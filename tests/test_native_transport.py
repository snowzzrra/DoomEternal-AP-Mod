import asyncio
from contextlib import asynccontextmanager

import pytest

from doom_eap.runtime import native_tcp
from doom_eap.runtime.native_transport import (
    IdentityMismatch,
    NativeTransport,
    PreparedCommand,
    ProtocolError,
    TransportError,
)
from tests.fixtures.native_transport_worker import TransportCore, loopback
from tests.native_transport_support import codec, fixtures


@asynccontextmanager
async def link(tmp_path, mode="normal"):
    core = TransportCore(mode)
    async with loopback(tmp_path, core, "a" * 64, mode=mode) as task:
        transport = NativeTransport(core.scope, game=native_tcp.game_identity(), timeout=2)
        try:
            await transport.connect()
            yield transport, core.operations, task
        finally:
            await transport.close()


@pytest.mark.parametrize("mode", ["correlation", "identity", "oversized", "truncated"])
def test_bad_responses_close_connection_without_resubmission(tmp_path, mode):
    async def run():
        async with link(tmp_path, mode) as (transport, operations, task):
            reference = fixtures()["terminal_query"][32:]
            with pytest.raises(IdentityMismatch if mode == "identity" else ProtocolError):
                await transport.query(reference)
            await asyncio.wait_for(asyncio.shield(task), 3)
            assert not transport.current()
            assert not transport.capabilities
            with pytest.raises(TransportError, match="Connect"):
                await transport.query(reference)
            assert operations == [6, 6, 3]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["timeout", "partial"])
def test_timeout_requires_explicit_reconnect_and_query(tmp_path, mode):
    async def run():
        command = PreparedCommand(fixtures()["submit"][32:], fixtures()["terminal_query"][32:])
        async with link(tmp_path, mode) as (transport, operations, task):
            with pytest.raises(asyncio.TimeoutError):
                await transport.submit(command)
            await asyncio.wait_for(asyncio.shield(task), 3)
            assert not transport.current()
            with pytest.raises(TransportError, match="Connect"):
                await transport.query(command.reference)
            assert operations == [6, 6, 0, 2]
        async with link(tmp_path) as (reconnected, operations, _):
            response = await reconnected.query(command.reference)
            assert response.result["balance_after"] == 3
            assert operations == [6, 6, 3]

    asyncio.run(run())


def test_read_identity_and_stored_reference_are_checked_before_send(tmp_path):
    async def run():
        async with link(tmp_path) as (transport, operations, _):
            ref = codec.decode("command_reference", fixtures()["terminal_query"][32:])
            envelope = {key: ref[key] for key in ("scope", "namespace_id", "payload_revision")}
            envelope.update(command_type=12, save_binding=bytes(16))
            result = await transport.read(envelope, codec.encode_variant(12, 1, 0, {}))
            assert result["observation"]["namespace_id"] == [0] * 65
            foreign = dict(ref, scope=dict(ref["scope"], pid=ref["scope"]["pid"] + 1))
            with pytest.raises(IdentityMismatch):
                await transport.query(codec.encode("command_reference", foreign))
            bad = dict(ref, command_id="different")
            with pytest.raises(IdentityMismatch):
                await transport.submit(
                    PreparedCommand(fixtures()["submit"][32:], codec.encode("command_reference", bad))
                )
            assert operations == [6, 6, 1, 0]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["normal", "evidence"])
def test_evidence_is_negotiated_per_pair_and_cleared_on_disconnect(tmp_path, mode):
    async def run():
        async with link(tmp_path, mode) as (transport, operations, _):
            assert all(transport.supports(command) == (mode == "evidence") for command in (53, 54, 55))
            assert not transport.supports(53, 2)
            for command, payload in ((53, dict(currency=4)), (54, {}), (55, dict(stage_id=2))):
                result = await transport.observe(command, b"a" * 64, bytes([9]) + bytes(15), **payload)
                assert (result is not None) == (mode == "evidence")
            assert operations == ([6, 6, 1, 1, 1] if mode == "evidence" else [6, 6])
        assert not transport.capabilities
    asyncio.run(run())
