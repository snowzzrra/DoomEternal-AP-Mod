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
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar

from .launcher_platform import redact_secrets

EVENT_PREFIX = "AP_EVENT "


class BridgeState(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DISCONNECTED = "DISCONNECTED"
    STOPPING = "STOPPING"
    FAILED = "FAILED"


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
        event_sink: Callable[[dict[str, Any]], None],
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
            raise RuntimeError("Room connection is already running.")
        with self._profiles_lock:
            if self.profile_id in self._profiles:
                raise RuntimeError("This player already has a room connection. Close the other launcher before retrying.")
            self._profiles.add(self.profile_id)
        self._password = password
        self.last_error = None
        self._intentional_stop = False
        self._emit_disconnected = True
        self._failure_emitted = False
        self._stopped.clear()
        self.state = BridgeState.STARTING
        environment = os.environ.copy()
        environment.update(
            {
                "DOOM_AP_LAUNCHER_EVENTS": "1",
                "DOOM_AP_PASSWORD": password,
                "DOOM_AP_CONFIG_FILE": str(self.config_path),
                "DOOM_AP_APPLICATION_DIR": str(self.application_dir),
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUNBUFFERED": "1",
                "SKIP_REQUIREMENTS_UPDATE": "1",
            }
        )
        if self.archipelago_source is not None:
            environment["ARCHIPELAGO_SOURCE"] = str(self.archipelago_source)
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
        except Exception:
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
        reported = set()
        while True:
            try:
                raw = stream.readline()
            except Exception as error:
                failure = {
                    "code": "bridge_read_failed",
                    "message": f"Could not read bridge {source} ({type(error).__name__}).",
                }
                break
            if not raw:
                return
            try:
                line = raw.rstrip("\r\n")
                if structured and line.startswith(EVENT_PREFIX):
                    event = json.loads(line[len(EVENT_PREFIX) :])
                    if not isinstance(event, dict):
                        raise ValueError("Expected a bridge event object.")
                    self._accept_event(event)
                else:
                    redacted = self._redact(line)
                    self.logs.append(redacted)
                    self.log_sink(redacted)
            except Exception as error:
                self._record_reader_error(source, error, reported)

        with self._lifecycle_lock:
            if self._intentional_stop or not self.running:
                return
            if self.last_error and self.last_error["code"] == failure["code"]:
                return
            self.state = BridgeState.FAILED
            self._failure_emitted = True
            self.last_error = failure
        try:
            self.event_sink({"type": "error", **failure, "technical_message": failure["message"]})
        except Exception as error:
            self._record_reader_error(source, error, reported)

    def _record_reader_error(self, source: str, error: Exception, reported: set[str]) -> None:
        message = f"Bridge {source} reader error ({type(error).__name__})"
        try:
            message += f": {self._redact(str(error))}"
        except Exception:
            pass
        if message in reported:
            return
        reported.add(message)
        self.logs.append(message)
        try:
            self.log_sink(message)
        except Exception:
            logging.getLogger(__name__).warning("%s", message)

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
            self.state = BridgeState.FAILED
            self._failure_emitted = True
            self.last_error = {
                "code": str(event.get("code", "bridge_error")),
                "message": self._redact(str(event.get("message", "Room connection failed. Retry, then select Help -> SAVE SUPPORT REPORT."))),
            }
            event = {**event, **self.last_error}
        elif event_type == "client_stopping":
            self.state = BridgeState.STOPPING
        self.event_sink(event)

    def send_command(self, text: str) -> None:
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("Connect to a room first.")
        with self._write_lock:
            process.stdin.write(text.rstrip("\r\n") + "\n")
            process.stdin.flush()

    def send_chat(self, text: str) -> None:
        """Send raw launcher chat through bridge control channel."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("Connect to a room first.")
        control = json.dumps({"type": "say", "text": text}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(f"AP_CONTROL {control}\n")
            process.stdin.flush()

    def request_support_condump(self) -> None:
        """Request one bounded AP_SUPPORT_FILE.txt diagnostic condump."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("Connect to a room first.")
        control = json.dumps({"type": "support_condump"}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(f"AP_CONTROL {control}\n")
            process.stdin.flush()

    def request_inventory_resync(self, *, domain="all", item_id=None) -> None:
        """Request one manual inventory reconciliation through bridge control."""
        process = self._process
        if process is None or process.poll() is not None or process.stdin is None:
            raise RuntimeError("Connect to a room first.")
        control = json.dumps({"type": "inventory_resync", "domain": domain, "item_id": item_id}, separators=(",", ":"))
        with self._write_lock:
            process.stdin.write(f"AP_CONTROL {control}\n")
            process.stdin.flush()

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
                self.event_sink({"type": "disconnected", "intentional": True})
        else:
            self.state = BridgeState.FAILED
            if not self._failure_emitted:
                self.last_error = {
                    "code": "bridge_exited",
                    "message": "Room connection stopped. Retry, then select Help -> SAVE SUPPORT REPORT.",
                }
                self._failure_emitted = True
                self.event_sink({"type": "setup_failed", **self.last_error})
        self._stopped.set()
        self.event_sink(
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
