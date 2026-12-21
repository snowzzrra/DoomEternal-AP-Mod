# auth v1   type  bytes           fields in order, unsigned big-endian integers and raw byte arrays
# header     all   12              "DEAP"[4] auth_version:u16=1 type:u16 payload_bytes:u32
# CHALLENGE   1    68              wire:u16=2 port:u16 run_id[16] publication_id[16] bridge_nonce[32]
# CORE_AUTH   2   228              core_nonce[32] namespace[32] control_sha256[32] core_version[32]
#                                   core_build_id[32] pid:u32 process_created:u64 instance_id[16]
#                                   lifecycle_generation:u64 core_proof[32]
# BRIDGE_AUTH 3    64              run_id[16] connection_id[16] bridge_proof[32]
# AUTH_FINISH 4    32              finish_proof[32]
# core_version is NUL-padded ASCII. T = header[:6] + challenge payload + core_auth payload[:196].
# after auth_finish, both directions use the little-endian v2 header and payload directly.

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import socket
import time
from contextlib import ExitStack
from struct import Struct

from doom_eap.runtime import native_discovery as discovery
from doom_eap.runtime import sentinel_protocol_generated as codec

HEADER = Struct("!4sHHI")
CHALLENGE = Struct("!HH16s16s32s")
CORE = Struct("!32s32s32s32s32sIQ16sQ")
GRANT = Struct("!16s16s32s")
PREFIX = b"DEAP\x00\x01"
HOST = "127.0.0.1"
MAX_FRAME = codec.SCHEMA["protocol"]["max_frame"]
HELLO = 6
_listener = None


def enabled():
    return True


def packet(kind, payload):
    return HEADER.pack(b"DEAP", 1, kind, len(payload)) + payload


async def receive(reader, kind, size):
    header = HEADER.unpack(await reader.readexactly(HEADER.size))
    if header != (b"DEAP", 1, kind, size):
        raise ValueError("Invalid authentication header")
    return await reader.readexactly(size)


def challenge(data, nonce):
    return CHALLENGE.pack(data["wire"], data["port"], bytes.fromhex(data["run_id"]),
                          bytes.fromhex(data["publication_id"]), nonce)


def proof(key, role, *parts):
    return hmac.digest(key, b"doom-eap/" + role + b"/v1" + b"".join(parts), "sha256")


def verify(received, expected):
    if not hmac.compare_digest(received, expected):
        raise ValueError("Authentication failed")


def _identity(data, version, raw):
    _, namespace, digest, reported, build, pid, created, instance, generation = CORE.unpack(raw)
    if (namespace.hex(), digest.hex(), reported, build.hex()) != (
        data["namespace"], data["control_sha256"], version, data["core_build_id"]
    ):
        raise ValueError("Core preparation mismatch")
    scope = dict(pid=pid, process_created=created, instance_id=list(instance), generation=generation)
    codec.encode("scope", scope)
    return scope


def _binding(lock, data, scope):
    run = bytes.fromhex(data["run_id"])
    fixed = b"".join(bytes.fromhex(data[name]) for name in ("namespace", "control_sha256", "core_build_id"))
    record = run + fixed + codec.encode("scope", dict(scope, generation=0))
    lock.seek(0)
    previous = lock.read(len(record) + 1)
    if previous and len(previous) != len(record):
        raise ValueError("Incomplete Core admission")
    if previous.startswith(run) and previous != record:
        raise ValueError("Run already bound to another Core")
    return record if record != previous else None


