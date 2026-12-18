from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import multiprocessing
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict
from enum import Enum
from functools import partial
from pathlib import Path

from doom_eap.content.options_foundation import load_options_schema, save_player_yaml
from doom_eap.launcher.launcher_doctor import Diagnostic, DoctorReport, LauncherDoctor
from doom_eap.launcher.launcher_injector import client_config_write, probe_core, probe_runtime_prerequisites
from doom_eap.launcher.launcher_platform import (
    STEAM_PROVIDER_FIELDS,
    ProcessInspectionError,
    SavedGamesSelection,
    SteamInstallationLocator,
    cleanup_legacy_doomeap_cfg,
    cleanup_stale_doom_config_bind,
    detect_doom_processes,
    discover_steam_remote_candidates,
    doom_saved_games_base,
    launch_doom_via_steam,
    launcher_config_lock,
    launcher_user_paths,
    migrate_legacy_launcher_data,
    normalize_steam_remote_dir,
    publish_file,
    read_ap_hotkey_state,
    redact_secrets,
    select_saved_games_dir,
    validate_game_root,
    validate_save_directory,
    write_ap_hotkey_states,
)
from doom_eap.launcher.launcher_support import write_support_bundle
from doom_eap.runtime.delivery import control_room
from doom_eap.strings import PlayerError, load_catalog

from .connection_errors import enrich_connection_failure, validate_server_address
from .events import EventOrigin, LauncherEvent, adapt_event, is_game_loading
from .install_journal import InstallationRecoveryRequired
from .launcher_core import ROOM_SLOT_DEFAULTS, LaunchWorkflow, RoomSnapshot, release_identity
from .launcher_integration import (
    IntegratedLaunchWorkflow,
    IntegratedSetupRecord,
    RoomSetupCoordinator,
    installed_package_issue_payload,
    setup_failure_payload,
)
from .launcher_interactions import LauncherInteractions
from .launcher_native_health import NativeHealthReader, doom_base_dir_from_config
from .launcher_repairs import apply_repair, install_game_link
from .launcher_reporting import (
    ScopedSupportReport,
    report_body,
    report_problem,
    save_report_draft,
    submission_endpoint,
    submit_report,
)
from .launcher_session import APSessionOwner, namespace_id
from .launcher_supervisor import BridgeSupervisor, LedgerReadAdapter
from .launcher_workers import LauncherWorkCancelled, LauncherWorkers
from .setup_progress import SetupStep
from .ui import strings
from .ui.strings import text as player_text


class LauncherState(str, Enum):
    IDLE = 'IDLE'
    CONNECTING = player_text('launcher.ui', 'connecting')
    CONNECTED = player_text('common', 'connected')
    FAILED = player_text('launcher.ui', 'failed')
    DISCONNECTING = 'DISCONNECTING'


logger = logging.getLogger(__name__)
AMMO_REFILL_KEYBIND_CONFIG = "ammo_refill_keybind"
DEFAULT_AMMO_REFILL_KEYBIND = "F9"

AMMO_REFILL_SUPPORTED_KEY_TOKENS = frozenset(
    {
        *(f'F{number}' for number in range(1, 13)), *(chr(code) for code in range(ord('A'), ord('Z') + 1)),
        *(str(number) for number in range(10)), 'Space', 'Tab', 'Backspace', 'Insert', 'Delete', 'Home', 'End',
        'PageUp', 'PageDown', 'Up', 'Down', 'Left', 'Right',
    }
)


def normalize_ammo_refill_keybind(keybind: str) -> str:
    """Accept one proven DOOM key token or an unbound value."""
    value = str(keybind).strip()
    value = {"pgup": "PageUp", "pgdn": "PageDown"}.get(value.casefold(), value)
    if not value or value.casefold() == "unbound":
        return ""
    if "\n" in value or "\r" in value or "+" in value or len(value) > 32:
        raise ValueError('Choose one key without Ctrl, Alt, or Shift.')
    folded = {token.casefold(): token for token in AMMO_REFILL_SUPPORTED_KEY_TOKENS}
    canonical = folded.get(value.casefold())
    if canonical is None:
        raise ValueError('Choose a letter, number, function key, or navigation key.')
    return canonical


