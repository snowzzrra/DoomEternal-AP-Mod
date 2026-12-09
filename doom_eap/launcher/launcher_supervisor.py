"""Supervise one headless Archipelago bridge worker and structured IPC."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar

from doom_eap.launcher.launcher_platform import redact_secrets
from doom_eap.launcher.ui.strings import text as player_text

from .events import EventOrigin, LauncherEvent, adapt_event
from .items_reader import LedgerReadAdapter as LedgerReadAdapter

EVENT_PREFIX = "AP_EVENT "


def bridge_environment(application_dir: Path, config_path: Path, *,
                       archipelago_source: Path | None = None, password: str | None = None) -> dict[str, str]:
    environment = {
        "DOOM_AP_LAUNCHER_EVENTS": "1",
        "DOOM_AP_CONFIG_FILE": str(config_path),
        "DOOM_AP_APPLICATION_DIR": str(application_dir),
        "PYTHONUNBUFFERED": "1",
        "SKIP_REQUIREMENTS_UPDATE": "1",
    }
    if archipelago_source is not None:
        environment["ARCHIPELAGO_SOURCE"] = str(archipelago_source)
    if password is not None:
        environment["DOOM_AP_PASSWORD"] = password
    return environment


class BridgeState(str, Enum):
    STOPPED = 'STOPPED'
    STARTING = 'STARTING'
    CONNECTING = player_text('launcher.ui', 'connecting')
    CONNECTED = player_text('common', 'connected')
    DISCONNECTED = 'DISCONNECTED'
    STOPPING = 'STOPPING'
    FAILED = player_text('launcher.ui', 'failed')


class BridgeSupervisor:
    """Process/IPC owner. Setup work is deliberately outside reader threads."""

    _profiles: ClassVar[set[str]] = set()
    _profiles_lock = threading.Lock()

    def __init__(
        self,
        *,
        entrypoint: Path,
        application_dir: Path,
        config_path: Path,
        profile_id: str,
        event_sink: Callable[[LauncherEvent], None],
        log_sink: Callable[[str], None],
        frozen: bool | None = None,
        archipelago_source: Path | None = None,
        log_limit: int = 500,
    ):
        self.entrypoint = entrypoint
        self.application_dir = application_dir
        self.config_path = config_path
        self.profile_id = profile_id
        self.event_sink = event_sink
        self.log_sink = log_sink
        self.frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
        self.archipelago_source = archipelago_source
        self.state = BridgeState.STOPPED
        self.logs: deque[str] = deque(maxlen=log_limit)
        self.last_error: dict[str, str] | None = None
        self._process: subprocess.Popen[str] | None = None
        self._password = ""
        self._intentional_stop = False
        self._emit_disconnected = True
        self._failure_emitted = False
        self._reader_errors: set[str] = set()
        self._write_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stopped = threading.Event()

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _command(self, endpoint: str, player: str) -> list[str]:
        worker_args = [
            "--bridge-worker",
            "--nogui",
            "--connect",
            endpoint,
            "--name",
            player,
        ]
        if self.frozen:
            return [str(self.entrypoint), *worker_args]
        return [sys.executable, str(self.entrypoint), *worker_args]

    def start(self, *, endpoint: str, player: str, password: str = "") -> None:
        if self.running:
            raise RuntimeError('Room connection is already running.')
        with self._profiles_lock:
            if self.profile_id in self._profiles:
                raise RuntimeError('This player already has a room connection. Close the other launcher before retrying.')
            self._profiles.add(self.profile_id)
        self._password = password
        self._intentional_stop = False
        self._emit_disconnected = True
        self._failure_emitted = False
        self._reader_errors.clear()
        self._stopped.clear()
        self.state = BridgeState.STARTING
        environment = os.environ.copy()
        environment.update(bridge_environment(self.application_dir, self.config_path,
                                              archipelago_source=self.archipelago_source, password=password))
        environment["PYTHONIOENCODING"] = "utf-8"
        try:
            self._process = subprocess.Popen(
                self._command(endpoint, player),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self.application_dir,
                env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
        except (OSError, ValueError, RuntimeError):
            with self._profiles_lock:
                self._profiles.discard(self.profile_id)
            self.state = BridgeState.FAILED
            raise
        threading.Thread(
            target=self._read_stream,
            args=(self._process.stdout, True),
            name="DoomBridgeStdout",
            daemon=True,
        ).start()
        threading.Thread(
            target=self._read_stream,
            args=(self._process.stderr, False),
            name="DoomBridgeStderr",
            daemon=True,
        ).start()
        threading.Thread(target=self._watch_process, name="DoomBridgeWait", daemon=True).start()

    def _redact(self, text: str) -> str:
        return redact_secrets(text, [self._password])

    def _read_stream(self, stream, structured: bool) -> None:
        if stream is None:
            return
        source = "stdout" if structured else "stderr"
        while True:
            try:
                raw = stream.readline()
            except Exception as error:
                if self.running:
                    message = f"Bridge {source} read failed: {self._error_detail(error)}"
                    self._report_failure("error", {
                        "code": "bridge_stream_failed", "message": message, "technical_message": message,
                    })
                return
            if not raw:
                return
            try:
                self._accept_line(raw.rstrip("\r\n"), structured)
            except Exception as error:
                self._record_reader_error(source, error)

    def _accept_line(self, line: str, structured: bool) -> None:
        if structured and line.startswith(EVENT_PREFIX):
            event = json.loads(line[len(EVENT_PREFIX) :])
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("invalid bridge event type")
            self._accept_event(event)
            return
        redacted = self._redact(line)
        self.logs.append(redacted)
        self.log_sink(redacted)

    def _error_detail(self, error: Exception) -> str:
        try:
            return f"{type(error).__name__}: {self._redact(str(error))}"
        except Exception:
            return type(error).__name__

    def _record_reader_error(self, source: str, error: Exception) -> None:
        detail = self._error_detail(error)
        with self._lifecycle_lock:
            if detail in self._reader_errors:
                return
            self._reader_errors.add(detail)
        message = f"Bridge {source}: {detail}"
        self.logs.append(message)
        try:
            self.log_sink(message)
        except Exception:
            logging.getLogger(__name__).warning("%s", message)

    def _report_failure(self, kind: str, failure: dict[str, str]) -> None:
        with self._lifecycle_lock:
            if self._intentional_stop:
                return
            self.state = BridgeState.FAILED
            if self._failure_emitted:
                return
            self._failure_emitted = True
            self.last_error = failure
        try:
            self._emit({"type": kind, **failure})
        except Exception as error:
            self._record_reader_error("event sink", error)
            self.stop(emit_disconnected=False)

    def _accept_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "client_started":
            self.state = BridgeState.STARTING
        elif event_type == "connecting":
            self.state = BridgeState.CONNECTING
        elif event_type == "connected":
            self.state = BridgeState.CONNECTED
        elif event_type == "disconnected":
            self.state = BridgeState.DISCONNECTED
        elif event_type == "error":
            self.last_error = {
                "code": str(event.get("code", "bridge_error")),
                "message": self._redact(str(event.get("message", 'Room connection failed. Retry, then select Help -> SAVE SUPPORT REPORT.'))),
            }
            self.state = BridgeState.FAILED
            self._failure_emitted = True
            try:
                self._emit({**event, **self.last_error})
            except Exception:
                self._failure_emitted = False
                raise
            return
        elif event_type == "client_stopping":
            self.state = BridgeState.STOPPING
        self._emit(event)

    def _emit(self, event: dict[str, Any]) -> None:
        self.event_sink(adapt_event(event, origin=EventOrigin.BRIDGE))

    def send_command(self, text: str) -> None:
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError('Connect to a room first.')
        with self._write_lock:
            process.stdin.write(text.rstrip("\r\n") + "\n")
            process.stdin.flush()

    def send_chat(self, text: str) -> None:
        """Send raw launcher chat through bridge control channel."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError('Connect to a room first.')
        control = json.dumps({"type": "say", "text": text}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(''.join((f'AP_CONTROL {control}', ''.join(('', '\n', '')))))
            process.stdin.flush()

    def request_support_condump(self) -> None:
        """Request one bounded AP_SUPPORT_FILE.txt diagnostic condump."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError('Connect to a room first.')
        control = json.dumps({"type": "support_condump"}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(''.join((f'AP_CONTROL {control}', ''.join(('', '\n', '')))))
            process.stdin.flush()

    def request_inventory_resync(self, *, domain="all", item_id=None) -> None:
        """Request one manual inventory reconciliation through bridge control."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError('Connect to a room first.')
        control = json.dumps({"type": "inventory_resync", "domain": domain, "item_id": item_id}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(''.join((f'AP_CONTROL {control}', ''.join(('', '\n', '')))))
            process.stdin.flush()

    def request_delivery_capabilities(self, room, request_id):
        control = {"type": "delivery_capabilities", "room": asdict(room), "request_id": request_id}
        self.send_command('AP_CONTROL ' + json.dumps(control, separators=(",", ":")))

    def resolve_item(self, request):
        control = {"type": "item_resolution", "room": asdict(request.room), "request_id": request.request_id,
                   "command_id": request.action.command_id, "expected_revision": request.action.expected_revision,
                   "action": request.action.kind.value}
        self.send_command('AP_CONTROL ' + json.dumps(control, separators=(",", ":")))

    def _watch_process(self) -> None:
        process = self._process
        if process is None:
            return
        return_code = process.wait()
        with self._profiles_lock:
            self._profiles.discard(self.profile_id)
        with self._lifecycle_lock:
            intentional_stop = self._intentional_stop
            emit_disconnected = self._emit_disconnected
        if intentional_stop:
            self.state = BridgeState.STOPPED
            if emit_disconnected:
                self._emit({"type": "disconnected", "intentional": True})
        else:
            self._report_failure("setup_failed", {
                "code": "bridge_exited",
                "message": 'Room connection stopped. Retry, then select Help -> SAVE SUPPORT REPORT.',
            })
        self._stopped.set()
        self._emit(
            {
                "type": "worker_stopped",
                "intentional": intentional_stop,
                "returncode": return_code,
            }
        )

    def wait_stopped(self, timeout: float) -> bool:
        return not self.running or self._stopped.wait(timeout)

    def stop(self, timeout: float = 5.0, *, emit_disconnected: bool = True) -> None:
        """Request shutdown and return without waiting for worker process."""
        process = self._process
        if process is None or process.poll() is not None:
            return
        with self._lifecycle_lock:
            if self._intentional_stop:
                return
            self._intentional_stop = True
            self._emit_disconnected = emit_disconnected
            self.state = BridgeState.STOPPING
        threading.Thread(
            target=self._stop_process,
            args=(process, timeout),
            name="DoomBridgeStop",
            daemon=True,
        ).start()

    def _stop_process(self, process: subprocess.Popen[str], timeout: float) -> None:
        try:
            self.send_command("/exit")
        except (BrokenPipeError, RuntimeError):
            pass
        if self._stopped.wait(timeout):
            return
        try:
            process.terminate()
        except OSError:
            pass
        if self._stopped.wait(timeout):
            return
        try:
            if process.poll() is None:
                process.kill()
        except OSError:
            pass