async def _authenticate(reader, writer, data, version, lock):
    if data["expires_at"] <= time.time():
        raise ValueError("Expired publication")
    key = bytes.fromhex(data["key"])
    offer = challenge(data, secrets.token_bytes(32))
    writer.write(packet(1, offer))
    await writer.drain()
    response = await receive(reader, 2, CORE.size + 32)
    raw, core = response[:-32], response[-32:]
    transcript = PREFIX + offer + raw
    verify(core, proof(key, b"core", transcript))
    scope = _identity(data, version, raw)
    record = _binding(lock, data, scope)
    connection = secrets.token_bytes(16)
    bridge = proof(key, b"bridge", transcript, core, connection)
    writer.write(packet(3, GRANT.pack(bytes.fromhex(data["run_id"]), connection, bridge)))
    await writer.drain()
    finish = await receive(reader, 4, 32)
    verify(finish, proof(key, b"finish", transcript, core, bridge, connection))
    if record is not None:
        lock.seek(0)
        lock.write(record)
        lock.flush()
        os.fsync(lock.fileno())
    return scope


def v2_header(operation, correlation, length, flags=0):
    return codec.encode("wire_header_2", dict(
        magic=codec.SCHEMA["protocol"]["magic"], version=2, operation=operation, payload_length=length,
        result=0, correlation_id=correlation, flags=flags, reserved=0,
    ))


async def _response(reader, first, operation, correlation):
    header = codec.decode("wire_header_2", first + await reader.readexactly(31))
    expected = (codec.SCHEMA["protocol"]["magic"], 2, operation, correlation, 1, 0)
    if tuple(header[k] for k in ("magic", "version", "operation", "correlation_id", "flags", "reserved")) != expected:
        raise ValueError("Invalid transport response header")
    size, result = header["payload_length"], header["result"]
    if size + 32 > MAX_FRAME or result not in {e["id"] for e in codec.SCHEMA["protocol"]["wire_errors"]}:
        raise ValueError("Invalid transport response limits")
    return result, await reader.readexactly(size)


async def exchange(reader, writer, operation, body, correlation):
    writer.write(v2_header(operation, correlation, len(body)) + body)
    await writer.drain()
    first = await reader.readexactly(1)
    return await asyncio.wait_for(_response(reader, first, operation, correlation), 1)


class Peer:
    def __init__(self, reader, writer, scope, namespace):
        self.reader, self.writer = reader, writer
        self.scope = scope
        self.namespace = namespace.encode("ascii")
        self.loop = asyncio.get_running_loop()
        self.serial = asyncio.Lock()
        self.correlation = 0
        self.last = 0.0
        self.connection = secrets.token_hex(16)

    def identity(self):
        scope = self.scope
        instance = bytes(scope["instance_id"]).hex()
        return (f"windows:{scope['pid']}:{scope['process_created']}:"
                f"{instance}:{scope['generation']}:{self.connection}")

    def _validate(self, operation, body):
        # every non-HELLO envelope begins with scope and namespace
        scope, end = codec._decode_type("scope", body, 0)
        if dict(scope, generation=0) != dict(self.scope, generation=0):
            raise ValueError("Wrong Core identity")
        if operation in (0, 1, 2) and scope["generation"] not in (0, self.scope["generation"]):
            raise ValueError("Stale Core generation")
        if body[end:end + 64] not in (self.namespace, b"0" * 64):
            raise ValueError("Wrong Core namespace")

    def _update_scope(self, operation, result, data):
        if operation == 1 and not result:
            scope, _ = codec._decode_type("scope", data, 0)
            if dict(scope, generation=0) != dict(self.scope, generation=0):
                raise ValueError("Unexpected observation scope")
            self.scope = scope
        if operation != HELLO:
            return
        if result:
            raise ValueError("Core HELLO refused")
        hello = codec.decode("hello_result", data)
        scope = hello["scope"]
        if dict(scope, generation=0) != dict(self.scope, generation=0) or hello["max_frame"] != MAX_FRAME:
            raise ValueError("Unexpected authenticated Core")
        self.scope = scope

    async def _locked(self, operation, body, timeout, heartbeat=False, expected=None):
        async with self.serial:
            if self.writer.is_closing() or self.reader.at_eof():
                raise ConnectionError("Core disconnected")
            if expected is not None and expected != game_identity():
                raise ConnectionError("Core session changed in queue")
            if heartbeat and self.loop.time() - self.last < 1:
                return
            if operation != HELLO:
                self._validate(operation, body)
            self.correlation += 1
            try:
                response = exchange(self.reader, self.writer, operation, body, self.correlation)
                result, data = await asyncio.wait_for(response, timeout)
                self._update_scope(operation, result, data)
                self.last = self.loop.time()
                return result, data
            except BaseException:
                self.writer.close()
                raise

    async def request(self, operation, body, timeout=5, *, expected=None):
        if asyncio.get_running_loop() is self.loop:
            return await self._locked(operation, body, timeout, expected=expected)
        call = self._locked(operation, body, timeout, expected=expected)
        try:
            future = asyncio.run_coroutine_threadsafe(call, self.loop)
        except RuntimeError as error:
            call.close()
            raise ConnectionError("Core listener stopped") from error
        return await asyncio.wrap_future(future)

    async def monitor(self):
        while not self.writer.is_closing() and not self.reader.at_eof():
            await asyncio.sleep(max(0, 1 + self.last - self.loop.time()))
            await self._locked(HELLO, b"", 2, heartbeat=True)


