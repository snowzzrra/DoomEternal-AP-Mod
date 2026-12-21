#!/usr/bin/env python3
"""Build scoped, reward-free overrides for proven Mission Challenges."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

from doom_eap.contracts.challenge_registry import load_challenge_registry

ROOT = Path(__file__).resolve().parent.parent.parent
CHILD_SOURCE_OWNER = "gameresources"
CHILD_TARGET_OWNER = "gameresources"
AGGREGATE_SOURCE_OWNER = "gameresources_patch2"
AGGREGATE_TARGET_OWNER = "gameresources_patch2"
AGGREGATE_LIST_PATH = "missionchallengelist/missionchallenge/main.decl"
AGGREGATE_LIST_SHA256 = "e4528a4751e40f1237224989c0357df4bdd8d0f6d86fee8c502eeed5ff393ff4"
DHB_MISSION_KEY = "e1m4"
PLAN_B_REGISTRATIONS = (
    {"mission_key": DHB_MISSION_KEY, "label": "DHB"},
    {"mission_key": "e3m2_hell", "label": "Nekravol"},
    {"mission_key": "e3m2_hell_b", "label": "Nekravol II"},
)
REWARD_FIELD = """\t\tcurrencyToGive = {
\t\t\tnum = 0;
\t\t}
"""


def _source(owner: str, path: str, expected_sha256: str) -> str:
    source = ROOT / "vanilla_decls" / "owners" / owner / "generated" / "decls" / path
    payload = source.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"Mission Challenge vanilla owner hash drift for {path}: {actual}")
    return payload.decode("utf-8")


def _assert_reward_owner_registry_paths(currencies, entries, hashes, owners):
    registry_paths = set(entry["completion_owner"]["path"] for entry in entries)
    if len(entries) != len(registry_paths) or len(set(entry["location_id"] for entry in entries)) != len(entries):
        raise ValueError("Mission Challenge entries have non-unique paths or location IDs")
    if owners != {"unlockable/mission_challenge/challenge_base.decl"}:
        raise ValueError("refusing an unscoped Mission Challenge reward override")
    if len(hashes) != 1 or currencies != {"CURRENCY_PRAETOR_UPGRADE"}:
        raise ValueError("Mission Challenge reward owner contract drift")
    base = _source(CHILD_SOURCE_OWNER, next(iter(owners)), next(iter(hashes)))
    if base.count("CURRENCY_PRAETOR_UPGRADE") != 1 or base.count("currencyToGive") != 1:
        raise ValueError("inherited Mission Challenge Suit Point reward is ambiguous")


def _assert_reward_owner(entries: list[dict]) -> None:
    owners = {entry["reward_owner"]["inherited_path"] for entry in entries}
    hashes = {entry["reward_owner"]["sha256"] for entry in entries}
    currencies = {entry["reward_owner"]["currency"] for entry in entries}
    _assert_reward_owner_registry_paths(currencies, entries, hashes, owners)


def _assert_proven_observer() -> None:
    bridge = (ROOT / "doom_eap" / "runtime" / "bridge_saves.py").read_text(encoding="utf-8")
    send = ("check_mission_challenge_locations", "unlockable_record_complete")
    core = ("def observe_core(", "READ_UNLOCKABLES", "_validate_frame", "observe_core_checks", "_store_core_checks")
    save = ("read_mission_challenge_records", "observe_mission_challenges", "mission_challenge_records")
    if not any(all(token in bridge for token in (*send, *path)) for path in (core, save)):
        raise ValueError("refusing to strip challenge rewards without an observer and check publisher")


def _block_end(source: str, start: int) -> int:
    opening = source.find("{", start)
    if opening < 0:
        raise ValueError("DECL block has no opening brace")
    depth = 0
    for offset in range(opening, len(source)):
        if source[offset] == "{":
            depth += 1
        elif source[offset] == "}":
            depth -= 1
            if depth == 0:
                return offset + 1
    raise ValueError("DECL block has unbalanced braces")


def _level_blocks(source: str) -> list[tuple[int, int, int, str]]:
    level_list = re.search(r"\blevelList\s*=\s*\{", source)
    if not level_list:
        raise ValueError("Mission Challenge list has no levelList")
    level_end = _block_end(source, level_list.start())
    body_start = source.find("{", level_list.start()) + 1
    blocks: list[tuple[int, int, int, str]] = []
    for match in re.finditer(r"(?m)^(\s*)item\[(\d+)\]\s*=\s*\{", source[body_start:level_end]):
        start = body_start + match.start()
        end = _block_end(source, start)
        if end > level_end:
            raise ValueError("Mission Challenge level item escapes levelList")
        blocks.append((int(match.group(2)), start, end, source[start:end]))
    if not blocks:
        raise ValueError("Mission Challenge list has no level items")
    return blocks


def _challenge_paths(block: str) -> tuple[str, ...]:
    challenge = re.search(r"\bchallenges\s*=\s*\{", block)
    if not challenge:
        return ()
    end = _block_end(block, challenge.start())
    return tuple(re.findall(
        r'(?m)^\s*item\[\d+\]\s*=\s*"([^"]+)";',
        block[challenge.start():end],
    ))


def _aggregate_contracts_challenges(registry):
    challenges = registry["mission_challenges"]
    contracts = []
    for aggregate in registry["all_mission_challenges"]:
        mission_key = aggregate["mission_key"]
        entries = [
            entry for entry in challenges
            if entry.get("mission_key") == mission_key
            or entry["signal"]["unlockable"].split("/")[1] == mission_key
        ]
        children = {entry["location_id"] for entry in entries}
        if children != set(aggregate["signal"]["children"]):
            raise ValueError(f"{aggregate['name']}: aggregate child discovery drift")
        unlockables = tuple(entry["signal"]["unlockable"] for entry in entries)
        if not unlockables or len(unlockables) != len(set(unlockables)):
            raise ValueError(f"{aggregate['name']}: aggregate unlockable set is invalid")
        contracts.append({
            "name": aggregate["name"],
            "mission_key": mission_key,
            "location_id": aggregate["location_id"],
            "unlockables": unlockables,
        })
    return contracts


def _aggregate_contracts(registry: dict) -> list[dict]:
    contracts = _aggregate_contracts_challenges(registry)
    if not contracts:
        raise ValueError("Mission Challenge registry has no aggregate contracts")
    return contracts


def _plan_b_registration_contracts(registry: dict) -> tuple[dict, ...]:
    contracts_by_mission = {
        contract["mission_key"]: contract for contract in _aggregate_contracts(registry)
    }
    contracts = []
    for plan in PLAN_B_REGISTRATIONS:
        contract = contracts_by_mission.get(plan["mission_key"])
        if contract is None:
            raise ValueError(f"{plan['label']} Mission Challenge registration contract is missing")
        if len(contract["unlockables"]) != 3:
            raise ValueError(
                f"{plan['label']} must retain exactly three real AP challenge children"
            )
        real_challenges = contract["unlockables"]
        contracts.append({**contract, "plan": plan, "real_challenges": real_challenges})
    return tuple(contracts)


def _plan_b_registration_override(registry: dict) -> tuple[str, tuple[dict, ...]]:
    # skip the automatic battery change; keep all three challenge entries, since a fourth breaks the engine array
    source = _source(
        AGGREGATE_SOURCE_OWNER,
        AGGREGATE_LIST_PATH,
        AGGREGATE_LIST_SHA256,
    ).replace("\r\n", "\n")
    contracts = _plan_b_registration_contracts(registry)
    audited_contracts = []
    for contract in contracts:
        expected = tuple(contract["real_challenges"])
        matches = [
            (index, block)
            for index, _, _, block in _level_blocks(source)
            if _challenge_paths(block) == expected and "_dev_" not in block
        ]
        if len(matches) != 1:
            raise ValueError(
                f"{contract['name']}: canonical registration count is {len(matches)}"
            )
        level_index, _ = matches[0]
        audited_contracts.append({
            **{key: value for key, value in contract.items() if key != "plan"},
            "level_index": level_index,
            "real_challenges": expected,
            "dummy": None,
            "native_suppression_required": "challenge::available()",
        })
    return source, tuple(audited_contracts)


def _reward_free_override(entry: dict) -> str:
    owner = entry["completion_owner"]
    source = _source(
        CHILD_SOURCE_OWNER,
        owner["path"],
        owner["sha256"],
    ).replace("\r\n", "\n")
    signal = entry["signal"]
    required = (
        'inherit = "mission_challenge/challenge_base";',
        f'completionStat = "{owner["completion_stat"]}";',
        f'stat = "{signal["rule_0_statname"]}";',
        "count = ",
    )
    for snippet in required:
        if source.count(snippet) != 1:
            raise ValueError(f"{entry['name']}: native owner drift for {snippet!r}")
    if "currencyToGive" in source or "CURRENCY_PRAETOR_UPGRADE" in source:
        raise ValueError(f"{entry['name']}: child owner unexpectedly defines a reward")
    edit = "\tedit = {\n"
    if source.count(edit) != 1:
        raise ValueError(f"{entry['name']}: edit block is missing or ambiguous")
    override = source.replace(edit, edit + REWARD_FIELD, 1)
    if "CURRENCY_PRAETOR_UPGRADE" in override or override.count("currencyToGive") != 1:
        raise ValueError(f"{entry['name']}: scoped reward suppression failed")
    source_equivalent = override.replace(REWARD_FIELD, "", 1)
    if source_equivalent != source:
        raise ValueError(f"{entry['name']}: fields other than the inherited reward changed")
    return override


def build_mission_challenge_overrides(mod_root: Path) -> dict:
    registry = load_challenge_registry()
    entries = registry["mission_challenges"]
    _assert_reward_owner(entries)
    _assert_proven_observer()
    written_paths = []
    for entry in entries:
        relative = entry["completion_owner"]["path"]
        target = mod_root / CHILD_TARGET_OWNER / "generated" / "decls" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_reward_free_override(entry), encoding="utf-8", newline="\n")
        written_paths.append(target.as_posix())
    if len(written_paths) != len(entries) or len(written_paths) != len(set(written_paths)):
        raise ValueError("Mission Challenge override set is incomplete or has duplicates")
    aggregate_override, plan_b_contracts = _plan_b_registration_override(registry)
    aggregate_target = (
        mod_root
        / AGGREGATE_TARGET_OWNER
        / "generated"
        / "decls"
        / AGGREGATE_LIST_PATH
    )
    aggregate_target.parent.mkdir(parents=True, exist_ok=True)
    aggregate_target.write_text(aggregate_override, encoding="utf-8", newline="\n")
    written_paths.append(aggregate_target.as_posix())
    return {
        "child_owner": CHILD_TARGET_OWNER,
        "aggregate_owner": AGGREGATE_TARGET_OWNER,
        "challenge_count": len(entries),
        "location_ids": [entry["location_id"] for entry in entries],
        "registration_experiment": {
            "strategy": "canonical_three_challenges_native_reward_suppression",
            "source_owner": AGGREGATE_SOURCE_OWNER,
            "target_owner": AGGREGATE_TARGET_OWNER,
            "source_path": AGGREGATE_LIST_PATH,
            "mission_count": len(plan_b_contracts),
            "contracts": plan_b_contracts,
        },
        "written_paths": written_paths,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mod-root", type=Path, required=True)
    parser.add_argument("--audit-output", type=Path, required=True)
    args = parser.parse_args()
    audit = build_mission_challenge_overrides(args.mod_root)
    args.audit_output.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
