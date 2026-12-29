from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from enum import Enum, IntEnum
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from doom_eap.contracts.foundation import MASTERY_ITEM_BITS, classify_item_definition, compile_item_delivery_plan
from doom_eap.contracts.inventory_domain import (
    MASTERY_BASE_MODS,
    MAX_CAPACITY_TIER,
    Currency,
    CurrencyGrant,
    EffectExpectation,
    EvidenceScope,
    InventoryEffect,
    MissionAccess,
    NativeEffectEvidence,
    SaveReadiness,
)
from doom_eap.contracts.receipt_delivery import GATE_KEY_TO_MAP, SUPPORT_RUNE_IDS, MaterializationScope
from doom_eap.runtime import sentinel_protocol_generated as codec
from doom_eap.runtime.ammo import AMMO_REFILL_CAPACITY, AmmoCommandScope, AmmoStorage, LedgerAmmoRefill
from doom_eap.runtime.campaign import ACCESS_IDS, STAGES
from doom_eap.runtime.inventory import (
    MEAT_HOOK,
    MEAT_HOOK_MOD,
    NEVER_REPLAY,
    NORMAL_RUNES,
    SUPER_SHOTGUN,
    InventoryObligation,
    NativeEffectKind,
    currency_grant_result,
    currency_observation,
    effect_confirmed,
    mission_access_observation,
    observe_delivery,
    ownership_from_ledger,
    progression_observation,
)
from doom_eap.runtime.ledger import (
    MASTERY_MOD_MISSING,
    AmmoState,
    Attempt,
    AttemptChange,
    AttemptRow,
    Authority,
    CommandChange,
    CommandPlan,
    CommandRow,
    CommandState,
    Commit,
    Conflict,
    Context,
    EffectSource,
    ItemStatus,
    Ledger,
    LedgerError,
    ManualResolution,
    NetworkReceipt,
    ReceiptDecision,
    ReplayPolicy,
    Resolution,
    ResolutionAction,
    RevisionConflict,
    RoomKey,
    SaveEpochState,
    SourceKind,
    StaleBinding,
    StorageError,
)
from doom_eap.runtime.ledger_schema import _writer_lock
from doom_eap.runtime.native_transport import (
    CommandResponse,
    IdentityMismatch,
    NativeTransport,
    PreparedCommand,
    TransportError,
    wait_for_command,
)
from doom_eap.strings import text

logger = logging.getLogger("doom_eternal_ap.bridge")


class DeliveryMode(Enum):
    COMPARE = "compare"
    OWNER = "owner"


class Progress(IntEnum):
    QUEUED = 0
    CLAIMED = 1
    TERMINAL = 2
    UNAVAILABLE = 3


class Execution(IntEnum):
    NOT_ENTERED = 0
    ENTERED = 1
    UNKNOWN = 2


class Effect(IntEnum):
    NO_EFFECT = 0
    OBSERVED = 1
    DISPATCH_ONLY = 2
    PUBLICATION = 3
    UNKNOWN = 4


class Retention(IntEnum):
    FULL = 0
    COMPACT = 1
    NOT_FOUND = 2


class CommandError(IntEnum):
    NONE = 0
    NOT_FOUND = 4


def classify(response: CommandResponse, *, expectation: EffectExpectation | None = None,
             evidence: NativeEffectEvidence | None = None, inventory_request=None) -> CommandState:
    dimensions = response.response["reply"]["dimensions"]
    refusal = _refusal_state(response)
    if refusal is not None:
        return refusal
    if response.response["error"] != CommandError.NONE:
        return CommandState.EFFECT_UNKNOWN
    if dimensions["progress"] in (Progress.QUEUED, Progress.CLAIMED):
        return CommandState.DISPATCHED
    return _terminal_state(response, expectation, evidence, inventory_request)


