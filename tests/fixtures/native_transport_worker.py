import asyncio
from contextlib import asynccontextmanager, suppress
from unittest.mock import patch
from uuid import uuid4

from doom_eap.runtime import native_discovery as discovery
from doom_eap.runtime import native_tcp as tcp
from doom_eap.runtime.inventory import namespace_id
from tests.native_transport_support import Replies, codec, evidence_result, frame, split
from tools.validation.fake_core import authenticate


def room_namespace(ctx):
    return namespace_id(ctx.room_seed_name, ctx.team, ctx.slot, ctx._connected_slot_data["native_generation_fingerprint"])


class TransportCore(Replies):
    def __init__(self, mode="normal"):
        super().__init__()
        self.evidence = mode == "evidence"
        if self.evidence:
            self.hello = evidence_result("hello_evidence")
            self.scope = self.hello["scope"]

    def reply(self, operation, body):
        if operation != 1 or not self.evidence:
            return 0, self.body(operation, body)
        self.operations.append(operation)
        envelope, payload = split("read_envelope", body)
        command = envelope["command_type"]
        name = {53: "currency_result", 54: "progression_result", 55: "mission_access_result"}[command]
        result = evidence_result(name)
        _, fields = codec.decode_variant(command, envelope["payload_revision"], payload)
        if command == 53:
            result["currency"] = fields["currency"]
        return 0, codec.encode("scope", self.scope) + codec.encode(codec.COMMANDS[command]["result"], result)


def corrupt(mode, response):
    if mode == "timeout":
        return b""
    if mode == "partial":
        return response[:17]
    if mode == "correlation":
        return response[:16] + bytes(8) + response[24:]
    if mode == "oversized":
        return response[:8] + (16384).to_bytes(4, "little") + response[12:32]
    if mode == "identity":
        return response[:32] + bytes([99]) * 16 + response[48:]
    if mode == "truncated":
        return response[:40]
    return response


async def serve_frames(reader, writer, core, mode):
    while first := await reader.read(1):
        raw = first + await reader.readexactly(31)
        header = codec.decode("wire_header_2", raw)
        operation, correlation = header["operation"], header["correlation_id"]
        size = header["payload_length"]
        assert raw == tcp.v2_header(operation, correlation, size)
        assert size + 32 <= tcp.MAX_FRAME
        result, body = core.reply(operation, await reader.readexactly(size))
        response = frame(operation, correlation, body, result)
        fault = mode if operation not in (0, tcp.HELLO) else None
        response = corrupt(fault, response)
        chunk = 3 if mode else len(response)
        for offset in range(0, len(response), chunk):
            writer.write(response[offset:offset + chunk])
            await writer.drain()
        if fault == "truncated":
            return


async def run_core(path, version, core, mode):
    data = discovery.read_client(path)
    reader, writer = await asyncio.open_connection(tcp.HOST, data["port"])
    try:
        scope = dict(core.scope, instance_id=bytes(core.scope["instance_id"]))
        await asyncio.wait_for(authenticate(reader, writer, data, version, scope), 2)
        with suppress(ConnectionResetError):
            await serve_frames(reader, writer, core, mode)
    finally:
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


async def wait_for_peer(task):
    while tcp.live_peer() is None:
        if task.done():
            await task
            raise AssertionError("Core disconnected before HELLO")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def loopback(root, core, namespace, *, mode=None):
    path = root / "sentinel" / "client.json"
    identity = dict(namespace=namespace, run_id=uuid4().hex, control_sha256="b" * 64, core_build_id="c" * 64)
    version = discovery.version_bytes("1.0.0")
    with patch.object(discovery, "preparation", return_value=(path, identity, version)):
        await tcp.start({}, {}, namespace)
    task = asyncio.create_task(run_core(path, version, core, mode))
    try:
        await asyncio.wait_for(wait_for_peer(task), 5)
        assert tcp.live_peer().scope == core.scope
        yield task
    finally:
        await tcp.stop()
        await asyncio.wait_for(task, 5)
