"""Offline campaign preparation and Core admission for one room."""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import zipfile
from ctypes import wintypes
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from doom_eap.contracts.core_distribution import verify_runtime
from doom_eap.launcher.ui.strings import text as player_text
from doom_eap.runtime.inventory import namespace_id
from doom_eap.runtime.observers import same_executable_path, windows_game_processes
from doom_eap.strings import PlayerError

from .checkpoint import CheckpointPlan, CheckpointState, RecoveryState, recovery_observation
from .launcher_platform import ProcessInspectionError, detect_doom_processes, require_steam_remote
from .ui.strings import checkpoint_blocked


def _death_policy_line(slot_data):
    policy = slot_data.get("runtime", {}).get("difficulty", {}).get("death_policy", "normal")
    return "death_policy=restart_stage\n" if policy == "restart_stage" else ""


class SaveInterruptedError(RuntimeError):
    code = "save_interrupted"
    failure_domain = "campaign_session"

    def __init__(self):
        super().__init__(player_text('launcher.save', 'interrupted'))


class CheckpointRecoveryBlockedError(RuntimeError):
    code = "checkpoint_recovery_blocked"
    failure_domain = "campaign_session"

    def __init__(self, reason):
        super().__init__(checkpoint_blocked(reason))

_UNSET = object()
SESSION_PIPE_LIMIT = 256 * 1024 * 1024
_INSTALL_KEYS = ("game_root", "doom_base_dir", "steam_remote_dir", "save_games_dir", "core_runtime_manifest", "selected_core_runtime_manifest", "client_state_file", "delivery_ledger_file", "delivery_ledger_expected", "proton_compat_data_dir", "proton_executable")


def prelaunch_owner_state(pid, created):
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    api.GetProcessTimes.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.OpenProcess(0x100000 | 0x1000, False, pid)
    if not handle:
        return "ended" if ctypes.get_last_error() == 87 else "unknown"
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            return "unknown"
        actual = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        waited = api.WaitForSingleObject(handle, 0)
        return "ended" if actual != created or waited == 0 else "alive" if waited == 258 else "unknown"
    finally:
        api.CloseHandle(handle)


def _require_stale_prelaunch_lease(state, raw):
    if state == "legacy":
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenSemaphoreW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        api.OpenSemaphoreW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenSemaphoreW(0x100000, False, "Local\\SentinelA-" + hashlib.sha256(raw).hexdigest())
        if handle:
            api.CloseHandle(handle)
            raise RuntimeError('A live prelaunch lease exists; its marker was preserved')
        if ctypes.get_last_error() != 2:
            raise RuntimeError('Prelaunch lease ownership cannot be inspected; marker preserved')

def _prelaunch_marker_owner(raw):
    match = re.match(rb"sentinel-run-v1\nrun=[0-9a-f]{32}\nprotection=[0-9a-f]{64}\nowner=([1-9][0-9]*)\ncreated=([1-9][0-9]*)\nsentinel-test-session-v3\n", raw)
    recognized = match and len(raw) <= 65536 and int(match[1]) <= 0xffffffff and int(match[2]) <= 0xffffffffffffffff
    state = prelaunch_owner_state(int(match[1]), int(match[2])) if recognized else "legacy"
    return state

def archive_prelaunch(path, state_dir, *, explicit=False):
    if not path.exists():
        return None
    with path.open("rb") as stream:
        raw = stream.read(65537)
    state = _prelaunch_marker_owner(raw)
    if state == "alive":
        raise RuntimeError('Another live launcher owns this game preparation; close that launcher before retrying')
    if state == "unknown" or (state == "legacy" and not explicit):
        raise RuntimeError('Prelaunch ownership is unknown. Use Repair Session with DOOM closed to inspect or archive this marker')
    _require_stale_prelaunch_lease(state, raw)
    directory = state_dir / "prelaunch-backups"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (hashlib.sha256(raw).hexdigest() + "-" + secrets.token_hex(8) + ".txt")
    if path.read_bytes() != raw:
        raise RuntimeError('Prelaunch marker changed during recovery; retry inspection')
    shutil.move(path, target)
    logging.getLogger(__name__).info("AP_PRELAUNCH_ARCHIVED owner_state=%s source=%s destination=%s", state, path, target)
    return target


def _campaign_native_root(campaign_root, namespace):
    record = campaign_root / namespace / "native.root"
    if not record.exists():
        return "ap-" + namespace[:40]
    with record.open("rb") as stream:
        text = stream.read(2049)
    header = f"sentinel-native-root-v1\nnamespace={namespace}\nroot=".encode("ascii")
    if not text.startswith(header) or not re.fullmatch(rb"ap-[0-9a-f]{40}\n", text[len(header):]):
        raise RuntimeError('AP campaign provider metadata is unreadable')
    return text[len(header):-1].decode("ascii")


def _inspect_save_path(path, kind):
    result = {"path": str(path), "status": "present"}
    try:
        info = path.lstat()
        if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR(info.st_mode) if kind == "directory" else stat.S_ISREG(info.st_mode))):
            result["status"] = "wrong_type"
        elif kind == "directory":
            with os.scandir(path) as entries:
                result["entries"] = [entry.name for _, entry in zip(range(32), entries, strict=False)]
    except FileNotFoundError:
        result["status"] = "missing"
    except OSError as error:
        result.update(status="inaccessible", error=str(error), errno=error.errno,
                      winerror=getattr(error, "winerror", None))
    return result


def _inspect_campaign_metadata(directory, paths, expected):
    entry = paths["campaign.contract"]
    if entry["status"] != "present":
        return
    try:
        with (directory / "campaign.contract").open("rb") as stream:
            raw = stream.read(65537)
        entry["status"] = "present" if raw == expected else "metadata_invalid"
    except OSError as error:
        entry.update(status="inaccessible", error=str(error))


def _campaign_copy_files(archive, sources):
    files = {}
    for index, source in enumerate(sources):
        if archive.resolve().is_relative_to(source.resolve()):
            raise RuntimeError('AP backup destination must be outside its sources')
        for path in _campaign_source_files(source):
            name = f"{index}/{path.relative_to(source).as_posix() if source.is_dir() else source.name}"
            files[name] = (path, hashlib.sha256(path.read_bytes()).hexdigest())
    return files


def _campaign_source_files(source):
    pending = [source]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise RuntimeError('AP backup refuses linked or special save files')
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                pending.extend(Path(entry.path) for entry in entries)
        else:
            yield path


def _restart_receipt_state(state, keys, state_key, owner, default_session_state):
    backend = state["sessions"].get(state_key, {}).get("delivery_backend")
    for key in keys:
        state["sessions"].pop(key)
    state["sessions"][state_key] = default_session_state()
    if owner or backend == "ledger":
        state["sessions"][state_key]["delivery_backend"] = "ledger"
        state["sessions"][state_key]["delivery_ledger_expected"] = owner


