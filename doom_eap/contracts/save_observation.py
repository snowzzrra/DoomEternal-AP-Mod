"""Save candidates and native handshake values; neither implies active-slot proof."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NamedTuple


class CheckpointRecoveryState(Enum):
    READY = "ready"
    RECOVERING = "recovering"
    RESUME_PENDING = "resume_pending"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class CheckpointRecovery:
    state: CheckpointRecoveryState
    reason: str
    token: tuple[str, int] | None = None


class PrimarySaveSelection(NamedTuple):
    slot_directory: str
    path: Path
    mtime_ns: int

    @property
    def cache_key(self):
        return (self.slot_directory, str(self.path), self.mtime_ns)


class GameplaySaveEvidence(NamedTuple):
    state: str
    epoch: int
    slot_directory: str
    map_name: str
    provisional: bool = False
    native_safe: bool = False
    namespace: str = ""
    native_root: str = ""
    pid: int = 0
    process_created: str = ""
    instance_id: str = ""
    source_file: str = ""


@dataclass(frozen=True)
class SaveSelectionSnapshot:
    slot: str | None = None
    path: str | None = None
    token: int | None = None
    native_evidence_epoch: int | None = None


@dataclass(frozen=True)
class SaveReadinessSnapshot:
    authoritative: bool = False
    slot: str | None = None
    evidence_epoch: int | None = None
    load_epoch: int | None = None
    frozen: bool = True


@dataclass(frozen=True)
class SaveCandidateDecision:
    """Next observation step; never an accepted runtime-map transition."""

    action: str
    reason: str | None = None
    target_slot: str | None = None
    continued: PrimarySaveSelection | None = None
    reset_observation_slot: bool = False


@dataclass(frozen=True)
class MissionSelectObservation:
    map_name: str | None = None
    epoch: int | None = None


@dataclass(frozen=True)
class SaveProofDecision:
    action: str
    reason: str | None = None
    new_evidence: bool = False
    reset_observation_slot: bool = False


def admitted_evidence_matches(evidence, selection, namespace, pid, admission):
    return admitted_evidence_block(evidence, selection, namespace, pid, admission) is None


def admitted_evidence_block(evidence, selection, namespace, pid, admission):
    if not evidence or evidence.state != "gameplay":
        return "evidence_not_gameplay"
    if not selection:
        return "save_not_admitted"
    for field, expected in (("namespace", namespace), ("native_root", admission.get("native_root")),
                            ("pid", pid), ("instance_id", admission.get("instance_id")),
                            ("slot_directory", selection.slot_directory)):
        if not expected or getattr(evidence, field) != expected:
            return f"save_{field}_mismatch"
    if not admission.get("process_created") or str(evidence.process_created) != str(admission["process_created"]):
        return "save_process_created_mismatch"
    if Path(evidence.source_file.replace("\\", "/")).resolve() != selection.path.with_name("game.details").resolve():
        return "save_source_file_mismatch"
    return None


def unlockable_record_complete(record: Mapping, signal: Mapping) -> bool:
    expected_count = signal.get("rule_0_statCount")
    return (
        int(record.get("numUnlockableRules", -1)) == signal["numUnlockableRules"]
        and record.get("rule_0_statname") == signal["rule_0_statname"]
        and (
            expected_count is None
            or int(record.get("rule_0_statCount", -1)) >= expected_count
        )
        and int(record.get("rule_0_statDuration", -1))
        == signal["rule_0_statDuration"]
        and bool(record.get("rule_0_satisfied", False))
        is signal["rule_0_satisfied"]
        and bool(record.get("unlockableIsUnlocked", False))
        is signal["unlockableIsUnlocked"]
    )