class DeliveryCoordinator:
    def __init__(self, ledger=None, binding=None, context=None, transport=None, *, mode=DeliveryMode.COMPARE, is_current=None):
        self.ledger, self.binding, self.context, self.transport = ledger, binding, context, transport
        self.mode = mode
        self.is_current = is_current
        self._lock = asyncio.Lock()
        self.ammo_refill_traces = {}

    def compare(self, ownership: InventoryOwnership, **snapshot) -> InventoryPlan:
        from doom_eap.runtime.inventory import compare_inventory

        return compare_inventory(ownership, **snapshot)

    async def require_owner(self, *, effect=True):
        if self.is_current is not None and not self.is_current():
            raise StaleBinding("Delivery session is not active")
        if self.mode is not DeliveryMode.OWNER or (effect and self.transport is None):
            raise Conflict("Compare delivery cannot execute or change obligations")
        room = await self.ledger.room(self.binding.room)
        if room.authority is not Authority.LEDGER or room.active_binding != self.binding.connection_id:
            raise StaleBinding("Delivery writer is not active")
        if effect:
            self._require_context(room)
            if room.blocked_reason is not None:
                raise Conflict(room.blocked_reason)

    def _require_context(self, room):
        if self.context is None or room.active_context_id != self.context.context_id:
            raise StaleBinding("Delivery context is not active")

    async def ingest(self, start: int, receipts: tuple[NetworkReceipt, ...]) -> Commit:
        async with self._lock:
            await self.require_owner(effect=False)
            return await self.ledger.ingest(self.binding, start, receipts)

    async def plan(self, commands: tuple[CommandPlan, ...], decisions: tuple[ReceiptDecision, ...] = (),
                   *, sources: tuple[EffectSource, ...] = ()) -> Commit:
        async with self._lock:
            await self.require_owner()
            return await self.ledger.plan(self.binding, commands, decisions, sources=sources)

    async def satisfy(self, indices: tuple[int, ...], evidence: bytes):
        async with self._lock:
            await self.require_owner()
            return await self.ledger.satisfy(self.binding, indices, evidence)

    async def expire_unsent(self, command_id: str):
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            original = await self.ledger.saved_context(self.binding.room, command.plan.context_id)
            if command.attempt_count or (self._same_context(original) and not _legacy_points(command)):
                raise Conflict("Only unsent work from an old context can expire")
            reason = "payload_revision" if _legacy_points(command) else "context_changed"
            await self.ledger.apply(self.binding, (CommandChange(command_id, command.revision, CommandState.STALE,
                                    reason, b"", None),), (), ())
            await self._replace_unexecuted(await self._command(command_id))

    async def plan_battery(self, command: CommandPlan, amount: int, namespace: bytes, *, sources=()) -> Commit:
        async with self._lock:
            await self.require_owner()
            if amount not in (1, 2):
                raise ValueError("Battery grants require amount 1 or 2")
            existing = await self.ledger.command(self.binding.room, command.command_id)
            if existing is not None:
                command = _stored_battery_plan(command, existing.plan, amount)
            elif self.transport.supports(COMMAND_IDS["currencies"]):
                command = await self._battery_plan(command, amount, namespace)
            return await self.ledger.plan(self.binding, (command,), (), sources=sources)

    async def _battery_plan(self, command, amount, namespace):
        result = await self.transport.observe(COMMAND_IDS["currencies"], namespace,
                                              UUID(self.context.save_binding_id).bytes,
                                              currency=Currency.SENTINEL_BATTERY)
        observation = currency_observation(result)
        scope = self._evidence_scope(self.context, namespace)
        value = observation.values[Currency.SENTINEL_BATTERY]
        if observation.before_scope != scope or observation.after_scope != scope or value.gained is None:
            raise Conflict("Battery baseline is unavailable in this context")
        payload = codec.encode_variant(COMMAND_IDS["currencies"], 1, 1,
                                       dict(currency=Currency.SENTINEL_BATTERY, amount=amount,
                                            expected_gained=value.gained))
        return replace(command, kind="currencies", payload_revision=1, payload=payload)

    async def ammo(self, operations=(), changes=(), totals=None, commands=(), *, plans=()):
        async with self._lock:
            await self.require_owner()
            return await self.ledger.ammo(self.binding, operations, changes, totals, commands, plans=plans)

    async def _command(self, command_id: str) -> CommandRow:
        command = await self.ledger.command(self.binding.room, command_id)
        if command is None:
            raise Conflict("Delivery command does not exist in this room")
        return command

    async def _attempt(self, command: CommandRow) -> AttemptRow | None:
        attempts = await self.ledger.attempts(self.binding.room, command.plan.command_id,
                                            max(0, command.attempt_count - 1), 1)
        return attempts[0] if attempts else None

    async def _eligible(self, command: CommandRow) -> bool:
        if command.resolution is not None or command.state in TERMINAL or _legacy_points(command):
            return False
        if command.next_eligible_at is not None and command.next_eligible_at > time.time_ns() // 1000:
            return False
        original = await self.ledger.saved_context(self.binding.room, command.plan.context_id)
        if not self._same_context(original):
            return False
        if command.plan.kind == "weapon_points" and not await self.ledger.owns_points_grant(self.binding, command.plan):
            return False
        if not await self._ammo_authorized(command):
            return False
        return await self._dependency_ready(command)

    async def _dependency_ready(self, command):
        if command.plan.predecessor_id is None:
            return True
        predecessor = await self._command(command.plan.predecessor_id)
        while predecessor.resolution is Resolution.REPLACED:
            assert predecessor.replacement_id is not None
            predecessor = await self._command(predecessor.replacement_id)
        return predecessor.state is CommandState.CONFIRMED or predecessor.resolution is Resolution.ACCEPTED_BY_PLAYER

    async def _ammo_authorized(self, command):
        if _ammo_capacity_rpc(command.plan):
            return await self.ledger.capacity_grant_available(self.binding.room, command.plan)
        operation_id = command.plan.ammo_operation_id
        if operation_id is None:
            return True
        row = await self.ledger.ammo_operation(self.binding.room, operation_id)
        return row is not None and (row.state is AmmoState.CONFIRMED
                                   or (row.state is AmmoState.REQUESTED and row.evidence == row.operation.request))

    def _ammo_refill_trace(self, command):
        # ordinal zero refills ammo even when a crucible command follows
        if command.plan.ordinal == 0:
            return self.ammo_refill_traces.get(command.plan.ammo_operation_id)

    def _same_context(self, original):
        fields = ("pid", "process_created", "native_instance", "campaign", "map_name", "save_id",
                  "load_id", "native_generation", "save_binding_id")
        return original is not None and self.context is not None and all(getattr(original, field) == getattr(self.context, field) for field in fields)

    def _submission(self, command, namespace):
        scope = {"pid": self.context.pid, "process_created": int(self.context.process_created),
                 "instance_id": UUID(self.context.native_instance).bytes, "generation": self.context.native_generation}
        return {"reference": {"scope": scope, "namespace_id": namespace, "command_id": command.plan.command_id,
                              "command_type": COMMAND_IDS[command.plan.kind],
                              "payload_revision": command.plan.payload_revision},
                "save_binding": UUID(self.context.save_binding_id).bytes, "deadline_ms": 5000}

    async def prepare(self, command_id: str, namespace: bytes) -> PreparedCommand:
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            stored = await self._attempt(command)
            if stored is not None:
                if not stored.attempt.reference:
                    raise Conflict("Legacy delivery needs the player's decision before retrying")
                return PreparedCommand(stored.attempt.envelope, stored.attempt.reference)
            if not await self._eligible(command):
                raise Conflict("Delivery command is waiting for its context or dependency")
            return await self._prepare_attempt(command, namespace)

    async def _prepare_attempt(self, command, namespace):
        plan = command.plan
        if plan.kind == "currencies":
            _, grant = codec.decode_variant(COMMAND_IDS["currencies"], plan.payload_revision, plan.payload)
            plan = await self._battery_plan(plan, grant["amount"], namespace)
        prepared = await self.transport.prepare(self._submission(command, namespace), plan.payload)
        attempt = Attempt(plan.command_id, 1, str(uuid4()), self.binding, plan.context_id,
                          prepared.envelope, time.time_ns() // 1000 + 5_000_000,
                          command.revision, prepared.reference)
        await self.ledger.prepare(self.binding, attempt)
        return prepared

    async def send(self, command_id: str) -> CommandResponse | None:
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            stored = await self._attempt(command)
            if stored is None:
                raise Conflict("Prepare delivery before sending it")
            if command.state in TERMINAL or command.resolution is not None:
                return None
            response = await self._query(command, stored)
            if response is None:
                return None
            if response.response["error"] == CommandError.NOT_FOUND:
                if not await self._eligible(command):
                    await self._record(command, stored, CommandState.EFFECT_UNKNOWN, response)
                    return response
                prepared = PreparedCommand(stored.attempt.envelope, stored.attempt.reference)
                await self.require_owner()
                response = await self._submit_delivery(command, prepared)
            elif not await self._eligible(command):
                response = await self.transport.cancel(stored.attempt.reference)
                await self._record(command, stored, self._classify(command, response), response)
                return response
            if _refusal_state(response) is not None:
                await self._recover_response(command, stored, response, None, None)
            else:
                await self._record(command, stored, CommandState.DISPATCHED, response)
            return response

    async def _submit_delivery(self, command, prepared):
        trace = self._ammo_refill_trace(command)
        if trace is not None:
            trace.log("dispatched")
        try:
            return await self.transport.submit(prepared)
        except (TransportError, OSError) as error:
            if trace is not None:
                trace.log("core_failed", type(error).__name__)
            raise

    async def _query(self, command: CommandRow, stored: AttemptRow, *, wait=False) -> CommandResponse | None:
        if not stored.attempt.reference:
            await self._record(command, stored, CommandState.EFFECT_UNKNOWN, None)
            return None
        try:
            reference = stored.attempt.reference
            response = await self.transport.query(reference)
            return await wait_for_command(self.transport, reference, response) if wait else response
        except IdentityMismatch:
            await self._record(command, stored, CommandState.EFFECT_UNKNOWN, None)
            return None
        except (TransportError, OSError) as error:
            trace = self._ammo_refill_trace(command)
            if trace is not None:
                trace.log("core_failed", type(error).__name__)
            raise

    async def recover(self, command_id: str, *, expectation: EffectExpectation | None = None,
                      evidence: NativeEffectEvidence | None = None, wait=False) -> CommandResponse | None:
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            if command.state is CommandState.STALE:
                await self._replace_unexecuted(command)
                return None
            stored = await self._attempt(command)
            if stored is None:
                return None
            if not stored.attempt.reference:
                return await self._query(command, stored)
            expectation = await self._prepare_expectation(command, stored, expectation, evidence)
            if not _recoverable(command, evidence or expectation):
                return None
            response = await self._query(command, stored, wait=wait)
            if response is not None:
                await self._recover_response(command, stored, response, expectation, evidence)
            return response

    async def _prepare_expectation(self, command, stored, expectation, evidence):
        if evidence is not None and expectation is None:
            raise Conflict("Evidence needs the prepared delivery expectation")
        if expectation is None and command.plan.kind == "currencies":
            expectation = await self._currency_expectation(command, stored)
        if expectation is not None:
            await self._check_expectation(command, stored, expectation)
        return expectation

    async def _recover_response(self, command, stored, response, expectation, evidence):
        if expectation is not None and evidence is None:
            try:
                evidence = await self._native_evidence(command, stored, response, expectation)
            except (TransportError, OSError, ValueError):
                evidence = None
        state = self._classify(command, response, expectation=expectation, evidence=evidence)
        proof = _proof_bytes(expectation, evidence) if evidence is not None else b""
        if _hook_authorization(command.plan) and state is CommandState.CONFIRMED:
            original = await self.ledger.saved_context(self.binding.room, command.plan.context_id)
            proof = _hook_authorization_key(original).encode()
        await self._record(command, stored, state, response, proof=proof)
        if state is CommandState.STALE:
            await self._replace_unexecuted(await self._command(command.plan.command_id))

    async def _replace_unexecuted(self, command):
        if command.resolution is not None or command.state is not CommandState.STALE:
            return
        if not await self._replacement_allowed(command.plan):
            return
        stored = await self._attempt(command)
        if stored is not None and not await self._retry_ready(command, stored):
            return
        replacement = self._replacement_plan(command)
        if stored is not None:
            replacement = replace(replacement, retry_limit=max(0, command.plan.retry_limit - 1))
        await self.ledger.resolve(self.binding, ManualResolution(
            command.plan.command_id, command.revision, ResolutionAction.TRY_AGAIN, replacement,
            stored.result if stored else b"unsent"))

    async def _replacement_allowed(self, plan):
        if plan.realization_key.startswith("restart:") or plan.effect_key.startswith("0:0:runtime:automap-cleanup-"):
            return plan.context_id == self.context.context_id
        if plan.required and plan.effect_key.startswith(GATE_KEY_PREFIXES):
            return self._same_context(await self.ledger.saved_context(self.binding.room, plan.context_id))
        return plan.kind != "weapon_points" or await self.ledger.owns_points_grant(self.binding, plan)

    async def _retry_ready(self, command, stored):
        if not stored.attempt.reference:
            await self._record(command, stored, CommandState.EFFECT_UNKNOWN, None)
            return False
        if not stored.result:
            if _legacy_points(command):
                await self._record(command, stored, CommandState.EFFECT_UNKNOWN, None, missing_reason="weapon_points_attempt_unconfirmed")
            return False
        result, _ = codec._decode_type("command_response", stored.result, 0)
        response = CommandResponse(result, None, stored.result)
        if _refusal_state(response) is not CommandState.STALE:
            await self._record(command, stored, CommandState.EFFECT_UNKNOWN, response)
            return False
        if command.plan.retry_limit == 0 and not _queue_full(response):
            await self._record(command, stored, CommandState.STALE, response)
            return False
        return command.next_eligible_at is None or command.next_eligible_at <= time.time_ns() // 1000

    async def _currency_expectation(self, command, stored):
        # the prepared envelope binds the balance observed immediately before this grant
        _, offset = codec._decode_type("submission", stored.attempt.envelope, 0)
        _, grant = codec.decode_variant(COMMAND_IDS["currencies"], command.plan.payload_revision, stored.attempt.envelope[offset:])
        original = await self.ledger.saved_context(self.binding.room, command.plan.context_id)
        reference = codec.decode("command_reference", stored.attempt.reference)
        return EffectExpectation(stored.attempt.reference, self._evidence_scope(original, reference["namespace_id"]),
                                 CurrencyGrant(Currency(grant["currency"]), grant["amount"], grant["expected_gained"]))

    @staticmethod
    def _evidence_scope(context, namespace):
        return EvidenceScope(context.pid, int(context.process_created), context.native_instance,
                             bytes(namespace).decode("ascii"), context.save_binding_id,
                             context.native_generation, context.map_name, SaveReadiness.READY)

    async def _native_evidence(self, command, stored, response, expectation):
        postcondition = expectation.postcondition
        if isinstance(postcondition, InventoryEffect):
            return None
        if isinstance(postcondition, CurrencyGrant):
            return _native_currency_evidence(command.plan.kind, stored.attempt.reference, response.result, postcondition)
        command_type = COMMAND_IDS["mission_access"] if isinstance(postcondition, MissionAccess) else COMMAND_IDS["progression"]
        if not getattr(self.transport, "supports", lambda _: False)(command_type):
            return None
        payload = dict(stage_id=postcondition.stage_id) if isinstance(postcondition, MissionAccess) else {}
        result = await self.transport.observe(command_type, expectation.scope.namespace.encode("ascii"),
                                              UUID(expectation.scope.save_binding).bytes, **payload)
        if result is None:
            return None
        return mission_access_observation(result) if isinstance(postcondition, MissionAccess) else progression_observation(result)

    @staticmethod
    def _classify(command, response, **proof):
        if _mastery_mask(command.plan):
            return _mastery_result(command.plan, response) or classify(response)
        if _ammo_capacity_rpc(command.plan):
            return CommandState.CONFIRMED if _capacity_dispatched(command, response) else classify(response)
        if _hook_authorization(command.plan):
            return _hook_authorization_state(response)
        return DeliveryCoordinator._grant_state(command, response, proof)

    @staticmethod
    def _grant_state(command, response, proof):
        if command.plan.ammo_operation_id is not None and _refill_dispatched(command, response):
            return CommandState.CONFIRMED
        if _grant_dispatched(command, response):
            return CommandState.CONFIRMED
        if command.plan.kind == "weapon_points" and _weapon_points_confirmed(command, response):
            return CommandState.CONFIRMED
        request = None
        if command.plan.kind == "inventory":
            tag, value = codec.decode_variant(COMMAND_IDS["inventory"], command.plan.payload_revision,
                                              command.plan.payload)
            if tag == 1:
                request = value
        return classify(response, inventory_request=request, **proof)

    async def _check_expectation(self, command, stored, expectation):
        original = await self.ledger.saved_context(self.binding.room, command.plan.context_id)
        reference = codec.decode("command_reference", stored.attempt.reference)
        scope = expectation.scope
        identity = (scope.pid, scope.process_created, scope.core_instance, scope.namespace, scope.save_binding,
                    scope.generation, scope.map_name)
        expected = (original.pid, int(original.process_created), original.native_instance,
                    bytes(reference["namespace_id"]).decode("ascii"), original.save_binding_id,
                    original.native_generation, original.map_name)
        if expectation.reference != stored.attempt.reference or identity != expected:
            raise Conflict("Evidence does not describe the prepared delivery")

    async def _record(self, command: CommandRow, stored: AttemptRow, state: CommandState,
                      response: CommandResponse | None, *, proof: bytes = b"", missing_reason="core_identity_changed") -> None:
        state, reason, next_eligible_at = self._retry_schedule(command, state, response)
        terminal = state in TERMINAL or state is CommandState.DEFERRED
        if response is None:
            reason = missing_reason if stored.attempt.reference else "legacy_reference_missing"
        if (command.state, command.reason, command.next_eligible_at) == (state, reason, next_eligible_at):
            unchanged_proof = not proof or command.result == proof
            if unchanged_proof and _same_reply(stored.result if terminal else stored.acceptance, response):
                return
        await self._apply_result(command, stored, state, reason, next_eligible_at, response, proof, terminal)

    async def _apply_result(self, command, stored, state, reason, next_eligible_at, response, proof, terminal):
        evidence = response.body if response is not None else b""
        completion = AttemptChange(command.plan.command_id, stored.attempt.number, stored.revision,
                                   stored.acceptance if terminal else evidence,
                                   evidence if terminal else b"", time.time_ns() // 1000 if terminal else None)
        change = CommandChange(command.plan.command_id, command.revision, state, reason, proof or evidence, next_eligible_at)
        await self.ledger.apply(self.binding, (change,), (), (), attempts=(completion,))
        if terminal and state != command.state:
            _log_hook_result(self.binding.room.slot, command, state, response)
            self._log_ammo_refill_result(command, state, reason)

    def _log_ammo_refill_result(self, command, state, reason):
        trace = self._ammo_refill_trace(command)
        if trace is None:
            return
        if state is CommandState.CONFIRMED:
            trace.log("core_acknowledged")
        else:
            trace.log("core_failed", reason or state.value)
        if state is not CommandState.STALE:
            self.ammo_refill_traces.pop(command.plan.ammo_operation_id, None)

    @staticmethod
    def _retry_schedule(command, state, response):
        if state is CommandState.DEFERRED:
            return state, "mastery_host", _mastery_retry_at(command)
        reason = state.value if state in (CommandState.EFFECT_UNKNOWN, CommandState.REJECTED) else None
        if state is CommandState.STALE and response is not None and _refusal_state(response) is CommandState.STALE:
            if command.plan.retry_limit == 0 and not _queue_full(response):
                return CommandState.REJECTED, "retry_limit", None
            return state, reason, time.time_ns() // 1000 + 5_000_000
        return state, reason, None

    async def ack(self, command_id: str) -> CommandResponse | None:
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            stored = await self._attempt(command)
            if stored is None or stored.completed_at is None:
                raise Conflict("Record the delivery result before acknowledging it")
            if not stored.attempt.reference or not stored.result:
                return None
            response, _ = codec._decode_type("command_response", stored.result, 0)
            if response["error"] or response["reply"]["dimensions"]["progress"] != Progress.TERMINAL:
                return None
            token = response["reply"]["dimensions"]["result_token"]
            return await self.transport.ack(stored.attempt.reference, token)

    async def resolve(self, command_id: str, expected_revision: int, action: ResolutionAction) -> str | None:
        async with self._lock:
            await self.require_owner()
            command = await self._command(command_id)
            if command.resolution is not None:
                expected = Resolution.REPLACED if action is ResolutionAction.TRY_AGAIN else Resolution.ACCEPTED_BY_PLAYER
                if command.resolution is not expected or command.revision != expected_revision + 1:
                    raise RevisionConflict("Delivery already has another resolution")
                return command.replacement_id
            if command.revision != expected_revision:
                raise RevisionConflict("Delivery changed; refresh Items before resolving it")
            if command.state not in (CommandState.EFFECT_UNKNOWN, CommandState.REJECTED):
                raise Conflict("Only blocked delivery can be resolved")
            stored = await self._attempt(command)
            response = await self._cancel(stored)
            replacement = None
            if action is ResolutionAction.TRY_AGAIN:
                replacement = self._replacement_plan(command)
            evidence = response.body if response is not None else b""
            await self.ledger.resolve(self.binding, ManualResolution(
                command_id, expected_revision, action, replacement, evidence))
            return replacement.command_id if replacement is not None else None

    def _replacement_plan(self, command):
        replacement_id = str(uuid4())
        realization = f"restart:retry:{replacement_id}" if command.plan.realization_key.startswith("restart:") else replacement_id
        replacement = replace(command.plan, command_id=replacement_id, supersedes_id=command.plan.command_id,
                              realization_key=realization, context_id=self.context.context_id)
        if command.plan.kind == "weapon_points":
            return replace(replacement, predecessor_id=None, payload_revision=2,
                           payload=codec.encode_variant(COMMAND_IDS["weapon_points"], 2, 1, {"amount": 3}))
        return replacement

    async def _cancel(self, stored: AttemptRow | None) -> CommandResponse | None:
        if stored is None or not stored.attempt.reference:
            return None
        try:
            response = await self.transport.query(stored.attempt.reference)
            if response.response["reply"]["dimensions"]["progress"] in (Progress.QUEUED, Progress.CLAIMED):
                response = await self.transport.cancel(stored.attempt.reference)
            if response.response["reply"]["dimensions"]["progress"] in (Progress.QUEUED, Progress.CLAIMED):
                raise Conflict("Delivery is still running; wait before resolving it")
            return response
        except IdentityMismatch:
            return None


def console_payload(command):
    """Translate the bounded console grammar to the Core's typed commands."""
    match = re.fullmatch(r"ai_ScriptCmdEnt ([A-Za-z0-9_-]+) activate", command)
    if match:
        return 1, {"entity": match[1]}
    match = re.fullmatch(r"ai_ScriptCmdEnt player1 givePlayerPerk ([A-Za-z0-9_/-]+)", command)
    if match:
        return 2, {"perk": match[1]}
    match = re.fullmatch(r"(g_damageScaleAllToAI|g_damageScaleAllToSlayer|g_infiniteAmmo) ([0-9]+(?:\.[0-9]+)?)", command)
    if match:
        variables = ("g_damageScaleAllToAI", "g_damageScaleAllToSlayer", "g_infiniteAmmo")
        variable = variables.index(match[1])
        if (variable == 2 and match[2] in ("0", "1")) or (variable != 2 and .01 <= float(match[2]) <= 100):
            return 8, {"variable": variable, "value": match[2]}
    raise ValueError("Unsupported runtime command")


def effect_identity(plan):
    return tuple(map(int, plan.effect_key.split(":")[:2]))


def _log_hook_result(slot, command, state, response):
    if not command.plan.required or not command.plan.effect_key.startswith(f"{MEAT_HOOK}:"):
        return
    result = response.result if response and response.result else {}
    logger.info("MEAT_HOOK_RESULT slot=%s receipt=%s command_id=%s outcome=%s mods_after=%#x",
                slot, command.plan.receipt_index, command.plan.command_id,
                result.get("outcome", state.value), result.get("mods_after", 0))


def _hook_authorization(plan):
    return plan.kind == "arsenal" and plan.effect_key.startswith(f"{MEAT_HOOK}:")


def _hook_authorization_key(context):
    return f"hook:{context.native_instance}:{context.save_binding_id}"


def _hook_authorized(context, rows):
    proof = _hook_authorization_key(context).encode()
    return any(row.state is CommandState.CONFIRMED and row.result == proof for row in rows)


def _hook_realization(context, retry):
    key = _hook_authorization_key(context)
    return f"{key}:retry:{retry}" if retry else key


def _hook_retry(context, rows):
    key = _hook_authorization_key(context)
    return sum(1 for row in rows
               if _hook_authorization(row.plan)
               and row.state in (CommandState.REJECTED, CommandState.EFFECT_UNKNOWN)
               and (row.plan.realization_key == key or row.plan.realization_key.startswith(key + ":retry:")))


def _hook_authorization_state(response):
    dimensions = response.response["reply"]["dimensions"]
    result = response.result or {}
    if (not response.response["error"] and dimensions["progress"] == Progress.TERMINAL
            and dimensions["execution"] == Execution.ENTERED and dimensions["retention"] == Retention.FULL
            and result.get("outcome") in (0, 1) and not result.get("native_exception")
            and result.get("flags", 0) & 2 and result.get("mods_after", 0) & MEAT_HOOK_MOD):
        return CommandState.CONFIRMED
    return classify(response)


def obligation(row, receipts, sources):
    if row.plan.ammo_operation_id is not None or not row.plan.required or _hook_authorization(row.plan):
        return None
    item_id, stage = effect_identity(row.plan)
    key = f"ap:{row.plan.receipt_index}" if row.plan.receipt_index is not None else sources[row.plan.local_source_id].source_key
    return InventoryObligation(item_id, stage, row.state, row.resolution, key)


def restore_confirmed(commands, rows):
    by_id = {row.plan.command_id: row for row in rows}
    children = {row.plan.supersedes_id: row for row in rows if row.plan.supersedes_id is not None}
    restored = []
    for command in commands:
        previous = by_id.get(command.command_id)
        if previous is not None and command.replay is ReplayPolicy.IDEMPOTENT and not command.realization_key.startswith("restart:"):
            previous = _latest(previous, children)
            if previous.state is CommandState.CONFIRMED:
                identity = str(uuid5(NAMESPACE_URL, f"{previous.plan.command_id}:{previous.revision}:missing"))
                command = replace(command, command_id=identity, realization_key=identity, supersedes_id=previous.plan.command_id)
        restored.append(command)
    return tuple(restored)


class DeliveryPlans:
    def __init__(self, room, context, ownership, definitions, epoch, observation):
        self.room, self.context, self.ownership, self.definitions = room, context, ownership, definitions
        self.epoch = epoch
        self.observation = observation
        self.commands = []
        self.sources = {}
        self.by_item = {}
        self.pending_sources = {}
        self.restart_key = None
        for acquisition in ownership.acquisitions:
            self.by_item.setdefault(acquisition.item_id, []).append(acquisition.source_key)
        self.ammo_receipts = tuple(int(key[3:]) for key in self.by_item.get(7770092, ()) if key.startswith("ap:"))

    def _source(self, item_id, stage, source_key=None):
        candidates = self.by_item.get(item_id, ())
        key = source_key or (candidates[min(stage, len(candidates) - 1)] if candidates else f"derived:{item_id}")
        if key.startswith("ap:"):
            return int(key[3:]), None
        identity = str(uuid5(NAMESPACE_URL, f"{self.room}:{key}"))
        kind = SourceKind.DERIVED_FACT if key.startswith("derived:") else SourceKind.STARTING_GRANT
        self.sources[identity] = EffectSource(identity, kind, key, str(item_id).encode("ascii"))
        return None, identity

    @contextmanager
    def encoding(self, item_id, stage, source_key=None):
        try:
            yield
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            source = self._source(item_id, stage, source_key)
            self.pending_sources[source] = item_id
            logger.warning("DELIVERY_ENCODING_DEFERRED item=%s stage=%s source=%s reason=%s", item_id, stage, source, error)

    def add(self, item_id, stage, ordinal, kind, tag, payload, *, source_key=None, acquisition=False, realization=None):
        receipt, local = self._source(item_id, stage, source_key)
        effect = f"{item_id}:{stage}:{kind}:{tag}:{json.dumps(payload, sort_keys=True)}"
        if realization is None:
            realization = "acquisition" if acquisition else (
                f"{self.epoch}:{self.context.native_instance}:{self.context.save_binding_id}:"
                f"{self.context.save_id}:{self.context.load_id}:{self.context.map_name}"
            )
        identity = str(uuid5(NAMESPACE_URL, f"{self.room}:{receipt}:{local}:{effect}:{realization}"))
        command_type = COMMAND_IDS[kind]
        revision = min(codec.COMMANDS[command_type]["payload_revisions"])
        self.commands.append(CommandPlan(identity, receipt, None, effect, realization, ordinal, None, None,
                                          kind, revision, codec.encode_variant(command_type, revision, tag, payload),
                                          self.context.context_id, ReplayPolicy.ADDITIVE if acquisition else ReplayPolicy.IDEMPOTENT,
                                          True, 1, local))

    def console(self, item_id, stage, ordinal, command, **options):
        tag, payload = console_payload(command)
        self.add(item_id, stage, ordinal, "command", tag, payload, **options)

    def persistent(self, command, ordinal):
        item_id, stage = command.item_id, command.stage
        if item_id in NORMAL_RUNES:
            self.add(item_id, stage, 0, "runes", 1, {"normal_runes": 1 << NORMAL_RUNES.index(item_id)})
        elif item_id in SUPPORT_RUNE_IDS:
            self.add(item_id, stage, 0, "runes", 2, {"support_runes": 1 << sorted(SUPPORT_RUNE_IDS).index(item_id)})
        elif self.restart_key and item_id == self.restart_key[0]:
            self.console(item_id, stage, ordinal, command.command, realization=self.restart_key[1])
        elif item_id == MEAT_HOOK:
            self.console(item_id, stage, ordinal, self.definitions[item_id])
        elif item_id in (7770901, 7770902):
            self.special(item_id, stage)
        else:
            self.console(item_id, stage, ordinal, command.command)

    def special(self, item_id, stage):
        hammer_only = item_id == 7770902
        hammer = int(hammer_only or stage >= 2)
        tier = 2 if stage >= (2 if hammer_only else 3) else hammer
        self.add(item_id, stage, 0, "special", 1, {"crucible": int(not hammer_only), "hammer": hammer, "hammer_tier": tier})

    def compile(self, plan, *, selected=None, hook_authorized=False, hook_retry=0):
        if plan.reconciliation is not None:
            for ordinal, command in enumerate(plan.reconciliation.commands):
                with self.encoding(command.item_id, command.stage):
                    self.persistent(command, ordinal)
        self._compile_native_effects(plan.native_effects)
        for acquisition in plan.acquisitions:
            with self.encoding(acquisition.item_id, 0, acquisition.source_key):
                if acquisition.item_id == 7770903:
                    self.add(acquisition.item_id, 0, 0, "weapon_points", 1, {"amount": 3},
                             source_key=acquisition.source_key, acquisition=True)
                for command in acquisition.commands:
                    self.console(acquisition.item_id, command.index, command.index, command.command,
                                 source_key=acquisition.source_key, acquisition=True)
        with self.encoding(MEAT_HOOK, 0):
            self._plan_meat_hook(selected, hook_authorized, hook_retry)
        self._dependencies(plan.dependencies)
        self.commands = list({c.command_id: c for c in self.commands
                              if (c.receipt_index, c.local_source_id) not in self.pending_sources}.values())
        return tuple(self.commands), tuple(s for s in self.sources.values() if (None, s.source_id) not in self.pending_sources)

    def _compile_native_effects(self, effects):
        for effect in effects:
            with self.encoding(effect.item_id, effect.stage):
                if effect.kind is NativeEffectKind.MASTERY:
                    self.add(effect.item_id, effect.stage, 0, "arsenal", 4, {"masteries": effect.mask})
                else:
                    compiled = compile_item_delivery_plan(effect.item_id, self.definitions, stage=effect.stage)
                    for command in compiled.commands:
                        self.console(effect.item_id, effect.stage, command.index, command.command)

    def _plan_meat_hook(self, selected, authorized, retry=0):
        if MEAT_HOOK not in self.by_item or (selected is not None and MEAT_HOOK not in selected):
            return
        grant = any(c.required and c.kind == "command" and effect_identity(c)[0] == MEAT_HOOK for c in self.commands)
        authorize = (self.observation.is_owned(SUPER_SHOTGUN) and not authorized
                     and retry <= HOOK_AUTHORIZATION_RETRIES)
        receipt, _ = self._source(MEAT_HOOK, 0)
        if authorize:
            self.add(MEAT_HOOK, 0, 1, "arsenal", 1, {"mods": MEAT_HOOK_MOD},
                     realization=_hook_realization(self.context, retry))
        logger.info("MEAT_HOOK_PLAN slot=%s receipt=%s ssg_state=%s perk_state=%s grant_planned=%s authorize_planned=%s retry=%s",
                    self.room.slot, receipt, self.observation.get_state(SUPER_SHOTGUN),
                    self.observation.get_state(MEAT_HOOK), grant, authorize, retry)

    def _dependencies(self, dependencies):
        by_effect = {effect_identity(c): c.command_id for c in self.commands if c.required}
        self._defer_dependents(dependencies, by_effect)
        commands = []
        for command in self.commands:
            item_id, stage = effect_identity(command)
            dependency = next((d for d in dependencies if command.required and (d.item_id, d.stage) == (item_id, stage)), None)
            if dependency is not None:
                predecessor = by_effect.get((dependency.prerequisite_item_id, dependency.prerequisite_stage))
                command = replace(command, predecessor_id=predecessor)
            commands.append(command)
        self.commands = commands

    def _defer_dependents(self, dependencies, by_effect):
        while True:
            previous = len(self.pending_sources)
            for dependency in dependencies:
                parent = dependency.prerequisite_item_id, dependency.prerequisite_stage
                if (self._source(*parent) in self.pending_sources
                        or (parent not in by_effect and not self.observation.confirms_repair(*parent))):
                    self.pending_sources[self._source(dependency.item_id, dependency.stage)] = dependency.item_id
            if len(self.pending_sources) == previous:
                break

    def with_deferred_sources(self, plan):
        if not self.pending_sources:
            return plan
        return replace(
            plan,
            unresolved_item_ids=tuple(sorted(set(plan.unresolved_item_ids).union(self.pending_sources.values()))),
            acquisitions=tuple(a for a in plan.acquisitions
                               if self._source(a.item_id, 0, a.source_key) not in self.pending_sources),
        )


async def owner_room_exists(config, seed, team, slot, generation):
    path = Path(config.get("delivery_ledger_file") or Path(config["client_state_file"]).with_name("delivery.sqlite3")).resolve()
    if not path.is_file():
        if config.get("delivery_ledger_expected") or path.with_suffix(".expected").exists():
            raise StorageError(text("launcher.items", "missing"))
        return False
    ledger = await Ledger.open(path, read_only=True)
    try:
        room = await ledger.room(RoomKey(seed, team, slot, generation))
        if room is None:
            return False
        if room.authority is not Authority.LEDGER:
            raise Conflict("Room requires ledger delivery")
        return True
    finally:
        await ledger.close()


class RoomDelivery:
    def __init__(self, bridge, config, definitions, policies, emit, *, publish_balance=None):
        self.bridge, self.config, self.definitions, self.policies, self.emit = bridge, config, definitions, policies, emit
        self.publish_balance = publish_balance
        self._session = bridge.session_state
        self.ledger = None
        self.coordinator = None
        self.transport = None
        self.ammo = None
        self.game_lock = None
        self.key = RoomKey(bridge.room_seed_name, bridge.team, bridge.slot,
                           bridge._connected_slot_data["native_generation_fingerprint"])
        self.path = Path(config.get("delivery_ledger_file") or Path(config["client_state_file"]).with_name("delivery.sqlite3")).resolve()
        self.lock = asyncio.Lock()
        self._ingest_lock = asyncio.Lock()
        self.can_spend = False
        self.closed = False
        self.planned_ids = ()
        self.balance = {"available": 0, "consumed": 0, "authoritative": False}
        self._acked = {}
        self._published_status = {}
        self._ammo_refill_traces = {}

    async def _open(self):
        if self.ledger is not None:
            return
        expected = self.path.with_suffix(".expected")
        if self.path.is_file():
            self.ledger = await Ledger.open(self.path)
        elif expected.exists() or self.config.get("delivery_ledger_expected") or self.bridge.session_state.get("delivery_ledger_expected"):
            raise StorageError(text("launcher.items", "missing"))
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.ledger = await Ledger.create(self.path)
        completed = False
        try:
            if not expected.exists():
                with expected.open("xb") as stream:
                    stream.write(b"delivery ledger\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            await self._bind()
            completed = True
        finally:
            if not completed:
                await self.ledger.close()
                self.ledger = None

    async def _bind(self):
        room = await self.ledger.room(self.key)
        self.binding = await self.ledger.bind(self.key, str(uuid4()), compatibility_revision=1, authority=Authority.LEDGER,
                                               expected_revision=None if room is None else room.revision)
        self.bridge.session_state["delivery_ledger_expected"] = True
        self.bridge.persist_session_state()

    async def _ingest_existing_owner(self):
        if self.coordinator is None:
            if not self.path.is_file():
                if self.path.with_suffix(".expected").exists() or self.config.get("delivery_ledger_expected") or self.bridge.session_state.get("delivery_ledger_expected"):
                    raise StorageError(text("launcher.items", "missing"))
                return
            await self._open()
            self.coordinator = DeliveryCoordinator(self.ledger, self.binding, transport=self.transport,
                                                   mode=DeliveryMode.OWNER, is_current=self.current)
        await self.ingest()

    def _blocked(self, gate):
        if getattr(self, "_blocked_gate", None) != gate:
            from doom_eap.runtime.bridge_config import logger
            self._blocked_gate = gate
            logger.info("[Delivery] READY_BLOCKED gate=%s", gate)
        return False

    async def _ready_gate(self):
        bridge = self.bridge
        if self.closed:
            return "closed"
        if not bridge.delivery_actions_ready():
            return "delivery_actions"
        if not await bridge.saves.checkpoint_recovery_ready():
            return "checkpoint_recovery"
        return None

    async def _connect_game(self, link, identity):
        if self.transport is None or self.transport.scope != identity or not self.transport.current():
            await self._transport(link, identity)
        else:
            await self.transport.connect()

    async def ready(self, evidence):
        gate = await self._ready_gate()
        if gate:
            return self._blocked(gate)
        bridge = self.bridge
        try:
            link = await bridge.items._native_game_link_async()
        except (RuntimeError, OSError, ValueError) as error:
            return self._blocked(f"native_link: {error}")
        scope, reason = await bridge.items.delivery_scope(evidence, link)
        if reason:
            return self._blocked(reason)
        expected_binding = link.save_admission["save_binding"]
        identity = dict(pid=link.pid, process_created=int(scope[3]), instance_id=list(UUID(scope[4]).bytes), generation=scope[6])
        await self._connect_game(link, identity)
        admission = await self.transport.observe(12, b"0" * 64, bytes(16))
        if self.transport.scope != identity:
            return self._blocked("transport_generation_changed")
        if admission is None:
            return self._blocked("admission_missing")
        if not any(admission["save_binding"]):
            return self._blocked("save_binding_zero")
        if bytes(admission["save_binding"]).hex() != expected_binding:
            return self._blocked("save_binding_changed")
        self._blocked_gate = None
        self.restart_visit = self._verified_restart(link, scope)
        await self._open()
        await self._context(link, scope, identity, admission)
        return True

    def _verified_restart(self, link, scope):
        activity = getattr(self.bridge, "_delivery_restart", None)
        if not activity or activity[0] != (link._process_identity, link.namespace):
            return None
        event = activity[1]
        if (event["status"], event["generation"], event["map"]) != (2, scope[6], scope[-1]) or event["sequence"] <= 0:
            return None
        stage = ACCESS_IDS.get(event["stage_id"])
        if STAGES.get(stage, {}).get("map") != scope[-1]:
            return None
        item = next((item for item, key in GATE_KEY_TO_MAP.items() if key == stage), None)
        token = f"restart:{scope[4]}:{event['stage_id']}:{event['sequence']}"
        return (item, token) if item else None

    async def _context(self, link, scope, identity, admission):
        epoch = await self.ledger.save_epoch(self.key)
        if epoch is not None and epoch.state is SaveEpochState.PREPARED:
            raise Conflict("New save preparation was interrupted; restore or finish the archived restart")
        save_id = f"{epoch.epoch_id if epoch else 'initial'}:{scope[1]}"
        candidate = Context(str(uuid4()), self.binding, link.pid, scope[3], str(UUID(bytes=bytes(identity["instance_id"]))),
                            self.bridge.runtime_lifecycle.snapshot.campaign, scope[-1], save_id, str(scope[6]), scope[6],
                            str(UUID(bytes=bytes(admission["save_binding"]))))
        if self.coordinator is None or not self.coordinator._same_context(candidate):
            await self.ledger.context(self.binding, candidate, ())
            self.coordinator = DeliveryCoordinator(self.ledger, self.binding, candidate, self.transport, mode=DeliveryMode.OWNER)
            self._access_diagnostics = set()
            self.can_spend = False
            self.balance = {**self.balance, "authoritative": False}
            self.coordinator.is_current = self.current
            self.bridge.delivery_coordinator = self.coordinator
            self.coordinator.ammo_refill_traces = self._ammo_refill_traces
            self.ammo = LedgerAmmoRefill(self.coordinator, self.storage, self.bridge.state_key)
            self.coordinator.accounting = self.ammo
        elif self.coordinator.transport is not self.transport:
            self.coordinator.transport = self.transport
            self.ammo = LedgerAmmoRefill(self.coordinator, self.storage, self.bridge.state_key)
            self.coordinator.accounting = self.ammo

    def current(self):
        return (not self.closed and self.bridge.session_state is self._session and self.bridge.room_seed_name == self.key.seed
                and (self.bridge.team, self.bridge.slot) == (self.key.team, self.key.slot)
                and self.bridge._connected_slot_data["native_generation_fingerprint"] == self.key.generation_fp)

    async def _transport(self, link, identity):
        if self.transport is not None:
            await self.transport.close()
        if self.game_lock is None:
            self.game_lock = _writer_lock(Path(self.bridge.base_directory) / "delivery-game")
        transport = NativeTransport(identity, game=link._process_identity)
        completed = False
        try:
            await transport.connect()
            if not all(transport.supports(command) for command in REQUIRED_COMMANDS):
                raise Conflict("Core does not support ledger delivery")
            completed = True
        finally:
            if not completed:
                await transport.close()
                self.transport = None
        self.transport = transport
        self._acked.clear()
        self.storage = AmmoStorage(self.bridge.send_msgs)

    async def ingest(self):
        async with self._ingest_lock:
            if self.current():
                await self._ingest_history()

    async def ingest_packet(self):
        if self.coordinator is None:
            return
        try:
            await self.ingest()
        except (LedgerError, OSError) as error:
            from doom_eap.runtime.bridge_config import logger
            logger.warning("Receipt ingestion pending: %s", error)

    async def _continue_history(self):
        # a restored server can list the same items in another order or miss the latest ones
        from doom_eap.runtime.inventory import continue_receipt_history

        received = self.bridge.items_received
        recorded = []
        while page := await self.ledger.receipts(self.key, len(recorded), 256):
            recorded.extend(page)
        if not self.current() or self.bridge.items_received is not received:
            raise StaleBinding("Received items changed while the saved history was read")
        history = continue_receipt_history(recorded, received)
        self.bridge.receipt_history_extended = len(history) != len(received)
        self.bridge.items_received = history

    async def _ingest_history(self):
        room = await self.ledger.room(self.key)
        start = room.receipt_boundary
        # each full list from the server is a new list object
        if self.bridge.items_received and self.bridge.items_received is not getattr(self, "checked_history", None):
            await self._continue_history()
            start = 0
        history = self.bridge.items_received
        for offset in range(start, len(history), 256):
            receipts = tuple(NetworkReceipt(item.item, item.location, item.player, item.flags) for item in history[offset:offset + 256])
            await self.coordinator.ingest(offset, receipts)
            await asyncio.sleep(0)
        self.checked_history = history
        boundary = (await self.ledger.room(self.key)).receipt_boundary
        if not self.current() or self.bridge.items_received is not history:
            return
        self.bridge.receipt_session.restore_boundary(boundary)
        self._project_receipt_history(boundary)
        if boundary != room.receipt_boundary:
            self.emit("items_ingested", room=asdict(self.key), boundary=boundary)

    def _project_receipt_history(self, boundary):
        """Keep the saved receipt history at the boundary the ledger just ingested."""
        from doom_eap.runtime.inventory import observe_received_items, processed_receipt_counts, project_receipt_history
        bridge = self.bridge
        observation = observe_received_items(bridge.items_received, boundary, processed_receipt_counts(bridge.session_state))
        if project_receipt_history(bridge.session_state, bridge.items_received, boundary, observation):
            bridge.persist_session_state()

    async def _rows(self, states=tuple(CommandState), *, unresolved_only=False):
        rows, after = [], None
        while True:
            page = await self.ledger.commands(self.key, states, after, 256, unresolved_only=unresolved_only)
            rows.extend(page)
            if len(page) < 256:
                return rows
            after = page[-1].plan.command_id
            await asyncio.sleep(0)

    async def _ownership(self, epoch):
        receipts, offset = [], 0
        while page := await self.ledger.receipts(self.key, offset, 256):
            receipts.extend(page)
            offset += len(page)
        live = frozenset(index for index in range(len(receipts)) if self.bridge.receipt_session.packet_is_live_tail(index))
        ownership = ownership_from_ledger(receipts, self.bridge.receipt_session.resolved_starting_ownership, live_receipt_indices=live)
        effective = self.bridge.items.effective_delivery_ownership(receipts)
        ownership = replace(ownership, reconciliation_item_ids=tuple(i for i in effective.reconciliation_item_ids
                                                                     if i in self.definitions and not self._gate_completed(i)),
                            blood_punch_upgrades=effective.blood_punch_upgrades,
                            acquisitions=tuple(a for a in ownership.acquisitions if a.item_id in self.definitions))
        return receipts, ownership

    def _gate_completed(self, item):
        if item not in GATE_KEY_TO_MAP:
            return False
        from doom_eap.runtime.bridge_config import SLAYER_GATE_COMPLETIONS
        title = STAGES[GATE_KEY_TO_MAP[item]]["name"]
        # the server can check a gate the player still has to beat
        return SLAYER_GATE_COMPLETIONS.get(title) in self.bridge.session_state.get("physical_slayer_gates", ())

    async def _snapshot(self, context, evidence):
        scope = self.coordinator._evidence_scope(self.coordinator.context, self.namespace)
        return await observe_delivery(self.transport, scope, context, self.key.seed, evidence.epoch)

    async def local_command(self, key, command, evidence=None, *, lease=None, receipt_index=None, expected_map=None, expected_generation=None):
        """Persist a scoped runtime effect before sending; dispatch stays unverified."""
        tag, payload = console_payload(command)
        async with self.lock:
            if not await self.ready(_gameplay_evidence(evidence)):
                return False
            if lease is not None and lease != self.bridge.runtime_lifecycle.map_epochs.published_materialization_lease:
                return False
            context = self.coordinator.context
            if (expected_map not in (None, context.map_name)
                    or expected_generation not in (None, (context.native_instance, context.native_generation))):
                return False
            plan, sources = self._runtime_plan(key, command, tag, payload, context, receipt_index)
            command_id = plan.command_id
            row = await self.ledger.command(self.key, command_id)
            if row is None:
                await self.coordinator.plan((plan,), sources=sources)
                row = await self.ledger.command(self.key, command_id)
            if row.state in (CommandState.PLANNED, CommandState.QUEUED):
                await self._execute_command(row)
            elif row.state is CommandState.DISPATCHED:
                await self._finalize(row)
            row = await self.ledger.command(self.key, command_id)
            return row.state not in (CommandState.REJECTED, CommandState.STALE)

    def _runtime_plan(self, key, command, tag, payload, context, receipt_index):
        source_id = str(uuid5(NAMESPACE_URL, f"{self.key}:runtime:{key}"))
        source = EffectSource(source_id, SourceKind.BOOTSTRAP if key.startswith("bootstrap-") else SourceKind.DERIVED_FACT,
                              f"runtime:{key}", command.encode("utf-8"))
        realization = (f"{context.native_instance}:{context.save_binding_id}:{context.save_id}:{context.load_id}:{context.map_name}"
                       if receipt_index is None else "acquisition")
        command_id = str(uuid5(NAMESPACE_URL, f"{source_id}:{realization}"))
        item_id = self.bridge.items_received[receipt_index].item if receipt_index is not None else 0
        plan = CommandPlan(command_id, receipt_index, None, f"{item_id}:0:runtime:{key}", realization, 0, None, None,
                           "command", 1, codec.encode_variant(46, 1, tag, payload), context.context_id,
                           ReplayPolicy.ADDITIVE, receipt_index is not None, 1, source_id if receipt_index is None else None)
        return plan, (source,) if receipt_index is None else ()

    @property
    def namespace(self):
        from doom_eap.runtime.inventory import namespace_id
        return namespace_id(self.key.seed, self.key.team, self.key.slot, self.key.generation_fp).encode("ascii")

    async def reconcile(self, evidence, *, selected=None):
        async with self.lock:
            await self._ingest_existing_owner()
            evidence = _gameplay_evidence(evidence)
            if not await self.ready(evidence):
                return None, 'Return to DOOM and unpause within 30 seconds. Inventory resync is waiting for safe gameplay.'
            await self.ingest()
            context = self.bridge.items._refresh_runtime_context(self.bridge._connected_slot_data, evidence)
            snapshot = await self._snapshot(context, evidence)
            if snapshot is None:
                return None, 'Repair dispatched; context changed before ownership could be observed'
            await self._recover(snapshot)
            plan = await self._plan_and_execute(context, snapshot, evidence, selected)
            if selected is None:
                await self._balance()
            await self._publish_local_obligation()
            if selected is not None and (plan.unresolved_item_ids or await self._has_unconfirmed_repairs(selected)):
                return plan.reconciliation, 'Repair dispatched; native ownership has not been confirmed. Consumables were preserved.'
        if selected is None:
            await self._temporaries(plan)
        return plan.reconciliation, None

    async def _temporaries(self, plan):
        for acquisition in plan.acquisitions:
            if acquisition.transient:
                await self.bridge.transient_effect_manager.apply_receipt(
                    acquisition.item_id, self.bridge.items._observe_transient_runtime(), receipt_index=int(acquisition.source_key[3:]))

    async def _has_unconfirmed_repairs(self, selected):
        for row in await self._rows((*ACTIVE, CommandState.DEFERRED, CommandState.REJECTED), unresolved_only=True):
            if row.plan.required and row.plan.ammo_operation_id is None and effect_identity(row.plan)[0] in selected:
                self.planned_ids = tuple(dict.fromkeys((*self.planned_ids, row.plan.command_id)))
                return True
        return False

    def _emit_status(self, kind, **status):
        if self._published_status.get(kind) != status:
            self.emit(kind, **status)
            self._published_status[kind] = status

    async def _publish_local_obligation(self):
        if await self._publish_ammo_recovery():
            return
        rows = await self._rows((CommandState.EFFECT_UNKNOWN, CommandState.REJECTED), unresolved_only=True)
        row = next((r for r in rows if r.plan.required and r.plan.receipt_index is None), None)
        self._emit_status("delivery_local_status", room=asdict(self.key),
                  command_id=row.plan.command_id if row else None,
                  expected_revision=row.revision if row else None,
                  item_id=(7770024 if row.plan.ammo_operation_id else effect_identity(row.plan)[0]) if row else None)

    async def _publish_ammo_recovery(self):
        operations = await self.ledger.ammo_operations(self.key, (AmmoState.UNKNOWN,), None, 1)
        operation = next((row for row in operations if row.operation.writer_id == self.ledger.profile_id), None)
        if operation is not None:
            self._emit_status("delivery_local_status", room=asdict(self.key), item_id=7770024,
                      command_id="ammo-operation:" + operation.operation.operation_id, expected_revision=operation.revision)
            return True
        return False

    async def _plan_and_execute(self, context, snapshot, evidence, selected):
        epoch = await self.ledger.save_epoch(self.key)
        receipts, ownership = await self._ownership(epoch)
        sources = await self._sources()
        rows = await self._rows()
        replacements = await self._missing_after_core_loss(rows, snapshot.readback.observation)
        planning_rows = _planning_rows(rows, replacements)
        restart = self._restart_key(snapshot.readback.observation)
        obligations = await self._planning_obligations(epoch, planning_rows, receipts, sources, restart)
        scope = MaterializationScope(self.key.seed, self.key.team, self.key.slot, self.bridge.state_key,
                                     self.bridge.runtime_lifecycle.map_epochs.published_materialization_lease, evidence.epoch, "delivery", self.bridge.state_key)
        comparison = _epoch_ownership(ownership, epoch, self.policies)
        plan = self.coordinator.compare(comparison, definitions=self.definitions, policies=self.policies,
            observation=snapshot.readback.observation, context=context, scope=scope, obligations=obligations,
            special_mode=self.bridge._connected_slot_data["runtime"].get("special_weapon"),
            selected_item_ids=selected)
        compiler = DeliveryPlans(self.key, self.coordinator.context, ownership, self.definitions, epoch.epoch_id if epoch else "initial",
                                 snapshot.readback.observation)
        compiler.restart_key = restart
        await self._compile_and_execute(plan, compiler, receipts, rows, replacements, snapshot, selected)
        after = await self._snapshot(context, evidence)
        if after is not None:
            await self._recover(after)
            await self._deliver_ready_masteries(snapshot.readback.observation, after, compiler.pending_sources)
            eligible = {i: r for i, r in enumerate(receipts) if (i, None) not in compiler.pending_sources}
            await self._satisfied(eligible, after.readback.observation, compiler)
        return compiler.with_deferred_sources(plan)

    async def _deliver_ready_masteries(self, before, after, pending_sources):
        observation = after.readback.observation
        ready = {item for item, mod in MASTERY_BASE_MODS.items()
                 if observation.is_owned(mod) and not before.is_owned(mod)}
        if ready:
            await self._execute(after, {}, (), pending_sources, mastery_items=ready)

    async def _planning_obligations(self, epoch, rows, receipts, sources, restart):
        contexts, obligations = {}, []
        for row in rows:
            value = obligation(row, receipts, sources)
            if value is None or (restart and value.item_id == restart[0] and value.state in TERMINAL):
                continue
            if await self._obligation_applies(epoch, row, value, contexts):
                obligations.append(value)
        return tuple(obligations)

    async def _obligation_applies(self, epoch, row, value, contexts):
        visit_only = (value.item_id in GATE_KEY_TO_MAP and value.state in TERMINAL
                      and not (self.restart_visit and value.item_id == self.restart_visit[0]))
        projected_mastery = value.item_id in MASTERY_BASE_MODS and value.state is CommandState.CONFIRMED
        if epoch is None and not (visit_only or projected_mastery):
            return True
        context_id = row.plan.context_id
        if context_id not in contexts:
            contexts[context_id] = await self.ledger.saved_context(self.key, context_id)
        if visit_only:
            return self.coordinator._same_context(contexts[context_id])
        return _obligation_in_epoch(row, contexts[context_id], self.coordinator.context, epoch, projected_mastery)

    async def _compile_and_execute(self, plan, compiler, receipts, rows, replacements, snapshot, selected):
        hook_authorized = _hook_authorized(compiler.context, rows)
        if selected is None:
            self._notifications(compiler, receipts)
        commands, local_sources = compiler.compile(plan, selected=selected, hook_authorized=hook_authorized,
                                                   hook_retry=_hook_retry(compiler.context, rows))
        commands = restore_confirmed(commands, rows)
        commands = _link_restoration(commands, _undelivered_gate_keys(rows) | replacements)
        commands = await self._unpaid_capacity(commands)
        self.planned_ids = tuple(c.command_id for c in commands)
        batteries = await self._store_plan(commands, local_sources)
        if compiler.restart_key and any(c.realization_key == compiler.restart_key[1] for c in commands):
            self._consume_restart(compiler.restart_key)
        excess_ammo = {(index, None) for index in compiler.ammo_receipts[MAX_CAPACITY_TIER:]}
        await self._execute(snapshot, batteries, local_sources, compiler.pending_sources.keys() | excess_ammo)

    def _restart_key(self, observation):
        restart = self.restart_visit
        if restart and restart[1] != self.bridge.session_state.get("gate_key_restart") and observation.progression_ready():
            quantity = observation.progression.slayer_key_quantity
            if quantity == 0:
                return restart
            if quantity is not None and quantity > 0:
                self._consume_restart(restart)
        return None

    def _consume_restart(self, restart):
        self.bridge.session_state["gate_key_restart"] = restart[1]
        self.bridge.persist_session_state()

    def _notifications(self, compiler, receipts):
        excess_ammo = set(compiler.ammo_receipts[MAX_CAPACITY_TIER:])
        for index, receipt in enumerate(receipts):
            if index in excess_ammo or receipt.item not in self.definitions:
                continue
            with compiler.encoding(receipt.item, 0, f"ap:{index}"):
                for ordinal, command in enumerate(self.bridge.items.delivery_notification_commands(receipt.item, index)):
                    compiler.console(receipt.item, 0, ordinal, command, source_key=f"ap:{index}", acquisition=True)
                    compiler.commands[-1] = replace(compiler.commands[-1], required=False)

    async def _unpaid_capacity(self, commands):
        unpaid = []
        for command in commands:
            if not _ammo_capacity_rpc(command) or await self.ledger.capacity_grant_available(self.key, command):
                unpaid.append(command)
        return unpaid

    async def _missing_after_core_loss(self, rows, observation):
        contexts, replacements = {}, {}
        superseded = {row.plan.supersedes_id for row in rows if row.plan.supersedes_id}
        for row in rows:
            if not _core_loss_candidate(row, superseded):
                continue
            context_id = row.plan.context_id
            if context_id not in contexts:
                contexts[context_id] = await self.ledger.saved_context(self.key, context_id)
            if contexts[context_id].native_instance == self.coordinator.context.native_instance:
                continue
            if (_ammo_capacity_rpc(row.plan) or _hook_authorization(row.plan)
                    or _persistent_missing(observation, *effect_identity(row.plan))):
                replacements[row.plan.command_id] = row.plan.effect_key
        return replacements

    async def _store_plan(self, commands, local_sources):
        batteries = {}
        for start in range(0, len(commands), 256):
            missing = [c for c in commands[start:start + 256] if await self.ledger.command(self.key, c.command_id) is None]
            regular = []
            for command in missing:
                item_id, _ = effect_identity(command)
                if command.required and item_id in (7770016, 7770142):
                    batteries[command.command_id] = command
                else:
                    regular.append(command)
            await self.coordinator.plan(tuple(regular), sources=local_sources)
            await asyncio.sleep(0)
        return batteries

    async def _sources(self):
        sources, after = {}, None
        while page := await self.ledger.sources(self.key, after, 256):
            sources.update({source.source_id: source for source in page})
            after = page[-1].source_id
        return sources

    async def _satisfied(self, receipts, observation, compiler):
        hook_authorized = observation.is_owned(MEAT_HOOK) and _hook_authorized(
            compiler.context, await self._rows((CommandState.CONFIRMED,)))
        indices = [i for i, receipt in receipts.items() if self._receipt_owned(receipt.item, observation, hook_authorized)]
        await self._satisfy_indices(indices, b"inventory_snapshot")
        await self._satisfy_excess_ammo(receipts, compiler.ammo_receipts)
        await self._satisfy_access(receipts)

    async def _satisfy_excess_ammo(self, receipts, ammo_receipts):
        excess = [index for index in ammo_receipts[MAX_CAPACITY_TIER:] if index in receipts]
        if not excess:
            return
        for index in ammo_receipts[:MAX_CAPACITY_TIER]:
            page = await self.ledger.items(self.key, index - 1, 1, before_index=index + 1)
            if not page.rows or page.rows[0].status != ItemStatus.DELIVERED:
                return
        await self._satisfy_indices(excess, b"ammo_capacity_cap")

    async def _satisfy_access(self, receipts):
        access = [(i, ACCESS_IDS[r.item]) for i, r in receipts.items() if r.item in ACCESS_IDS]
        if access:
            rows = self.bridge.saves.campaign_projection()["rows"]
            unlocked = {row["stage"] for row in rows if row["unlocked"]}
            await self._satisfy_indices([i for i, stage in access if stage in unlocked], b"campaign_projection")
            await self._observe_access_destination({stage for _, stage in access} & unlocked)

    async def _observe_access_destination(self, stages):
        context = self.coordinator.context
        if not self.transport or not self.transport.supports(COMMAND_IDS["mission_access"]):
            return
        for stage in stages - self._access_diagnostics:
            if STAGES[stage]["map"] != context.map_name:
                continue
            stage_id = STAGES[stage]["access_id"]
            try:
                result = await self.transport.observe(COMMAND_IDS["mission_access"], self.namespace,
                                                      UUID(context.save_binding_id).bytes, stage_id=stage_id)
                if result is not None:
                    observation = mission_access_observation(result)
                    expected = MissionAccess(observation.revision, stage_id, context.map_name)
                    verified = (observation.destination_scope == self.coordinator._evidence_scope(context, self.namespace)
                                and effect_confirmed(EffectExpectation(b"", observation.menu_scope, expected), observation))
                    logger.info("CAMPAIGN_ACCESS_DESTINATION stage=%s verified=%s", stage_id, verified)
            except (TransportError, TimeoutError, OSError, ValueError) as error:
                logger.debug("CAMPAIGN_ACCESS_DESTINATION stage=%s unavailable=%s", stage_id, error)
            self._access_diagnostics.add(stage)

    def _receipt_owned(self, item, observation, hook_authorized):
        if item == 7770092 or item in ACCESS_IDS or item not in self.definitions:
            return False
        if item == MEAT_HOOK:
            return hook_authorized
        return classify_item_definition(self.definitions[item]) == "no_op" or observation.is_owned(item)

    async def _satisfy_indices(self, indices, evidence):
        for start in range(0, len(indices), 256):
            await self.coordinator.satisfy(tuple(indices[start:start + 256]), evidence)

    async def _recover(self, snapshot):
        rows = await self._rows()
        superseded = {row.plan.supersedes_id for row in rows if row.plan.supersedes_id}
        for row in rows:
            if row.plan.command_id in superseded and (_mastery_mask(row.plan) or _ammo_capacity_rpc(row.plan)):
                continue
            await self._recover_row(row, snapshot)

    async def _recover_row(self, row, snapshot):
        if row.state in (CommandState.CONFIRMED, CommandState.REJECTED) or row.resolution is not None:
            await self._ack(row)
        elif row.state is CommandState.STALE:
            await self.coordinator.recover(row.plan.command_id)
            await self._ack(row)
        elif _legacy_points(row):
            await self._recover_legacy_points(row)
        elif row.state in (*ACTIVE, CommandState.DEFERRED):
            await self._recover_active(row, snapshot)

    async def _recover_active(self, row, snapshot):
        if not row.attempt_count:
            row = await self._mastery_mod_status(row, snapshot.readback.observation)
            if row.reason == MASTERY_MOD_MISSING:
                return
        if row.state is CommandState.EFFECT_UNKNOWN and not row.plan.required and row.plan.kind == "command":
            await self._ack(row)
        elif row.attempt_count:
            if not await self._recover_retained_grant(row, snapshot):
                await self._recover_attempt(row, snapshot)
        elif row.plan.context_id != self.coordinator.context.context_id:
            original = await self.ledger.saved_context(self.key, row.plan.context_id)
            if not self.coordinator._same_context(original):
                await self.coordinator.expire_unsent(row.plan.command_id)

    async def _recover_retained_grant(self, row, snapshot):
        if not (_mastery_mask(row.plan) or _ammo_capacity_rpc(row.plan)):
            return False
        stored = await self.coordinator._attempt(row)
        response = await self._retained_response(row, stored)
        if response is None:
            return False
        if _ammo_capacity_rpc(row.plan):
            if not _capacity_dispatched(row, response):
                return False
            state = CommandState.CONFIRMED
        else:
            state = _mastery_result(row.plan, response)
        if state is None:
            return False
        if row.state is not CommandState.DEFERRED or state is not CommandState.DEFERRED:
            await self.coordinator._record(row, stored, state, response)
            row = await self.ledger.command(self.key, row.plan.command_id)
        if state is CommandState.DEFERRED:
            await self._retry_mastery(row, snapshot, response)
        return True

    async def _retained_response(self, row, stored):
        response = _stored_response(row.plan, stored, stored.result or stored.acceptance)
        if row.state is CommandState.EFFECT_UNKNOWN and (response is None or response.result is None):
            raw = await self.ledger.retained_attempt_result(self.key, row.plan.command_id, stored.attempt.number)
            response = _stored_response(row.plan, stored, raw) or response
        if response and response.response["reply"]["dimensions"]["progress"] == Progress.TERMINAL:
            return response
        return None

    async def _retry_mastery(self, row, snapshot, response):
        row = await self._mastery_mod_status(row, snapshot.readback.observation)
        if row.reason == MASTERY_MOD_MISSING:
            return
        mask = _mastery_mask(row.plan)
        host = MASTERY_HOSTS[mask.bit_length() - 1]
        if not snapshot.readback.observation.is_owned(host):
            return
        if row.next_eligible_at and row.next_eligible_at > time.time_ns() // 1000:
            return
        replacement = self.coordinator._replacement_plan(row)
        replacement = replace(replacement, realization_key=f"mastery-host:{replacement.command_id}")
        await self.ledger.resolve(self.binding, ManualResolution(row.plan.command_id, row.revision,
                                  ResolutionAction.TRY_AGAIN, replacement, response.body))

    async def _mastery_mod_status(self, row, observation):
        if not _mastery_mask(row.plan):
            return row
        item, _ = effect_identity(row.plan)
        mod = MASTERY_BASE_MODS[item]
        owned = observation.is_owned(mod)
        if mod == MEAT_HOOK and not owned:
            owned = _hook_authorized(self.coordinator.context, await self._rows((CommandState.CONFIRMED,)))
        if (row.reason == MASTERY_MOD_MISSING) == (not owned):
            return row
        reason = (MASTERY_MOD_MISSING if not owned else "mastery_host" if row.state is CommandState.DEFERRED else None)
        change = CommandChange(row.plan.command_id, row.revision, row.state, reason, row.result, None)
        await self.ledger.apply(self.binding, (change,), (), ())
        logger.info("MASTERY_DEPENDENCY receipt=%s item=%s mod=%s reason=%s",
                    row.plan.receipt_index, item, mod, "mod_observed" if owned else MASTERY_MOD_MISSING)
        return await self.ledger.command(self.key, row.plan.command_id)

    async def _recover_legacy_points(self, row):
        if row.state is CommandState.EFFECT_UNKNOWN:
            return
        if not row.attempt_count:
            await self.coordinator.expire_unsent(row.plan.command_id)
        else:
            stored = await self.coordinator._attempt(row)
            await self.coordinator._record(row, stored, CommandState.EFFECT_UNKNOWN, None,
                                           proof=row.result, missing_reason="weapon_points_attempt_unconfirmed")

    async def _recover_attempt(self, row, snapshot):
        if row.state in (CommandState.PLANNED, CommandState.QUEUED) and not await self._recover_prepared(row):
            return
        proof = {}
        if (row.plan.required and row.plan.replay is ReplayPolicy.IDEMPOTENT
                and row.plan.ammo_operation_id is None and not _ammo_capacity_rpc(row.plan)):
            attempts = await self.ledger.attempts(self.key, row.plan.command_id, row.attempt_count - 1, 1)
            item_id, stage = effect_identity(row.plan)
            original = await self.ledger.saved_context(self.key, row.plan.context_id)
            if self.coordinator._same_context(original):
                proof = dict(expectation=EffectExpectation(attempts[0].attempt.reference, snapshot.readback.after_scope,
                                                           InventoryEffect(item_id, stage)), evidence=snapshot.readback)
        await self._finalize(row, **proof)

    async def _recover_prepared(self, row):
        if _ammo_capacity_rpc(row.plan):
            original = await self.ledger.saved_context(self.key, row.plan.context_id)
            return original.native_instance != self.coordinator.context.native_instance
        return await self._retained_gate_key(row)

    async def _retained_gate_key(self, row):
        if not row.plan.required or not row.plan.effect_key.startswith(GATE_KEY_PREFIXES):
            return False
        stored = await self.coordinator._attempt(row)
        if stored is None or not stored.attempt.reference:
            return False
        response = await self.coordinator._query(row, stored)
        return response is not None and response.response["error"] == CommandError.NONE

    async def _finalize(self, row, **proof):
        await self.coordinator.recover(row.plan.command_id, **proof)
        current = await self.ledger.command(self.key, row.plan.command_id)
        await self._ack(current)
        if current.revision != row.revision:
            self.emit("delivery_progress", room=asdict(self.key), command_id=row.plan.command_id,
                      state=current.state.value, revision=current.revision, receipt_index=row.plan.receipt_index)
        return current

    async def _ack(self, row):
        if (self._acked.get(row.plan.command_id) == row.revision or not row.attempt_count
                or row.state not in TERMINAL | {CommandState.DEFERRED}):
            return
        try:
            response = await self.coordinator.ack(row.plan.command_id)
        except IdentityMismatch:
            response = None
        except (TransportError, OSError, TimeoutError):
            return
        if response is None or response.response["error"] in (CommandError.NONE, CommandError.NOT_FOUND):
            self._acked[row.plan.command_id] = row.revision

    async def _execute(self, snapshot, batteries, local_sources, pending_sources, *, mastery_items=None):
        rows = await self._rows((CommandState.PLANNED, CommandState.QUEUED), unresolved_only=True)
        existing = {row.plan.command_id: row for row in rows
                    if (row.plan.receipt_index, row.plan.local_source_id) not in pending_sources}
        plans = [row.plan for row in existing.values()] + list(batteries.values())
        for command in _execution_batch(plans, mastery_items):
            if self._waiting_for_inventory(command, snapshot.readback.observation):
                continue
            try:
                row = await self._execution_row(command, existing, local_sources)
                if not await self._execute_if_ready(row, snapshot.readback.observation):
                    return
            except Conflict:
                continue
            except (TransportError, TimeoutError):
                if command.required:
                    raise
                return
            await asyncio.sleep(0)

    async def _execute_if_ready(self, row, observation):
        row = await self._mastery_mod_status(row, observation)
        return row.reason == MASTERY_MOD_MISSING or await self._execute_command(row)

    def _waiting_for_inventory(self, plan, observation):
        if not plan.required:
            return False
        if plan.effect_key.startswith(GATE_KEY_PREFIXES):
            item, _ = effect_identity(plan)
            return self._gate_completed(item) or not observation.is_proven_missing(item)
        return plan.effect_key.startswith(f"{MEAT_HOOK}:") and not observation.is_owned(SUPER_SHOTGUN)

    async def _execution_row(self, command, existing, local_sources):
        if command.command_id in existing:
            return existing[command.command_id]
        # each battery needs the balance left by the preceding grant
        amount = 2 if effect_identity(command)[0] == 7770142 else 1
        await self.coordinator.plan_battery(command, amount, self.namespace, sources=local_sources)
        return await self.ledger.command(self.key, command.command_id)

    async def _execute_command(self, row):
        if not row.attempt_count:
            await self.coordinator.prepare(row.plan.command_id, self.namespace)
        submitted = await self.coordinator.send(row.plan.command_id)
        current = await self._finalize(row, wait=True)
        return current.state is not CommandState.DISPATCHED and not _queue_full(submitted)

    async def _balance(self):
        self.can_spend = await self.ammo.owner() in (None, self.ledger.profile_id)
        self.coordinator.can_spend = self.can_spend
        totals = None
        if self.can_spend:
            boundary = self.bridge.receipt_session.processed_boundary
            received = sum(item.item == 7770024 for item in self.bridge.items_received[:boundary])
            received += self.bridge.receipt_session.resolved_starting_count(7770024)
            scope = AmmoCommandScope(self.bridge.state_key, self.coordinator.context.map_name, self.coordinator.context.save_id, False)
            totals = await self.ammo.synchronize(received, scope)
        if totals is not None:
            self.balance = dict(available=min(AMMO_REFILL_CAPACITY, max(0, totals.credited - totals.consumed - totals.discarded - totals.reserved)),
                                consumed=totals.consumed, authoritative=True)
        else:
            self.balance = {**self.balance, "authoritative": False}
        self._emit_status("ammo_refill", **self.balance, can_spend=self.can_spend, status="balance",
                  message='Ammo Refill charges available: {count}'.format(count=str(self.balance["available"])))
        if self.publish_balance:
            await self.publish_balance()

    async def close(self):
        self.closed = True
        if self.transport is not None:
            await self.transport.close()
        if self.ledger is not None:
            await self.ledger.close()
        if self.game_lock is not None:
            self.game_lock.close()


def control_room(value) -> RoomKey:
    if not isinstance(value, dict) or value.keys() != {"seed", "team", "slot", "generation_fp"}:
        raise ValueError("invalid delivery room")
    if not all(isinstance(value[key], str) and value[key] for key in ("seed", "generation_fp")):
        raise ValueError("invalid delivery room identity")
    if not all(type(value[key]) is int and value[key] >= 0 for key in ("team", "slot")):
        raise ValueError("invalid delivery player")
    return RoomKey(**value)


async def handle_delivery_control(coordinator, control, emit):
    kind = control.get("type")
    if kind not in {"delivery_capabilities", "item_resolution"}:
        return False
    request_id = control.get("request_id")
    room = None
    try:
        room = control_room(control.get("room"))
        if not isinstance(request_id, str):
            raise ValueError("invalid delivery request")
        UUID(request_id)
    except (ValueError, TypeError):
        return True
    try:
        replacement = await _execute(coordinator, room, control)
    except (LedgerError, TransportError, ValueError, TypeError, OSError, TimeoutError):
        ok = False
        replacement = None
    else:
        ok = True
    emit(
        "item_resolution_result" if kind == "item_resolution" else "accounting_capability_changed",
        request_id=request_id,
        room=asdict(room) if room else None,
        ok=ok,
        can_resolve=ok if kind == "delivery_capabilities" else False,
        can_spend=ok and getattr(coordinator, "can_spend", False),
        command_id=control.get("command_id"),
        expected_revision=control.get("expected_revision"),
        replacement_id=replacement,
    )
    return True


def _terminal_state(response, expectation, evidence, inventory_request):
    from doom_eap.runtime.inventory import effect_confirmed

    dimensions = response.response["reply"]["dimensions"]
    if dimensions["progress"] != Progress.TERMINAL:
        return CommandState.EFFECT_UNKNOWN
    if dimensions["execution"] == Execution.NOT_ENTERED and dimensions["effect"] == Effect.NO_EFFECT:
        return CommandState.REJECTED
    if expectation is not None:
        proven = evidence is not None and effect_confirmed(expectation, evidence)
        return CommandState.CONFIRMED if proven else CommandState.EFFECT_UNKNOWN
    if (dimensions["retention"] == Retention.FULL
            and dimensions["effect"] == Effect.OBSERVED
            and _inventory_confirmed(inventory_request, response.result)):
        return CommandState.CONFIRMED
    return CommandState.EFFECT_UNKNOWN


_QUEUE_FULL = next(rule for rule in codec.SCHEMA["command_results"]["admission_refusals"] if rule["name"] == "queue_full")


def _queue_full(response):
    return response is not None and _matches_result(response, _QUEUE_FULL)


def _refusal_state(response):
    rules = codec.SCHEMA["command_results"]
    if not _matches_result(response, rules["not_executed"]):
        return None
    if any(_matches_result(response, rule) for rule in rules["admission_refusals"]):
        return CommandState.STALE
    if any(_matches_result(response, rule) for rule in rules["definitive_rejections"]):
        return CommandState.REJECTED
    return None


def _matches_result(response, rule):
    value = response.response
    fields = {"error": value["error"], "state": value["execution"]["state"],
              "reason": value["execution"]["reason"],
              "execution": value["reply"]["dimensions"]["execution"],
              "effect": value["reply"]["dimensions"]["effect"]}
    return all(fields[key] == expected for key, expected in rule.items() if key in fields)


def _mastery_mask(plan):
    if plan.kind != "arsenal":
        return 0
    tag, payload = codec.decode_variant(COMMAND_IDS["arsenal"], plan.payload_revision, plan.payload)
    mask = MASTERY_ITEM_BITS.get(effect_identity(plan)[0], 0)
    return mask if tag == 4 and payload["masteries"] == mask else 0


def _mastery_result(plan, response):
    mask = _mastery_mask(plan)
    result = response.result
    if not mask or not result or not _full_grant_result(response):
        return None
    if result.get("kind") != 4 or not result.get("masteries_ap_after", 0) & mask:
        return None
    if result.get("outcome") in (0, 1) and (
            result.get("masteries_effective_after", 0) & mask or result.get("flags", 0) & ARSENAL_EFFECTIVE_UNOBSERVED):
        return CommandState.CONFIRMED
    return CommandState.DEFERRED if result.get("outcome") == 2 else None


def _mastery_retry_at(command):
    if command.plan.realization_key.startswith("mastery-host:"):
        return command.next_eligible_at or time.time_ns() // 1000 + 30_000_000
    return None


def _full_grant_result(response):
    dimensions = response.response["reply"]["dimensions"]
    return (not response.response["error"] and not response.result.get("native_exception")
            and (dimensions["progress"], dimensions["execution"], dimensions["retention"])
            == (Progress.TERMINAL, Execution.ENTERED, Retention.FULL))


def _ammo_capacity_rpc(plan):
    if plan.kind != "command" or not plan.required or not plan.effect_key.startswith("7770092:"):
        return False
    tag, value = codec.decode_variant(COMMAND_IDS["command"], plan.payload_revision, plan.payload)
    return tag == 1 and value["entity"] == f"ap_rpc_v3_7770092_{effect_identity(plan)[1]}"


def _capacity_dispatched(command, response):
    if not _dispatch_completed(command, response):
        return False
    result = response.result
    return result is None or (result.get("kind"), result.get("outcome"), result.get("native_exception")) == (1, 1, 0)


def _stored_response(plan, stored, raw):
    if not raw or not stored.attempt.reference:
        return None
    value, tail = codec._decode_type("command_response", raw, 0)
    if value["reply"]["reference"] != codec.decode("command_reference", stored.attempt.reference):
        return None
    result = codec.decode(codec.COMMANDS[COMMAND_IDS[plan.kind]]["result"], raw[tail:]) if tail < len(raw) else None
    return CommandResponse(value, result, raw)


def _same_reply(previous, response):
    if response is None:
        return not previous
    if previous == response.body:
        return True
    if not previous:
        return False
    try:
        old, tail = codec._decode_type("command_response", previous, 0)
    except ValueError:
        return False
    current = response.response
    # querying a retained result updates its retrieval timestamp
    execution = old["execution"] | {"retrieved_at_ms": current["execution"]["retrieved_at_ms"]}
    return old | {"execution": execution} == current and previous[tail:] == response.body[tail:]


def _inventory_confirmed(request, result):
    if request is None or result is None or result.get("native_exception", 0):
        return False
    masks = (request["weapons"], request["equipment"])
    if not any(masks):
        return False
    after = (result.get("weapons_after", 0xffffffff), result.get("equipment_after", 0xffffffff))
    return all(value != 0xffffffff and value & mask == mask
               for value, mask in zip(after, masks, strict=True) if mask)


def _proof_bytes(expectation, evidence):
    return json.dumps({"expectation": asdict(expectation), "evidence_type": type(evidence).__name__,
                       "evidence": asdict(evidence)},
                      default=lambda value: value.hex() if isinstance(value, bytes) else value.value,
                      sort_keys=True).encode("utf-8")


def _dispatch_completed(command, response):
    dimensions = response.response["reply"]["dimensions"]
    return not (command.plan.kind != "command" or response.response["error"]
                or dimensions["progress"] != Progress.TERMINAL or dimensions["execution"] != Execution.ENTERED
                or dimensions["effect"] != Effect.DISPATCH_ONLY or dimensions["retention"] == Retention.NOT_FOUND)


def _refill_dispatched(command, response):
    if not _dispatch_completed(command, response):
        return False
    tag, _ = codec.decode_variant(COMMAND_IDS["command"], command.plan.payload_revision, command.plan.payload)
    return tag in (3, 4)


def _grant_dispatched(command, response):
    """A received one-shot grant is delivered once the game ran that item's own grant entity."""
    plan = command.plan
    if plan.replay is not ReplayPolicy.ADDITIVE or plan.receipt_index is None or not _dispatch_completed(command, response):
        return False
    tag, value = codec.decode_variant(COMMAND_IDS["command"], plan.payload_revision, plan.payload)
    return tag == 1 and re.fullmatch(rf"ap_rpc_v3_{effect_identity(plan)[0]}(?:_[0-9]+)?", value["entity"]) is not None


def _weapon_points_confirmed(command, response):
    dimensions = response.response["reply"]["dimensions"]
    if (response.response["error"] or dimensions["progress"] != Progress.TERMINAL
            or dimensions["effect"] != Effect.OBSERVED or dimensions["retention"] != Retention.FULL):
        return False
    result = response.result
    if result is None or result.get("native_exception") or not result.get("flags", 0) & 16:
        return False
    _, grant = codec.decode_variant(COMMAND_IDS["weapon_points"], command.plan.payload_revision, command.plan.payload)
    return result["balance_after"] - result["balance_before"] == grant["amount"]


def _legacy_points(row):
    return row.plan.kind == "weapon_points" and row.plan.payload_revision == 1


def _native_currency_evidence(kind, reference, result, grant):
    if kind != "currencies" or result is None or result["kind"] != 1:
        return None
    if (result["amount"], result["expected_gained"]) != (grant.amount, grant.expected_gained):
        return None
    return currency_grant_result(result, reference)


def _stored_battery_plan(command, stored, amount):
    if stored.kind != "currencies":
        return command
    _, grant = codec.decode_variant(COMMAND_IDS["currencies"], stored.payload_revision, stored.payload)
    if grant["amount"] != amount:
        raise Conflict("Battery amount differs from the stored command")
    return replace(command, kind=stored.kind, payload_revision=stored.payload_revision, payload=stored.payload)


def _recoverable(command, evidence):
    if command.resolution is not None:
        return False
    if command.state not in TERMINAL:
        return True
    return command.state is CommandState.EFFECT_UNKNOWN and evidence is not None


def _latest(row, children):
    while row.plan.command_id in children:
        row = children[row.plan.command_id]
    return row


def _epoch_ownership(ownership, epoch, policies):
    if epoch is None:
        return ownership
    acquisitions = tuple(a for a in ownership.acquisitions
                         if policies[a.item_id].policy != NEVER_REPLAY
                         or (a.source_key.startswith("ap:") and int(a.source_key[3:]) >= epoch.receipt_boundary))
    return replace(ownership, acquisitions=acquisitions)


def _persistent_missing(observation, item, stage):
    from doom_eap.contracts.inventory_domain import UNKNOWN
    if item in GATE_KEY_TO_MAP:
        # a missing key can mean the player spent it before the native instance closed
        return False
    if item == 7770904:
        return item in observation.stage_masks and not observation.stage_masks[item] & (1 << stage)
    return observation.get_state(item) != UNKNOWN and not observation.confirms_repair(item, stage)


def _core_loss_candidate(row, superseded):
    plan = row.plan
    if not plan.required or plan.replay is not ReplayPolicy.IDEMPOTENT or row.state is not CommandState.EFFECT_UNKNOWN:
        return False
    if _ammo_capacity_rpc(plan):
        return row.resolution is None and plan.command_id not in superseded
    return True


def _undelivered_gate_keys(rows):
    superseded = {row.plan.supersedes_id for row in rows}
    return {row.plan.command_id: row.plan.effect_key for row in rows
            if row.state in TERMINAL - {CommandState.CONFIRMED} and row.plan.required
            and row.plan.effect_key.startswith(GATE_KEY_PREFIXES)
            and row.plan.command_id not in superseded and not row.plan.realization_key.startswith("restart:")}


def _link_restoration(commands, replacements):
    by_effect = {effect: original for original, effect in replacements.items()}
    linked = []
    for command in commands:
        previous = by_effect.get(command.effect_key)
        if previous and previous != command.command_id and not command.supersedes_id:
            command = replace(command, supersedes_id=previous)
        linked.append(command)
    return tuple(linked)


def _planning_rows(rows, replacements):
    superseded = {row.plan.supersedes_id for row in rows if row.plan.supersedes_id}
    return [row for row in rows if row.plan.command_id not in replacements
            and not (row.plan.command_id in superseded and (_ammo_capacity_rpc(row.plan) or _mastery_mask(row.plan)))]


def _obligation_in_epoch(row, original, current, epoch, projected_mastery):
    if projected_mastery and original.native_instance != current.native_instance:
        return False
    if epoch is None or original.save_id == current.save_id:
        return True
    if row.plan.ammo_operation_id is not None:
        return False
    return row.plan.replay is ReplayPolicy.ADDITIVE


def _gameplay_evidence(evidence):
    if evidence is None:
        from doom_eap.runtime.bridge_saves import read_gameplay_save_evidence
        return read_gameplay_save_evidence()
    return evidence


def _execution_batch(plans, mastery_items=None):
    if mastery_items is not None:
        plans = [plan for plan in plans if _mastery_mask(plan) and effect_identity(plan)[0] in mastery_items]
    ordered = sorted(plans, key=lambda p: (p.receipt_index is None, p.receipt_index, p.ordinal, p.command_id))
    return [p for p in ordered if p.required] + [p for p in ordered if not p.required][:64]


async def _execute(coordinator, room, control):
    if coordinator is None or coordinator.binding is None or room != coordinator.binding.room:
        raise Conflict("Delivery room is not active")
    await coordinator.require_owner()
    if control["type"] == "item_resolution":
        return await _resolve(coordinator, control)


async def _resolve(coordinator, control):
    command = control.get("command_id")
    revision = control.get("expected_revision")
    if not isinstance(command, str) or not command or type(revision) is not int or revision < 0:
        raise ValueError("invalid delivery resolution target")
    if command.startswith("ammo-operation:"):
        if ResolutionAction(control.get("action")) is not ResolutionAction.TRY_AGAIN:
            raise ValueError("invalid ammo recovery action")
        if not await coordinator.accounting.retry(command.removeprefix("ammo-operation:"), revision):
            raise Conflict("Ammo recovery is waiting for server confirmation")
        return None
    return await coordinator.resolve(command, revision, ResolutionAction(control.get("action")))


if TYPE_CHECKING:
    from doom_eap.runtime.inventory import InventoryOwnership, InventoryPlan


MASTERY_HOSTS = (7770900, 7770900, 7770000, 7770000, 7770001, 7770001, 7770002,
                 7770002, SUPER_SHOTGUN, 7770004, 7770004, 7770005, 7770005)
ARSENAL_EFFECTIVE_UNOBSERVED = 1 << 6
GATE_KEY_PREFIXES = tuple(f"{item}:" for item in GATE_KEY_TO_MAP)
TERMINAL = frozenset((CommandState.CONFIRMED, CommandState.REJECTED, CommandState.EFFECT_UNKNOWN, CommandState.STALE))
HOOK_AUTHORIZATION_RETRIES = 20
COMMAND_IDS = {command["name"]: command_id for command_id, command in codec.COMMANDS.items()}
REQUIRED_COMMANDS = (12, 18, 25, 29, 33, 37, 46, 53, 54)
ACTIVE = (CommandState.PLANNED, CommandState.QUEUED, CommandState.DISPATCHED, CommandState.EFFECT_UNKNOWN)