def _verify_campaign_archive(archive, files, raw):
    with zipfile.ZipFile(archive) as saved:
        if saved.testzip() is not None or any(hashlib.sha256(saved.read(name)).hexdigest() != digest
                                            for name, (_, digest) in files.items()):
            raise RuntimeError('AP backup verification failed; existing saves were kept')
        if raw is not None and saved.read("client_state.json") != raw:
            raise RuntimeError('AP receipt backup verification failed; existing saves were kept')

def _archive_campaign_files(archive, snapshot, namespace, sources, raw=None, ledger_snapshot=None):
    files = _campaign_copy_files(archive, sources)
    if ledger_snapshot is not None:
        files["delivery.sqlite3"] = (ledger_snapshot, hashlib.sha256(ledger_snapshot.read_bytes()).hexdigest())
    archive.parent.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as output:
        for name, (path, _digest) in files.items():
            output.write(path, name)
        if raw is not None:
            output.writestr("client_state.json", raw)
        output.writestr("room.json", json.dumps({"seed": snapshot.seed_name, "team": snapshot.team,
            "slot": snapshot.slot, "namespace": namespace, "sources": [str(path) for path in sources],
            "sha256": {name: digest for name, (_, digest) in files.items()}}))
    with archive.open("r+b") as stream:
        os.fsync(stream.fileno())
    _verify_campaign_archive(archive, files, raw)
    return archive


def _proton_bridge_config(client_dir, config_path, archipelago_source):
    from .launcher_platform import launcher_user_paths
    from .launcher_supervisor import bridge_environment

    if config_path is None:
        config_path = launcher_user_paths().config_dir / "launcher.json"
    for key, value in bridge_environment(client_dir, config_path, archipelago_source=archipelago_source).items():
        if os.environ.get(key) != value:
            os.environ[key] = value

    from doom_eap.runtime import bridge_config
    return bridge_config


class _OfflinePreparation:
    def __init__(self, client_dir, data_dir, state_dir, config_path=None, archipelago_source=None):
        self.client_dir, self.data_dir, self.state_dir = client_dir, data_dir, state_dir
        self.config_path = config_path
        self.archipelago_source = archipelago_source

    def _check_response(self, response):
        if "error" in response:
            error = RuntimeError(response["error"])
            for key, value in response.get("failure", {}).items():
                if key in {"code", "failure_domain", "stage", "operation", "source_path", "destination_path", "errno", "winerror", "filename", "filename2", "proton_reason", "proton_candidates", "proton_selected"}:
                    setattr(error, key, value)
            raise error

    def _windows_session_config(self, config, windows_path):
        converted = {key: config[key] for key in _INSTALL_KEYS if key in config}
        for key in ("game_root", "doom_base_dir", "steam_remote_dir", "save_games_dir", "core_runtime_manifest", "selected_core_runtime_manifest", "client_state_file", "delivery_ledger_file"):
            if converted.get(key):
                converted[key] = windows_path(converted[key])
        if not converted.get("game_root"):
            converted["game_root"] = windows_path(Path(config["doom_base_dir"]).parent)
        return converted

    def prepare(self, snapshot, config, *, recover_prelaunch=False):
        require_steam_remote(config.get("steam_remote_dir"))
        bridge_config = _proton_bridge_config(self.client_dir, self.config_path, self.archipelago_source)
        windows_path = bridge_config.windows_path
        executable = self.client_dir / "APSessionOwner.exe"
        if not executable.is_file():
            raise PlayerError("launcher.failures", "ap_save_prep_failed")
        command, environment = bridge_config.runtime(config)
        self._runtime_details = {"source": "manual" if config.get("proton_executable") else "config_info",
            "executable": command[0], "tool": Path(command[0]).parent.name,
            "compat_data_path": environment["STEAM_COMPAT_DATA_PATH"],
            "wineprefix": environment["WINEPREFIX"], "steam_install": environment["STEAM_COMPAT_CLIENT_INSTALL_PATH"]}
        converted = self._windows_session_config(config, windows_path)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        request = dict(action="prepare", room=asdict(snapshot), config=converted,
                       recover_prelaunch=recover_prelaunch, client_dir=windows_path(self.client_dir),
                       data_dir=windows_path(self.data_dir), state_dir=windows_path(self.state_dir))
        data = json.dumps(request).encode("ascii") + b"\n"
        if len(data) > SESSION_PIPE_LIMIT:
            raise ValueError("Session request is too large")
        try:
            result = subprocess.run([*command, windows_path(executable)], env=environment, input=data,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300, check=True)
            response = json.loads(result.stdout)
        except (ValueError, subprocess.SubprocessError) as error:
            raise PlayerError("launcher.failures", "ap_save_prep_failed") from error
        if not isinstance(response, dict) or not isinstance(response.get("status"), dict):
            raise PlayerError("launcher.failures", "ap_save_prep_failed")
        self.status = response["status"]
        self._check_response(response)
        return dict(self.status, proton_runtime=self._runtime_details)


def _lock_marker(path):
    import fcntl

    stream = path.open("rb")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except OSError as error:
        stream.close()
        raise PlayerError("launcher.setup", "another_session_running") from error


