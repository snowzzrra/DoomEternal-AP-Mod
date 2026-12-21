import asyncio
import json
import time
from collections import deque
from contextlib import asynccontextmanager
from types import SimpleNamespace

from websockets.legacy.client import connect

from doom_eap.runtime.deathlink import DEATHLINK_MESSAGES, DeathLinkReceiver, DeathLinkSession
from doom_eap.runtime.inventory import ReceiptSession
from tests.delivery_scenario_support import Scenario
from tests.fixtures.fake_delivery_core import WireCore
from tests.fixtures.native_transport_worker import loopback, room_namespace


class DeathLinkCore(WireCore):
    def __init__(self, root, namespace):
        super().__init__(root)
        self.namespace = namespace
        self.queue = deque()
        self.sequence = 0
        self.enabled = False
        self.mode = 0
        self.remote = 0
        self.applied = []

    def wire_result(self, command, namespace, tag, fields):
        value = super().wire_result(command, namespace, tag, fields)
        if command == 4:
            value.update(availability=1, lifecycle=2, context_generation=self.scope["generation"])
        elif command == 12:
            value["observation"].update(state=3, flags=3, namespace_id=[*self.namespace.encode("ascii"), 0])
        elif command == 41:
            assert bytes(namespace).decode("ascii") == self.namespace
            value.update(self.deathlink_request(tag, fields))
        return value

    def die(self, cause=0, flags=0):
        if self.enabled:
            self.sequence += 1
            self.queue.append(dict(local_death_sequence=self.sequence, local_cause=cause, local_flags=flags))

    def deathlink_request(self, kind, fields):
        if kind == 1:
            self.enabled, self.mode = fields["enabled"], fields["mode"]
        elif kind == 2:
            self.applied.append(fields["event_id"])
            self.die(cause=1, flags=512)
            self.remote = fields["event_id"]
        elif kind == 4:
            self.ack(fields["sequence"])
        event = self.queue[0] if self.queue else dict(local_death_sequence=0, local_cause=0, local_flags=0)
        return dict(kind=kind, flags=3, outcome=0, enabled=self.enabled, mode=self.mode,
                    remote_event_id=self.remote, remote_state=6 if self.remote else 0,
                    local_state=int(bool(self.queue)), **event)

    def ack(self, sequence):
        assert self.queue[0]['local_death_sequence'] == sequence
        self.queue.popleft()


def deathlink_context(bridge, socket, monkeypatch):
    from doom_eap.runtime import bridge_config

    context = bridge.DoomEternalContext.__new__(bridge.DoomEternalContext)
    context.auth, context.slot, context.team = 'Slayer', 1, 0
    context.player_names = {1: 'Slayer'}
    context.server = SimpleNamespace(socket=socket)
    context.state_key = 'seed:0:1:generation'
    context.room_seed_name = 'seed'
    context._connected_slot_data = {"native_generation_fingerprint": "a" * 64}
    context.runtime_lifecycle = SimpleNamespace(capture_work=lambda: ())
    context.exit_event = asyncio.Event()
    context.session_state = {}
    context.receipt_session = ReceiptSession()
    context.items = bridge.bridge_items.ItemRuntime(context)
    context.checks = bridge.bridge_checks.CheckRuntime(context)
    context.room_delivery = None
    context._slot_validation_task = None
    context.last_death_link = 0
    context.persist_session_state = lambda: None
    monkeypatch.setattr(bridge_config, 'load_config', lambda: dict(death_link_grace=3))
    context.deathlink = DeathLinkSession(DeathLinkReceiver(), DEATHLINK_MESSAGES,
                                        lambda *args, **kwargs: None, bridge_config.logger)
    context.deathlink.configure(True)
    context.deathlink.bind(context.state_key, context.session_state)
    context.deathlink.reconfigure_grace(3, context.persist_session_state)
    return context


@asynccontextmanager
async def attach_core(context, root):
    core = DeathLinkCore(root, room_namespace(context))
    async with loopback(root, core, core.namespace):
        worker = context.items._blocking_native_worker()
        try:
            yield core
        finally:
            try:
                if getattr(context, "_native_link", None) is not None:
                    await worker.call(context._native_link.close)
            finally:
                worker.close()


async def die_three_times(context, core, sent):
    for deaths in range(1, 4):
        core.die()
        await context.checks.poll_native_deathlink()
        assert context.session_state['death_link_grace']['deaths'] == deaths % 3
        outgoing = [p for p in sent if p['cmd'] == 'Bounce']
        assert len(outgoing) == int(deaths == 3)


def test_deathlink_sends_after_three_deaths_and_applies_remote_once(bridge, tmp_path, monkeypatch):
    from CommonClient import process_server_cmd

    peer = Scenario(tmp_path / 'peers')

    async def play():
        async with connect(f'ws://127.0.0.1:{peer.port}') as socket:
            peer.ap.expect('connected')
            context = deathlink_context(bridge, socket, monkeypatch)
            monkeypatch.setattr(context.items, 'reset_transient_effects', lambda reason: None)
            sent = []

            async def send(packets):
                sent.extend(packets)
                await socket.send(json.dumps(packets))

            context.send_msgs = send
            async with attach_core(context, peer.root) as core:
                await context.checks.poll_native_deathlink()
                assert core.enabled
                await die_three_times(context, core, sent)
                echo, = json.loads(await asyncio.wait_for(socket.recv(), 30))
                await process_server_cmd(context, echo)
                assert not context.deathlink.receiving

                packet = dict(cmd='Bounced', tags=['DeathLink'],
                              data=dict(time=time.time() + 100, source='Other player', cause='Remote death'))
                peer.ap.send(dict(action='send', packets=[packet, packet]))
                peer.ap.expect('sent')
                for incoming in json.loads(await asyncio.wait_for(socket.recv(), 30)):
                    await process_server_cmd(context, incoming)
                await context.checks.queue_received_deathlink()
                await context.checks.queue_received_deathlink()
                await context.checks.poll_native_deathlink()
                assert len(core.applied) == 1
                assert not context.deathlink.receiving and not core.queue
                peer.ap.send(dict(action='snapshot'))
                assert len([p for p in peer.ap.expect('snapshot')['messages'] if p['cmd'] == 'Bounce']) == 1

    try:
        asyncio.run(play())
    finally:
        peer.close()
