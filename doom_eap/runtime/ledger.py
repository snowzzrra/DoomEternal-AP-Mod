from __future__ import annotations

import asyncio
import os
import queue
import sqlite3
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass, fields
from enum import Enum
from hashlib import sha256
from pathlib import Path

from doom_eap.contracts.receipt_delivery import GATE_KEY_TO_MAP

_SUPERSEDED_COMMAND = """EXISTS (SELECT 1 FROM commands replacement
    WHERE replacement.supersedes_id=c.command_id AND
    (c.state IN ('stale','rejected') OR (c.replay='idempotent'
     AND replacement.context_id<>c.context_id AND replacement.effect_key=c.effect_key)))"""
MASTERY_MOD_MISSING = "mastery_mod_missing"


class LedgerError(Exception):
    """The ledger could not complete an operation."""


class InvalidRecord(LedgerError):
    pass


class StorageError(LedgerError):
    pass


class SchemaError(StorageError):
    pass


class WriterBusy(StorageError):
    pass


class Conflict(LedgerError):
    pass


class StaleBinding(Conflict):
    pass


class RevisionConflict(Conflict):
    pass


class HistoryConflict(Conflict):
    pass


class LedgerClosed(LedgerError):
    pass


class WorkerFull(LedgerError):
    pass


class CommandState(str, Enum):
    PLANNED = "planned"
    DEFERRED = "deferred"
    QUEUED = "queued"
    DISPATCHED = "dispatched"
    CONFIRMED = "confirmed"
    STALE = "stale"
    REJECTED = "rejected"
    EFFECT_UNKNOWN = "effect_unknown"


class ReceiptState(str, Enum):
    RECEIVED = "received"
    DEFERRED = "deferred"
    PLANNED = "planned"
    SATISFIED = "satisfied"
    REJECTED = "rejected"


class ReplayPolicy(str, Enum):
    IDEMPOTENT = "idempotent"
    ADDITIVE = "additive"


class ItemStatus(str, Enum):
    RECEIVED = "received"
    WAITING = "waiting"
    DELIVERED = "delivered"
    BLOCKED = "blocked"


class ItemReason(str, Enum):
    PLANNING = "planning"
    EXECUTION = "execution"
    CONTEXT = "context"
    DEPENDENCY = "dependency"
    MASTERY_MOD_MISSING = MASTERY_MOD_MISSING
    CONFIRMATION = "confirmation"
    REJECTED = "rejected"
    EFFECT_UNKNOWN = "effect_unknown"
    ROOM_BLOCKED = "room_blocked"
    PLAYER_RESOLVED = "player_resolved"
    NONE = "none"


class Authority(str, Enum):
    SHADOW = "shadow"
    LEDGER = "ledger"


class SourceKind(str, Enum):
    STARTING_GRANT = "starting_grant"
    DERIVED_FACT = "derived_fact"
    BOOTSTRAP = "bootstrap"
    TEMPORARY_CLEANUP = "temporary_cleanup"


class SaveEpochState(str, Enum):
    PREPARED = "prepared"
    APPLIED = "applied"
    ABORTED = "aborted"


class ResolutionAction(str, Enum):
    TRY_AGAIN = "try_again"
    MARK_AS_RECEIVED = "mark_as_received"


class Resolution(str, Enum):
    ACCEPTED_BY_PLAYER = "accepted_by_player"
    REPLACED = "replaced"


class AmmoKind(str, Enum):
    SPEND = "spend"
    DISCARD = "discard"


