"""Core connection details for the launcher and support report."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .sentinel_diagnostics import sentinel_directory

_REFUSALS = {
    "Authentication failed": "authentication_failed",
    "Core preparation mismatch": "preparation_mismatch",
    "Run already bound to another Core": "different_core",
    "Incomplete Core admission": "incomplete_admission",
    "Expired publication": "expired",
    "Invalid authentication header": "invalid_header",
}


def _authentication_observer(tcp, authenticate):
    async def observed(*args, **kwargs):
        listener = tcp._listener
        try:
            scope = await authenticate(*args, **kwargs)
        except asyncio.CancelledError:
            if listener and not listener.stopping:
                listener.handshake = ("failed", "timeout")
            raise
        except (OSError, EOFError, ValueError) as error:
            if listener:
                fallback = "invalid_response" if isinstance(error, ValueError) else "connection_lost"
                listener.handshake = ("failed", _REFUSALS.get(str(error), fallback))
            raise
        if listener:
            listener.handshake = ("accepted", None)
            listener.bound_process = scope["pid"], scope["process_created"]
        return scope

    return observed


def _admission_state(peer, value):
    namespace = bytes(value["namespace_id"]).rstrip(b"\0")
    if namespace == peer.namespace and value["state"] == 3 and value["flags"] & 3 == 3:
        return "admitted"
    return "loading" if value["state"] in (1, 2, 6) else "refused"


def _admission_observer(tcp, read):
    async def observed(transport, envelope, payload):
        result = await read(transport, envelope, payload)
        if envelope["command_type"] == 12 and transport.current():
            peer = tcp.live_peer()
            if peer and peer.identity() == transport._game:
                value = result["observation"]
                peer.admission = (time.monotonic(), _admission_state(peer, value), value["fault"])
        return result

    return observed


def _saved_binding(listener):
    from doom_eap.runtime import sentinel_protocol_generated as codec

    # a restarted bridge can inherit a run that already authenticated
    keys = ("run_id", "namespace", "control_sha256", "core_build_id")
    prefix = b"".join(bytes.fromhex(listener.identity[key]) for key in keys)
    try:
        listener.lock.seek(0)
        record = listener.lock.read(256)
        if record.startswith(prefix):
            scope = codec.decode("scope", record[len(prefix):])
            if scope["generation"] == 0:
                return scope["pid"], scope["process_created"]
    except (OSError, ValueError):
        return None
    return None


def _bridge_snapshot(tcp, sample):
    listener = tcp._listener
    if listener is None or not listener.server.is_serving():
        return {"listener_open": False}
    result, refusal = getattr(listener, "handshake", ("pending", None))
    fields = dict(listener_open=True, control_sha256=listener.identity["control_sha256"],
                  last_handshake=result, refusal_reason=refusal)
    peer = tcp.live_peer()
    if peer is None or peer.loop.time() - peer.last >= 3:
        if not hasattr(listener, "bound_process"):
            listener.bound_process = _saved_binding(listener)
        if listener.bound_process:
            # only a live peer supplies an instance id
            fields["pid"], fields["process_created"] = listener.bound_process
        return fields
    fields.update(pid=peer.scope["pid"], process_created=peer.scope["process_created"],
                  instance_id=bytes(peer.scope["instance_id"]).hex())
    stamp, state, fault = getattr(peer, "admission", (0, None, None))
    if time.monotonic() - stamp < 3:
        fields.update(admission_state=state, admission_fault=fault)
    current = sample()
    if current:
        fields["native_safe"] = current.evidence.native_safe
    return fields


@contextmanager
def bridge_health():
    from doom_eap.runtime import bridge_config, bridge_saves, native_tcp
    from doom_eap.runtime.native_transport import NativeTransport

    emit = bridge_config.emit_launcher_event
    authenticate, read = native_tcp._authenticate, NativeTransport.read

    def report(event_type, **payload):
        if event_type in {"sentinel_health", "sentinel_listening"}:
            payload.update(_bridge_snapshot(native_tcp, bridge_saves.current_core_sample))
            payload["timestamp_ms"] = time.time_ns() // 1_000_000
        emit(event_type, **payload)

    # observe the worker's existing requests without adding traffic to the game
    try:
        native_tcp._authenticate = _authentication_observer(native_tcp, authenticate)
        NativeTransport.read = _admission_observer(native_tcp, read)
        bridge_config.emit_launcher_event = report
        yield
    finally:
        bridge_config.emit_launcher_event = emit
        native_tcp._authenticate, NativeTransport.read = authenticate, read


def client_present(config):
    try:
        directory = sentinel_directory(config, "DoomEternalAP")
        return bool(directory and (directory / "client.json").is_file())
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def _connected(event, listening, matches):
    return bool(listening and matches and event.get("pid") and event.get("instance_id"))


def _bound_process(handshake):
    pid, created = handshake.get("pid"), handshake.get("process_created")
    if type(pid) is int and type(created) is int and 0 < pid < 2**32 and 0 < created < 2**64:
        return pid, created
    return None


def connection_health(event, session, active):
    stamp = event.get("timestamp_ms", 0)
    current = active and 0 <= time.time_ns() // 1_000_000 - stamp < 3000
    matches = bool(session.get("control_sha256") and event.get("control_sha256") == session["control_sha256"])
    listening = current and event.get("listener_open") is True
    connected = _connected(event, listening, matches)
    handshake = event if matches else {}
    details = ("pid", "process_created", "instance_id", "admission_state", "admission_fault", "native_safe")
    return {
        "transport": "tcp", "listener_open": listening, "core_connected": connected,
        "bound_process": _bound_process(handshake),
        "last_handshake": handshake.get("last_handshake", "pending"),
        "refusal_reason": handshake.get("refusal_reason"),
        "native_state": "ready" if connected else "not_ready", "timestamp_ms": stamp,
        **{key: event.get(key) for key in details if connected},
    }


def doom_base_dir_from_config(config: Mapping[str, Any]) -> Path | None:
    value = config.get("doom_base_dir")
    if not isinstance(value, str) or not value.strip():
        game_root = config.get("game_root")
        if not isinstance(game_root, str) or not game_root.strip():
            return None
        value = str(Path(game_root).expanduser() / "base")
    return Path(value).expanduser()