class Listener:
    def __init__(self, path, identity, version):
        self.path, self.identity, self.version = path, identity, version
        self.resources = ExitStack()
        self.task = self.peer = None
        self.stopping = False

    async def open(self):
        self.server = await asyncio.start_server(self._accept, HOST, 0, family=socket.AF_INET,
                                                 backlog=4, limit=MAX_FRAME, reuse_address=False)
        try:
            port = self.server.sockets[0].getsockname()[1]
            self.data, self.lock = self.resources.enter_context(discovery.publish(self.path, self.identity, port))
        except BaseException:
            self.server.close()
            await self.server.wait_closed()
            raise

    def _accept(self, reader, writer):
        if self.stopping or self.task is not None or not hasattr(self, "data"):
            writer.close()
            return
        self.writer = writer
        self.task = asyncio.create_task(self._serve(reader, writer))

    async def _serve(self, reader, writer):
        try:
            writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            auth = _authenticate(reader, writer, self.data, self.version, self.lock)
            scope = await asyncio.wait_for(auth, 2)
            peer = Peer(reader, writer, scope, self.identity["namespace"])
            await peer.request(HELLO, b"")
            self.peer = peer
            await peer.monitor()
        except (OSError, EOFError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            self.peer = self.task = None
            writer.close()

    async def close(self):
        self.stopping = True
        self.server.close()
        try:
            if self.task:
                self.writer.close()
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            await self.server.wait_closed()
        finally:
            self.resources.close()


def check_room(namespace):
    if _listener and _listener.identity["namespace"] != namespace:
        raise ValueError("Close the prepared Core session before switching rooms")


async def start(config, control, namespace):
    global _listener
    check_room(namespace)
    path, identity, version = discovery.preparation(config, control, namespace)
    if _listener:
        same = (_listener.path, _listener.identity, _listener.version) == (path, identity, version)
        if same and _listener.data["expires_at"] > time.time() + 5:
            if discovery.read_client(path) != _listener.data:
                raise ValueError("Publication changed")
            return
        if _listener.task:
            raise ValueError("Core session busy")
        await stop()
    listener = Listener(path, identity, version)
    await listener.open()
    _listener = listener


async def stop():
    global _listener
    listener, _listener = _listener, None
    if listener:
        await listener.close()


def live_peer():
    peer = _listener.peer if _listener else None
    if peer is None or peer.writer.is_closing() or peer.reader.at_eof():
        return None
    return peer


def game_identity():
    peer = live_peer()
    return peer.identity() if peer else None


def connected_peer(pid):
    peer = live_peer()
    if peer is None or peer.scope["pid"] != pid:
        raise ConnectionError("Authenticated Core unavailable")
    return peer