class AmmoState(str, Enum):
    PREPARED = "prepared"
    REQUESTED = "requested"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class CheckState(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    ACKNOWLEDGED = "acknowledged"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class RoomKey:
    seed: str
    team: int
    slot: int
    generation_fp: str


@dataclass(frozen=True)
class Binding:
    room: RoomKey
    writer_epoch: int
    connection_id: str


@dataclass(frozen=True)
class NetworkReceipt:
    item: int
    location: int
    player: int
    flags: int


@dataclass(frozen=True)
class Context:
    context_id: str
    binding: Binding
    pid: int
    process_created: str
    native_instance: str
    campaign: str
    map_name: str
    save_id: str
    load_id: str
    native_generation: int
    save_binding_id: str | None = None


@dataclass(frozen=True)
class EffectSource:
    source_id: str
    kind: SourceKind
    source_key: str
    evidence: bytes


@dataclass(frozen=True)
class CommandPlan:
    command_id: str
    receipt_index: int | None
    ammo_operation_id: str | None
    effect_key: str
    realization_key: str
    ordinal: int
    predecessor_id: str | None
    supersedes_id: str | None
    kind: str
    payload_revision: int
    payload: bytes
    context_id: str
    replay: ReplayPolicy
    required: bool
    retry_limit: int
    local_source_id: str | None = None


@dataclass(frozen=True)
class ManualResolution:
    command_id: str
    expected_revision: int
    action: ResolutionAction
    replacement: CommandPlan | None = None
    evidence: bytes = b""


@dataclass(frozen=True)
class ReceiptDecision:
    ap_index: int
    state: ReceiptState
    reason: str | None
    evidence: bytes
    expected_revision: int = 0


@dataclass(frozen=True)
class CommandChange:
    command_id: str
    expected_revision: int
    state: CommandState
    reason: str | None
    evidence: bytes
    next_eligible_at: int | None


@dataclass(frozen=True)
class Attempt:
    command_id: str
    number: int
    request_id: str
    binding: Binding
    context_id: str
    envelope: bytes
    deadline_at: int
    expected_revision: int = 0
    reference: bytes = b""


@dataclass(frozen=True)
class AttemptRow:
    attempt: Attempt
    envelope_fingerprint: str
    prepared_at: int
    acceptance: bytes
    result: bytes
    completed_at: int | None
    revision: int


@dataclass(frozen=True)
class AttemptChange:
    command_id: str
    number: int
    expected_revision: int
    acceptance: bytes
    result: bytes
    completed_at: int | None


@dataclass(frozen=True)
class Observation:
    run_id: str
    sequence: int
    kind: str
    command_id: str | None
    receipt_index: int | None
    evidence: bytes


@dataclass(frozen=True)
class AmmoOperation:
    operation_id: str
    storage_key: str
    request: bytes
    kind: AmmoKind
    absolute_target: int
    writer_id: str
    deadline_at: int


@dataclass(frozen=True)
class AmmoChange:
    operation_id: str
    expected_revision: int
    state: AmmoState
    evidence: bytes
    reason: str | None


@dataclass(frozen=True)
class AmmoOperationRow:
    operation: AmmoOperation
    state: AmmoState
    revision: int
    evidence: bytes
    reason: str | None


@dataclass(frozen=True)
class AmmoTotals:
    expected_revision: int
    credited: int
    consumed: int
    discarded: int
    reserved: int
    observations: bytes


@dataclass(frozen=True)
class CheckChange:
    location_id: int
    expected_revision: int | None
    state: CheckState
    observation: bytes
    send_attempts: int
    next_attempt_at: int | None
    acknowledgement: bytes
    reason: str | None


@dataclass(frozen=True)
class Commit:
    event_sequence: int
    receipt_boundary: int


@dataclass(frozen=True)
class ItemAction:
    kind: ResolutionAction
    command_id: str
    expected_revision: int


@dataclass(frozen=True)
class ItemRow:
    ap_index: int
    item: int
    sender: int
    status: ItemStatus
    reason: str | None
    actions: tuple[ItemAction, ...]
    event_sequence: int
    reason_code: ItemReason = ItemReason.NONE
    revision: int = 0
    resolution: Resolution | None = None
    flags: int | None = None
    received_at: int | None = None


@dataclass(frozen=True)
class ItemPage(Sequence[ItemRow]):
    rows: tuple[ItemRow, ...]
    watermark: int

    def __getitem__(self, index):
        return self.rows[index]

    def __len__(self):
        return len(self.rows)


@dataclass(frozen=True)
class Room:
    key: RoomKey
    compatibility_revision: int
    authority: Authority
    receipt_boundary: int
    active_binding: str | None
    active_context_id: str | None
    activation_event_sequence: int | None
    blocked_reason: str | None
    revision: int


@dataclass(frozen=True)
class SaveEpoch:
    epoch_id: str
    receipt_boundary: int
    evidence: bytes
    state: SaveEpochState = SaveEpochState.APPLIED


@dataclass(frozen=True)
class CommandRow:
    plan: CommandPlan
    state: CommandState
    revision: int
    attempt_count: int
    next_eligible_at: int | None
    result: bytes
    reason: str | None
    resolution: Resolution | None = None
    replacement_id: str | None = None


class Ledger:
    def __init__(self, path: Path, create: bool, read_only: bool, capacity: int) -> None:
        self._path = path
        self._create = create
        self._read_only = read_only
        self._queue = queue.Queue(maxsize=capacity)
        self._ready = Future()
        self._closed = False
        self._close_future = None
        self._thread = threading.Thread(target=self._worker, name="delivery-ledger", daemon=True)

    @classmethod
    async def create(cls, path: Path, *, capacity: int = 64) -> Ledger:
        return await cls._start(path, True, False, capacity)

    @classmethod
    async def open(cls, path: Path, *, read_only: bool = False, capacity: int = 64) -> Ledger:
        return await cls._start(path, False, read_only, capacity)

    @classmethod
    async def _start(cls, path: Path, create: bool, read_only: bool, capacity: int) -> Ledger:
        from doom_eap.runtime import ledger_schema

        if not isinstance(path, Path) or not path.is_absolute():
            raise InvalidRecord("database path must be an absolute Path")
        ledger_schema._validate(read_only, bool, "read_only")
        ledger_schema._validate(capacity, int, "capacity")
        if capacity < 1:
            raise InvalidRecord("worker capacity must be positive")
        ledger = cls(path.resolve(), create, read_only, capacity)
        ledger._thread.start()
        try:
            await asyncio.shield(asyncio.wrap_future(ledger._ready))
        except asyncio.CancelledError:
            await ledger.close()
            raise
        return ledger

    def _connect(self) -> sqlite3.Connection:
        from doom_eap.runtime import ledger_schema

        mode = "ro" if self._read_only else "rw"
        connection = sqlite3.connect(f"{self._path.as_uri()}?mode={mode}", uri=True, isolation_level=None)
        self._connection = connection
        connection.row_factory = sqlite3.Row
        version = ledger_schema._schema_version(connection, self._create)
        ledger_schema._configure(connection, self._read_only)
        ledger_schema._migrate(connection, self._path, self._create, self._read_only, version)
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise StorageError("database integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise StorageError("database references are damaged")
        self._epoch, self.profile_id = connection.execute(
            "SELECT writer_epoch, database_id FROM profile WHERE singleton=1"
        ).fetchone()
        if not self._read_only:
            self._claim_writer()
        return connection

    def _initialize(self):
        from doom_eap.runtime import ledger_schema

        if self._path.exists():
            raise StorageError("delivery ledger already exists")
        staging = self._path.with_name(self._path.name + ".creating")
        for suffix in ("", "-wal", "-shm"):
            staging.with_name(staging.name + suffix).unlink(missing_ok=True)
        try:
            descriptor = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            connection = sqlite3.connect(staging, isolation_level=None)
            try:
                ledger_schema._configure(connection, False)
                ledger_schema._migrate(connection, staging, True, False, 0)
            finally:
                connection.close()
            os.rename(staging, self._path)
        finally:
            for suffix in ("", "-wal", "-shm"):
                staging.with_name(staging.name + suffix).unlink(missing_ok=True)

    def _claim_writer(self) -> None:
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE")
        completed = False
        try:
            connection.execute("UPDATE profile SET writer_epoch=writer_epoch+1 WHERE singleton=1")
            self._epoch = connection.execute("SELECT writer_epoch FROM profile WHERE singleton=1").fetchone()[0]
            connection.commit()
            completed = True
        finally:
            if not completed:
                connection.rollback()

    def _worker(self) -> None:
        from doom_eap.runtime import ledger_schema

        lock = None
        failure = None
        self._connection = None
        try:
            if not self._read_only:
                lock = ledger_schema._writer_lock(self._path)
            if self._create:
                self._initialize()
            self._connect()
            self._ready.set_result(None)
            self._work_loop()
        except (LedgerError, sqlite3.Error, OSError, ValueError, TypeError) as error:
            failure = self._error(error)
        finally:
            if self._connection is not None:
                self._connection.close()
            if lock is not None:
                lock.close()
            if failure is not None and not self._ready.done():
                self._ready.set_exception(failure)
            if self._close_future is not None:
                self._close_future.set_result(None)

    def _work_loop(self) -> None:
        while not self._closed or not self._queue.empty():
            try:
                request = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            operation, arguments, future, mutate = request
            try:
                result = self._execute(operation, arguments, mutate)
            except (LedgerError, sqlite3.Error, OSError, ValueError, TypeError) as error:
                future.set_exception(self._error(error))
            else:
                future.set_result(result)

    @staticmethod
    def _error(error: Exception) -> LedgerError:
        if isinstance(error, LedgerError):
            return error
        if isinstance(error, sqlite3.IntegrityError):
            return Conflict(str(error))
        return StorageError(str(error))

    def _execute(self, operation, arguments: tuple, mutate: bool):
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE" if mutate else "BEGIN")
        completed = False
        try:
            result = operation(*arguments)
            connection.commit()
            completed = True
            return result
        finally:
            if not completed:
                connection.rollback()

    async def _submit(self, operation, arguments: tuple, mutate: bool = True):
        if self._closed:
            raise LedgerClosed("ledger is closed")
        if mutate and self._read_only:
            raise StorageError("ledger is read only")
        future = Future()
        try:
            self._queue.put_nowait((operation, arguments, future, mutate))
        except queue.Full as error:
            raise WorkerFull("ledger worker is full") from error
        return await asyncio.shield(asyncio.wrap_future(future))

    async def close(self) -> None:
        if self._close_future is None:
            self._close_future = Future()
            self._closed = True
            if not self._thread.is_alive():
                self._close_future.set_result(None)
        await asyncio.shield(asyncio.wrap_future(self._close_future))

    async def backup(self, destination: Path) -> None:
        await self._submit(self._backup, (destination.resolve(),), False)

    def _backup(self, destination):
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        completed = False
        try:
            target = sqlite3.connect(destination)
            try:
                self._connection.backup(target)
                if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise StorageError("ledger backup integrity check failed")
            finally:
                target.close()
            with destination.open("r+b") as stream:
                os.fsync(stream.fileno())
            completed = True
        finally:
            if not completed:
                destination.unlink()

    async def bind(
        self,
        room: RoomKey,
        connection_id: str,
        *,
        compatibility_revision: int,
        authority: Authority = Authority.SHADOW,
        expected_revision: int | None = None,
    ) -> Binding:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(connection_id, str, "connection_id")
        ledger_schema._validate(compatibility_revision, int, "compatibility_revision")
        ledger_schema._validate(authority, Authority)
        ledger_schema._validate(expected_revision, int | None, "expected_revision")
        return await self._submit(
            self._bind, (room, connection_id, compatibility_revision, authority, expected_revision)
        )

    def _bind(self, room, connection_id, compatibility_revision, authority, expected_revision):
        row = self._room(room)
        if row is None:
            if expected_revision is not None:
                raise RevisionConflict("room does not exist")
            activation = None
            if authority is Authority.LEDGER:
                activation = self._connection.execute("SELECT coalesce(max(sequence),0)+1 FROM events").fetchone()[0]
            self._insert(
                "rooms",
                self._room_dict(room),
                compatibility_revision=compatibility_revision,
                authority=authority,
                active_binding=connection_id,
                activation_event_sequence=activation,
            )
            self._insert("ammo_totals", self._room_dict(room))
            self._event(room, "room_created", new_state=authority)
        else:
            self._check_room_identity(row, compatibility_revision, authority)
            self._update("rooms", room, {"active_binding": connection_id}, expected_revision)
            self._event(room, "binding_changed")
        return Binding(room, self._epoch, connection_id)

    @staticmethod
    def _check_room_identity(row, compatibility_revision, authority):
        if (row["compatibility_revision"], row["authority"]) != (compatibility_revision, authority):
            raise Conflict("room compatibility and authority are fixed at creation")

    def _room(self, room: RoomKey):
        from doom_eap.runtime import ledger_schema

        return self._connection.execute(f"SELECT * FROM rooms WHERE {ledger_schema._ROOM_WHERE}", ledger_schema._room_values(room)).fetchone()

    def _binding(self, binding: Binding):
        row = self._room(binding.room)
        epoch = self._connection.execute("SELECT writer_epoch FROM profile WHERE singleton=1").fetchone()[0]
        if row is None or binding.writer_epoch != epoch or row["active_binding"] != binding.connection_id:
            raise StaleBinding("writer or connection binding has changed")
        return row

    def _insert(self, table: str, values: dict, **extra):
        values = values | extra
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        return self._connection.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
        )

    def _room_dict(self, room: RoomKey) -> dict:
        from doom_eap.runtime import ledger_schema

        return dict(zip(ledger_schema._ROOM_COLUMNS.split(", "), ledger_schema._room_values(room), strict=True))

    def _update(self, table: str, room: RoomKey, values: dict, revision: int, **key) -> None:
        from doom_eap.runtime import ledger_schema

        assignments = ", ".join(f"{name}=?" for name in values)
        where = " AND ".join(f"{name}=?" for name in key)
        clause = f" AND {where}" if key else ""
        parameters = (*values.values(), *ledger_schema._room_values(room), *key.values(), revision)
        cursor = self._connection.execute(
            f"UPDATE {table} SET {assignments}, revision=revision+1 WHERE {ledger_schema._ROOM_WHERE}{clause} AND revision=?",
            parameters,
        )
        if cursor.rowcount != 1:
            raise RevisionConflict(f"{table} row or revision has changed")

    def _event(self, room: RoomKey, kind: str, **details) -> int:
        from doom_eap.runtime import ledger_schema

        values = self._room_dict(room) | {"kind": kind, "evidence": b"", "wall_time": ledger_schema._now()} | details
        cursor = self._insert("events", values)
        return cursor.lastrowid

    def _commit(self, room: RoomKey) -> Commit:
        from doom_eap.runtime import ledger_schema

        sequence = self._connection.execute(
            f"SELECT coalesce(max(sequence),0) FROM events WHERE {ledger_schema._ROOM_WHERE}",
            ledger_schema._room_values(room),
        ).fetchone()[0]
        return Commit(sequence, self._room(room)["receipt_boundary"])

    async def ingest(self, binding: Binding, start: int, items: tuple[NetworkReceipt, ...]) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(start, int, "start")
        ledger_schema._validate(items, tuple[NetworkReceipt, ...])
        if len(items) > 256:
            raise InvalidRecord("receipt batch cannot exceed 256 items")
        result = await self._submit(self._ingest, (binding, start, items))
        if isinstance(result, HistoryConflict):
            raise result
        return result

    def _ingest(self, binding, start, items):
        from doom_eap.runtime import ledger_schema

        row = self._binding(binding)
        boundary = row["receipt_boundary"]
        if start > boundary:
            raise Conflict("receipt history has a gap")
        room = binding.room
        old = self._connection.execute(
            f"SELECT * FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index>=? AND ap_index<? ORDER BY ap_index",
            (*ledger_schema._room_values(room), start, min(start + len(items), boundary)),
        ).fetchall()
        if not self._matching_receipts(old, items):
            return self._block_history(room, row)
        timestamp = ledger_schema._now()
        for offset in range(len(old), len(items)):
            index = start + offset
            receipt = items[offset]
            self._insert(
                "receipts",
                self._room_dict(room),
                ap_index=index,
                **vars(receipt),
                received_at=timestamp,
                state=ReceiptState.RECEIVED,
                evidence=b"",
            )
            self._event(room, "receipt_received", receipt_index=index, new_state=ReceiptState.RECEIVED)
        changes = {}
        if start + len(items) > boundary:
            changes["receipt_boundary"] = start + len(items)
        if row["blocked_reason"] is not None:
            changes["blocked_reason"] = None
            self._event(room, "history_restored")
        if changes:
            self._update("rooms", room, changes, row["revision"])
        return self._commit(room)

    @staticmethod
    def _matching_receipts(old, items):
        return all(
            tuple(row[name] for name in ("item", "location", "player", "flags"))
            == (receipt.item, receipt.location, receipt.player, receipt.flags)
            for row, receipt in zip(old, items, strict=False)
        )

    def _block_history(self, room, row):
        reason = "receipt index has different contents"
        self._update("rooms", room, {"blocked_reason": reason}, row["revision"])
        self._event(room, "history_conflict", reason=reason)
        return HistoryConflict(reason)

    async def context(self, binding: Binding, context: Context, changes: tuple[CommandChange, ...]) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(context, Context)
        ledger_schema._validate(changes, tuple[CommandChange, ...])
        if context.binding != binding:
            raise InvalidRecord("context belongs to another binding")
        return await self._submit(self._context, (binding, context, changes))

    def _context(self, binding, context, changes):
        from doom_eap.runtime import ledger_schema

        row = self._binding(binding)
        values = self._room_dict(binding.room) | vars(context)
        del values["binding"]
        values.update(connection_id=binding.connection_id, writer_epoch=binding.writer_epoch)
        existing = self._connection.execute(
            "SELECT * FROM contexts WHERE context_id=?", (context.context_id,)
        ).fetchone()
        if existing is not None:
            self._same(existing, values, "context")
        else:
            self._insert("contexts", values, started_at=ledger_schema._now())
        if row["active_context_id"] != context.context_id:
            self._end_context(row["active_context_id"])
            self._update("rooms", binding.room, {"active_context_id": context.context_id}, row["revision"])
            self._event(binding.room, "context_started", context_id=context.context_id)
        self._changes(binding.room, changes, ())
        return self._commit(binding.room)

    def _end_context(self, context_id):
        from doom_eap.runtime import ledger_schema

        if context_id is not None:
            self._connection.execute(
                "UPDATE contexts SET ended_at=? WHERE context_id=? AND ended_at IS NULL", (ledger_schema._now(), context_id)
            )

    @staticmethod
    def _same(row, values, entity):
        if any(row[name] != value for name, value in values.items()):
            raise Conflict(f"{entity} identity has different contents")

    async def plan(
        self, binding: Binding, plans: tuple[CommandPlan, ...], decisions: tuple[ReceiptDecision, ...],
        *, sources: tuple[EffectSource, ...] = (),
    ) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(plans, tuple[CommandPlan, ...])
        ledger_schema._validate(decisions, tuple[ReceiptDecision, ...])
        ledger_schema._validate(sources, tuple[EffectSource, ...])
        for plan in plans:
            if sum(source is not None for source in (plan.receipt_index, plan.ammo_operation_id, plan.local_source_id)) != 1:
                raise InvalidRecord("command needs exactly one source")
        return await self._submit(self._plan, (binding, plans, decisions, sources))

    def _plan(self, binding, plans, decisions, sources):
        self._binding(binding)
        for source in sources:
            self._source(binding.room, source)
        for plan in plans:
            self._command_plan(binding.room, plan)
        self._changes(binding.room, (), decisions)
        return self._commit(binding.room)

    def _source(self, room, source):
        values = self._room_dict(room) | vars(source)
        row = self._connection.execute("SELECT * FROM effect_sources WHERE source_id=?", (source.source_id,)).fetchone()
        if row is not None:
            self._same(row, values, "local source")
            return
        self._insert("effect_sources", values)
        self._event(room, "local_source_recorded", evidence=source.evidence)

    async def resolve(self, binding: Binding, resolution: ManualResolution) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(resolution, ManualResolution)
        if (resolution.action is ResolutionAction.TRY_AGAIN) != (resolution.replacement is not None):
            raise InvalidRecord("only Try again needs a replacement")
        return await self._submit(self._resolve, (binding, resolution))

    def _resolve(self, binding, resolution):
        self._binding(binding)
        room = binding.room
        row = self._command(room, resolution.command_id)
        if row is None:
            raise RevisionConflict("command does not exist in this room")
        outcome = (Resolution.REPLACED if resolution.replacement is not None else Resolution.ACCEPTED_BY_PLAYER)
        replacement_id = resolution.replacement.command_id if resolution.replacement is not None else None
        if row["resolution"] is not None:
            self._same(row, {"resolution": outcome, "replacement_id": replacement_id,
                             "resolution_revision": resolution.expected_revision}, "resolution")
            if resolution.replacement is not None:
                self._command_plan(room, resolution.replacement)
            return self._commit(room)
        self._validate_resolution(row, resolution)
        if resolution.replacement is not None:
            self._replacement(room, row, resolution.replacement)
        self._update("commands", room, {"resolution": outcome, "replacement_id": replacement_id,
                                       "resolution_revision": resolution.expected_revision},
                     resolution.expected_revision, command_id=resolution.command_id)
        self._event(room, "command_resolved", command_id=resolution.command_id,
                    receipt_index=row["receipt_index"], new_state=outcome, evidence=resolution.evidence)
        return self._commit(room)

    @staticmethod
    def _validate_resolution(row, resolution):
        if resolution.replacement is not None and _uncertain_capacity(row):
            raise Conflict("Ammo capacity needs inventory confirmation")
        if row["state"] == CommandState.DEFERRED and row["reason"] == "mastery_host" and resolution.replacement is not None:
            return
        if row["state"] not in (CommandState.EFFECT_UNKNOWN, CommandState.REJECTED, CommandState.STALE):
            raise Conflict("only blocked or unsent stale commands can be resolved")
        if row["state"] == CommandState.STALE and resolution.replacement is None:
            raise Conflict("stale commands need a replacement")

    def _replacement(self, room, original, replacement):
        if replacement.supersedes_id != original["command_id"] or replacement.command_id == original["command_id"]:
            raise Conflict("replacement needs a new ID linked to the original")
        self._same(original, {name: getattr(replacement, name) for name in
                             ("receipt_index", "ammo_operation_id", "local_source_id", "effect_key", "required")},
                   "replacement source and obligation")
        self._command_plan(room, replacement, original["command_id"])

    async def owns_points_grant(self, binding, plan):
        return await self._submit(self._points_source_available, (binding.room, plan, plan.command_id), False)

    def _points_source_available(self, room, plan, owner_id):
        from doom_eap.runtime import ledger_schema

        epoch = self._read_save_epoch(room)
        if epoch and (plan.receipt_index is None or plan.receipt_index < epoch.receipt_boundary):
            return False
        source = f"receipt:{plan.receipt_index}" if plan.receipt_index is not None else f"local:{plan.local_source_id}"
        # a paid grant wins, then its current replacement, then any uncertain attempt
        row = self._connection.execute(f"""
            SELECT command_id FROM commands WHERE {ledger_schema._ROOM_WHERE} AND source_key=?
            AND kind='weapon_points' AND resolution IS NOT 'replaced'
            ORDER BY (state='confirmed' OR resolution IS 'accepted_by_player') DESC, payload_revision DESC,
                     (state IN ('effect_unknown','rejected') OR (attempt_count>0 AND state<>'stale')) DESC,
                     attempt_count DESC, command_id LIMIT 1
            """, (*ledger_schema._room_values(room), source)).fetchone()
        return (row["command_id"] if row else None) == owner_id

    def _command_plan(self, room, plan, original_id=None):
        values = self._room_dict(room) | vars(plan) | {"payload_hash": sha256(plan.payload).hexdigest()}
        row = self._connection.execute("SELECT * FROM commands WHERE command_id=?", (plan.command_id,)).fetchone()
        if row is not None:
            self._same(row, values, "command")
            return
        if plan.kind == "weapon_points" and not self._points_source_available(room, plan, original_id):
            raise Conflict("Weapon point grant already belongs to another command or save epoch")
        self._insert("commands", values, state=CommandState.PLANNED, result=b"")
        self._event(
            room,
            "command_planned",
            command_id=plan.command_id,
            receipt_index=plan.receipt_index,
            operation_id=plan.ammo_operation_id,
            new_state=CommandState.PLANNED,
        )

    async def prepare(self, binding: Binding, attempt: Attempt) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(attempt, Attempt)
        if attempt.binding != binding or attempt.number < 1:
            raise InvalidRecord("attempt needs this binding and a positive number")
        return await self._submit(self._prepare, (binding, attempt))

    def _prepare(self, binding, attempt):
        from doom_eap.runtime import ledger_schema

        self._binding(binding)
        command = self._command(binding.room, attempt.command_id)
        if command is None or command["context_id"] != attempt.context_id:
            raise Conflict("attempt context differs from command context")
        if attempt.number != command["attempt_count"] + 1:
            raise Conflict("attempt number must follow the stored count")
        if command["kind"] == "currencies" and attempt.reference:
            self._check_pending_battery(binding.room)
        self._insert(
            "attempts",
            self._room_dict(binding.room),
            command_id=attempt.command_id,
            attempt_no=attempt.number,
            request_id=attempt.request_id,
            connection_id=binding.connection_id,
            writer_epoch=binding.writer_epoch,
            context_id=attempt.context_id,
            envelope=attempt.envelope,
            reference=attempt.reference,
            envelope_hash=sha256(attempt.envelope).hexdigest(),
            prepared_at=ledger_schema._now(),
            deadline_at=attempt.deadline_at,
            acceptance=b"",
            result=b"",
        )
        self._update(
            "commands",
            binding.room,
            {"attempt_count": attempt.number},
            attempt.expected_revision,
            command_id=attempt.command_id,
        )
        self._event(
            binding.room,
            "attempt_prepared",
            command_id=attempt.command_id,
            context_id=attempt.context_id,
            attempt_no=attempt.number,
        )
        return self._commit(binding.room)

    def _check_pending_battery(self, room):
        from doom_eap.runtime import ledger_schema

        pending = self._connection.execute(
            f"SELECT 1 FROM commands WHERE {ledger_schema._ROOM_WHERE} AND kind='currencies' "
            "AND attempt_count>0 AND state IN ('planned','queued','dispatched') LIMIT 1",
            ledger_schema._room_values(room)).fetchone()
        if pending:
            raise Conflict("Waiting for the preceding battery grant")

    async def apply(
        self,
        binding: Binding,
        changes: tuple[CommandChange, ...],
        decisions: tuple[ReceiptDecision, ...],
        observations: tuple[Observation, ...],
        *,
        attempts: tuple[AttemptChange, ...] = (),
    ) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(changes, tuple[CommandChange, ...])
        ledger_schema._validate(decisions, tuple[ReceiptDecision, ...])
        ledger_schema._validate(observations, tuple[Observation, ...])
        ledger_schema._validate(attempts, tuple[AttemptChange, ...])
        return await self._submit(self._apply, (binding, changes, decisions, observations, attempts))

    def _apply(self, binding, changes, decisions, observations, attempts):
        self._binding(binding)
        self._changes(binding.room, changes, decisions)
        for attempt in attempts:
            self._attempt_change(binding.room, attempt)
        self._observations(binding.room, observations)
        return self._commit(binding.room)

    def _changes(self, room, changes, decisions):
        for change in changes:
            self._state_change(
                "commands",
                room,
                {"command_id": change.command_id},
                change,
                result=change.evidence,
                next_eligible_at=change.next_eligible_at,
            )
        for decision in decisions:
            self._state_change("receipts", room, {"ap_index": decision.ap_index}, decision, evidence=decision.evidence)

    def _state_change(self, table, room, key, change, **extra):
        from doom_eap.runtime import ledger_schema

        clause = " AND ".join(f"{name}=?" for name in key)
        row = self._connection.execute(
            f"SELECT state FROM {table} WHERE {ledger_schema._ROOM_WHERE} AND {clause}",
            (*ledger_schema._room_values(room), *key.values()),
        ).fetchone()
        previous = row["state"] if row is not None else None
        self._update(
            table, room, {"state": change.state, "reason": change.reason, **extra}, change.expected_revision, **key
        )
        event_key = {"ap_index": "receipt_index", "command_id": "command_id", "operation_id": "operation_id"}
        references = {event_key[name]: value for name, value in key.items()}
        self._event(
            room,
            f"{table}_changed",
            previous_state=previous,
            new_state=change.state,
            reason=change.reason,
            evidence=change.evidence,
            **references,
        )

    def _attempt_change(self, room, change):
        self._update(
            "attempts",
            room,
            {"acceptance": change.acceptance, "result": change.result, "completed_at": change.completed_at},
            change.expected_revision,
            command_id=change.command_id,
            attempt_no=change.number,
        )
        self._event(
            room, "attempt_changed", command_id=change.command_id, attempt_no=change.number, evidence=change.result
        )
        if change.acceptance:
            self._event(
                room,
                "attempt_acceptance",
                command_id=change.command_id,
                attempt_no=change.number,
                evidence=change.acceptance,
            )

    async def observe(self, binding: Binding, observations: tuple[Observation, ...]) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(observations, tuple[Observation, ...])
        return await self._submit(self._apply, (binding, (), (), observations, ()))

    async def timeline(self, room: RoomKey, limit: int = 128) -> tuple[dict, ...]:
        """Recent room events without private command or observation payloads."""
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(limit, int, "limit")
        if not 1 <= limit <= 256:
            raise InvalidRecord("timeline limit must be between 1 and 256")
        return await self._submit(self._timeline, (room, limit), False)

    def _timeline(self, room, limit):
        from doom_eap.runtime import ledger_schema

        rows = self._connection.execute(
            f"SELECT sequence, kind, receipt_index, command_id, previous_state, new_state, wall_time "
            f"FROM events WHERE {ledger_schema._ROOM_WHERE} ORDER BY sequence DESC LIMIT ?",
            (*ledger_schema._room_values(room), limit),
        ).fetchall()
        return tuple(dict(row) for row in reversed(rows))

    async def observations(self, room: RoomKey, run_id: str, after_sequence: int, limit: int) -> tuple[Observation, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(run_id, str, "run_id")
        ledger_schema._validate(after_sequence, int, "after_sequence")
        ledger_schema._validate(limit, int, "limit")
        if not 1 <= limit <= 256:
            raise InvalidRecord("observation limit must be between 1 and 256")
        return await self._submit(self._read_observations, (room, run_id, after_sequence, limit), False)

    def _read_observations(self, room, run_id, after_sequence, limit):
        from doom_eap.runtime import ledger_schema

        rows = self._connection.execute(
            f"SELECT * FROM events WHERE {ledger_schema._ROOM_WHERE} AND observer_run=? AND observer_sequence>? "
            "ORDER BY observer_sequence LIMIT ?", (*ledger_schema._room_values(room), run_id, after_sequence, limit),
        ).fetchall()
        return tuple(Observation(row["observer_run"], row["observer_sequence"], row["kind"],
                                 row["command_id"], row["receipt_index"], row["evidence"]) for row in rows)

    def _observations(self, room, observations):
        from doom_eap.runtime import ledger_schema

        for observation in observations:
            values = self._room_dict(room) | {
                "observer_run": observation.run_id,
                "observer_sequence": observation.sequence,
                "kind": observation.kind,
                "command_id": observation.command_id,
                "receipt_index": observation.receipt_index,
                "evidence": observation.evidence,
            }
            existing = self._connection.execute(
                "SELECT * FROM events WHERE observer_run=? AND observer_sequence=?",
                (observation.run_id, observation.sequence),
            ).fetchone()
            if existing is None:
                self._insert("events", values, wall_time=ledger_schema._now())
            else:
                self._same(existing, values, "observation")

    async def ammo(
        self,
        binding: Binding,
        operations: tuple[AmmoOperation, ...],
        changes: tuple[AmmoChange, ...],
        totals: AmmoTotals | None = None,
        commands: tuple[CommandChange, ...] = (),
        *, plans: tuple[CommandPlan, ...] = (),
    ) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(operations, tuple[AmmoOperation, ...])
        ledger_schema._validate(changes, tuple[AmmoChange, ...])
        ledger_schema._validate(totals, AmmoTotals | None)
        ledger_schema._validate(commands, tuple[CommandChange, ...])
        ledger_schema._validate(plans, tuple[CommandPlan, ...])
        return await self._submit(self._ammo, (binding, operations, changes, totals, commands, plans))

    def _ammo(self, binding, operations, changes, totals, commands, plans):
        self._binding(binding)
        room = binding.room
        for operation in operations:
            self._ammo_operation(room, operation)
        for plan in plans:
            self._command_plan(room, plan)
        for change in changes:
            self._state_change(
                "ammo_operations", room, {"operation_id": change.operation_id}, change, evidence=change.evidence
            )
        if totals is not None:
            values = {
                field.name: getattr(totals, field.name) for field in fields(totals) if field.name != "expected_revision"
            }
            self._update("ammo_totals", room, values, totals.expected_revision)
            self._event(room, "ammo_totals_changed", evidence=totals.observations)
        self._changes(room, commands, ())
        return self._commit(room)

    def _ammo_operation(self, room, operation):
        values = self._room_dict(room) | vars(operation) | {"request_hash": sha256(operation.request).hexdigest()}
        row = self._connection.execute(
            "SELECT * FROM ammo_operations WHERE operation_id=?", (operation.operation_id,)
        ).fetchone()
        if row is not None:
            self._same(row, values, "ammo operation")
            return
        self._insert("ammo_operations", values, state=AmmoState.PREPARED, evidence=b"")
        self._event(room, "ammo_prepared", operation_id=operation.operation_id, new_state=AmmoState.PREPARED)

    async def ammo_totals(self, room: RoomKey) -> AmmoTotals:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        return await self._submit(self._read_ammo_totals, (room,), False)

    def _read_ammo_totals(self, room):
        from doom_eap.runtime import ledger_schema

        row = self._connection.execute(
            f"SELECT * FROM ammo_totals WHERE {ledger_schema._ROOM_WHERE}", ledger_schema._room_values(room)
        ).fetchone()
        if row is None:
            raise Conflict("Ammo room does not exist")
        return AmmoTotals(row["revision"], row["credited"], row["consumed"], row["discarded"],
                          row["reserved"], row["observations"])

    async def ammo_operations(
        self, room: RoomKey, states: tuple[AmmoState, ...], after_id: str | None, limit: int,
    ) -> tuple[AmmoOperationRow, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(states, tuple[AmmoState, ...])
        ledger_schema._validate(after_id, str | None, "after_id")
        _page_limit(limit)
        return await self._submit(self._read_ammo_operations, (room, states, after_id, limit), False)

    def _read_ammo_operations(self, room, states, after_id, limit):
        from doom_eap.runtime import ledger_schema

        placeholders = ",".join("?" for _ in states)
        rows = self._connection.execute(
            f"SELECT * FROM ammo_operations WHERE {ledger_schema._ROOM_WHERE} AND state IN ({placeholders}) "
            "AND operation_id>? ORDER BY operation_id LIMIT ?",
            (*ledger_schema._room_values(room), *states, after_id or "", limit),
        ).fetchall()
        return tuple(self._ammo_row(row) for row in rows)

    async def ammo_operation(self, room: RoomKey, operation_id: str) -> AmmoOperationRow | None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(operation_id, str, "operation_id")
        return await self._submit(self._read_ammo_operation, (room, operation_id), False)

    def _read_ammo_operation(self, room, operation_id):
        from doom_eap.runtime import ledger_schema

        row = self._connection.execute(
            f"SELECT * FROM ammo_operations WHERE {ledger_schema._ROOM_WHERE} AND operation_id=?",
            (*ledger_schema._room_values(room), operation_id),
        ).fetchone()
        return self._ammo_row(row) if row is not None else None

    @staticmethod
    def _ammo_row(row):
        return AmmoOperationRow(
            AmmoOperation(row["operation_id"], row["storage_key"], row["request"], AmmoKind(row["kind"]),
                          row["absolute_target"], row["writer_id"], row["deadline_at"]),
            AmmoState(row["state"]), row["revision"], row["evidence"], row["reason"],
        )

    async def checks(self, binding: Binding, changes: tuple[CheckChange, ...]) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(changes, tuple[CheckChange, ...])
        return await self._submit(self._checks, (binding, changes))

    def _checks(self, binding, changes):
        self._binding(binding)
        for change in changes:
            self._check_change(binding.room, change)
        return self._commit(binding.room)

    def _check_change(self, room, change):
        values = vars(change).copy()
        del values["expected_revision"]
        if change.expected_revision is None:
            self._insert("checks_outbox", self._room_dict(room), **values)
        else:
            self._update("checks_outbox", room, values, change.expected_revision, location_id=change.location_id)
        self._event(
            room,
            "check_changed",
            location_id=change.location_id,
            new_state=change.state,
            reason=change.reason,
            evidence=change.acknowledgement,
        )

    async def room(self, room: RoomKey) -> Room | None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        return await self._submit(self._read_room, (room,), False)

    async def new_save_epoch(self, binding: Binding, epoch_id: str, evidence: bytes, *, pending: bool = False) -> SaveEpoch:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(epoch_id, str, "epoch_id")
        ledger_schema._validate(evidence, bytes, "evidence")
        ledger_schema._validate(pending, bool, "pending")
        return await self._submit(self._new_save_epoch, (binding, epoch_id, evidence, pending))

    def _new_save_epoch(self, binding, epoch_id, evidence, pending):
        from doom_eap.runtime import ledger_schema

        room = self._binding(binding)
        if room["authority"] != Authority.LEDGER:
            raise Conflict("Save epochs require ledger delivery")
        existing = self._connection.execute(
            f"SELECT * FROM save_epochs WHERE {ledger_schema._ROOM_WHERE} AND epoch_id=?",
            (*ledger_schema._room_values(binding.room), epoch_id),
        ).fetchone()
        if existing is None:
            self._insert("save_epochs", self._room_dict(binding.room), epoch_id=epoch_id,
                         receipt_boundary=room["receipt_boundary"], evidence=evidence, created_at=ledger_schema._now(),
                         state=SaveEpochState.PREPARED if pending else SaveEpochState.APPLIED)
            self._event(binding.room, "new_save_epoch", evidence=evidence)
        elif existing["evidence"] != evidence:
            raise Conflict("Save epoch has different evidence")
        return SaveEpoch(epoch_id, room["receipt_boundary"], evidence, SaveEpochState.PREPARED if pending else SaveEpochState.APPLIED)

    async def finish_save_epoch(self, binding: Binding, epoch_id: str, *, applied: bool) -> None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(epoch_id, str, "epoch_id")
        ledger_schema._validate(applied, bool, "applied")
        await self._submit(self._finish_save_epoch, (binding, epoch_id, applied))

    def _finish_save_epoch(self, binding, epoch_id, applied):
        from doom_eap.runtime import ledger_schema

        row = self._binding(binding)
        state = SaveEpochState.APPLIED if applied else SaveEpochState.ABORTED
        existing = self._connection.execute(f"SELECT state FROM save_epochs WHERE {ledger_schema._ROOM_WHERE} AND epoch_id=?",
                                             (*ledger_schema._room_values(binding.room), epoch_id)).fetchone()
        if existing is None or existing["state"] not in (SaveEpochState.PREPARED, state):
            raise Conflict("Save epoch has a different outcome")
        if existing["state"] == state:
            return
        self._connection.execute(f"UPDATE save_epochs SET state=? WHERE {ledger_schema._ROOM_WHERE} AND epoch_id=? AND state='prepared'",
                                 (state, *ledger_schema._room_values(binding.room), epoch_id))
        self._end_context(row["active_context_id"])
        self._update("rooms", binding.room, {"active_context_id": None}, row["revision"])
        self._event(binding.room, "save_epoch_finished", new_state=state)

    async def save_epoch(self, room: RoomKey) -> SaveEpoch | None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        return await self._submit(self._read_save_epoch, (room,), False)

    def _read_save_epoch(self, room):
        from doom_eap.runtime import ledger_schema

        row = self._connection.execute(
            f"SELECT * FROM save_epochs WHERE {ledger_schema._ROOM_WHERE} AND state<>'aborted' ORDER BY created_at DESC LIMIT 1", ledger_schema._room_values(room),
        ).fetchone()
        return SaveEpoch(row["epoch_id"], row["receipt_boundary"], row["evidence"], SaveEpochState(row["state"])) if row else None

    async def receipts(self, room: RoomKey, start: int, limit: int) -> tuple[NetworkReceipt, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(start, int, "start")
        _page_limit(limit)
        return await self._submit(self._read_receipts, (room, start, limit), False)

    def _read_receipts(self, room, start, limit):
        from doom_eap.runtime import ledger_schema

        rows = self._connection.execute(
            f"SELECT item, location, player, flags FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index>=? ORDER BY ap_index LIMIT ?",
            (*ledger_schema._room_values(room), start, limit),
        ).fetchall()
        return tuple(NetworkReceipt(*row) for row in rows)

    async def satisfy(self, binding: Binding, indices: tuple[int, ...], evidence: bytes) -> Commit:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(binding, Binding)
        ledger_schema._validate(indices, tuple[int, ...])
        ledger_schema._validate(evidence, bytes)
        return await self._submit(self._satisfy, (binding, indices, evidence))

    def _satisfy(self, binding, indices, evidence):
        from doom_eap.runtime import ledger_schema

        self._binding(binding)
        decisions = []
        for index in indices:
            row = self._connection.execute(f"SELECT state, revision FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index=?",
                                           (*ledger_schema._room_values(binding.room), index)).fetchone()
            if row is not None and row["state"] == ReceiptState.RECEIVED:
                decisions.append(ReceiptDecision(index, ReceiptState.SATISFIED, None, evidence, row["revision"]))
        self._changes(binding.room, (), decisions)
        return self._commit(binding.room)

    async def capacity_grant_available(self, room, plan):
        return await self._submit(self._capacity_grant_available, (room, plan), False)

    def _capacity_grant_available(self, room, plan):
        from doom_eap.runtime import ledger_schema

        key = ledger_schema._room_values(room)
        paid = self._connection.execute(
            f"SELECT 1 FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index=? AND state='satisfied' "
            f"UNION ALL SELECT 1 FROM commands c WHERE {ledger_schema._ROOM_WHERE} AND effect_key=? "
            "AND (state='confirmed' OR resolution='accepted_by_player' OR "
            "(command_id<>? AND command_id IS NOT ? AND attempt_count>0 AND state NOT IN ('stale','rejected') "
            f"AND NOT ({_SUPERSEDED_COMMAND}))) LIMIT 1",
            (*key, plan.receipt_index, *key, plan.effect_key, plan.command_id, plan.supersedes_id)).fetchone()
        return paid is None

    async def retained_attempt_result(self, room, command_id, number):
        return await self._submit(self._retained_attempt_result, (room, command_id, number), False)

    def _retained_attempt_result(self, room, command_id, number):
        from doom_eap.runtime import ledger_schema

        row = self._connection.execute(
            f"SELECT evidence FROM events WHERE {ledger_schema._ROOM_WHERE} AND command_id=? AND attempt_no=? "
            "AND kind='attempt_changed' AND length(evidence)>0 ORDER BY length(evidence) DESC, sequence DESC LIMIT 1",
            (*ledger_schema._room_values(room), command_id, number)).fetchone()
        return row[0] if row else b""

    async def saved_context(self, room: RoomKey, context_id: str) -> Context | None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(context_id, str, "context_id")
        return await self._submit(self._read_context, (room, context_id), False)

    def _read_context(self, room, context_id):
        from doom_eap.runtime import ledger_schema

        row = self._connection.execute(
            f"SELECT * FROM contexts WHERE {ledger_schema._ROOM_WHERE} AND context_id=?",
            (*ledger_schema._room_values(room), context_id),
        ).fetchone()
        if row is None:
            return None
        binding = Binding(room, row["writer_epoch"], row["connection_id"])
        return Context(context_id, binding, row["pid"], row["process_created"], row["native_instance"],
                       row["campaign"], row["map_name"], row["save_id"], row["load_id"],
                       row["native_generation"], row["save_binding_id"])

    def _read_room(self, room):
        row = self._room(room)
        if row is None:
            return None
        return Room(
            room,
            row["compatibility_revision"],
            Authority(row["authority"]),
            row["receipt_boundary"],
            row["active_binding"],
            row["active_context_id"],
            row["activation_event_sequence"],
            row["blocked_reason"],
            row["revision"],
        )

    def _command(self, room, command_id):
        from doom_eap.runtime import ledger_schema

        return self._connection.execute(
            f"SELECT * FROM commands WHERE {ledger_schema._ROOM_WHERE} AND command_id=?",
            (*ledger_schema._room_values(room), command_id),
        ).fetchone()

    async def command(self, room: RoomKey, command_id: str) -> CommandRow | None:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(command_id, str, "command_id")
        return await self._submit(self._read_command, (room, command_id), False)

    def _read_command(self, room, command_id):
        row = self._command(room, command_id)
        return self._command_row(row) if row is not None else None

    @staticmethod
    def _command_row(row):
        from doom_eap.runtime import ledger_schema

        values = {name: row[name] for name in ledger_schema._COMMAND_FIELDS}
        values.update(replay=ReplayPolicy(row["replay"]), required=bool(row["required"]))
        return CommandRow(
            CommandPlan(**values),
            CommandState(row["state"]),
            row["revision"],
            row["attempt_count"],
            row["next_eligible_at"],
            row["result"],
            row["reason"],
            Resolution(row["resolution"]) if row["resolution"] is not None else None,
            row["replacement_id"],
        )

    async def commands(
        self, room: RoomKey, states: tuple[CommandState, ...], after_id: str | None, limit: int,
        *, unresolved_only: bool = False,
    ) -> tuple[CommandRow, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(states, tuple[CommandState, ...])
        ledger_schema._validate(after_id, str | None, "after_id")
        ledger_schema._validate(unresolved_only, bool, "unresolved_only")
        _page_limit(limit)
        return await self._submit(self._read_commands, (room, states, after_id, limit, unresolved_only), False)

    def _read_commands(self, room, states, after_id, limit, unresolved_only):
        from doom_eap.runtime import ledger_schema

        placeholders = ",".join("?" for _ in states)
        resolution_filter = f"AND resolution IS NULL AND NOT ({_SUPERSEDED_COMMAND}) " if unresolved_only else ""
        rows = self._connection.execute(
            f"SELECT * FROM commands c WHERE {ledger_schema._ROOM_WHERE} AND state IN ({placeholders}) "
            f"{resolution_filter}AND command_id>? ORDER BY command_id LIMIT ?",
            (*ledger_schema._room_values(room), *states, after_id or "", limit),
        ).fetchall()
        return tuple(self._command_row(row) for row in rows)

    async def sources(self, room: RoomKey, after_id: str | None, limit: int) -> tuple[EffectSource, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(after_id, str | None, "after_id")
        _page_limit(limit)
        return await self._submit(self._read_sources, (room, after_id, limit), False)

    def _read_sources(self, room, after_id, limit):
        from doom_eap.runtime import ledger_schema

        rows = self._connection.execute(
            f"SELECT * FROM effect_sources WHERE {ledger_schema._ROOM_WHERE} AND source_id>? ORDER BY source_id LIMIT ?",
            (*ledger_schema._room_values(room), after_id or "", limit),
        ).fetchall()
        return tuple(EffectSource(row["source_id"], SourceKind(row["kind"]), row["source_key"], row["evidence"])
                     for row in rows)

    async def attempts(self, room: RoomKey, command_id: str, after_number: int, limit: int) -> tuple[AttemptRow, ...]:
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(command_id, str, "command_id")
        ledger_schema._validate(after_number, int, "after_number")
        _page_limit(limit)
        return await self._submit(self._read_attempts, (room, command_id, after_number, limit), False)

    def _read_attempts(self, room, command_id, after_number, limit):
        from doom_eap.runtime import ledger_schema

        rows = self._connection.execute(
            f"SELECT * FROM attempts WHERE {ledger_schema._ROOM_WHERE} AND command_id=? AND attempt_no>? ORDER BY attempt_no LIMIT ?",
            (*ledger_schema._room_values(room), command_id, after_number, limit),
        ).fetchall()
        return tuple(AttemptRow(
            Attempt(row["command_id"], row["attempt_no"], row["request_id"],
                    Binding(room, row["writer_epoch"], row["connection_id"]), row["context_id"],
                    row["envelope"], row["deadline_at"], reference=row["reference"]),
            row["envelope_hash"], row["prepared_at"], row["acceptance"], row["result"], row["completed_at"], row["revision"],
        ) for row in rows)

    async def items(
        self, room: RoomKey, after_index: int, limit: int, *,
        since: int | None = None, watermark: int | None = None,
        before_index: int | None = None, newest_first: bool = False,
        blocked_only: bool = False,
    ) -> ItemPage:
        """Rows are current; pin the first watermark while paging, then poll since it from index -1."""
        from doom_eap.runtime import ledger_schema

        ledger_schema._validate(room, RoomKey)
        ledger_schema._validate(after_index, int, "after_index")
        ledger_schema._validate(since, int | None, "since")
        ledger_schema._validate(watermark, int | None, "watermark")
        ledger_schema._validate(before_index, int | None, "before_index")
        ledger_schema._validate(newest_first, bool, "newest_first")
        ledger_schema._validate(blocked_only, bool, "blocked_only")
        _page_limit(limit)
        if after_index < -1 or (since is not None and watermark is not None and since > watermark):
            raise InvalidRecord("invalid items cursor or watermark")
        return await self._submit(self._items, (room, after_index, limit, since, watermark, before_index, newest_first, blocked_only), False)

    def _items(self, room, after_index, limit, since, watermark, before_index, newest_first, blocked_only):
        stored_room = self._room(room)
        current = self._commit(room).event_sequence if stored_room is not None else 0
        if watermark is None:
            watermark = current
        if watermark > current or (since is not None and since > watermark):
            raise InvalidRecord("items watermark is ahead of this room")
        if stored_room is None:
            return ItemPage((), watermark)
        receipts = self._item_receipts(room, after_index, limit, since, watermark, before_index, newest_first,
                                       blocked_only and stored_room["blocked_reason"] is None)
        return ItemPage(tuple(self._item(room, receipt, stored_room["blocked_reason"], watermark)
                              for receipt in receipts), watermark)

    def _item_receipts(self, room, after_index, limit, since, watermark, before_index, newest_first, blocked_only):
        from doom_eap.runtime import ledger_schema

        order = "DESC" if newest_first else "ASC"
        cursor = "AND ap_index<?" if before_index is not None else ""
        upper = (before_index,) if before_index is not None else ()
        if since is None:
            blocked, arguments = self._blocked_items_filter(room, blocked_only)
            return self._connection.execute(
                f"SELECT * FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index>? {cursor} "
                f"AND ap_index IN (SELECT receipt_index FROM events WHERE {ledger_schema._ROOM_WHERE} "
                f"AND kind='receipt_received' AND sequence<=?) {blocked} ORDER BY ap_index {order} LIMIT ?",
                (*ledger_schema._room_values(room), after_index, *upper, *ledger_schema._room_values(room), watermark, *arguments, limit),
            ).fetchall()
        keys = self._changed_items_sql()
        return self._connection.execute(
            f"SELECT * FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND ap_index>? {cursor} AND ap_index IN ({keys}) "
            f"ORDER BY ap_index {order} LIMIT ?",
            (*ledger_schema._room_values(room), after_index, *upper,
             *ledger_schema._room_values(room), since or 0, watermark,
             *ledger_schema._room_values(room), since or 0, watermark,
             *ledger_schema._room_values(room), *ledger_schema._room_values(room), since or 0, watermark, limit),
        ).fetchall()

    @staticmethod
    def _blocked_items_filter(room, blocked_only):
        from doom_eap.runtime import ledger_schema

        if not blocked_only:
            return "", ()
        return (f"""AND (state='rejected' OR ap_index IN (
            SELECT receipt_index FROM commands c WHERE {ledger_schema._ROOM_WHERE} AND required=1 AND resolution IS NULL
            AND state IN ('effect_unknown','rejected') AND NOT ({_SUPERSEDED_COMMAND})))""",
                ledger_schema._room_values(room))

    @staticmethod
    def _changed_items_sql():
        from doom_eap.runtime import ledger_schema

        return f"""SELECT receipt_index FROM events WHERE {ledger_schema._ROOM_WHERE}
            AND sequence>? AND sequence<=? AND receipt_index IS NOT NULL
            UNION SELECT c.receipt_index FROM commands c JOIN events e ON e.command_id=c.command_id
            WHERE e.seed=? AND e.team=? AND e.slot=? AND e.generation_fp=? AND e.sequence>? AND e.sequence<=?
            AND c.receipt_index IS NOT NULL
            UNION SELECT ap_index FROM receipts WHERE {ledger_schema._ROOM_WHERE} AND EXISTS
                (SELECT 1 FROM events WHERE {ledger_schema._ROOM_WHERE} AND sequence>? AND sequence<=? AND kind IN ('history_conflict', 'history_restored'))"""

    def _item(self, room, receipt, blocked_reason, watermark):
        from doom_eap.runtime import ledger_schema

        commands = self._connection.execute(
            f"""SELECT c.* FROM commands c WHERE {ledger_schema._ROOM_WHERE} AND receipt_index=? AND required=1
            AND resolution IS NOT 'replaced'
            AND NOT ({_SUPERSEDED_COMMAND})
            ORDER BY ordinal, command_id""",
            (*ledger_schema._room_values(room), receipt["ap_index"]),
        ).fetchall()
        status, reason, actions = _item_status(receipt, commands, blocked_reason)
        resolution = Resolution.ACCEPTED_BY_PLAYER if any(
            command["resolution"] == Resolution.ACCEPTED_BY_PLAYER for command in commands) else None
        code = _item_reason(status, receipt, commands, blocked_reason, resolution)
        revision = receipt["revision"] + sum(command["revision"] for command in commands)
        return ItemRow(receipt["ap_index"], receipt["item"], receipt["player"], status, reason, actions,
                       watermark, code, revision, resolution, receipt["flags"], receipt["received_at"])


def _item_reason(status, receipt, commands, blocked_reason, resolution):
    if blocked_reason is not None:
        return ItemReason.ROOM_BLOCKED
    if status is ItemStatus.BLOCKED:
        uncertain = any(command["state"] == CommandState.EFFECT_UNKNOWN and command["resolution"] is None
                        for command in commands)
        return ItemReason.EFFECT_UNKNOWN if uncertain else ItemReason.REJECTED
    if status is ItemStatus.WAITING:
        return _waiting_item_reason(receipt, commands)
    if resolution is not None:
        return ItemReason.PLAYER_RESOLVED
    if status is ItemStatus.RECEIVED:
        return ItemReason.CONTEXT if receipt["item"] in GATE_KEY_TO_MAP else ItemReason.PLANNING
    return ItemReason.NONE


def _waiting_item_reason(receipt, commands):
    pending = _pending_item_command(commands)
    if pending is None:
        return ItemReason.EXECUTION if receipt["state"] == ReceiptState.DEFERRED else ItemReason.PLANNING
    if pending["reason"] == MASTERY_MOD_MISSING:
        return ItemReason.MASTERY_MOD_MISSING
    dependency = next((command for command in commands if command["command_id"] == pending["predecessor_id"]), None)
    if dependency is not None and dependency["state"] != CommandState.CONFIRMED and dependency["resolution"] is None:
        return ItemReason.DEPENDENCY
    return ItemReason.CONFIRMATION if pending["state"] == CommandState.DISPATCHED else ItemReason.EXECUTION


def _item_status(receipt, commands, blocked_reason):
    if blocked_reason is not None:
        return ItemStatus.BLOCKED, blocked_reason, ()
    blocked = next((command for command in commands if command["resolution"] is None
                    and command["state"] in ("rejected", "effect_unknown")), None)
    if blocked is not None:
        return _blocked_item(blocked)
    if receipt["state"] == "rejected":
        return ItemStatus.BLOCKED, receipt["reason"] or "receipt rejected", ()
    return _item_progress(receipt, commands)


def _blocked_item(command):
    reason = command["reason"] or command["state"].replace("_", " ")
    if _uncertain_capacity(command):
        return ItemStatus.BLOCKED, reason, (ItemAction(ResolutionAction.MARK_AS_RECEIVED, command["command_id"], command["revision"]),)
    if command["state"] == "effect_unknown":
        reason += "; trying again may duplicate the effect"
    actions = tuple(ItemAction(action, command["command_id"], command["revision"]) for action in ResolutionAction)
    return ItemStatus.BLOCKED, reason, actions


def _uncertain_capacity(command):
    return (command["state"] == CommandState.EFFECT_UNKNOWN and command["required"]
            and command["kind"] == "command" and command["effect_key"].startswith("7770092:"))


def _item_progress(receipt, commands):
    pending = _pending_item_command(commands)
    if pending is not None:
        return ItemStatus.WAITING, pending["reason"] or pending["state"], ()
    if receipt["state"] == "satisfied" or commands:
        return ItemStatus.DELIVERED, receipt["reason"], ()
    if receipt["state"] in ("deferred", "planned"):
        return ItemStatus.WAITING, receipt["reason"] or "waiting for a plan", ()
    return ItemStatus.RECEIVED, receipt["reason"], ()


def _pending_item_command(commands):
    return next((command for command in commands if command["state"] != CommandState.CONFIRMED
                 and command["resolution"] != Resolution.ACCEPTED_BY_PLAYER), None)


def _page_limit(limit):
    from doom_eap.runtime import ledger_schema

    ledger_schema._validate(limit, int, "limit")
    if not 1 <= limit <= 256:
        raise InvalidRecord("page limit must be between 1 and 256")
