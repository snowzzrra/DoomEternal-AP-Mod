import asyncio
import gc
import json
import sys
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from websockets.legacy.client import connect

from doom_eap.runtime import delivery
from doom_eap.runtime.delivery import RoomDelivery
from doom_eap.runtime.ledger import CommandState, NetworkReceipt
from doom_eap.runtime.native_transport import NativeTransport
from tests.delivery_scenario_support import FIXTURES, Scenario, environment, runtime_bridge


async def admit_delivery_game(value):
    from doom_eap.runtime.bridge_items import ItemRuntime

    link = await value.items._native_game_link_async()
    link.save_admission = {"save_binding": UUID(int=1).hex}
    scope = await value.items._native_materialization_scope()
    value.items._native_materialization_scope = AsyncMock(return_value=(scope, None))
    value.runtime_lifecycle.map_identity = SimpleNamespace(cached_marker={"runtime_map": scope[-1], "native_scope": scope})
    value.items.delivery_scope = partial(ItemRuntime.delivery_scope, value.items)


async def read_packets(socket, received, value):
    async for raw in socket:
        for packet in json.loads(raw):
            if packet["cmd"] == "ReceivedItems":
                await received.put(packet)
            else:
                value.room_delivery.storage.receive(packet["cmd"], packet)


async def assert_initial_delivery(owner, peer):
    commands = await owner._rows()
    assert {row.plan.receipt_index: row.state for row in commands} == {
        0: CommandState.CONFIRMED, 1: CommandState.CONFIRMED,
        2: CommandState.CONFIRMED, 3: CommandState.CONFIRMED,
    }
    effects = [json.loads(line) for line in (peer.root / "wire-effects.jsonl").read_text().splitlines()]
    assert sorted(json.dumps([row["command"], row["tag"], row["payload"]]) for row in effects) == sorted(
        json.dumps(effect) for effect in (
            [18, 1, {"amount": 3}],
            [46, 1, {"entity": "ap_rpc_v3_7770900"}],
            [46, 1, {"entity": "ap_rpc_v3_7770043"}],
            [46, 1, {"entity": "ap_rpc_v3_7770025"}],
        ))


async def resume_delivery(owner):
    await owner.reconcile(SimpleNamespace(epoch=1))


async def receive_offline_item(peer, value, owner, received):
    offline = [7770903, 7770005, 1, 0]
    peer.ap.send({"action": "send", "packets": [{"cmd": "ReceivedItems", "index": 4, "items": [offline]}]})
    peer.ap.expect("sent")
    packet = await asyncio.wait_for(received.get(), 30)
    assert packet["index"] == len(value.items_received)
    value.items_received.extend(NetworkReceipt(*item) for item in packet["items"])
    value.receipt_session.observe_packet(4, 1, 5, 2)
    with patch.object(value.items, "_native_game_link_async", side_effect=ConnectionError("game offline")):
        await owner.reconcile(SimpleNamespace(epoch=1))
    assert (await owner.ledger.room(owner.key)).receipt_boundary == 5
    assert len((peer.root / "wire-effects.jsonl").read_text().splitlines()) == 4
    await deliver_offline_item_once(peer, owner)


async def deliver_offline_item_once(peer, owner):
    await resume_delivery(owner)
    await owner.reconcile(SimpleNamespace(epoch=1))
    after = [json.loads(line) for line in (peer.root / "wire-effects.jsonl").read_text().splitlines()]
    assert (len(after), len({row["id"] for row in after})) == (5, 5)
    assert (after[-1]["command"], after[-1]["tag"], after[-1]["payload"]) == (18, 1, {"amount": 3})
    offline_grant, = [row for row in await owner._rows() if row.plan.receipt_index == 4]
    assert (offline_grant.plan.payload_revision, offline_grant.state) == (2, CommandState.CONFIRMED)
    assert json.loads((peer.root / "wire-core.json").read_text())["points"] == 6


def test_items_reconnect_and_offline_delivery_once(tmp_path, monkeypatch):
    peer = Scenario(tmp_path / "peers")
    value, definitions, policies = runtime_bridge(tmp_path)
    env = environment(peer.root)
    scope = {"pid": 123, "process_created": 123, "instance_id": [0] * 15 + [2], "generation": 1}
    env["PILLAR_CORE_SCOPE"] = json.dumps(scope)
    monkeypatch.setattr(delivery, "NativeTransport", lambda command, scope, **kw: NativeTransport(
        (sys.executable, str(FIXTURES / "fake_delivery_core.py"), "--wire", str(peer.root)), scope, env=env, timeout=30))

    async def play():
        await admit_delivery_game(value)
        owner = RoomDelivery(value, {"client_state_file": str(tmp_path / "state.json")}, definitions, policies,
                             lambda *args, **kwargs: None)
        value.room_delivery = owner
        async with connect(f"ws://127.0.0.1:{peer.port}") as socket:
            peer.ap.expect("connected")
            received = asyncio.Queue()

            reader = asyncio.create_task(read_packets(socket, received, value))

            async def send(packets):
                await socket.send(json.dumps(packets))

            value.send_msgs = send
            items = [[7770900, 7770001, 1, 0], [7770903, 7770002, 1, 0],
                     [7770043, 7770003, 1, 4], [7770025, 7770004, 1, 0]]
            try:
                for restart in range(2):
                    peer.ap.send({"action": "send", "packets": [{"cmd": "ReceivedItems", "index": 0, "items": items}]})
                    peer.ap.expect("sent")
                    packet = await asyncio.wait_for(received.get(), 30)
                    value.items_received = [NetworkReceipt(*item) for item in packet["items"]]
                    value.receipt_session.observe_packet(0, len(items), len(items), 1)
                    _, error = await owner.reconcile(SimpleNamespace(epoch=1))
                    assert error is None
                    rows = await owner.ledger.receipts(owner.key, 0, 256)
                    assert [row.item for row in rows] == [item[0] for item in items]
                    if restart == 0:
                        await owner.close()
                        owner = RoomDelivery(value, {"client_state_file": str(tmp_path / "state.json")},
                                             definitions, policies, lambda *args, **kwargs: None)
                        value.room_delivery = owner
                await assert_initial_delivery(owner, peer)
                await receive_offline_item(peer, value, owner, received)
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
                await owner.close()
                gc.collect()
                await asyncio.sleep(0)

    try:
        asyncio.run(play())
    finally:
        peer.close()


def test_received_items_packet_reaches_real_bridge(bridge, tmp_path):
    from CommonClient import process_server_cmd

    peer = Scenario(tmp_path / "peers")

    async def play():
        ctx = bridge.DoomEternalContext(None, None)
        ctx.exit_event.set()
        async with connect(f"ws://127.0.0.1:{peer.port}") as socket:
            peer.ap.expect("connected")
            packet = {"cmd": "ReceivedItems", "index": 0, "items": [[7770900, 7770001, 1, 0]]}
            peer.ap.send({"action": "send", "packets": [packet]})
            peer.ap.expect("sent")
            received, = json.loads(await asyncio.wait_for(socket.recv(), 30))
            await process_server_cmd(ctx, received)
            assert [item.item for item in ctx.items_received] == [7770900]
            assert ctx.receipt_session.packet_is_live_tail(0)

    try:
        asyncio.run(play())
    finally:
        peer.close()