def application_directory() -> Path:
    """Use distribution directory for external package resources."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    module_dir = Path(__file__).resolve().parent
    return module_dir if (module_dir / "data").is_dir() else Path(__file__).resolve().parents[2]


def bundle_directory() -> Path:
    """Return root directory for bundled resources (sys._MEIPASS in frozen runtime)."""
    if getattr(sys, "frozen", False) and hasattr(sys, '_MEIPASS'):
        return Path(sys._MEIPASS).resolve()
    return application_directory()


def client_directory(application_dir: Path) -> Path:
    client = application_dir / "client"
    if client.is_dir():
        return client
    if not getattr(sys, "frozen", False) and (application_dir / "data/options_schema.json").is_file():
        return application_dir
    raise PlayerError("launcher.controller", "client_folder_missing")


class LauncherController:
    """Own launcher state; UI consumes queued events on its main thread."""

    def __init__(self, application_dir: Path | None = None):
        self.application_dir = (application_dir or application_directory()).resolve()
        self.bundle_dir = bundle_directory()
        self.client_dir = client_directory(self.application_dir)
        self.user_paths = launcher_user_paths()
        migrate_legacy_launcher_data(self.application_dir / "launcher-data", self.user_paths)
        self.state_dir = self.user_paths.state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.user_paths.config_dir.mkdir(parents=True, exist_ok=True)
        self.user_paths.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.user_paths.config_dir / "launcher.json"
        self.events: queue.Queue[LauncherEvent] = queue.Queue()
        self.diagnostic_history: deque[str] = deque(maxlen=500)
        self._injector_output: str | None = None
        self.config = self._load_config()
        self.config.setdefault("core_auto_update", True)
        self.config.setdefault("death_link_grace", 0)
        self._configure_items_reader()
        if not self.config.get("client_state_file"):
            receipt_root = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) if os.name == "nt" else Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
            self.config["client_state_file"] = str(receipt_root / "doom-eternal-ap/client_state.json")
        for key, default, special in ((AMMO_REFILL_KEYBIND_CONFIG, "F9", False), ("special_toggle_keybind", "F10", True)):
            configured = self.config.get(key)
            if configured is None:
                configured = read_ap_hotkey_state(doom_base_dir_from_config(self.config), special=special)
            self.config[key] = normalize_ammo_refill_keybind(default if configured is None else configured)
        self._persist_config()
        self.options_schema = load_options_schema(self.client_dir / 'data' / 'options_schema.json')
        self.state = LauncherState.IDLE
        self.connected_room = False
        self.item_history_status: dict[str, object] | None = None
        self._physical_check_status = None
        self.supervisor: BridgeSupervisor | None = None
        self._lifecycle_lock = threading.Lock()
        self._condump_lock = threading.Lock()
        self._condump_pending = None
        self._pending_connect: dict[str, str] | None = None
        self.last_setup: IntegratedSetupRecord | None = None
        self._last_integration_diagnostic = None
        self._last_ap_session_status = None
        self._observed_room_processes = set()
        self._warned_early_processes = set()
        self.last_operation_failure = None
        self.last_setup_failure: dict[str, object] | None = None
        self.last_connection_error: dict[str, object] | None = None
        self.connection_attempt_id = 0
        self._supervisor_attempt = 0
        self.last_room_package_issue: dict[str, object] | None = None
        self.session_start_time = time.time()
        self.workers = LauncherWorkers(self._job_failed)
        self.interactions = LauncherInteractions(lambda kind, payload: self.emit(kind, **payload))
        self.workflow = IntegratedLaunchWorkflow(
            self.client_dir, self.state_dir, self.config_path, data_dir=self.user_paths.data_dir,
            event_sink=self._setup_event, consent=self._request_consent,
            confirmation=self._request_installation_confirmation,
            uninstall_confirmation=self._request_uninstall_confirmation,
            session_owner=APSessionOwner(self.client_dir, self.user_paths.data_dir, self.state_dir,
                                         config_path=self.config_path, archipelago_source=self._archipelago_source())
            if os.name != "nt" else None,
            stop_native_client=self._stop_native_client_for_installation,
        )
        self.setup = RoomSetupCoordinator(
            self.workflow, self._setup_event, self._setup_result, self.workers, self.interactions,
        )
        self._native_health_reader: NativeHealthReader | None = None
        self._last_native_health: dict[str, object] | None = None
        self._native_client_process: subprocess.Popen | None = None
        self._native_helper_startup: dict[str, object] = {
            'process_start_status': 'not_attempted', 'winerror': None, 'normalized_category': None,
            'disappeared_after_validation': False, 'latest_startup_error': None,
        }
        self._last_game_running: bool = False
        self._game_lifecycle_sample: bool | None = None
        self._game_lifecycle_sample_lock = threading.Lock()
        self._game_lifecycle_stop = threading.Event()
        self._game_lifecycle_thread: threading.Thread | None = None
        if self.config["core_auto_update"] and not self.config.get("core_runtime_manifest"):
            threading.Thread(target=self.workflow.core_runtime.check, name="CoreUpdateCheck", daemon=True).start()

    def _configure_items_reader(self):
        path = Path(self.config.get("delivery_ledger_file") or self.state_dir / "delivery.sqlite3").resolve()
        self.config["delivery_ledger_file"] = str(path)
        self.items_reader = LedgerReadAdapter(path, expected=bool(self.config.get("delivery_ledger_expected") or path.is_file()))
        self.items_diagnostics = {"availability": "inactive"}
        try:
            self.items_room = control_room(self.config.get("last_delivery_room"))
        except ValueError:
            self.items_room = None

    def _remember_delivery_room(self, event):
        self.items_room = control_room({"seed": event["seed_name"], "team": event["team"], "slot": event["slot"],
                                       "generation_fp": event["slot_data"]["native_generation_fingerprint"]})
        entry = {"server": str(self.config.get("server_address", "")),
                 "player": str(self.config.get("slot", "")), "room": asdict(self.items_room),
                 "item_names": event.get("item_names", {}), "player_names": event.get("player_names", {})}
        recent = [entry] + [row for row in self.config.get("recent_rooms", [])
                            if row.get("room") != entry["room"]]
        self.config.update(last_delivery_room=asdict(self.items_room), recent_rooms=recent[:8])
        self._persist_config()


    def _load_config(self) -> dict[str, object]:
        if self.config_path.is_file():
            try:
                value = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(value, dict):
                    value.pop("password", None)
                    return value
            except (OSError, json.JSONDecodeError):
                pass
        return {}

    def _restore_steam_provider(self) -> None:
        stored = self._load_config()
        if STEAM_PROVIDER_FIELDS.isdisjoint(stored):
            return
        for key in STEAM_PROVIDER_FIELDS:
            self.config.pop(key, None)
            if key in stored:
                self.config[key] = stored[key]

    def _persist_config(self, *, updates=None, discovery=None) -> None:
        temporary = self.config_path.with_suffix(".tmp")
        try:
            with launcher_config_lock(self.config_path):
                self._restore_steam_provider()
                if updates:
                    if "steam_remote_dir" in updates and "steam_id3" not in updates:
                        self.config.pop("steam_id3", None)
                    self.config.update(updates)
                if discovery is not None:
                    self._discover_steam_remote(discovery)
                    self.config.update(discovery)
                self.config.pop("password", None)
                payload = json.dumps(self.config, indent=2, sort_keys=True) + '\n'
                if self.config_path.is_file() and self.config_path.read_text(encoding='utf-8') == payload:
                    return
                temporary.write_text(payload, encoding='utf-8')
                publish_file(temporary, self.config_path, operation="launcher_config_publish")
        except OSError as error:
            error.code = "config_publish_failed"
            error.destination_path = str(self.config_path)
            raise

    def ensure_ammo_refill_keybind(self) -> Path | None:
        """Write AP-owned Ammo Refill hotkey state and clean stale config binds."""
        base_dir = doom_base_dir_from_config(self.config)
        if base_dir is None:
            return self._write_ammo_refill_keybind(base_dir)
        try:
            with client_config_write((base_dir,)):
                return self._write_ammo_refill_keybind(base_dir)
        except InstallationRecoveryRequired:
            return None

    def _write_ammo_refill_keybind(self, base_dir):
        configured_keybind = self.config.get(AMMO_REFILL_KEYBIND_CONFIG, DEFAULT_AMMO_REFILL_KEYBIND)
        normalized_keybind = self._configured_ammo_refill_keybind(configured_keybind)

        if base_dir is not None:
            cleanup_legacy_doomeap_cfg(base_dir)

        is_running = self.game_running_or_unknown()
        cleanup_stale_doom_config_bind(self.config, is_game_running=is_running)

        special = normalize_ammo_refill_keybind(str(self.config.get("special_toggle_keybind", "F10")))
        if normalized_keybind and normalized_keybind == special:
            raise ValueError('Choose different keys for Ammo Refill and Special Weapon.')
        state_file = write_ap_hotkey_states(base_dir, normalized_keybind, special)
        logger.info(
            'AMMO_HOTKEY_CONFIG path=%s token=%s state=%s', state_file, normalized_keybind or 'UNBOUND',
            'loaded' if normalized_keybind else 'disabled',
        )
        self._record_diagnostic(
            'AMMO_HOTKEY_CONFIG path={value_0} token={value_1} state={value_2}'.format(value_0=f'{state_file}', value_1=f"{normalized_keybind or 'UNBOUND'}", value_2=f"{('loaded' if normalized_keybind else 'disabled')}")
        )

        self.emit(
            'ammo_refill_keybind_status', state='configured' if normalized_keybind else 'unbound',
            configured_key=normalized_keybind, path=str(state_file) if state_file else None,
        )
        return state_file

    @staticmethod
    def _configured_ammo_refill_keybind(value):
        if not isinstance(value, str):
            return DEFAULT_AMMO_REFILL_KEYBIND
        try:
            return normalize_ammo_refill_keybind(value)
        except ValueError:
            return DEFAULT_AMMO_REFILL_KEYBIND

    def ensure_ammo_refill_config(self) -> Path | None:
        """Ensure launcher-managed Ammo Refill configuration."""
        return self.ensure_ammo_refill_keybind()

    def _proton_config_changed(self, proton_changed):
        if proton_changed and self.supervisor is not None and self.supervisor.running:
            try:
                self.supervisor.send_command('AP_CONTROL {"type":"core_runtime_reload"}')
            except (OSError, RuntimeError) as error:
                self.emit("core_runtime_rebind_pending", message=str(error))
        if proton_changed and self.connected_room and self.setup.current_event:
            self._queue_room_readiness(self.setup.current_event)

    def _write_client_preferences(self) -> None:
        try:
            self.workflow._publish_client_config(runtime_config=self.config)
        except InstallationRecoveryRequired:
            # the pending installation writes this file when it finishes, and Play must stay usable to resume it
            pass

    def save_config(self, updates: dict[str, object]) -> None:
        proton_changed = any(key in updates and updates[key] != self.config.get(key)
            for key in ("proton_executable", "proton_compat_data_dir"))
        if proton_changed and self.is_game_running():
            raise RuntimeError('Close DOOM Eternal before changing Proton.')
        self._persist_config(updates=updates)
        self._write_client_preferences()
        self._proton_config_changed(proton_changed)
        self.emit("configuration_saved", keys=tuple(updates))

    def set_launcher_language(self, code: str) -> None:
        if code not in load_catalog().languages:
            raise ValueError('unsupported launcher language: {value_0}'.format(value_0=f'{code}'))
        previous = dict(self.config)
        self.config["launcher_language"] = code
        try:
            self._persist_config()
        except OSError:
            self.config.clear()
            self.config.update(previous)
            raise

    def _save_game_root(self, game_root):
        root_value = game_root
        if root_value is None:
            for key in ("game_root", "doom_base_dir"):
                candidate = self.config.get(key)
                if candidate and str(candidate):
                    root_value = candidate
                    break
        root_path: Path | None = None
        if root_value is not None:
            try:
                root_path = Path(str(root_value)).expanduser()
                if root_path.name.casefold() == "base":
                    root_path = root_path.parent
            except (OSError, TypeError, ValueError, RuntimeError):
                root_path = None
        return root_path

    def resolve_saved_games_dir(
        self,
        *,
        configured: object = None,
        game_root: Path | str | None = None,
        known_base: Path | str | None = None,
    ) -> SavedGamesSelection:
        """Resolve the single effective Saved Games base with self-heal evidence.

        A configured path with valid .../id Software/DOOMEternal/base shape is
        preserved. A stale configured path (launcher/client directory, game
        installation, wrong shape, or missing) never becomes authority: the
        canonical Known-Folder/Proton base wins, then a single live-writer
        candidate, otherwise selection fails closed.
        """
        value = configured if configured is not None else self.config.get("save_games_dir")
        root_path = self._save_game_root(game_root)
        known = Path(str(known_base)).expanduser() if known_base is not None else None
        if known is None:
            try:
                known = doom_saved_games_base(game_root=root_path)
            except (OSError, TypeError, ValueError, RuntimeError):
                known = None
        client_dir = self.client_dir if self.client_dir != self.application_dir else None
        return select_saved_games_dir(
            str(value) if value is not None and str(value) else None, known_base=known, app_dir=self.application_dir,
            client_dir=client_dir, game_root=root_path, game_running=self.game_running_or_unknown(),
        )

    def _discover_steam_remote(self, found):
        try:
            remote, steam_id3 = normalize_steam_remote_dir(self.config.get("steam_remote_dir"), self.config.get("steam_id3"))
        except ValueError:
            candidates = discover_steam_remote_candidates(self.config, found.get("game_root") or self.config.get("doom_base_dir"))
            if not candidates:
                return
            remote, steam_id3 = candidates[0]
        self.config.pop("ambiguous_steam_remote_dirs", None)
        found.update(steam_remote_dir=str(remote), steam_id3=steam_id3)

    def discover(self) -> dict[str, object]:
        found: dict[str, object] = {"platform": "windows" if os.name == "nt" else "linux"}
        installations, sentinel = SteamInstallationLocator().inspect_discovery()
        found["game_discovery"] = asdict(sentinel)
        game_root_value: Path | None = None
        if len(installations) == 1:
            installation = installations[0]
            game_root_value = installation.game_root
            found["game_root"] = str(installation.game_root)
            found["doom_base_dir"] = str(installation.game_root / "base")
        elif len(installations) > 1:
            found["ambiguous_game_roots"] = [str(item.game_root) for item in installations]

        selection = self.resolve_saved_games_dir(game_root=game_root_value)
        if selection.path is not None:
            found["save_games_dir"] = str(selection.path)
        if selection.repaired and selection.path is not None:
            found["save_games_repair"] = {
                'previous_path': selection.previous_path, 'selected_path': str(selection.path),
                'source': selection.source, 'reason': selection.reason,
            }
            self.emit(
                'SAVED_GAMES_PATH_REPAIRED', previous_path=selection.previous_path, selected_path=str(selection.path),
                source=selection.source, reason=selection.reason,
            )

        self._persist_config(discovery=found)
        self._write_client_preferences()
        self.emit("discovery_changed", attempt_id=None, launcher_job_generation=None, setup_progress_room=None, **found)
        return found

    def game_processes(self) -> tuple[dict[str, object], ...]:
        return detect_doom_processes()

    def game_running_or_unknown(self) -> bool:
        """Treat an unreadable process list as running so callers stay on the safe side."""
        try:
            return self.is_game_running()
        except ProcessInspectionError:
            return True

    def is_game_running(self) -> bool:
        return any(str(item.get("name", "")).casefold() in {"doometernalx64vk", "doometernalx64vk.exe"} for item in self.game_processes())

    def _prepare_launch_session(self, job, configuration, snapshot):
        root = validate_game_root(Path(str(configuration.get("game_root") or configuration.get("doom_base_dir"))))
        prerequisites = probe_runtime_prerequisites(root, self.client_dir, configuration)
        if not prerequisites.ok:
            raise RuntimeError('Cannot play: ' + "; ".join(check.message for check in prerequisites.checks if not check.ok))
        workflow = self.workflow.for_job(job, self._setup_event, self.interactions.for_job(job))
        installed = workflow.install_state(snapshot)
        if installed.state != "already_installed":
            raise RuntimeError('Prepare the room package before playing')
        workflow.ensure_game_link(root)
        configuration.update(workflow._config())
        status = workflow.session_owner.prepare(snapshot, configuration)
        return status

    def launch_game(self, *, platform: str | None = None) -> str:
        """Prepare process-session admission on the shared worker before opening Steam."""
        event = self.setup.current_event
        if not self.connected_room or not event:
            raise RuntimeError('Connect to an AP room before playing')
        snapshot = RoomSnapshot.from_event(event)
        configuration = dict(self.config)
        generation = self.workers.generation

        def operation(job):
            job.check()
            status = self._prepare_launch_session(job, configuration, snapshot)
            job.check()
            if status["state"] in {"admitted", "awaiting_admission", "recovering", "awaiting_resume"}:
                self.emit("ap_session_status", **status)
                return
            if status["state"] not in {"prelaunch_ready", "awaiting_recovery"}:
                raise RuntimeError('An AP game process is already active or requires attention')
            if (platform or os.name) == "nt" and not self._ensure_native_client(generation=generation):
                raise RuntimeError('The game integration helper could not start')
            self.emit("ap_session_status", **status)
            url = launch_doom_via_steam()
            self.emit("steam_launch_requested", url=url)

        if not self.workers.submit("launch_game", operation, generation=generation):
            raise RuntimeError('A game launch is already being prepared')
        return "queued"


    def _request_consent(self, spec) -> bool:
        return self.interactions.consent(spec)

    def resolve_consent(self, request_id: str, accepted: bool) -> None:
        self.interactions.resolve('dependency_consent_required', request_id, accepted)

    def _request_installation_confirmation(self) -> bool:
        return self.interactions.confirmation()

    def resolve_installation_confirmation(self, request_id: str, confirmed: bool) -> None:
        self.interactions.resolve('installation_confirmation_required', request_id, confirmed)

    def _request_uninstall_confirmation(self) -> bool:
        return self.interactions.uninstall_confirmation()

    def resolve_uninstall_confirmation(self, request_id: str, confirmed: bool) -> None:
        self.interactions.resolve('uninstall_confirmation_required', request_id, confirmed)

    def confirm_manual_installation(self, *, generation: int | None = None) -> bool:
        """Queue verified manual-install acknowledgement for the captured room."""
        with self._lifecycle_lock:
            generation = self.workers.generation if generation is None else generation
            if not self.workers.accepts(generation):
                return False
            last_event = self.setup.current_event
        if not last_event:
            raise RuntimeError('No connected room session is available.')

        transaction_id = self.last_setup.transaction_id if self.last_setup else self.workflow.installation_transaction_id()

        def operation(job):
            job.check()
            workflow = self.workflow.for_job(job, self._setup_event, self.interactions.for_job(job))
            snapshot = RoomSnapshot.from_event(last_event)
            record = workflow.confirm_manual_installation(snapshot, str(last_event.get("endpoint") or ""),
                                                          transaction_id=transaction_id)
            self._setup_result(record, job.generation)
            if record.adapter_state == 'manual_install_required':
                self._setup_event('manual_install_required', job.event({'message': record.adapter_message}))
                return
            if record.user_confirmed:
                self._setup_event('log', job.event({'message': 'Manual mod installation confirmed.'}))
            self._setup_event("setup_ready", job.event({
                'manifest_hash': record.manifest_hash, 'randomize_dash': record.randomize_dash,
                'adapter_state': record.adapter_state, 'message': record.adapter_message,
                'steam_launch_option': record.steam_launch_option, 'new_install': record.new_install,
            }))

        return self.workers.submit(
            ('manual_confirmation', self.setup.room_key(last_event)), operation, generation=generation,
        )

    def _entrypoint(self) -> Path:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve()
        return self.client_dir / "doom_eap" / "launcher" / "launcher_app.py"

    def _archipelago_source(self) -> Path | None:
        if getattr(sys, "frozen", False):
            return None
        configured = os.environ.get("ARCHIPELAGO_SOURCE")
        candidate = Path(configured).expanduser() if configured else self.application_dir.parent / "Archipelago"
        return candidate.resolve() if (candidate / "CommonClient.py").is_file() else None

    def _start_supervisor(self, connection: dict[str, str]) -> None:
        profile = hashlib.sha256(f"{connection['endpoint']}\x00{connection['slot']}\x00{self.state_dir}".encode()).hexdigest()
        supervisor = BridgeSupervisor(
            entrypoint=self._entrypoint(), application_dir=self.client_dir, config_path=self.config_path,
            profile_id=profile, event_sink=lambda event: self._worker_event(supervisor, event),
            log_sink=lambda text: self._worker_log(supervisor, text), archipelago_source=self._archipelago_source(),
        )
        with self._lifecycle_lock:
            self.supervisor = supervisor
            self._physical_check_status = None
            self._supervisor_attempt = self.connection_attempt_id
            self.state = LauncherState.CONNECTING
        try:
            supervisor.start(
                endpoint=connection['endpoint'], player=connection['slot'], password=connection['password'],
            )
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            with self._lifecycle_lock:
                if self.supervisor is supervisor:
                    self.supervisor = None
                    self.state = LauncherState.FAILED
            self.emit('setup_failed', code='bridge_start_failed', **setup_failure_payload(error, phase='game_setup'))
            return
        self.emit("connecting", endpoint=connection["endpoint"], slot=connection["slot"])

    def _begin_connection(self):
        with self._lifecycle_lock:
            if "new_ap_save" in self.workers.active:
                raise RuntimeError('Wait for the save operation to finish before reconnecting.')
            if self.state in {LauncherState.CONNECTING, LauncherState.CONNECTED}:
                raise RuntimeError('Disconnect from the current room first.')
            if self.state is LauncherState.DISCONNECTING:
                raise RuntimeError('Disconnecting… Wait before joining another room.')
            self.connection_attempt_id += 1
            self.item_history_status = None
            self.setup.invalidate()

    def connect(self, *, endpoint: str, slot: str, password: str, game_root: str, saves_root: str) -> None:
        if not endpoint.strip():
            raise ValueError('server address is required')
        if not slot.strip():
            raise ValueError('player name is required')
        endpoint = validate_server_address(endpoint)
        game = validate_game_root(Path(game_root))
        saves = validate_save_directory(Path(saves_root))
        self._begin_connection()
        self.interactions.cancel_all()
        self.save_config(
            {
                'server_address': endpoint, 'slot': slot.strip(), 'game_root': str(game),
                'doom_base_dir': str(game / 'base'), 'save_games_dir': str(saves),
            }
        )
        self.ensure_ammo_refill_config()
        connection = {'endpoint': endpoint, 'slot': slot.strip(), 'password': password}
        stop_failed_worker: BridgeSupervisor | None = None
        with self._lifecycle_lock:
            if self.state in {LauncherState.CONNECTING, LauncherState.CONNECTED}:
                raise RuntimeError('Disconnect from the current room first.')
            if self.state is LauncherState.DISCONNECTING:
                raise RuntimeError('Disconnecting… Wait before joining another room.')
            if self.supervisor is not None:
                self._pending_connect = connection
                self.state = LauncherState.CONNECTING
                stop_failed_worker = self.supervisor
        if stop_failed_worker is not None:
            stop_failed_worker.stop(emit_disconnected=False)
            return
        self._start_supervisor(connection)

    def request_integration_status(self) -> bool:
        with self._lifecycle_lock:
            generation = self.workers.generation
            game_root = self.config.get("game_root") or self.config.get("doom_base_dir")

        def operation(job):
            root = Path(str(game_root)).expanduser().resolve() if game_root else None
            meathook = probe_core(root)
            try:
                health = self.native_health()
                state = str(health.get("state", "not_ready")) if isinstance(health, dict) else "not_ready"
            except (OSError, RuntimeError, ValueError, KeyError):
                state = "not_ready"
                health = {"reason": "health_unavailable", "session": dict(self.workflow.session_owner.status)}
            self._setup_event("integration_status", job.event({
                'meathook_ok': meathook.ok, 'meathook_status': meathook.status.value,
                'meathook_message': meathook.message, 'native_state': state, 'reason': health.get('reason'),
                'session': health.get('session', {}),
            }))

        return self.workers.submit("integration_status", operation, generation=generation)

    @staticmethod
    def _emit_room_session_failure(emit, state, error):
        phase = "game_setup" if getattr(error, "failure_domain", None) == "game_setup" else "campaign_session"
        emit("room_install_state", state="already_installed", manifest_hash=state.manifest_hash,
             staged_mod=state.staged_mod, steam_launch_option=state.steam_launch_option,
             readiness="blocked", readiness_reason=str(error),
             **setup_failure_payload(error, phase=phase))

    def _queue_room_readiness(self, event) -> bool:
        generation = self.workers.generation
        event = deepcopy(event)
        configuration = dict(self.config)

        def operation(job):
            def emit(kind, **payload):
                self._setup_event(kind, job.event(payload))

            def readiness_event(kind, payload):
                self._setup_event(kind, {**payload, "setup_progress_step": SetupStep.SAVE})

            try:
                snapshot = RoomSnapshot.from_event(event)
                workflow = self.workflow.for_job(job, readiness_event, self.interactions.for_job(job))
                state = workflow.install_state(snapshot)
            except LauncherWorkCancelled:
                raise
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                issue = setup_failure_payload(error, phase="room_snapshot")
                emit(
                    'room_install_state', state='install_needed',
                    reason='could not verify installed room mod: {value_0}'.format(value_0=f'{error}'),
                    readiness='blocked', readiness_reason=str(error), **issue,
                )
                return
            session_state = None
            if state.state == "already_installed" and state.readiness != "blocked":
                job.check()
                try:
                    root = workflow._game_root(configuration)
                    workflow.ensure_game_link(root)
                    configuration.update(workflow._config())
                    status = workflow.session_owner.prepare(snapshot, configuration)
                except (RuntimeError, OSError, ValueError) as error:
                    self._emit_room_session_failure(emit, state, error)
                    return
                job.check()
                emit("ap_session_status", **status)
                session_state = status.get("state")
            emit(
                'room_install_state', state=state.state, manifest_hash=state.manifest_hash, staged_mod=state.staged_mod,
                steam_launch_option=state.steam_launch_option, reason=state.reason, readiness=state.readiness,
                readiness_reason=state.readiness_reason, reason_code=state.reason_code, session_state=session_state,
                **installed_package_issue_payload(state.reason) if state.state == 'update_required' else {},
            )

        return self.workers.submit(("room_readiness", self.setup.room_key(event)), operation, generation=generation)

    def process_event(self, event: dict[str, object]) -> bool | None:
        attempt = event.get("attempt_id")
        if attempt is not None and attempt != self.connection_attempt_id:
            return False
        generation = event.get("launcher_job_generation")
        if generation is not None and not self.workers.accepts(generation):
            return False
        event_type = event.get("type")
        if event_type == "connected":
            self.connected_room = True
            self.last_setup_failure = None
            self.last_room_package_issue = None
            self._remember_delivery_room(event)
            self.setup.observe(event)
            self._queue_room_readiness(event)

    def send_chat(self, text: str) -> None:
        if not text.strip():
            return
        with self._lifecycle_lock:
            connected = self.connected_room
            supervisor = self.supervisor
        if not connected or supervisor is None:
            raise RuntimeError('not connected')
        supervisor.send_chat(text)

    def request_items(self, query, *, online=False) -> bool:
        generation = self.workers.generation

        def operation(job):
            result = asyncio.run(self.items_reader.read(query, online=online))
            job.check()
            self.items_diagnostics = {"availability": result.availability.value, "online": result.online,
                "authority": result.authority.value if result.authority else None,
                "watermark": result.page.watermark if result.page is not None else None}
            self._queue_event(result)

        return self.workers.submit(("items", query.request_id), operation, generation=generation, serialized=False)

    def request_delivery_capabilities(self, room, request_id):
        supervisor = self.supervisor
        if self.connected_room and supervisor is not None:
            try:
                supervisor.request_delivery_capabilities(room, request_id)
            except (RuntimeError, OSError):
                return False
            return True
        return False

    def resolve_item(self, request):
        supervisor = self.supervisor
        if not self.connected_room or supervisor is None:
            raise RuntimeError('delivery connection unavailable')
        supervisor.resolve_item(request)


    def set_ap_keybinds(self, refill: str, special: str) -> None:
        refill, special = normalize_ammo_refill_keybind(refill), normalize_ammo_refill_keybind(special)
        if refill and refill == special:
            raise ValueError('Choose different keys for Ammo Refill and Special Weapon.')
        previous = {key: self.config.get(key) for key in (AMMO_REFILL_KEYBIND_CONFIG, "special_toggle_keybind")}
        write_ap_hotkey_states(doom_base_dir_from_config(self.config), refill, special)
        try:
            self.save_config({AMMO_REFILL_KEYBIND_CONFIG: refill, "special_toggle_keybind": special})
        except OSError:
            self.config.update(previous)
            write_ap_hotkey_states(doom_base_dir_from_config(self.config), str(previous[AMMO_REFILL_KEYBIND_CONFIG]), str(previous["special_toggle_keybind"]))
            raise
        self.emit("ammo_refill_keybind_status", state="configured", keybind=refill)

    def set_killsanity_counter_visible(self, visible: bool) -> None:
        if type(visible) is not bool:
            raise ValueError('Killsanity counter visibility must be a boolean')
        previous = self.config.get("killsanity_counter_visible", True)
        try:
            self.save_config({"killsanity_counter_visible": visible})
        except OSError:
            self.config["killsanity_counter_visible"] = previous
            raise
        supervisor = self.supervisor
        if supervisor is not None and supervisor.running:
            control = json.dumps({"type": "killsanity_counter_visibility", "visible": visible})
            try:
                supervisor.send_command(f'AP_CONTROL {control}')
            except (OSError, RuntimeError) as error:
                self.emit("killsanity_counter_status", state="pending", message=str(error))

    def set_death_link_grace(self, deaths: int) -> None:
        if type(deaths) is not int or not 0 <= deaths <= 2147483647:
            raise ValueError('Enter a whole number of deaths from 0 to 2147483647.')
        previous = self.config.get("death_link_grace", 0)
        try:
            self.save_config({"death_link_grace": deaths})
        except OSError:
            self.config["death_link_grace"] = previous
            raise
        supervisor = self.supervisor
        if supervisor is not None and supervisor.running:
            try:
                supervisor.send_command('AP_CONTROL {"type":"deathlink_grace"}')
            except (OSError, RuntimeError):
                self.emit('deathlink_progress', status='unavailable', interval=max(1, deaths), remaining=None)

    def ap_backups(self) -> list[str]:
        if not self.connected_room or not self.setup.current_event:
            raise RuntimeError('Connect to a room before selecting its AP backups')
        return self.workflow.session_owner.list_backups(RoomSnapshot.from_event(self.setup.current_event))

    def request_ap_save_inspection(self, *, copy_files=False) -> bool:
        if not self.connected_room or not self.setup.current_event:
            raise RuntimeError('Connect to a room before inspecting its AP save')
        snapshot = RoomSnapshot.from_event(self.setup.current_event)
        configuration = dict(self.config)

        def operation(job):
            job.check()
            try:
                if copy_files:
                    archive = job.publish(lambda: self.workflow.session_owner.backup_local_files(snapshot, configuration))
                    self.emit("ap_backup_result", **job.event({"message":
                        player_text('launcher.controller', 'backup_verified', value_0=f'{archive}')}))
                else:
                    inspection = self.workflow.session_owner.inspect_campaign(snapshot, configuration)
                    job.check()
                    self.emit("ap_save_inspection", **job.event({"inspection": inspection}))
            except LauncherWorkCancelled:
                raise
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                self.emit("ap_save_error", **job.event({"message": str(error), "code": getattr(error, "code", None)}))

        return self.workers.submit("ap_save_inspection", operation, generation=self.workers.generation)

    def request_new_ap_save(self) -> bool:
        if not self.connected_room or not self.setup.current_event:
            raise RuntimeError('Connect to the existing room before creating its new game save')
        if self.workflow.session_owner.game_processes(self.config) != ():
            raise RuntimeError('Exit DOOM Eternal before creating a new AP game save')
        snapshot = RoomSnapshot.from_event(self.setup.current_event)
        configuration = dict(self.config)
        supervisor = self.supervisor
        self.disconnect()

        def operation(job):
            job.check()
            if supervisor is not None and not supervisor.wait_stopped(15):
                raise RuntimeError('The bridge has not stopped; existing saves were kept')
            archive = job.publish(lambda: self.workflow.session_owner.restart_campaign(snapshot, configuration))
            self.emit("ap_backup_result", message=player_text("launcher.save", "restart_ready", path=str(archive)))

        return self.workers.submit("new_ap_save", operation, generation=self.workers.generation)

    def request_ap_backup(self, *, restore=None) -> bool:
        if not self.connected_room or not self.setup.current_event:
            raise RuntimeError('Connect to a room before managing its AP save')
        snapshot=RoomSnapshot.from_event(self.setup.current_event)
        configuration=dict(self.config)

        def operation(job):
            job.check()
            if restore is not None:
                self.workflow.session_owner.prepare(snapshot,configuration,recovery_basename=restore)
                message=player_text('launcher.controller', 'backup_restore_ready')
            else:
                expected=namespace_id(snapshot.seed_name,snapshot.team,snapshot.slot,
                                      snapshot.slot_data["native_generation_fingerprint"])
                if self.workflow.session_owner.namespace != expected:
                    raise RuntimeError('The live AP session belongs to a different room')
                result=self.workflow.session_owner.create_backup()
                message=player_text('launcher.controller', 'backup_verified', value_0=f"{result['basename']}")
            job.check()
            self.emit("ap_backup_result",**job.event({"message":message}))

        return self.workers.submit("ap_backup",operation,generation=self.workers.generation)

    def request_inventory_resync(self, *, domain="all", item_id=None) -> None:
        with self._lifecycle_lock:
            connected = self.connected_room
            supervisor = self.supervisor
        if not connected:
            raise RuntimeError('not connected')
        if supervisor is None or not supervisor.running:
            raise RuntimeError('bridge worker is not running')
        try:
            supervisor.request_inventory_resync(domain=domain, item_id=item_id)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            message = str(error).replace("\r", " ").replace("\n", " ")[:512]
            self.emit("inventory_resync", status="error", message=message)
            raise

    def disconnect(self) -> None:
        with self._lifecycle_lock:
            self.setup.invalidate()
        self.interactions.cancel_all()
        self._stop_native_client()
        supervisor: BridgeSupervisor | None
        with self._lifecycle_lock:
            if self.state is LauncherState.DISCONNECTING:
                return
            supervisor = self.supervisor
            self._pending_connect = None
            self.connected_room = False
            self.item_history_status = None
            self.last_setup_failure = None
            self.last_room_package_issue = None
            if supervisor is None:
                self.state = LauncherState.IDLE
            else:
                self.state = LauncherState.DISCONNECTING
        if os.name != "nt" and self.workflow.session_owner.can_close():
            try:
                self.workflow.session_owner.retire(reason="room_disconnected")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                logger.warning("Could not retire the AP session on disconnect: %s", error)
        if supervisor is None:
            self.emit("disconnected", intentional=True)
            return
        supervisor.stop(emit_disconnected=False)

    def save_player_options(
        self,
        destination: Path,
        player_name: str,
        values: dict[str, object],
        *, imported: dict[str, object] | None = None,
    ) -> Path:
        """Save future-room generation input without touching connected room state."""
        saved = save_player_yaml(destination, self.options_schema, player_name, values, imported=imported)
        self.emit("player_yaml_saved", path=str(saved))
        return saved

    def _start_room_setup(self, *, force: bool, generation: int | None) -> bool:
        with self._lifecycle_lock:
            generation = self.workers.generation if generation is None else generation
            if not self.workers.accepts(generation):
                return False
            self.ensure_ammo_refill_config()
        return self.setup.start(force=force, generation=generation)

    def prepare_setup(self, *, generation: int | None = None) -> bool:
        return self._start_room_setup(force=False, generation=generation)

    def reinstall_setup(self, *, generation: int | None = None) -> bool:
        return self._start_room_setup(force=True, generation=generation)

    def uninstall_setup(self, *, generation: int | None = None) -> dict[str, object]:
        """Queue current room package uninstall on serialized setup worker."""
        with self._lifecycle_lock:
            generation = self.workers.generation if generation is None else generation
            if not self.workers.accepts(generation):
                raise RuntimeError('Room changed before uninstall confirmation.')
            last_event = self.setup.last_event
            connected = self.connected_room
        if not connected or not last_event:
            raise RuntimeError('connect to room before uninstalling its mod')
        if not self.setup.submit_uninstall(last_event, generation=generation):
            payload = {
                'state': 'attention', 'message': 'Another room setup or uninstall operation is already active.',
                'attention': True,
            }
            self.emit("uninstall_attention", **payload)
            return payload
        return {"state": "queued", "attention": False}

    def close(self) -> bool:
        if not self.workflow.session_owner.can_close():
            raise PlayerError('launcher.ui', 'close_doom_eternal_before_closing_this_launcher')
        self.workers.close(timeout=0)
        if self.workers.active:
            return False
        self.workflow.session_owner.retire(reason="launcher_closed")
        self._game_lifecycle_stop.set()
        lifecycle_thread = self._game_lifecycle_thread
        if lifecycle_thread is not None and lifecycle_thread.is_alive():
            lifecycle_thread.join(timeout=1.0)
        self._stop_native_client()
        self.disconnect()
        return True

    def emit(self, kind: str, **payload: object) -> None:
        event = {"type": kind, **payload}
        self._queue_event(event)

    def _queue_event(self, event, *, origin=EventOrigin.APPLICATION) -> None:
        self._record_event(event)
        if event["type"] == "connected":
            room = RoomSetupCoordinator.room_key(event)
        else:
            room = None if origin is EventOrigin.BRIDGE else self.setup.current_room_key
        self.events.put(adapt_event(event, origin=origin, attempt=self.connection_attempt_id,
            generation=self.workers.generation if origin is EventOrigin.APPLICATION else None, room=room))

    def _record_diagnostic(self, text: object) -> None:
        sanitized = redact_secrets(str(text)).replace("\r", " ").replace("\n", " ").strip()
        if sanitized:
            self.diagnostic_history.append(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + sanitized[:1000])

    def _record_event(self, event: dict[str, object]) -> None:
        kind = str(event.get("type", "event"))
        if "heartbeat" in kind.casefold():
            return
        fields = []
        for key in (
            'endpoint', 'slot', 'seed_name', 'state', 'code', 'reason', 'message', 'raw_message', 'technical_message',
            'failure_domain', 'recovery_action', 'category', 'attempt_id', 'reason_codes', 'meathook_ok',
            'meathook_status', 'meathook_message', 'native_state',
        ):
            if key in event and event[key] not in (None, ""):
                fields.append(f"{key}={event[key]}")
        message = f"{kind}: {' | '.join(fields) or 'received'}"
        if kind == "integration_status":
            if self._last_integration_diagnostic == message:
                return
            self._last_integration_diagnostic = message
        self._record_diagnostic(message)

    def _normalize_worker_event(self, kind, event):
        if kind == "item_history_status":
            self.item_history_status = dict(event)
        if kind == "error" and not event.get("failure_domain"):
            event = enrich_connection_failure(event, attempt_id=self.connection_attempt_id)
            self.last_connection_error = dict(event)
        if kind == "setup_failed" and not event.get("failure_domain"):
            event = {
                **event,
                **setup_failure_payload(RuntimeError(str(event.get('message', 'setup failed'))), phase='game_setup'),
            }
        if kind == "setup_failed" and not event.get("attempt_id"):
            event = {**event, "attempt_id": self.connection_attempt_id}
        return event

    def _worker_connection_state(self, kind, supervisor, emit_event, stop_failed_worker, pending, intentional_disconnect, stop_native):
        if kind in {"client_started", "connecting"}:
            if self.state is not LauncherState.DISCONNECTING:
                self.state = LauncherState.CONNECTING
        elif kind == "connected":
            emit_event = self._worker_connected()
        elif kind in {"error", "setup_failed"}:
            emit_event, stop_failed_worker = self._worker_failed(supervisor)
            stop_native = True
        elif kind in {"client_stopping", "disconnected"}:
            emit_event = self._worker_disconnecting(kind)
        elif kind == "worker_stopped":
            pending, intentional_disconnect = self._worker_stopped()
            emit_event = False
            stop_native = True
        return emit_event, stop_failed_worker, pending, intentional_disconnect, stop_native

    def _worker_connected(self):
        if self.state is LauncherState.DISCONNECTING:
            return False
        self.state = LauncherState.CONNECTED
        self.last_setup_failure = None
        self.last_connection_error = None
        self.last_room_package_issue = None
        return True

    def _worker_failed(self, supervisor):
        if self.state is LauncherState.DISCONNECTING or self._pending_connect is not None:
            return False, False
        self.state = LauncherState.FAILED
        self.connected_room = False
        return True, supervisor.running

    def _worker_disconnecting(self, kind):
        if kind == "disconnected":
            self.last_setup_failure = None
            self.last_room_package_issue = None
        return not (self.state in {LauncherState.FAILED, LauncherState.DISCONNECTING} or self._pending_connect is not None)

    def _worker_stopped(self):
        self.supervisor = None
        pending = None
        intentional_disconnect = False
        if self._pending_connect is not None:
            pending = self._pending_connect
            self._pending_connect = None
            self.state = LauncherState.CONNECTING
        elif self.state is LauncherState.DISCONNECTING:
            self.state = LauncherState.IDLE
            intentional_disconnect = True
        elif self.state is not LauncherState.FAILED:
            self.state = LauncherState.FAILED
        return pending, intentional_disconnect

    def _worker_event(self, supervisor: BridgeSupervisor, event: dict[str, object]) -> None:
        kind = str(event.get("type", ""))
        stop_failed_worker = False
        pending: dict[str, str] | None = None
        emit_event = True
        intentional_disconnect = False
        stop_native = False
        with self._lifecycle_lock:
            if supervisor is not self.supervisor:
                return
            if kind == "physical_check_status":
                self._physical_check_status = {name: event.get(name) for name in (
                    "last_scan_ms", "pending_files", "blocked_reason")}
                return
            event = self._normalize_worker_event(kind, event)
            emit_event, stop_failed_worker, pending, intentional_disconnect, stop_native = self._worker_connection_state(kind, supervisor, emit_event, stop_failed_worker, pending, intentional_disconnect, stop_native)
        if stop_native:
            self._stop_native_client()
        if emit_event:
            self._queue_event(event, origin=EventOrigin.BRIDGE)
        if stop_failed_worker:
            supervisor.stop(emit_disconnected=False)
        if intentional_disconnect:
            self.emit("disconnected", intentional=True)
        if pending is not None:
            self._start_supervisor(pending)

    def _worker_log(self, supervisor: BridgeSupervisor, text: str) -> None:
        with self._lifecycle_lock:
            if supervisor is not self.supervisor or not text:
                return
            self._record_diagnostic(f"worker: {text}")
            self.events.put(adapt_event({"type": "log", "message": text, "attempt_id": self._supervisor_attempt},
                                        origin=EventOrigin.BRIDGE))

    def _job_failed(self, job, error) -> None:
        self._setup_event(
            'setup_failed',
            {**setup_failure_payload(error, phase='game_setup'), 'launcher_job_generation': job.generation},
        )

    def _setup_runtime_event(self, kind, payload, runtime_changed):
        if kind == "injector_started":
            self._injector_output = None
        elif kind == "injector_finished":
            output = (''.join(('stdout:', '\n', '', '{value_0}'.format(value_0=f"{payload.get('stdout', '')}"), '', '\n', 'stderr:', '\n', '', '{value_0}'.format(value_0=f"{payload.get('stderr', '')}"))))
            self._injector_output = output
        if kind == "core_runtime_selected":
            old = self.config.get("selected_core_runtime_manifest")
            self.config["selected_core_runtime_manifest"] = payload["path"]
            self._persist_config()
            runtime_changed = old != payload["path"]
        return runtime_changed

    def _setup_meathook_evidence(self, kind, payload):
        if (kind == "setup_ready" and payload.get("adapter_state") == "applied") or (
            kind == "room_install_state" and payload.get("state") == "already_installed"
            and payload.get("readiness") == "blocked"
        ):
            game_root = self.config.get("game_root") or self.config.get("doom_base_dir")
            meathook = probe_core(Path(str(game_root)).expanduser().resolve() if game_root else None)
            payload = {**payload, "meathook_ok": meathook.ok, "meathook_status": meathook.status.value}
        return payload

    def _clear_session_failure(self, kind, payload):
        if kind == "setup_ready" or (kind == "ap_session_status" and payload.get("state") in {"prelaunch_ready", "admitted"}):
            from .launcher_platform import _atomic_write_bytes

            try:
                self.state_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(self.state_dir / "session_prepare_success.json", b'{"status":"ready"}\n')
            except OSError:
                logger.exception("AP_SESSION_PREPARATION_SUCCESS_WRITE_FAILED")
        if kind in {"ap_session_status", "room_install_state"} and (payload.get("state") in {"prelaunch_ready", "admitted"} or payload.get("readiness") == "ready"):
            if self.last_setup_failure and self.last_setup_failure.get("failure_domain") in {"campaign_session", "proton_runtime"}:
                self.last_setup_failure = None

    def _setup_failure_state(self, kind, payload):
        if kind == "setup_failed" or (kind == "room_install_state" and payload.get("readiness") == "blocked"
                                      and payload.get("failure_domain") in {"campaign_session", "proton_runtime"}):
            self.last_setup_failure = dict(payload)
            if payload.get("failure_domain") in {"room_package", "installed_room_package"}:
                self.last_room_package_issue = dict(payload)
        elif kind == "room_install_state" and (
            payload.get("state") == "update_required" or payload.get("failure_domain") in {"room_package", "installed_room_package"}
        ):
            self.last_room_package_issue = {"type": kind, **payload}
        elif kind == "setup_ready":
            self.last_setup_failure = None
            self.last_room_package_issue = None
            self._clear_session_failure(kind, payload)
        else:
            self._clear_session_failure(kind, payload)

    def _setup_event(self, kind: str, payload: dict[str, object]) -> None:
        runtime_changed = False
        with self._lifecycle_lock:
            generation = payload.get("launcher_job_generation")
            if generation is not None and not self.workers.accepts(generation):
                return
            payload = self._setup_progress_context(payload)
            runtime_changed = self._setup_runtime_event(kind, payload, runtime_changed)
            payload = self._setup_meathook_evidence(kind, payload)
            self._setup_failure_state(kind, payload)
            self.emit(kind, **payload)
        if runtime_changed:
            self._write_client_preferences()
            supervisor = self.supervisor
            if supervisor is not None and supervisor.running:
                try:
                    supervisor.send_command('AP_CONTROL {"type":"core_runtime_reload"}')
                except (OSError, RuntimeError) as error:
                    self.emit("core_runtime_rebind_pending", message=str(error))
            self._stop_native_client()

    def _setup_progress_context(self, payload):
        if "launcher_job_generation" not in payload:
            return payload
        room = self.setup.current_event
        return {'setup_progress_room': RoomSetupCoordinator.room_key(room) if room else None, **payload}

    def _setup_result(self, record: IntegratedSetupRecord, generation: int) -> None:
        with self._lifecycle_lock:
            if not self.workers.accepts(generation):
                return
            self.last_setup = record
        if record.adapter_state == "applied":
            self.ensure_ammo_refill_config()

    def _native_start_failure(
        self,
        *,
        reason: str,
        technical_message: str,
        executable_path: Path,
        exit_code: int | None = None,
    ) -> None:
        if reason == "native_helper_missing":
            message = (
                'A required DoomEAP file is missing. Check Windows Security -> Protection history, then reinstall DoomEAP from its official download. If it happens again, select Help -> SAVE SUPPORT REPORT.'
            )
        elif reason == "native_helper_application_control_blocked":
            message = (
                'Windows blocked DoomEAP from starting its game connection. Select Help -> SAVE SUPPORT REPORT and ask your device administrator or DoomEAP support for help.'
            )
        elif reason == "native_helper_removed_after_validation":
            message = (
                'DoomEAP could not start its game connection. Check Windows Security -> Protection history, retry once, then select Help -> SAVE SUPPORT REPORT if it continues.'
            )
        elif reason == "native_helper_access_denied":
            message = (
                'DoomEAP could not start its game connection. Check Windows Security -> Protection history, retry once, then select Help -> SAVE SUPPORT REPORT if it continues.'
            )
        elif reason == "immediate_exit":
            message = (
                'DoomEAP could not start its game connection. Check Windows Security -> Protection history, retry once, then select Help -> SAVE SUPPORT REPORT if it continues.'
            )
        else:
            message = (
                'DoomEAP could not start its game connection. Check Windows Security -> Protection history, retry once, then select Help -> SAVE SUPPORT REPORT if it continues.'
            )
        detail = (
            'Game integration helper startup failed: reason={value_0} path={value_1} detail={value_2}'.format(value_0=f'{reason}', value_1=f'{executable_path}', value_2=f'{technical_message}')
        )
        if exit_code is not None:
            detail += f" exit_code={exit_code}"
        self._record_diagnostic(detail)
        self.emit(
            'native_client_start_failed', title=player_text('launcher.controller', 'game_connection_could_not_start'),
            message=message, reason=reason, executable_path=str(executable_path), technical_message=technical_message,
            exit_code=exit_code,
        )

    @staticmethod
    def _classify_native_start_error(error: Exception, *, helper_exists: bool) -> tuple[str, bool]:
        winerror = getattr(error, "winerror", None)
        disappeared = (isinstance(error, FileNotFoundError) or winerror in {2, 3}) and not helper_exists
        if winerror == 4556:
            return "native_helper_application_control_blocked", False
        if disappeared:
            return "native_helper_removed_after_validation", True
        if isinstance(error, PermissionError) or winerror == 5:
            return "native_helper_access_denied", False
        return "native_helper_process_creation_failed", False

    def _native_helper_path(self):
        client_exe = self.client_dir / "ap_client.exe"
        if not client_exe.is_file():
            self._native_helper_startup.update({
                'expected_path': str(client_exe), 'present': False, 'sha256': None, 'process_start_status': 'failed',
                'winerror': None, 'normalized_category': 'native_helper_missing', 'disappeared_after_validation': False,
                'latest_startup_error': 'expected helper is missing; it may have been quarantined',
            })
            self._native_start_failure(
                reason="native_helper_missing",
                technical_message='file not found: {value_0}; it may have been quarantined'.format(value_0=f'{client_exe}'),
                executable_path=client_exe,
            )
            return False
        return client_exe

    def _launch_native_helper(self, client_exe, root):
        command = [str(client_exe), str(root)]
        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        try:
            self._native_client_process = subprocess.Popen(command, cwd=str(root), creationflags=creationflags)
            time.sleep(0.15)
            exit_code = self._native_client_process.poll()
            if exit_code is not None:
                health = self.read_native_health(force=True)
                self._native_client_process = None
                if health.get("native_state") in {"starting", "ready", "unavailable"}:
                    self.emit(
                        'native_client_already_running', pid=health.get('pid'), native_state=health.get('native_state'),
                    )
                    return True
                self._native_helper_startup.update({
                    'process_start_status': 'failed', 'normalized_category': 'immediate_exit',
                    'latest_startup_error': 'process exited before publishing current native health',
                })
                self._native_start_failure(
                    reason='immediate_exit', technical_message='process exited before publishing current native health',
                    executable_path=client_exe, exit_code=exit_code,
                )
                return False
            self.emit("native_client_started", path=str(client_exe), game_root=str(root))
            self._native_helper_startup["process_start_status"] = "started"
            return True
        except (OSError, subprocess.SubprocessError) as error:
            self._native_client_process = None
            winerror = getattr(error, "winerror", None)
            category, disappeared = self._classify_native_start_error(error, helper_exists=client_exe.is_file())
            technical_message = (f'{type(error).__name__}: {error}' + (f' (winerror={winerror})' if winerror is not None else '')).replace('\r', ' ').replace(
                '\n', ' ',
            )[:512]
            self._native_helper_startup.update({
                'present': client_exe.is_file(), 'process_start_status': 'failed', 'winerror': winerror,
                'normalized_category': category, 'disappeared_after_validation': disappeared,
                'latest_startup_error': technical_message,
            })
            self._native_start_failure(reason=category, technical_message=technical_message, executable_path=client_exe)
            return False

    def _reuse_native_client(self):
        if self._native_client_process is not None:
            if self._native_client_process.poll() is None:
                return True
            exit_code = self._native_client_process.poll()
            self._native_client_process = None
            self.emit("native_client_exited", returncode=exit_code)

    def _native_game_root(self):
        game_root = self.config.get("game_root") or self.config.get("doom_base_dir")
        if not game_root:
            return False
        try:
            root = validate_game_root(Path(str(game_root)))
        except (OSError, ValueError) as error:
            logger.warning("Native client game directory rejected: %s", error)
            return False
        return root

    def _native_helper_identity(self, client_exe):
        try:
            helper_sha256 = hashlib.sha256(client_exe.read_bytes()).hexdigest()
        except OSError:
            helper_sha256 = None
        self._native_helper_startup.update({
            'expected_path': str(client_exe), 'present': True, 'sha256': helper_sha256,
            'process_start_status': 'validated', 'winerror': None, 'normalized_category': None,
            'disappeared_after_validation': False, 'latest_startup_error': None,
        })

    def _ensure_native_client(self, *, platform: str | None = None, generation: int | None = None) -> bool:
        target_platform = platform if platform is not None else os.name
        if target_platform != "nt":
            return False
        with self._lifecycle_lock:
            if generation is not None and not self.workers.accepts(generation):
                return False
            if not self.connected_room:
                return False
            if self._reuse_native_client():
                return True

            root = self._native_game_root()
            if not root:
                return False
            client_exe = self._native_helper_path()
            if client_exe is None:
                return False

            self._native_helper_identity(client_exe)

            meathook = probe_core(root)
            if not meathook.ok:
                return False

            LaunchWorkflow.write_client_config(self.client_dir, runtime_config=self.config)
            return self._launch_native_helper(client_exe, root)

    def _stop_native_client_for_installation(self) -> None:
        if self.game_running_or_unknown():
            return
        stopped = self._stop_native_client()
        if os.name != "nt":
            stopped = self.workflow.session_owner.retire() or stopped
        if stopped:
            self.emit("native_client_stopped_for_install")

    def _stop_native_client(self) -> bool:
        from .launcher_session import stop_native_client

        if not self.workflow.session_owner.can_close():
            return False
        with self._lifecycle_lock:
            stopped = stop_native_client(self._native_client_process)
            self._native_client_process = None
        if stopped:
            self.emit("native_client_stopped")
        return stopped

    def read_native_health(self, *, force: bool = False) -> dict[str, object]:
        """Return normalized native AP health without emitting launcher activity."""
        base = doom_base_dir_from_config(self.config)
        if base is None:
            result = {'state': 'not_ready', 'ready': False, 'degraded': False, 'reason': 'base_directory_unconfigured'}
            return result
        path = base / "ap_rpc_health.state"
        if self._native_health_reader is None or self._native_health_reader.path != path:
            self._native_health_reader = NativeHealthReader(path)
        result = self._native_health_reader.read(force=force).document()
        session = dict(self.workflow.session_owner.status)
        result["session"] = session
        if result.get("ready") and not session.get("ready"):
            reason = "game_loading" if is_game_loading(session) else session["state"]
            result.update(state="not_ready", ready=False, reason=reason)
        if result.get("native_state") is not None:
            self._last_native_health = dict(result)
        return result

    def native_health(self, *, force: bool = False) -> dict[str, object]:
        return self.read_native_health(force=force)

    def poll_game_lifecycle(self) -> None:
        """Consume cached process state and clean stale bindings on game exit."""
        if self._game_lifecycle_thread is None:
            self._game_lifecycle_thread = threading.Thread(
                target=self._sample_game_lifecycle, name='DoomLifecycleSampler', daemon=True,
            )
            self._game_lifecycle_thread.start()
        current_running = self.sampled_game_running()
        if current_running is None:
            return
        if self._last_game_running and not current_running:
            cleanup_stale_doom_config_bind(self.config, is_game_running=False)
        self._last_game_running = current_running

    def sampled_game_running(self) -> bool | None:
        with self._game_lifecycle_sample_lock:
            return self._game_lifecycle_sample

    def _sample_game_lifecycle(self) -> None:
        """Run the slow Windows process enumeration away from the Qt thread."""
        while not self._game_lifecycle_stop.is_set():
            owner = self.workflow.session_owner
            previous_status = owner.status
            previous = dict(previous_status)
            processes, identities = self._game_lifecycle_processes()
            current_running = None if processes is None else bool(processes)
            with self._game_lifecycle_sample_lock:
                self._game_lifecycle_sample = current_running
            status = owner.observe(processes) if os.name == 'nt' else owner.observe()
            warning_status = status if os.name == 'nt' or owner.status is not previous_status else {}
            self._warn_if_game_started_early(identities, previous, warning_status)
            self._observe_game_lifecycle(current_running, status)
            self._game_lifecycle_stop.wait(1.0)

    def _game_lifecycle_processes(self):
        if os.name == "nt":
            from doom_eap.runtime.observers import windows_game_processes
            processes = windows_game_processes()
            return processes, tuple((process['pid'], process['created']) for process in processes or ())
        try:
            processes = self.game_processes()
        except ProcessInspectionError:
            processes = None
        return processes, self._proton_process_identities(processes or ())

    @staticmethod
    def _proton_process_identities(processes):
        identities = []
        for process in processes:
            pid = int(process['pid'])
            try:
                # linux exposes process start time in field 22 after the parenthesized executable name
                fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
                identities.append((pid, int(fields[19])))
            except (OSError, IndexError, ValueError):
                continue
        return tuple(identities)

    @staticmethod
    def _room_session_prepared(namespace, previous, status):
        same_session = status.get('namespace_id') == namespace
        prelaunch_ready = (previous.get('namespace_id') == namespace
                           and previous.get('state') in {'prelaunch_ready', 'awaiting_recovery'})
        session_bound = status.get('state') in {
            'admitted', 'awaiting_admission', 'awaiting_resume', 'recovering',
        }
        return same_session and (prelaunch_ready or session_bound)

    def _warn_if_game_started_early(self, identities, previous, status):
        room = self.setup.current_room_key
        if not identities or room is None:
            return
        try:
            namespace = namespace_id(*room)
        except (RuntimeError, ValueError):
            return
        session_prepared = self._room_session_prepared(namespace, previous, status)
        observed = status.get('pid'), str(status.get('process_created'))
        for pid, created in identities:
            identity = pid, created
            room_process = room, identity
            if room_process in self._observed_room_processes or identity in self._warned_early_processes:
                continue
            self._observed_room_processes.add(room_process)
            prepared = session_prepared
            if os.name == 'nt':
                prepared = prepared and observed == (pid, str(created))
            if not prepared:
                self._warned_early_processes.add(identity)
                self.emit('doom_started_too_early', pid=pid, process_created=created, setup_progress_room=room)

    def _observe_game_lifecycle(self, current_running, status):
        if current_running:
            try:
                self._ensure_native_client()
            except InstallationRecoveryRequired:
                pass
        semantic = (current_running, status.get("state"), status.get("pid"), status.get("namespace_id"),
                    status.get("process_created"), status.get("reason"),
                    status.get("admission", {}).get("instance_id"), status.get("ready"),
                    status.get("recovery_state"), status.get("resume_verified"), status.get("recovery_reason"))
        if semantic != self._last_ap_session_status:
            self._last_ap_session_status = semantic
            self.emit("process_state_changed", running=current_running)
            self.emit("ap_session_status", **status)
            if status.get("state") == "game_exited" and current_running is False:
                self._stop_native_client()
                with self._lifecycle_lock:
                    event = self.setup.current_event
                    if event is not None:
                        self._queue_room_readiness(event)

    def _supervisor_support_details(self) -> dict[str, object]:
        supervisor = self.supervisor
        if supervisor is None:
            details: dict[str, object] = {
                'status': 'unavailable', 'running': False, 'reason': 'supervisor_not_created',
            }
        else:
            details = {
                'status': supervisor.state.value.lower(), 'running': supervisor.running,
                'last_error': dict(supervisor.last_error) if supervisor.last_error else None,
            }
        if self._physical_check_status is not None:
            details["physical_checks"] = self._physical_check_status
        return details

    def _live_support_diagnostics(self) -> dict[str, object]:
        """Expose live ownership/process facts without bridge credentials."""
        supervisor_details = self._supervisor_support_details()
        direct = self.read_native_health(force=True)
        expected_native_path = None
        base = doom_base_dir_from_config(self.config)
        if base is not None:
            expected_native_path = str(base / "ap_rpc_health.state")
        last_known = self._last_native_health
        if (
            last_known is not None
            and (
                expected_native_path is None
                or str(last_known.get("path", "")) != expected_native_path
            )
        ):
            last_known = None
        if direct.get("native_state") is not None:
            native = {'source': 'direct', 'evidence': 'direct', 'health': direct, 'direct': direct}
        elif last_known is not None:
            native = {'source': 'last_known', 'evidence': 'last_known', 'health': dict(last_known), 'direct': direct}
        else:
            native = {'source': 'unknown', 'evidence': 'unavailable', 'health': direct, 'direct': direct}
        return {
            "supervisor": supervisor_details,
            "last_operation_failure": self.last_operation_failure,
            "delivery_ledger": {"path": str(self.items_reader.path), "exists": self.items_reader.path.is_file(),
                                "room": asdict(self.items_room) if self.items_room else None, **self.items_diagnostics},
            "native_rpc": native,
            "ap_session": dict(self.workflow.session_owner.status),
            "native_diagnostics": self._native_diagnostics(),
            "native_helper_startup": dict(self._native_helper_startup),
            "config_paths": {
                'application_dir': str(self.application_dir), 'client_dir': str(self.client_dir),
                'config_file': str(self.config_path), 'state_dir': str(self.state_dir),
            },
        }

    def _native_diagnostics(self) -> dict:
        from .sentinel_diagnostics import collect
        session = dict(self.workflow.session_owner.status)
        if not session.get("pid") and os.name == "nt":
            from doom_eap.runtime.observers import windows_game_processes
            processes = windows_game_processes()
            root = self.config.get("game_root") or self.config.get("doom_base_dir")
            if root and processes and len(processes) == 1:
                game = Path(str(root)).resolve()
                if game.name.casefold() == "base":
                    game = game.parent
                if os.path.normcase(processes[0]["path"]) == os.path.normcase(str(game / "DOOMEternalx64vk.exe")):
                    session.update(pid=processes[0]["pid"], process_created=processes[0]["created"])
        return collect(self.config, session)

    def run_doctor(self, *, job=None) -> DoctorReport:
        if job is not None:
            job.check()
        report = LauncherDoctor(config={**self.config, 'application_dir': str(self.application_dir), 'client_dir': str(self.client_dir)}, paths=self.user_paths, config_path=self.config_path, last_setup_failure=self.last_setup_failure, last_room_package_issue=self.last_room_package_issue, live_support=self._live_support_diagnostics()).run()
        # the window only shows the checks; the full support diagnostics stay in the bundle
        document = report.document()
        shown = {"ok": document.get("ok"), "diagnostics": document.get("diagnostics")}
        if job is None:
            self.emit("doctor_report", report=shown)
        else:
            self._setup_event("doctor_report", job.event({"report": shown}))
        return report

    def request_doctor(self, *, preview: bool = False) -> bool:
        with self._lifecycle_lock:
            generation = self.workers.generation
            config = deepcopy(self.config)
            failure = deepcopy(self.last_setup_failure)
            issue = deepcopy(self.last_room_package_issue)

        def operation(job):
            try:
                doctor = LauncherDoctor(
                    config={**config, 'application_dir': str(self.application_dir), 'client_dir': str(self.client_dir)},
                    paths=self.user_paths, config_path=self.config_path, last_setup_failure=failure,
                    last_room_package_issue=issue, live_support=None if preview else self._live_support_diagnostics(),
                )
                if preview:
                    payload = {"actions": tuple(asdict(action) for action in doctor.repair_actions())}
                else:
                    payload = {"report": doctor.run().document()}
                self._setup_event("repair_preview_result" if preview else "doctor_report", job.event(payload))
            except LauncherWorkCancelled:
                raise
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self._setup_event("doctor_failed", job.event({"message": str(error), "preview": preview}))

        return self.workers.submit(("doctor", preview), operation, generation=generation)

    def _queue_repair_setup(self, job) -> bool:
        return self.setup.start(force=True, generation=job.generation)

    @property
    def operation_generation(self) -> int:
        return self.workers.generation

    def _repair_core_files(self, action_key, workflow, root, repair_event):
        if action_key == "rollback_core":
            from .launcher_core_install import rollback_core
            self.save_config({"core_auto_update": False})
            workflow.session_owner.retire()
            self._stop_native_client()
            rollback_core(root, self.state_dir)
            self.save_config({"core_auto_update": False, "core_runtime_manifest": None, "selected_core_runtime_manifest": None})
            workflow.core_runtime.checked = False
            message = 'Previous game connection version restored. Automatic updates are off. Reconnect to the same room.'
        elif action_key == "repair_core":
            workflow.session_owner.retire()
            self._stop_native_client()
            message = workflow.ensure_game_link(root, force_repair=True).message
        else:
            if not repair_event:
                raise RuntimeError('Connect to the same room before repairing its session')
            workflow.ensure_game_link(root)
            message = 'Save setup repaired. Saves, received items, and spending records were kept.'
        return message

    def _repair_core_session(self, action_key, workflow, config, repair_event, job, emit):
        root = workflow._game_root(config)
        if workflow.session_owner.game_processes(config) != ():
            raise RuntimeError('Close DOOM Eternal before repairing save setup or restoring a previous version.')
        message = self._repair_core_files(action_key, workflow, root, repair_event)
        if action_key != "rollback_core" and repair_event:
            job.check()
            config.update(workflow._config())
            status = workflow.session_owner.prepare(RoomSnapshot.from_event(repair_event), config, recover_prelaunch=True)
            job.check()
            with self._lifecycle_lock:
                job.check()
                self.last_setup_failure = None
            emit("ap_session_status", **status)
        return message

    def _repair_operation(self, job, integration_only, action_key, repair_event, last_failure, last_issue):
        try:
            if integration_only or action_key in {
                'install_game_link', 'repair_game_link', 'rebuild_room_package', 'update_room_package',
                'reinstall_room_mod',
            }:
                with self._lifecycle_lock:
                    job.check()
                    self.ensure_ammo_refill_config()
            workflow = self.workflow.for_job(job, self._setup_event, self.interactions.for_job(job))
            config = workflow._config()

            def emit(kind, **payload):
                self._setup_event(kind, job.event(payload))

            if action_key in {"repair_core", "repair_session", "rollback_core"}:
                message = self._repair_core_session(action_key, workflow, config, repair_event, job, emit)
            elif integration_only:
                result = install_game_link(config, workflow, emit, force_repair=True)
                message = result.message
            else:
                doctor = LauncherDoctor(
                    config=config, paths=self.user_paths, config_path=self.config_path, last_setup_failure=last_failure,
                    last_room_package_issue=last_issue,
                )
                message = apply_repair(
                    action_key, doctor=doctor, config=config, workflow=workflow, emit=emit,
                    start_room_setup=lambda: self._queue_repair_setup(job),
                )
            emit("integration_repair_result" if integration_only else "ui_repair_result",
                 message=str(message), success=True)
        except LauncherWorkCancelled:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            self._setup_event(
                'integration_repair_result' if integration_only else 'ui_repair_result',
                job.event({'message': 'Repair error: {value_0}'.format(value_0=f'{error}'), 'success': False}),
            )

    def request_repair(self, action_key: str, *, integration_only: bool = False, generation: int | None = None) -> bool:
        with self._lifecycle_lock:
            generation = self.workers.generation if generation is None else generation
            if not self.workers.accepts(generation):
                return False
            last_failure = deepcopy(self.last_setup_failure)
            last_issue = deepcopy(self.last_room_package_issue)
            repair_event = self.setup.current_event if self.connected_room else None

        operation = partial(self._repair_operation, integration_only=integration_only, action_key=action_key, repair_event=repair_event, last_failure=last_failure, last_issue=last_issue)

        return self.workers.submit(("repair", action_key), operation, generation=generation)

    def request_support_bundle(self, destination: Path, *, logs: list[str]) -> bool:
        generation = self.workers.generation
        logs = list(logs)
        requested = time.monotonic()

        def operation(job):
            try:
                self._setup_event("support_bundle_started", job.event({"queue_wait_ms": round((time.monotonic() - requested) * 1000)}))
                self.create_support_bundle(destination, logs=logs, job=job)
            except LauncherWorkCancelled:
                raise
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self._setup_event("support_bundle_failed", job.event({"message": str(error)}))

        return self.workers.submit(("support_bundle", str(destination)), operation, generation=generation, serialized=False)

    def request_problem_report(self, *, logs: list[str]) -> bool:
        generation = self.workers.generation
        logs = list(logs)

        def operation(job):
            result = report_problem(ScopedSupportReport(self.create_support_bundle, job), logs=logs, job=job,
                                    draft_path=self.user_paths.data_dir / "reports" / "draft.json")
            self._setup_event("problem_report_ready", job.event({
                'message': result.message, 'path': str(result.path) if result.path else None, 'payload': result.payload,
                'submitted': result.submitted, 'url': result.url,
            }))

        return self.workers.submit("problem_report", operation, generation=generation)

    def save_problem_report(self, payload):
        save_report_draft(self.user_paths.data_dir / "reports" / "draft.json", payload)

    def start_new_problem_report(self, *, logs):
        draft = self.user_paths.data_dir / "reports" / "draft.json"
        saved = json.loads(draft.read_text(encoding="utf-8"))
        if not saved.get("url"):
            raise ValueError('Retry the saved report before starting a new one. Its submitted text cannot be changed.')
        archived = draft.with_name(str(uuid.UUID(saved["payload"]["idempotency_key"])) + ".json")
        publish_file(draft, archived, operation="report_archive_publish")
        return self.request_problem_report(logs=logs)

    def request_report_submission(self, payload: dict) -> bool:
        endpoint = submission_endpoint(self.client_dir)
        if endpoint is None:
            raise RuntimeError('Sending reports is unavailable. Open Report a Problem in Help to save a copy.')
        payload = deepcopy(payload)
        report_body(payload)
        def operation(job):
            job.check()
            draft = self.user_paths.data_dir / "reports" / "draft.json"
            save_report_draft(draft, payload, submitted=True)
            try:
                url = submit_report(endpoint, payload)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                self._setup_event("problem_report_retry", job.event({"message": str(error)}))
                return
            save_report_draft(draft, payload, submitted=True, url=url)
            self._setup_event("problem_report_submitted", job.event({"url": url}))
        return self.workers.submit(("report_submission", payload["idempotency_key"]), operation)

    def _support_collection(self, job, timings):
        started = time.monotonic()
        try:
            support_condump: dict[str, object] | None = (
                self._request_support_condump() if job is None else self._request_support_condump(job=job)
            )
        except LauncherWorkCancelled:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            support_condump = {'status': 'unavailable', 'reason': f'{type(error).__name__}: {error}'}
        timings["condump_ms"] = round((time.monotonic() - started) * 1000)
        stage = time.monotonic()
        try:
            report = self.run_doctor() if job is None else self.run_doctor(job=job)
        except LauncherWorkCancelled:
            raise
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            report = DoctorReport(
                LauncherDoctor.VERSION,
                (Diagnostic(
                    "support",
                    "attention",
                    'doctor inspection is unavailable: {value_0}: {value_1}'.format(value_0=f'{type(error).__name__}', value_1=f'{error}'),
                ),),
                "needs_attention",
                "",
                "",
                'Support bundle collected without a doctor report: {value_0}'.format(value_0=f'{error}'),
                {},
            )
        timings["doctor_ms"] = round((time.monotonic() - stage) * 1000)
        return support_condump, report

    def _support_room_details(self, room, connected, report, timings):
        slot_data = room.get("slot_data")
        slot_data = slot_data if isinstance(slot_data, dict) else {}
        option_keys = set(ROOM_SLOT_DEFAULTS) | {
            option["key"] for option in self.options_schema.get("options", [])
            if isinstance(option, dict) and isinstance(option.get("key"), str)
        }
        support_diagnostics = {
            **report.support_diagnostics,
            "collection_timings": timings,
            "session": {
                "connected": connected,
                "identity_source": "connected" if connected else "last_known" if room else "unavailable",
                "seed_name": room.get("seed_name"),
                "slot": room.get("slot"),
                "team": room.get("team"),
                # Keep options and contract identity; omit placements/protocol history.
                "slot_data": {
                    key: value for key, value in slot_data.items()
                    if key in option_keys or key in {
                        'death_link', 'death_link_mode', 'slot_data_version', 'slot_data_schema_version',
                        'slot_data_revision', 'apworld_revision', 'release_version', 'content_revision', 'capabilities',
                    }
                },
            },
        }
        return support_diagnostics

    def _support_campaign_details(self, support_diagnostics, room):
        try:
            support_diagnostics["campaign_inspection"] = self.workflow.session_owner.inspect_campaign(
                RoomSnapshot.from_event(room), dict(self.config)) if room else {"status": "room_unavailable"}
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            support_diagnostics["campaign_inspection"] = {"status": "unavailable", "reason": str(error)}
        try:
            support_diagnostics["release"] = release_identity()
        except (OSError, ValueError, KeyError) as error:
            support_diagnostics["release"] = {"status": "unavailable", "reason": str(error)}

    def _cleanup_support_capture(self, support_condump):
        if support_condump and support_condump.get("owned_capture"):
            capture = Path(str(support_condump["path"]))
            if capture.parent.resolve() == (self.user_paths.data_dir / "support-captures").resolve():
                capture.unlink(missing_ok=True)

    def create_support_bundle(self, destination: Path, *, logs: list[str] | None = None, job=None) -> Path:
        """Collect a support bundle without requiring a healthy game install.

        Condump capture and doctor inspection are both best-effort: either may
        degrade to an unavailable marker while the bundle still records logs,
        configuration evidence, and the last setup failure.
        """
        started = time.monotonic()
        timings = {}
        support_condump, report = self._support_collection(job, timings)
        diagnostic_logs = [*self.diagnostic_history, *(logs or [])]
        with self._lifecycle_lock:
            room = self.setup.last_event or {}
            connected = self.connected_room
        support_diagnostics = self._support_room_details(room, connected, report, timings)
        self._support_campaign_details(support_diagnostics, room)
        if job is not None:
            job.check()
        stage = time.monotonic()
        archive = partial(
            write_support_bundle, destination, report, logs=diagnostic_logs, config=self.config, paths=self.user_paths,
            application_dir=self.client_dir, session_start=self.session_start_time,
            last_setup_failure=self.last_setup_failure, last_connection_error=self.last_connection_error,
            support_condump=support_condump, support_diagnostics=support_diagnostics,
            archive_directory=self.user_paths.data_dir / 'support-bundles', injector_output=self._injector_output,
        )
        bundle = archive() if job is None else self._write_support_archive(archive)
        timing = {"archive_ms": round((time.monotonic() - stage) * 1000),
                  "total_ms": round((time.monotonic() - started) * 1000), **timings}
        self._cleanup_support_capture(support_condump)
        self._setup_event("support_bundle_timing", job.event(timing) if job is not None else timing)
        if job is None:
            self.emit("support_bundle_ready", path=str(bundle))
        else:
            self._setup_event("support_bundle_ready", job.event({"path": str(bundle)}))
        return bundle

    @staticmethod
    def _write_support_archive(archive):
        # long redaction scans hold the interpreter lock needed by qt callbacks
        with ExitStack() as resources:
            try:
                worker = resources.enter_context(ProcessPoolExecutor(
                    max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                    initializer=strings.configure_language, initargs=(strings._locale, ""),
                ))
                result = worker.submit(archive)
            except OSError:
                return archive()
            return result.result()

    def _request_support_condump(self, *, job=None) -> dict[str, object]:
        """Attempt one diagnostic condump, recording closed-game availability."""
        if job is None:
            return self._capture_support_condump()
        job.check()
        result = self.workers.try_serialized(lambda: self._capture_support_condump(job=job))
        return result if result is not None else {
            'status': 'unavailable', 'reason': 'launcher_busy', 'requested_at': time.time()}

    def _read_condump_copy(self, source):
        capture_dir = self.user_paths.data_dir / "support-captures"
        capture_dir.mkdir(parents=True,exist_ok=True)
        destination = capture_dir / (uuid.uuid4().hex + ".txt")
        with source.open("rb") as incoming:
            payload = incoming.read(16*1024*1024 + 1)
        after = source.stat()
        return destination, payload, after

    def _publish_condump_copy(self, destination, payload, source, scope, requested_at):
        with destination.open("xb") as outgoing:
            outgoing.write(payload)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        self._condump_pending = None
        return {"status":"available", "path":str(destination), "owned_capture":True,
            "source_filename":source.name, "source_size":len(payload),
            "pid":scope["pid"], "process_created":scope["process_created"],
            "namespace":scope.get("admission", {}).get("namespace_id"),
            "build_id":scope.get("admission", {}).get("build_id"),
            "instance_id":scope.get("admission", {}).get("instance_id"),
            "requested_at":requested_at, "freshness":"request_copy"}

    def _copy_condump_sources(self, sources, previous, requested_at, identity, process_scope, scope):
        for source in sources():
            try:
                stat = source.stat()
                changed = previous.get(source.name) != (stat.st_size, stat.st_mtime_ns)
                if not changed or stat.st_mtime < requested_at - 1:
                    continue
                destination, payload, after = self._read_condump_copy(source)
                if (after.st_size,after.st_mtime_ns) != (stat.st_size,stat.st_mtime_ns):
                    continue
                if len(payload) > 16*1024*1024:
                    return {"status":"unavailable", "reason":"condump_too_large"}
                current = self.workflow.session_owner.observe()
                if not current.get("ready") or process_scope(current) != identity:
                    return {"status":"unavailable", "reason":"process_scope_changed"}
                return self._publish_condump_copy(destination, payload, source, scope, requested_at)
            except FileNotFoundError:
                continue

    def _collect_current_condump(self, scope, process_scope, save_dir, requested_at, supervisor, job):
        identity = process_scope(scope)
        def sources():
            return [path for path in save_dir.glob("AP_SUPPORT_FILE*.txt")
                    if re.fullmatch(r"AP_SUPPORT_FILE(?:_[0-9]+)*\.txt", path.name)]

        pending = self._condump_pending
        if pending is None or pending["identity"] != identity:
            previous = {}
            for path in sources():
                stat = path.stat()
                previous[path.name] = (stat.st_size, stat.st_mtime_ns)
            pending = {"identity": identity, "requested_at": requested_at, "previous": previous}
            self._condump_pending = pending
            supervisor.request_support_condump()
        requested_at = pending["requested_at"]
        previous = pending["previous"]
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if job is not None:
                job.check()
            current = self.workflow.session_owner.observe()
            if not current.get("ready") or process_scope(current) != identity:
                return {"status":"unavailable", "reason":"process_scope_changed"}
            captured = self._copy_condump_sources(sources, previous, requested_at, identity, process_scope, scope)
            if captured is not None:
                return captured
            time.sleep(.1)
        return {"status":"pending", "reason":"game_diagnostic_condump_not_observed_within_timeout"}

    def _condump_availability(self, supervisor_available, requested_at):
        native_health = self.read_native_health(force=True)
        native_stopped = native_health.get("native_state") == "stopped"
        if native_stopped:
            return {
                'status': 'unavailable', 'reason': 'game_closed',
                'message': 'diagnostic condump unavailable: game not running', 'requested_at': requested_at,
            }
        # use fresh native readiness on proton; diagnostics don't need to wait for the host process-name check
        game_running = bool(native_health.get("ready")) if supervisor_available else self.game_running_or_unknown()
        if not game_running:
            return {
                'status': 'unavailable', 'reason': 'game_closed',
                'message': 'diagnostic condump unavailable: game not running', 'requested_at': requested_at,
            }
        if not supervisor_available:
            return {'status': 'unavailable', 'reason': 'bridge_worker_unavailable', 'requested_at': requested_at}

    def _capture_support_condump(self, *, job=None) -> dict[str, object]:
        if job is not None:
            job.check()
        requested_at = time.time()
        supervisor = self.supervisor
        supervisor_available = supervisor is not None and supervisor.running
        unavailable = self._condump_availability(supervisor_available, requested_at)
        if unavailable is not None:
            return unavailable
        save_value = self.config.get("save_games_dir")
        if not save_value:
            return {'status': 'unavailable', 'reason': 'saved_games_path_unconfigured', 'requested_at': requested_at}
        try:
            save_dir = Path(str(save_value)).expanduser()
        except (OSError, TypeError, ValueError, RuntimeError) as error:
            return {
                "status": "unavailable",
                "reason": "saved_games_path_invalid",
                "message": 'Saved Games path unavailable: {value_0}: {value_1}'.format(value_0=f'{type(error).__name__}', value_1=f'{error}'),
                "requested_at": requested_at,
            }
        with self._condump_lock:
            scope = self.workflow.session_owner.observe()
            if not scope.get("ready") or not scope.get("pid") or not scope.get("process_created"):
                return {"status":"unavailable", "reason":"qualified_process_unavailable"}
            def process_scope(value):
                admission = value.get("admission", {})
                return (value.get("pid"), value.get("process_created"),
                        admission.get("namespace_id"), admission.get("build_id"), admission.get("instance_id"))

            return self._collect_current_condump(scope, process_scope, save_dir, requested_at, supervisor, job)