class APSessionOwner:
    def __init__(self, client_dir: Path, data_dir: Path, state_dir: Path, *,
                 config_path: Path | None = None, archipelago_source: Path | None = None, health=None):
        self.client_dir, self.data_dir, self.state_dir = client_dir, data_dir, state_dir
        self.config_path = config_path
        self.archipelago_source = archipelago_source
        self._lock = threading.RLock()
        self._health = health or dict
        self._marker_lock = None
        self._process = None
        self._bound_process = None
        self._loading_since = None
        self.status = {"state": "not_prepared", "ready": False}
        self.namespace = ""
        self._control = None
        self._config_identity = None

    def _probe(self, *arguments: str) -> dict:
        try:
            result = subprocess.run([str(self._runtime / "sentinel_probe.exe"), *arguments], capture_output=True,
                                    timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(player_text("launcher.failures", "ap_save_prep_failed")) from error
        try:
            value = json.loads(result.stdout)
        except (ValueError, UnicodeError) as error:
            raise RuntimeError('Core session probe did not return a valid response') from error
        if not isinstance(value, dict):
            raise RuntimeError('Core session probe returned an invalid object')
        if result.returncode:
            outcome = value.get("outcome", value.get("result", "unknown"))
            refused = RuntimeError('Core session refused: {value_0} (error {value_1})'.format(value_0=f'{outcome}', value_1=f"{value.get('win32_error', 0)}"))
            refused.storage_outcome = outcome
            raise refused
        return value

    def prepare(self, snapshot, config: dict, *, recovery_basename=None, recover_prelaunch=False) -> dict:
        from .launcher_core import _normalize_slot_data
        _normalize_slot_data(snapshot.slot_data)
        try:
            if not (config.get("game_root") or config.get("doom_base_dir")):
                return self._prepare(snapshot, config, recovery_basename=recovery_basename, recover_prelaunch=recover_prelaunch)
            from .launcher_core_install import game_write_lock
            root = Path(str(config.get("game_root") or config["doom_base_dir"])).resolve()
            if root.name.casefold() == "base":
                root = root.parent
            with game_write_lock(root), self._lock:
                return self._prepare(snapshot, config, recovery_basename=recovery_basename, recover_prelaunch=recover_prelaunch)
        except (RuntimeError, OSError, ValueError) as error:
            self._record_preparation_failure(error, snapshot, config)
            raise

    def _record_preparation_failure(self, error, snapshot, config):
        import traceback
        from datetime import datetime, timezone

        from .launcher_integration import setup_failure_payload
        if not getattr(error, "failure_domain", None):
            error.failure_domain = "campaign_session"
        phase = "game_setup" if error.failure_domain == "game_setup" else "campaign_session"
        diagnostic = setup_failure_payload(error, phase=phase)
        diagnostic["traceback"] = traceback.format_exc()
        diagnostic["at_utc"] = datetime.now(timezone.utc).isoformat()
        diagnostic["metadata"] = getattr(error.__cause__, "private_metadata", None)
        if snapshot is not None and diagnostic.get("code") != "game_running":
            try:
                diagnostic["campaign_inspection"] = self.inspect_campaign(snapshot, config)
            except (OSError, RuntimeError, ValueError, KeyError) as inspection_error:
                diagnostic["campaign_inspection"] = {"status": "unavailable", "reason": str(inspection_error)}
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / "session_prepare_failure.json").write_text(
                json.dumps(diagnostic, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        except OSError:
            logging.getLogger(__name__).exception("AP_SESSION_DIAGNOSTIC_WRITE_FAILED")
        logging.getLogger(__name__).exception("AP_SESSION_PREPARATION_REFUSED %s", diagnostic)

    def _prepare_remote_session(self, recovery_basename, snapshot, config, recover_prelaunch, namespace):
        if recovery_basename is not None:
            raise RuntimeError('Recovery requires a qualified native helper in this environment')
        root = Path(config.get("game_root") or config["doom_base_dir"]).expanduser().resolve()
        marker = (root.parent if root.name.casefold() == "base" else root) / "sentinel-prelaunch.txt"
        # a second launcher must not archive a live marker after the helper exits
        if marker.exists():
            _lock_marker(marker).close()
        helper = _OfflinePreparation(self.client_dir, self.data_dir, self.state_dir,
                                     self.config_path, self.archipelago_source)
        try:
            status = helper.prepare(snapshot, config, recover_prelaunch=recover_prelaunch)
        except (RuntimeError, OSError, ValueError):
            self.status = getattr(helper, "status", self.status)
            raise
        text = marker.read_bytes()
        if status.get("namespace_id") != namespace or status.get("control_sha256") != hashlib.sha256(text).hexdigest():
            raise PlayerError("launcher.failures", "ap_save_prep_failed")
        self._marker_lock = _lock_marker(marker)
        self._control, self._control_bytes = marker, text
        self._config_identity = tuple(config.get(key) for key in _INSTALL_KEYS)
        self.namespace, self.status = namespace, status
        return dict(status)

    def _reusable_prelaunch_status(self, recovery_basename, namespace, config_identity):
        if recovery_basename is None and self._control and namespace == self.namespace and self._config_identity == config_identity and self.status["state"] in {"prelaunch_ready", "awaiting_recovery"}:
            return dict(self.status)

    def _prepared_session_status(self, recovery_basename, namespace, config_identity):
        processes = self.game_processes()
        if processes is None:
            error = RuntimeError('Game process identity is unknown; AP session preparation refused')
            error.code = 'process_identity_unknown'
            raise error
        if processes:
            if recovery_basename is None and self._control and namespace == self.namespace and self._config_identity == config_identity:
                return self.observe(processes)
            error = RuntimeError('Close DOOM Eternal before preparing this save.' if recovery_basename is None
                                 else 'Close DOOM Eternal before restoring a backup.')
            error.code = 'game_running'
            error.processes = processes
            raise error
        reused = self._reusable_prelaunch_status(recovery_basename, namespace, config_identity)
        if reused is not None:
            return reused
        return processes

    def _session_runtime(self, snapshot, config):
        if any(char in snapshot.seed_name for char in "\r\n\0"):
            raise ValueError('Room seed contains unsupported control characters')
        root = Path(str(config.get("game_root") or config["doom_base_dir"])).resolve()
        if root.name.casefold() == "base":
            root = root.parent
        self._game_exe = root / "DOOMEternalx64vk.exe"
        runtime_manifest = config.get("core_runtime_manifest") or config.get("selected_core_runtime_manifest")
        if not runtime_manifest:
            raise RuntimeError('Select or download a compatible Core runtime before preparing this session')
        self._runtime = Path(str(runtime_manifest)).resolve()
        if not self._runtime.is_dir():
            self._runtime = self._runtime.parent
        manifest, contents = verify_runtime(self._runtime / "distribution.json", bootstrap_from_archive=True)
        helper = self._runtime / "prepare_vanilla_backup.py"
        if "prepare_vanilla_backup.py" not in contents or helper.read_bytes() != contents["prepare_vanilla_backup.py"]:
            raise RuntimeError('Runtime package lacks its verified vanilla-protection helper')
        return root, helper, manifest, contents

    @staticmethod
    def _matches_marker(file, expected):
        if expected is None:
            return False
        info = file.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        with file.open("rb") as stream:
            return stream.read(len(expected) + 1) == expected

    def _native_marker_files(self, directory, marker, records):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return True
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        names = set()
        for file in directory.iterdir():
            if not self._matches_marker(file, records.get(file.name)):
                return False
            names.add(file.name)
        return not names or marker in names

    def _native_marker_only(self, native_exists, contract, checkpoint, namespace, snapshot, native_dirs):
        if not contract.exists() and not checkpoint.exists():
            marker = f"sentinel-owner-{namespace}.txt"
            ownership = (f"sentinel-native-session-v1\nnamespace_id={namespace}\nseed_hex={snapshot.seed_name.encode('utf-8').hex()}\n"
                         f"team={snapshot.team}\nslot={snapshot.slot}\ngeneration_fingerprint={snapshot.slot_data['native_generation_fingerprint']}\n"
                         "provenance=synthetic-fixture\n").encode()
            records = {marker: ownership}
            # an empty native catalog can only select AUTOSAVE0
            for campaign in ("GAME", "DLC1", "DLC2"):
                record = (f"sentinel-native-selection-v1\nnamespace_id={namespace}\n"
                          f"campaign={campaign}-\nname=AUTOSAVE0\n").encode("ascii")
                if len(record) <= 256:
                    records[f"sentinel-selection-{campaign}.txt"] = record
            steam, local = native_dirs
            native_exists = not (self._native_marker_files(steam, marker, records)
                                 and self._native_marker_files(local, marker, {marker: ownership}))
        return native_exists

    def _campaign_native_state(self, campaign_root, namespace, remote, local, snapshot):
        native_name = _campaign_native_root(campaign_root, namespace)
        native_dirs = [remote / native_name, local / native_name]
        native_exists = any(path.exists() for path in native_dirs)
        namespace_dir = campaign_root / namespace
        contract, checkpoint = namespace_dir / "campaign.contract", namespace_dir / "campaign.checkpoint"
        native_exists = self._native_marker_only(native_exists, contract, checkpoint, namespace, snapshot, native_dirs)
        if not contract.exists() and (checkpoint.exists() or native_exists):
            raise RuntimeError('AP campaign metadata and native saves disagree; inspect or recover the campaign before playing')
        return namespace_dir, contract, native_exists

    def _campaign_session_provider(self, config, namespace, snapshot, recovery_basename):
        remote, _ = require_steam_remote(config.get("steam_remote_dir"))
        account = remote.parent.parent.name
        local = Path(str(config["save_games_dir"])).resolve()
        campaign_root = self.data_dir / "campaigns"
        campaign_root.mkdir(parents=True, exist_ok=True)
        namespace_dir, contract, native_exists = self._campaign_native_state(campaign_root, namespace, remote, local, snapshot)
        intent = "resume" if native_exists or contract.exists() else "create"
        if recovery_basename is not None:
            if not re.fullmatch(r"[a-z0-9-]{1,128}", str(recovery_basename)):
                raise ValueError('Invalid AP backup basename')
            intent = "recover"
        return remote, account, local, campaign_root, namespace_dir, contract, intent

    def _campaign_descriptor(self, snapshot, namespace, campaign_root, intent, contract):
        difficulty = snapshot.slot_data["runtime"]["difficulty"]["engine"]
        death_policy = _death_policy_line(snapshot.slot_data)
        if type(difficulty) is not int or not 0 <= difficulty <= 3:
            raise ValueError('Room campaign difficulty is unsupported')
        descriptor = (f"sentinel-test-session-v3\nseed_hex={snapshot.seed_name.encode('utf-8').hex()}\nteam={snapshot.team}\nslot={snapshot.slot}\n"
                      f"generation_fingerprint={snapshot.slot_data['native_generation_fingerprint']}\n"
                      "slot_data_revision=0.7.0\nsession_mod_contract_revision=2\n"
                      f"provenance=synthetic-fixture\nroot={campaign_root}\ncampaign=unified\nstarting_stage=hub\n"
                      f"difficulty={difficulty}\n{death_policy}intent={intent}\n")
        if intent in {"resume", "recover"}:
            expected = (f"sentinel-campaign-v2\nnamespace={namespace}\ngeneration={snapshot.slot_data['native_generation_fingerprint']}\n"
                        f"provenance=synthetic-fixture\ncampaign=unified\nstarting_stage=hub\n"
                        f"difficulty={difficulty}\n{death_policy}slot=AUTOSAVE0\n")
            if contract.read_bytes() != expected.encode("utf-8"):
                raise RuntimeError('AP campaign identity or immutable options differ from this room')
        return descriptor

    def _vanilla_protection_error(self, error, backup):
        refused = RuntimeError('Vanilla protection could not be verified; AP activation refused: {value_0}'.format(value_0=f'{error}'))
        refused.stage = getattr(error, "stage", "vanilla_protection")
        metadata = getattr(error, "private_metadata", None) or {}
        refused.operation = metadata.get("operation", refused.stage)
        refused.source_path = metadata.get("source_path") or metadata.get("path") or getattr(error, "filename", None)
        refused.destination_path = metadata.get("destination_path") or getattr(error, "filename2", None) or str(backup)
        refused.cause_errno = getattr(error, "errno", None) or metadata.get("errno")
        refused.cause_winerror = getattr(error, "win32_error", None) or getattr(error, "winerror", None)
        refused.cause_filename = getattr(error, "filename", None) or metadata.get("filename")
        refused.cause_filename2 = getattr(error, "filename2", None) or metadata.get("filename2")
        return refused

    def _protect_vanilla_saves(self, helper, namespace, account, remote, local, campaign_root):
        spec = importlib.util.spec_from_file_location("_sentinel_vanilla_protection", helper)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        backup = self.data_dir.parent / "backups" / "vanilla" / namespace[:16] / secrets.token_hex(12)
        backup.parent.mkdir(parents=True, exist_ok=True)
        try:
            protection = module.protect(SimpleNamespace(action="prepare", steam_account=account,
                steam_app_root=str(remote.parent), local_provider_root=str(local), backup_directory=str(backup),
                ap_root=str(campaign_root), uninstall_root=[str(self.state_dir)], reference_directory=None,
                run_backup_parent=None, slot_data_revision="0.7.0", mod_contract_revision=2))
        except (module.Refused, OSError, ValueError) as error:
            refused = self._vanilla_protection_error(error, backup)
            raise refused from error
        return backup, protection

    def _launcher_process_created(self, api):
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(api.GetCurrentProcess(), *(ctypes.byref(value) for value in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return created

    def _prelaunch_control(self, protection, descriptor, root):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.GetCurrentProcess.restype = wintypes.HANDLE
        api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        api.GetProcessTimes.restype = wintypes.BOOL
        created = self._launcher_process_created(api)
        if os.environ.get("SENTINEL_AP_TEST_SESSION"):
            raise RuntimeError('A conflicting native session environment is present')
        text = (f"sentinel-run-v1\nrun={secrets.token_hex(16)}\nprotection={protection['reference_manifest_sha256']}\n"
                f"owner={os.getpid()}\ncreated={created}\n" + descriptor).encode("utf-8")
        control_hash = hashlib.sha256(text).hexdigest()
        control = root / "sentinel-prelaunch.txt"
        with control.open("xb") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        return control, text, control_hash

    def _verify_session_plan(self, plan, namespace, campaign_root):
        if plan.get("namespace_id") != namespace:
            raise RuntimeError('Core storage returned a different room namespace')
        if plan.get("native_root") != _campaign_native_root(campaign_root, namespace):
            raise RuntimeError('Core storage returned a different campaign provider')

    def _verify_session_dlls(self, root, contents):
        for name in ("sentinel_core.dll", "msimg32.dll"):
            if not (root / name).is_file() or (root / name).read_bytes() != contents[name]:
                raise RuntimeError('Installed game integration differs from the qualified runtime; prepare setup again')

    def _prepare_campaign_checkpoint(self, snapshot, config, descriptor_path, intent):
        if intent == "resume":
            return self._prepare_checkpoint(snapshot, config, descriptor_path)
        if intent == "recover":
            return {"state": "awaiting_recovery", "recovery_state": RecoveryState.RECOVERING.value,
                    "preservation_path": str(self.backup_local_files(snapshot, config))}
        return {}

    def _prepare(self, snapshot, config: dict, *, recovery_basename=None, recover_prelaunch=False) -> dict:
        with self._lock:
            config_identity = tuple(config.get(key) for key in _INSTALL_KEYS)
            namespace = namespace_id(snapshot.seed_name, snapshot.team, snapshot.slot,
                                 snapshot.slot_data["native_generation_fingerprint"])
            prepared = self._prepared_session_status(recovery_basename, namespace, config_identity)
            if isinstance(prepared, dict):
                return prepared
            processes = prepared
            self.retire(processes)
            if os.name != "nt":
                return self._prepare_remote_session(recovery_basename, snapshot, config, recover_prelaunch, namespace)
            root, helper, manifest, contents = self._session_runtime(snapshot, config)
            self._build = manifest["build_id"]
            self._verify_session_dlls(root, contents)
            try:
                archive_prelaunch(root / "sentinel-prelaunch.txt", self.state_dir, explicit=recover_prelaunch)
                remote, account, local, campaign_root, namespace_dir, contract, intent = self._campaign_session_provider(config, namespace, snapshot, recovery_basename)
                descriptor = self._campaign_descriptor(snapshot, namespace, campaign_root, intent, contract)
                self.state_dir.mkdir(parents=True, exist_ok=True)
                descriptor_path = self.state_dir / "ap-session-descriptor.txt"
                if intent == "recover":
                    descriptor += f"backup={recovery_basename}\n"
                descriptor_path.write_text(descriptor, encoding="utf-8", newline="\n")
                checkpoint_status = self._prepare_campaign_checkpoint(snapshot, config, descriptor_path, intent)
                mode = "--save-session-prepare" if intent == "create" or not namespace_dir.exists() else "--save-session-reopen"
                plan = self._probe(mode, str(descriptor_path))
                self._verify_session_plan(plan, namespace, campaign_root)
                if intent == "recover":
                    self.verify_backup(str(recovery_basename), namespace=namespace)
                backup, protection = self._protect_vanilla_saves(helper, namespace, account, remote, local, campaign_root)
                self._require_game_closed()
                control, text, control_hash = self._prelaunch_control(protection, descriptor, root)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                if not getattr(error, 'code', None):
                    error.code = 'ap_save_prep_failed'
                raise
            self._control, self._control_bytes = control, text
            self.namespace = namespace
            self._config_identity = config_identity
            self.status = {"state": "prelaunch_ready", "ready": False, "namespace_id": namespace,
                           "control_sha256": control_hash, "intent": intent, "build_id": self._build,
                           "backup_directory": str(backup), **checkpoint_status}
            return dict(self.status)

    def _require_game_closed(self):
        processes = self.game_processes()
        if processes != ():
            code = "game_running" if processes else "process_identity_unknown"
            self.status = {"state": "not_prepared", "ready": False}
            error = RuntimeError(player_text("launcher.failures", code))
            error.code = code
            error.processes = processes
            raise error

    def _prepare_checkpoint(self, snapshot, config, descriptor):
        archive = self.backup_local_files(snapshot, config)
        self.status = {"state": "recovery_blocked", "ready": False, "preservation_path": str(archive),
                       "namespace_id": namespace_id(snapshot.seed_name, snapshot.team, snapshot.slot,
                                 snapshot.slot_data["native_generation_fingerprint"])}
        try:
            plan = CheckpointPlan.decode(self._probe("--save-session-checkpoint-plan", str(descriptor)))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as cause:
            self.status.update(recovery_state=RecoveryState.BLOCKED.value, recovery_reason=str(cause))
            raise CheckpointRecoveryBlockedError(str(cause)) from cause
        status = {**plan.projection(), "preservation_path": str(archive),
                  "new_save_available": plan.state is CheckpointState.INTERRUPTED and plan.checkpoint == 0}
        if not plan.resume_allowed and not plan.recoverable:
            self.status.update(status, recovery_reason=plan.state.value, recovery_state=RecoveryState.BLOCKED.value)
            raise CheckpointRecoveryBlockedError(plan.state.value)
        if plan.recoverable:
            status.update(state="awaiting_recovery", recovery_state=RecoveryState.RECOVERING.value)
        return status

    def verify_backup(self, basename: str, *, namespace=None) -> dict:
        if not re.fullmatch(r"[a-z0-9-]{1,128}", basename):
            raise ValueError('Invalid AP backup basename')
        result = self._probe("--save-session-verify-backup", str(self.state_dir / "ap-session-descriptor.txt"), basename)
        if (result.get("archive_verified") is not True or result.get("owner_bound") is not True
                or result.get("quarantine") is not False or result.get("namespace") != (namespace or self.namespace)):
            raise RuntimeError('Backup lacks compatible AP identity and native owner proof')
        return result

    def game_processes(self, config=None):
        if os.name == "nt":
            return windows_game_processes()
        try:
            return detect_doom_processes()
        except ProcessInspectionError:
            return None

    def _campaign_metadata_status(self, paths, result):
        metadata = [paths[name]["status"] == "present" for name in ("campaign.contract", "campaign.checkpoint")]
        autosave = any(paths.get(name + "_autosave", {}).get("status") == "present" for name in ("steam_native", "local_native"))
        if any(metadata) and not all(metadata):
            result["status"] = "partial_metadata"
        elif all(metadata):
            result["status"] = "files_present" if autosave else "metadata_only"
        else:
            result["status"] = "native_only" if autosave else "absent"

    def _campaign_file_status(self, paths, result):
        statuses = {item["status"] for item in paths.values()}
        for status in ("inaccessible", "wrong_type", "metadata_invalid", "not_configured"):
            if status in statuses:
                result["status"] = status
                return
        self._campaign_metadata_status(paths, result)

    def _campaign_storage_plan(self, snapshot, campaign_root, result):
        descriptor = self.state_dir / "ap-session-descriptor.txt"
        if os.name == "nt" and descriptor.is_file() and hasattr(self, "_runtime"):
            text = descriptor.read_text(encoding="utf-8")
            identity = (''.join((f"seed_hex={snapshot.seed_name.encode('utf-8').hex()}", '', '\n', 'team=', '{value_0}'.format(value_0=f'{snapshot.team}'), '', '\n', 'slot=', '{value_0}'.format(value_0=f'{snapshot.slot}'), '', '\n', 'generation_fingerprint=', '{value_0}'.format(value_0=f"{snapshot.slot_data['native_generation_fingerprint']}"), '', '\n', '')))
            if identity in text and f"root={campaign_root}\n" in text:
                try:
                    result["storage"] = self._probe("--save-session-plan", str(descriptor))
                    checkpoint = self._probe("--save-session-checkpoint-plan", str(descriptor))
                    plan = CheckpointPlan.decode(checkpoint)
                    result.update(plan.projection())
                    result["status"] = plan.state.value
                    result["new_save_available"] = plan.state is CheckpointState.INTERRUPTED and plan.checkpoint == 0
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    result["storage"] = {"status": "refused", "reason": str(error)}
                    if getattr(error, "storage_outcome", None) == "busy":
                        result["status"] = "session_busy"

    def _campaign_provider_paths(self, config, native, paths):
        for name, key in (("steam_native", "steam_remote_dir"), ("local_native", "save_games_dir")):
            if config.get(key):
                root = Path(str(config[key])).expanduser().resolve() / native
                paths[name] = _inspect_save_path(root, "directory")
                paths[name + "_autosave"] = _inspect_save_path(root / 'GAME-AUTOSAVE0', "directory")
            else:
                paths[name] = {"status": "not_configured", "path": None}

    def inspect_campaign(self, snapshot, config):
        namespace = namespace_id(snapshot.seed_name, snapshot.team, snapshot.slot,
                                 snapshot.slot_data["native_generation_fingerprint"])
        campaign_root = self.data_dir / "campaigns"
        directory = campaign_root / namespace

        paths = {name: _inspect_save_path(directory / name, "file")
                 for name in ("native.root", "campaign.contract", "campaign.checkpoint")}
        result = {"namespace_id": namespace, "seed": snapshot.seed_name, "team": snapshot.team,
                  "slot": snapshot.slot, "paths": paths, "native_root_source": "derived",
                  "session": dict(self.status), "native_load_verified": False,
                  "native_backup_available": os.name == "nt" and self.status.get("ready") is True
                      and self.status.get("namespace_id") == namespace}
        if paths["native.root"]["status"] in {"inaccessible", "wrong_type"}:
            result["status"] = paths["native.root"]["status"]
            return result
        try:
            native = _campaign_native_root(campaign_root, namespace)
            if paths["native.root"]["status"] == "present":
                result["native_root_source"] = "native.root"
        except OSError as error:
            result.update(status="inaccessible", reason=str(error))
            return result
        except (RuntimeError, UnicodeError) as error:
            result.update(status="metadata_invalid", reason=str(error))
            return result
        self._campaign_provider_paths(config, native, paths)
        expected = (f"sentinel-campaign-v2\nnamespace={namespace}\ngeneration={snapshot.slot_data['native_generation_fingerprint']}\n"
                    f"provenance=synthetic-fixture\ncampaign=unified\nstarting_stage=hub\n"
                    f"difficulty={snapshot.slot_data['runtime']['difficulty']['engine']}\n"
                    f"{_death_policy_line(snapshot.slot_data)}slot=AUTOSAVE0\n").encode()
        _inspect_campaign_metadata(directory, paths, expected)
        self._campaign_file_status(paths, result)
        self._campaign_storage_plan(snapshot, campaign_root, result)
        if self.status.get("namespace_id") == namespace and self.status.get("state") in {"admitted", "awaiting_admission", "recovering"}:
            result["status"] = "session_busy"
        return result

    def _room_receipt_backup(self, config, snapshot):
        raw = None
        if config.get("client_state_file"):
            try:
                with Path(config["client_state_file"]).open("rb") as stream:
                    contents = stream.read(16 * 1024 * 1024 + 1)
            except FileNotFoundError:
                contents = None
            if contents is not None:
                if len(contents) > 16 * 1024 * 1024:
                    raise RuntimeError('Local AP receipt state is too large to back up')
                state = json.loads(contents)
                if not isinstance(state, dict) or not isinstance(state.get("sessions"), dict):
                    raise RuntimeError('Local AP receipt state is unreadable')
                prefix = f"{snapshot.seed_name}:{snapshot.team}:{snapshot.slot}"
                raw = json.dumps({"version": state.get("version"), "sessions": {
                    key: value for key, value in state["sessions"].items()
                    if key in {prefix, prefix + ":" + snapshot.slot_data["native_generation_fingerprint"]}
                }}).encode("utf-8")
        return raw

    def backup_local_files(self, snapshot, config):
        from .ledger_preservation import delivery_backup, room_key

        with self._lock:
            if self.game_processes(config) != ():
                raise RuntimeError('Close DOOM Eternal before copying saves.')
            inspection = self.inspect_campaign(snapshot, config)
            if inspection["status"] in {"inaccessible", "wrong_type", "metadata_invalid", "not_configured", "session_busy"}:
                raise RuntimeError('Inspect AP save details before copying local files: ' + inspection["status"])
            namespace = inspection["namespace_id"]
            directory = self.data_dir / "campaigns" / namespace
            sources = self._preservation_sources(snapshot, inspection, directory)
            if not sources:
                raise RuntimeError('No local files are available for this room')
            raw = self._room_receipt_backup(config, snapshot)
            archive = self.data_dir / "campaigns/local-copies" / secrets.token_hex(16) / "campaign.zip"
            with delivery_backup(config, room_key(snapshot), archive.parent.parent) as ledger_snapshot:
                _archive_campaign_files(archive, snapshot, namespace, list(dict.fromkeys(sources)), raw, ledger_snapshot)
            if self.game_processes(config) != ():
                raise RuntimeError('DOOM Eternal started during the copy; its completeness is unconfirmed')
            return archive

    def _preservation_sources(self, snapshot, inspection, directory):
        sources = [directory] if directory.is_dir() else []
        sources.extend(self.data_dir / "campaigns" / name for name in self.list_backups(snapshot))
        for name in ("steam_native", "local_native"):
            entry = inspection["paths"][name]
            if entry["status"] == "present":
                if inspection["native_root_source"] != "native.root":
                    raise RuntimeError('The native save provider is derived; its room association is unconfirmed')
                sources.append(Path(entry["path"]))
        return sources

    def _restart_campaign_state(self, config, snapshot, CLIENT_STATE_VERSION):
        root = Path(config["doom_base_dir"]).resolve()
        if (root.parent / "sentinel-prelaunch.txt").exists():
            raise RuntimeError('Another launcher owns an AP session; close it before restarting')
        remote = Path(config["steam_remote_dir"]).resolve()
        if remote.name.casefold() != "remote" or remote.parent.name != "782330" or remote.parent.parent.parent.name.casefold() != "userdata":
            raise RuntimeError('Select the Steam account save provider before restarting')
        local = Path(config["save_games_dir"]).resolve()
        namespace = namespace_id(snapshot.seed_name, snapshot.team, snapshot.slot,
                         snapshot.slot_data["native_generation_fingerprint"])
        prefix = f"{snapshot.seed_name}:{snapshot.team}:{snapshot.slot}"
        state_key = prefix + ":" + snapshot.slot_data["native_generation_fingerprint"]
        state_file = Path(config["client_state_file"]).resolve()
        raw = None
        if state_file.exists():
            with state_file.open("rb") as stream:
                raw = stream.read(16 * 1024 * 1024 + 1)
        if raw is not None and len(raw) > 16 * 1024 * 1024:
            raise RuntimeError('Local AP receipt state is too large to back up')
        state = json.loads(raw) if raw is not None else {"version": CLIENT_STATE_VERSION, "sessions": {}}
        return root, remote, local, namespace, prefix, state_key, state_file, raw, state

    def _restart_event_sources(self, local, keys, state_key, sources, root):
        event_key = None
        event_session = local / "ap_event_session.json"
        if event_session.is_file():
            event_key = json.loads(event_session.read_text(encoding="utf-8")).get("ap_state_key")
        if event_key is None or event_key in keys | {state_key}:
            for pattern in ("ap_event_*.txt", "ap_active_map*.txt", "ap_telemetry*.txt", "ap_condump*.txt", "ap_event_session.json"):
                sources.extend(local.glob(pattern))
            sources.extend(root.glob("ap_transition_*.evt"))
            from doom_eap.content.content_catalog import load_publisher_contracts
            sources.extend(local / trigger["filename"] for publisher in load_publisher_contracts()
                           for trigger in publisher.triggers_for("map_event_file"))

    def _restart_campaign_sources(self, namespace, remote, local, snapshot, root, keys, state_key, queue_session_namespace):
        native_name = _campaign_native_root(self.data_dir / "campaigns", namespace)
        sources = [remote / native_name, local / native_name,
                   self.data_dir / "campaigns" / namespace]
        sources.extend(self.data_dir / "campaigns" / name for name in self.list_backups(snapshot))
        queue = root / "ap_queue"
        for key in keys | {state_key}:
            sources.extend(queue.glob(f"recv-{queue_session_namespace(key)}-*"))
        self._restart_event_sources(local, keys, state_key, sources, root)
        sources = list(dict.fromkeys(path for path in sources if path.exists() or path.is_symlink()))
        return sources

    def _restart_campaign_files(self, ledger, room_key, snapshot, token, archive, sources, state, keys, state_key, default_session_state, store, finish_new_save, audit_new_save, raw, state_file):
        moved = []
        epoch_binding = None
        applied = False
        try:
            epoch_binding = asyncio.run(audit_new_save(ledger, room_key(snapshot), token, archive))
            for index, source in enumerate(sources):
                target = source.with_name(f".r-{token}-{index}")
                os.replace(source, target)
                moved.append((source, target))
            _restart_receipt_state(state, keys, state_key, ledger is not None, default_session_state)
            store.commit(state, reason="campaign_restart")
            finish_new_save(ledger, epoch_binding, token, applied=True)
            applied = True
        finally:
            if not applied:
                for source, target in reversed(moved):
                    os.replace(target, source)
                if raw is not None:
                    store.commit(json.loads(raw), reason="campaign_restart_rollback")
                elif state_file.exists():
                    state_file.unlink()
                finish_new_save(ledger, epoch_binding, token, applied=False)

    def restart_campaign(self, snapshot, config: dict) -> Path:
        from doom_eap.contracts.receipt_delivery import queue_session_namespace
        from doom_eap.runtime.inventory import (
            CLIENT_STATE_VERSION,
            ClientStateStore,
            default_session_state,
            migrate_client_state,
        )

        from .ledger_preservation import audit_new_save, delivery_backup, delivery_restart, finish_new_save, room_key

        with self._lock:
            processes = self.game_processes(config)
            if processes != ():
                raise RuntimeError('Exit DOOM Eternal before creating a new AP game save; its process must be confirmed closed')
            with delivery_restart(config, room_key(snapshot)) as ledger:
                self.retire(processes)
                root, remote, local, namespace, prefix, state_key, state_file, raw, state = self._restart_campaign_state(config, snapshot, CLIENT_STATE_VERSION)
                if not isinstance(state, dict) or not isinstance(state.get("sessions"), dict):
                    raise RuntimeError('Local AP receipt state is unreadable; restart refused')
                logger = logging.getLogger(__name__)
                store = ClientStateStore(state_file, version=CLIENT_STATE_VERSION, migrate=migrate_client_state,
                    logger=logger, log_event=lambda kind, **details: logger.info("%s %s", kind, details))
                keys = {key for key in state["sessions"] if key == prefix or key.startswith(prefix + ":")}
                sources = self._restart_campaign_sources(namespace, remote, local, snapshot, root, keys, state_key, queue_session_namespace)
                token = secrets.token_hex(16)
                backup = self.data_dir / "campaigns" / "restarts" / token
                archive = backup / "campaign.zip"
                with delivery_backup(config, room_key(snapshot), backup.parent) as ledger_snapshot:
                    _archive_campaign_files(archive, snapshot, namespace, sources, raw, ledger_snapshot)
                if self.game_processes(config) != ():
                    raise RuntimeError('DOOM Eternal started during backup; existing saves were kept')
                self._restart_campaign_files(ledger, room_key, snapshot, token, archive, sources, state, keys, state_key, default_session_state, store, finish_new_save, audit_new_save, raw, state_file)
                self.namespace = ""
                return archive

    def list_backups(self, snapshot) -> list[str]:
        namespace = namespace_id(snapshot.seed_name, snapshot.team, snapshot.slot,
                                 snapshot.slot_data["native_generation_fingerprint"])
        candidates=[]
        for path in (self.data_dir / "campaigns").glob("transport-backup-*"):
            manifest=path / "transport.manifest"
            if not path.is_symlink() and manifest.is_file() and manifest.stat().st_size <= 65536:
                if f"namespace={namespace}\n" in manifest.read_text(encoding="utf-8"):
                    candidates.append(path.name)
        return sorted(candidates,reverse=True)

    @staticmethod
    def _backup_identity(scope):
        return dict(pid=scope["pid"], process_created=scope["process_created"],
                    instance_id=scope["admission"]["instance_id"], namespace_id=scope["namespace_id"])

    def _confirm_native_backup(self, current, expected, result):
        if (not current.get("ready") or self.namespace != expected["namespace_id"]
                or self._backup_identity(current) != expected or result.get("identity") != expected
                or result.get("state") != "complete" or not isinstance(result.get("basename"), str)):
            raise RuntimeError('Native backup not confirmed; retained archives remain available. No retry was made.')

    def create_backup(self, namespace, request_backup) -> dict:
        scope = self.observe()
        if os.name != "nt" or not scope.get("ready"):
            raise RuntimeError('Native AP backup requires a fresh qualified game session')
        if self.namespace != namespace or scope.get("namespace_id") != namespace:
            raise RuntimeError('The live AP session belongs to a different room')
        expected = self._backup_identity(scope)
        result = request_backup(expected)
        self._confirm_native_backup(self.observe(), expected, result)
        self.verify_backup(result["basename"], namespace=namespace)
        return result

    def _admission_status(self, state, *, ready=False, **details):
        self.status.pop("reason", None)
        self.status.update(state=state, ready=ready, **details)

    def _session_health(self):
        health = self._health()
        if os.name == "nt" and health.get("bound_process"):
            self._bound_process = health["bound_process"]
        return health

    def _core_active(self):
        health = self._session_health()
        if health.get("core_connected"):
            return True
        if os.name != "nt" or self._bound_process is None:
            return False
        try:
            return prelaunch_owner_state(*self._bound_process) != "ended"
        except OSError:
            return True

    def _waiting_for_core(self, health):
        reason = health.get("refusal_reason")
        if reason or health.get("last_handshake") == "accepted":
            self._loading_since = None
        if reason:
            self._admission_status("admission_refused", reason=reason)
        elif self._loading_since is not None and time.monotonic() - self._loading_since >= 180:
            self._admission_status("awaiting_admission", reason="mod_not_started")
        else:
            self._admission_status("awaiting_admission", reason="game_loading")

    def _observe_core(self, process):
        health = self._session_health()
        if not health.get("core_connected"):
            self._waiting_for_core(health)
            return
        self._loading_since = None
        identity = health["pid"], health["process_created"]
        if os.name == "nt" and identity != (process["pid"], process["created"]):
            self._admission_status("process_changed")
            return
        state = health.get("admission_state")
        admission = dict(namespace_id=self.namespace, build_id=self.status["build_id"],
                         instance_id=health["instance_id"], state=state, fault=health.get("admission_fault"))
        self.status.update(pid=identity[0], process_created=identity[1], admission=admission)
        if state == "refused":
            self._observe_checkpoint(False)
            self._admission_status("admission_refused", reason="save_refused")
        elif state == "admitted":
            self._admission_status("admitted", ready=True)
            self._observe_checkpoint(True)
        else:
            self._admission_status("awaiting_admission", reason="game_loading")
            self._observe_checkpoint(False)

    def _windows_process_matches(self, process):
        try:
            if not same_executable_path(process["path"], self._game_exe):
                self._admission_status("process_ambiguous")
                return False
        except OSError:
            self._admission_status("process_unknown")
            return False
        self.status.update(pid=process["pid"], process_created=process["created"])
        return True

    def _observe_process(self, processes):
        if len(processes) != 1:
            self._admission_status("process_ambiguous")
            return
        process = processes[0]
        if os.name == "nt" and not self._windows_process_matches(process):
            return
        identity = process["pid"], process.get("created")
        if self._process is not None and self._process != identity:
            self._admission_status("process_changed")
            return
        if self._process is None:
            self._process = identity
            self._loading_since = time.monotonic()
        self._observe_core(process)

    def observe(self, processes=_UNSET) -> dict:
        with self._lock:
            if self._control is None:
                return dict(self.status)
            processes = self.game_processes() if processes is _UNSET else processes
            exited = None
            self.status.pop("admission", None)
            if processes is None:
                self._admission_status("process_unknown")
            elif processes:
                self._observe_process(processes)
            elif self._core_active():
                self._admission_status("process_unknown")
            elif self._process is not None or self._bound_process is not None:
                exited = self._control, self._control_bytes
            if exited is None:
                return dict(self.status)
        return self._finish_exit(*exited)

    def _finish_exit(self, control, marker):
        from .launcher_core_install import game_write_lock

        with game_write_lock(control.parent), self._lock:
            if self._control != control or self._control_bytes != marker:
                return dict(self.status)
            binding = self._bound_process
            try:
                self._retire(self.game_processes())
            except PlayerError:
                return dict(self.status)
            self.status.update(state="game_exited", ready=False)
            if binding:
                digest = hashlib.sha256(marker).hexdigest()
                logging.getLogger(__name__).info("AP_RUN_SPENT control=%s pid=%s created=%s", digest, *binding)
                self.status.update(reason="bound_process_exited", spent_control=digest)
            return dict(self.status)

    def _observe_checkpoint(self, admitted):
        if self.status.get("intent") not in {"resume", "recover"}:
            return
        config = dict(zip(_INSTALL_KEYS, self._config_identity, strict=True))
        recovery, verified, reason = recovery_observation(config, self.status)
        if self.status.get("resume_allowed") is False and recovery is RecoveryState.NONE:
            recovery = RecoveryState.RECOVERING
        self.status.update(recovery_state=recovery.value, recovery_reason=reason, resume_verified=verified)
        if recovery is RecoveryState.BLOCKED:
            self.status.update(state="recovery_blocked", ready=False)
        elif admitted and recovery is RecoveryState.RECOVERING:
            self.status.update(state="recovering", ready=False)
        elif admitted and not verified:
            self.status.update(state="awaiting_resume", ready=False)

    def can_close(self) -> bool:
        return self._control is None or (self.game_processes() == () and not self._health().get("core_connected"))

    def retire(self, processes=_UNSET, *, reason="session_reset") -> bool:
        from .launcher_core_install import game_write_lock
        while True:
            with self._lock:
                control = self._control
                if control is None:
                    return self._retire(processes, reason=reason)
            with game_write_lock(control.parent), self._lock:
                if self._control == control:
                    return self._retire(processes, reason=reason)

    def _retire(self, processes=_UNSET, *, reason="session_reset") -> bool:
        with self._lock:
            if self._control is None:
                return False
            processes = self.game_processes() if processes is _UNSET else processes
            if processes != () or self._core_active():
                raise PlayerError('launcher.ui', 'close_doom_eternal_before_closing_this_launcher')
            if self._control.exists() and self._control.read_bytes() == self._control_bytes:
                self._control.unlink()
            self._control = None
            self._process = None
            self._bound_process = None
            self._loading_since = None
            if self._marker_lock:
                self._marker_lock.close()
                self._marker_lock = None
            self.status = {"state": "not_prepared", "ready": False}
            return True
