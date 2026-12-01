#!/usr/bin/env python3
"""Fail-closed map hooks for authored mission-completion publishers."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path

from doom_eap.content.content_catalog import load_content_catalog
from doom_eap.content.master_levels import load_master_levels
from doom_eap.contracts.publisher_contracts import (
    PublisherContract,
    map_publishers_for_owner,
)
from tools.maps.ap_map_generator import (
    entity_definition_index,
    extract_target_names,
    find_entity_block_bounds,
    find_matching_brace,
    generate_check_event,
    generate_event_relay,
    replace_targets_block,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _matching_brace(text: str, opening: int) -> int:
    try:
        return find_matching_brace(text, opening)
    except ValueError as error:
        raise ValueError("unbalanced DECL braces") from error


def _target_list(text: str, context: str) -> list[str]:
    count = re.search(r"\bnum\s*=\s*(\d+);", text)
    if not count:
        raise ValueError(f"{context}: target list has no count")
    targets = re.findall(r'item\[\d+\]\s*=\s*"([^"]+)";', text)
    if len(targets) != int(count.group(1)):
        raise ValueError(f"{context}: target count drift")
    return targets


def _hell_node_value_bounds(text: str, node_id: int) -> tuple[int, int]:
    marker = f"id = {node_id};"
    if text.count(marker) != 1:
        raise ValueError("Hell native owner node is missing or duplicated")
    node_marker = text.index(marker)
    node_start = text.rfind("item[", 0, node_marker)
    if node_start < 0:
        raise ValueError("Hell native owner node container is missing")
    node_opening = text.find("{", node_start, node_marker)
    node_end = _matching_brace(text, node_opening)
    node = text[node_start:node_end]
    if "className = \"idLogicNodeModelEntityActivate\";" not in node:
        raise ValueError("Hell native owner node class drift")
    value_match = re.search(r"\bvalue\s*=\s*\{", node)
    if not value_match or len(re.findall(r"\bvalue\s*=\s*\{", node)) != 1:
        raise ValueError("Hell native owner target list is missing or duplicated")
    start = node_start + value_match.start()
    opening = node_start + value_match.end() - 1
    return start, _matching_brace(text, opening)


def _render_hell_target_list(original: str, targets: list[str]) -> str:
    newline = "\r\n" if "\r\n" in original else "\n"
    value_match = re.match(r"(\s*)value\s*=\s*\{", original)
    if not value_match:
        raise ValueError("Hell target list formatting drift")
    indent = value_match.group(1)
    child = indent + "\t"
    item = child + "\t"
    return (
        f"{indent}value = {{{newline}"
        f"{child}num = {len(targets)};{newline}"
        + "".join(
            f'{item}item[{index}] = "{target}";{newline}'
            for index, target in enumerate(targets)
        )
        + f"{child}}}"
    )


def _patch_hell_ap_check(contract, retained_overrides, root):
    if retained_overrides is None:
        source = root / contract["source_path"]
        raw = source.read_bytes()
        source_sha = _sha256(raw)
        if source_sha != contract["source_sha256"]:
            raise ValueError(f"Hell source hash mismatch: {source}")
        text = raw.decode("utf-8")
        start, end = _hell_node_value_bounds(text, contract["node_id"])
        before = _target_list(text[start:end], "Hell native owner")
        if before != contract["original_targets"]:
            raise ValueError(f"Hell native owner target drift: {before}")
        after = [contract["ap_check"], *before]
        result = text[:start] + _render_hell_target_list(text[start:end], after) + text[end:]
        override_raw = result.encode("utf-8")
    else:
        try:
            override_raw = retained_overrides[contract["override_path"]]
        except KeyError as exc:
            raise ValueError(f"missing retained Hell override: {contract['override_path']}") from exc
        if not contract["override_sha256"]:
            raise ValueError("Hell retained override has no pinned hash")
        result = override_raw.decode("utf-8")
        start, end = _hell_node_value_bounds(result, contract["node_id"])
        before = contract["original_targets"]
        after = _target_list(result[start:end], "Hell retained override")
        if after != [contract["ap_check"], *before]:
            raise ValueError(f"Hell retained override target drift: {after}")
        source_sha = None
    if result.count(contract["ap_check"]) != 1:
        raise ValueError("Hell AP target was not inserted exactly once")
    return after, before, override_raw, source_sha


def _patch_hell(
    contract: dict, root: Path, mod_root: Path,
    *, retained_overrides: Mapping[str, bytes] | None = None,
) -> dict:
    after, before, override_raw, source_sha = _patch_hell_ap_check(contract, retained_overrides, root)
    override_sha = _sha256(override_raw)
    expected_override = contract["override_sha256"]
    if expected_override and override_sha != expected_override:
        raise ValueError("Hell override hash mismatch")
    output = mod_root / contract["override_path"]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(override_raw)
    return {
        "source_path": contract["source_path"],
        "override_path": contract["override_path"],
        "source_sha256": source_sha,
        "expected_source_sha256": contract["source_sha256"],
        "override_sha256": override_sha,
        "expected_override_sha256": expected_override or override_sha,
        "before_targets": before,
        "after_targets": after,
        "changed_lists": 1 if retained_overrides is None else 0,
    }


def _source_map_text(contract: dict, root: Path, source_maps: Mapping[str, str] | None) -> str:
    if source_maps is None:
        return (root / contract["source_path"]).read_text(encoding="utf-8")
    try:
        source = source_maps[contract["map_key"]]
    except KeyError as exc:
        raise ValueError(f"missing Mission Complete source map: {contract['map_key']}") from exc
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _patch_exultia_owner(contract, generated_map, publishers, source_sha):
    text = generated_map.read_text(encoding="utf-8")
    if text.count(f"entityDef {contract['owner']}") != 1:
        raise ValueError("Exultia native owner is missing or duplicated")
    bounds = find_entity_block_bounds(text, contract["owner"])
    if bounds is None:
        raise ValueError("Exultia native owner is missing")
    block = text[bounds[0]:bounds[1]]
    if _sha256(block.encode("utf-8")) != source_sha:
        raise ValueError("Exultia generated native owner drift")
    for snippet in contract["required_snippets"]:
        if snippet not in block:
            raise ValueError(f"Exultia native owner drift: missing {snippet}")
    before = extract_target_names(block)
    if before != contract["original_targets"]:
        raise ValueError(f"Exultia native owner target drift: {before}")
    compiled = None
    if contract["patch_strategy"] == "deferred_publishers":
        compiled = compile_publishers(map_publishers_for_owner(
            publishers, contract["map_key"], contract["owner"]
        ))
        if compiled["preserved_native_targets"] != before:
            raise ValueError(f"{contract['map_key']}: native transition target drift")
    after = compiled["owner_targets"] if compiled else [contract["ap_check"], *before]
    patched = replace_targets_block(block, after)
    result = text[:bounds[0]] + patched + text[bounds[1]:]
    return after, before, compiled, result


def _patch_exultia(contract: dict, root: Path, generated_map: Path,
                    publishers: tuple[PublisherContract, ...] = (),
                    *, source_maps: Mapping[str, str] | None = None) -> dict:
    source = _source_map_text(contract, root, source_maps)
    source_bounds = find_entity_block_bounds(source, contract["owner"])
    if source_bounds is None or source.count(f"entityDef {contract['owner']}") != 1:
        raise ValueError("Exultia native owner is missing or duplicated in source")
    source_block = source[source_bounds[0]:source_bounds[1]]
    source_sha = _sha256(source_block.encode("utf-8"))
    expected_source = contract["source_sha256"]
    if expected_source and source_sha != expected_source:
        raise ValueError("Exultia source owner hash mismatch")
    after, before, compiled, result = _patch_exultia_owner(contract, generated_map, publishers, source_sha)
    if compiled:
        result = result.rstrip() + "\n" + compiled["entities"]
    generated_map.write_text(result, encoding="utf-8", newline="")
    audit = {
        "source_path": contract["source_path"],
        "source_sha256": source_sha,
        "expected_source_sha256": expected_source or source_sha,
        "before_targets": before,
        "after_targets": after,
        "changed_lists": 1,
    }
    if compiled:
        audit["publishers"] = compiled["publishers"]
        audit["preserved_native_targets"] = compiled["preserved_native_targets"]
    return audit


def _append_standard_event_target(path: Path, ap_check: str, location_id: int) -> None:
    text = path.read_text(encoding="utf-8")
    if f"entityDef {ap_check}" in text or f"AP_CHECK_EVENT_{location_id}" in text:
        raise ValueError(f"Mission Complete AP target already exists: {ap_check}")
    addition = (
        generate_event_relay(ap_check, location_id, "", include_notification=False)
        + generate_check_event(location_id)
    )
    path.write_text(text.rstrip() + "\n" + addition, encoding="utf-8", newline="")


def _render_relay(name: str, targets: list[str], delay: float, layer=None) -> str:
    items = "\n".join(
        f'\t\t\t\titem[{index}] = "{target}";'
        for index, target in enumerate(targets)
    )
    membership = f'\tlayers {{ "{layer}" }}\n' if layer else ""
    return f'''entity {{
{membership}\tentityDef {name} {{
\t\tinherit = "target/relay";
\t\tclass = "idTarget_Count";
\t\texpandInheritance = false;
\t\tpoolCount = 0;
\t\tpoolGranularity = 2;
\t\tnetworkReplicated = false;
\t\tdisableAIPooling = false;
\t\tedit = {{
\t\t\tcount = 1;
\t\t\ttargets = {{
\t\t\t\tnum = {len(targets)};
{items}
\t\t\t}}
\t\t\tdelay = {delay:.2f};
\t\t}}
\t}}
}}
'''


def _render_command(name: str, command: str) -> str:
    return f'''entity {{
\tentityDef {name} {{
\t\tclass = "idTarget_Command";
\t\texpandInheritance = false;
\t\tpoolCount = 0;
\t\tpoolGranularity = 2;
\t\tnetworkReplicated = false;
\t\tdisableAIPooling = false;
\t\tedit = {{
\t\t\tcommandText = "{command};";
\t\t}}
\t}}
}}
'''


def compile_publishers(publishers: tuple[PublisherContract, ...]) -> dict:
    """Compile deterministic, isolated marker/dump pipelines for one owner."""
    if not publishers:
        raise ValueError("terminal owner requires at least one publisher")
    ordered = tuple(sorted(publishers, key=lambda publisher: publisher.key))
    owner_targets: list[str] = []
    entities: list[str] = []
    audit: dict[str, dict] = {}
    native_targets: list[str] = []
    seen_entity_names: set[str] = set()
    for index, publisher in enumerate(ordered):
        triggers = publisher.triggers_for("map_event_file")
        if len(triggers) != 1:
            raise ValueError(f"{publisher.key}: compiler requires one map_event_file trigger")
        trigger = triggers[0]
        prefix = f"ap_publisher_{publisher.key}"
        relay = f"{prefix}_relay"
        marker = f"{prefix}_marker"
        dump_delay = f"{prefix}_dump_delay"
        dump = f"{prefix}_dump"
        names = {relay, marker, dump_delay, dump}
        if seen_entity_names & names:
            raise ValueError(f"{publisher.key}: generated publisher entity collision")
        seen_entity_names.update(names)
        owner_targets.append(relay)
        offset = index * 0.35
        entities.extend([
            _render_relay(relay, [marker, dump_delay], offset, trigger.get("layer")),
            _render_command(marker, f"echo {trigger['marker']}"),
            _render_relay(dump_delay, [dump], 0.10),
            _render_command(dump, f"condump {trigger['filename']}"),
        ])
        audit[publisher.key] = {
            "relay": relay,
            "marker_entity": marker,
            "dump_relay": dump_delay,
            "dump_entity": dump,
            "filename": trigger["filename"],
            "marker": trigger["marker"],
            "offset": offset,
        }
        for effect in publisher.effects:
            if effect["strategy"] == "preserved_native_target":
                native_targets.append(effect["target"])
    for native_target in dict.fromkeys(native_targets):
        native_relay = f"ap_publisher_preserved_{native_target}_relay"
        owner_targets.append(native_relay)
        entities.append(_render_relay(native_relay, [native_target], len(ordered) * 0.35 + 0.25))
    return {
        "owner_targets": owner_targets,
        "entities": "".join(entities),
        "publishers": audit,
        "preserved_native_targets": list(dict.fromkeys(native_targets)),
    }


def _patch_sentinel_prime_end_source_bounds(generated_map, mission, root, source_maps):
    source = _source_map_text(mission, root, source_maps)
    source_bounds = find_entity_block_bounds(source, mission["owner"])
    if source_bounds is None or source.count(f"entityDef {mission['owner']}") != 1:
        raise ValueError("Sentinel Prime terminal owner is missing or duplicated")
    source_block = source[source_bounds[0]:source_bounds[1]]
    source_sha = _sha256(source_block.encode("utf-8"))
    if source_sha != mission["source_sha256"]:
        raise ValueError("Sentinel Prime terminal owner hash mismatch")
    for snippet in mission["required_snippets"]:
        if snippet not in source_block:
            raise ValueError(f"Sentinel Prime terminal owner drift: missing {snippet}")
    if extract_target_names(source_block):
        raise ValueError("Sentinel Prime terminal unexpectedly has targets")

    text = generated_map.read_text(encoding="utf-8")
    bounds = find_entity_block_bounds(text, mission["owner"])
    if bounds is None or _sha256(text[bounds[0]:bounds[1]].encode("utf-8")) != source_sha:
        raise ValueError("generated Sentinel Prime terminal owner drift")
    return bounds, source_block, source_sha, text


def _patch_sentinel_prime_end(
    mission: dict,
    publishers: tuple[PublisherContract, ...],
    root: Path,
    generated_map: Path,
    *, source_maps: Mapping[str, str] | None = None,
) -> dict:
    bounds, source_block, source_sha, text = _patch_sentinel_prime_end_source_bounds(generated_map, mission, root, source_maps)
    native = source_block.replace(
        f"entityDef {mission['owner']}",
        f"entityDef {mission['native_owner']}",
        1,
    )
    relay = generate_event_relay(
        mission["owner"], mission["location_id"], "",
        include_notification=False,
    )
    relay_bounds = find_entity_block_bounds(relay, mission["owner"])
    if relay_bounds is None:
        raise ValueError("could not build Sentinel Prime terminal relay")
    compiled = compile_publishers(
        map_publishers_for_owner(publishers, mission["map_key"], mission["owner"])
    )
    if compiled["preserved_native_targets"] != [mission["native_owner"]]:
        raise ValueError("Sentinel Prime preserved native target contract drift")
    relay_block = replace_targets_block(
        relay[relay_bounds[0]:relay_bounds[1]],
        compiled["owner_targets"],
    )
    result = text[:bounds[0]] + relay_block + native + text[bounds[1]:]
    generated_map.write_text(
        result.rstrip() + "\n" + compiled["entities"],
        encoding="utf-8",
        newline="",
    )
    mission_publisher = next(
        publisher for publisher in publishers
        if publisher.key == "sentinel_prime_mission_complete"
    )
    event = mission_publisher.triggers_for("map_event_file")[0]
    return {
        "source_path": mission["source_path"],
        "source_sha256": source_sha,
        "owner": mission["owner"],
        "native_owner": mission["native_owner"],
        "runtime_map": "game/sp/e2m4_boss/e2m4_boss",
        "destination_map": "maps/game/hub/hub.map",
        "before_targets": [],
        "after_targets": compiled["owner_targets"],
        "location_id": mission["location_id"],
        "location_event_target": compiled["publishers"]["sentinel_prime_mission_complete"]["relay"],
        "event_file": event["filename"],
        "marker": event["marker"],
        "publishers": compiled["publishers"],
        "preserved_native_targets": compiled["preserved_native_targets"],
        "changed_lists": 1,
    }


def _patch_declared_terminal_text_block(bounds, map_key, owner, publishers, text):
    block = text[bounds[0]:bounds[1]]
    before = extract_target_names(block)
    compiled = compile_publishers(publishers)
    native_owner = f"{owner}_ap_native_transition"
    native_owner_pattern = rf"\bentityDef\s+{re.escape(native_owner)}\s*\{{"
    if native_owner in text and re.search(native_owner_pattern, text):
        return text, {
            "owner": owner,
            "before_targets": before,
            "after_targets": before,
            "publishers": compiled["publishers"],
            "preserved_native_targets": compiled["preserved_native_targets"],
            "changed_lists": 0,
        }
    terminal_class = re.search(r'\bclass\s*=\s*"([^"]+)";', block)
    is_level_transition = bool(terminal_class and terminal_class.group(1) == "idTarget_LevelTransition")
    if not is_level_transition and before == compiled["owner_targets"]:
        return text, {
            "owner": owner,
            "before_targets": before,
            "after_targets": compiled["owner_targets"],
            "publishers": compiled["publishers"],
            "preserved_native_targets": compiled["preserved_native_targets"],
            "changed_lists": 0,
        }
    if compiled["preserved_native_targets"] != before:
        raise ValueError(
            f"{map_key}: preserved terminal targets differ from vanilla: "
            f"{compiled['preserved_native_targets']} != {before}"
        )
    if is_level_transition:
        native_owner = f"{owner}_ap_native_transition"
        native_delay = f"{owner}_ap_native_delay"
        native = block.replace(f"entityDef {owner}", f"entityDef {native_owner}", 1)
        relay_entity = _render_relay(
            owner,
            [*compiled["owner_targets"], native_delay],
            0.0,
        )
        relay_bounds = find_entity_block_bounds(relay_entity, owner)
        if relay_bounds is None:
            raise ValueError(f"{map_key}: could not build terminal publisher relay")
        patched = relay_entity[relay_bounds[0]:relay_bounds[1]] + "\n" + native
        delay = max(compiled["publishers"].values(), key=lambda row: row["offset"])["offset"] + 0.25
        compiled["entities"] += _render_relay(native_delay, [native_owner], delay)
        compiled["native_owner"] = native_owner
        compiled["native_delay"] = native_delay
    else:
        patched = replace_targets_block(block, compiled["owner_targets"])
    result = (text[:bounds[0]] + patched + text[bounds[1]:]).rstrip() + "\n" + compiled["entities"]
    return result, {
        "owner": owner,
        "before_targets": before,
        "after_targets": compiled["owner_targets"],
        "publishers": compiled["publishers"],
        "preserved_native_targets": compiled["preserved_native_targets"],
        **({"native_owner": compiled["native_owner"], "native_delay": compiled["native_delay"]}
           if "native_owner" in compiled else {}),
        "changed_lists": 1,
    }


def _patch_declared_terminal_text(
    map_key: str,
    owner: str,
    publishers: tuple[PublisherContract, ...],
    text: str,
) -> tuple[str, dict]:
    index = entity_definition_index(text)
    if index.counts[owner] != 1:
        raise ValueError(f"{map_key}: terminal owner is missing or duplicated: {owner}")
    bounds = find_entity_block_bounds(text, owner, index=index)
    if bounds is None:
        raise ValueError(f"{map_key}: terminal owner block not found: {owner}")
    return _patch_declared_terminal_text_block(bounds, map_key, owner, publishers, text)


def patch_generated_map_text(map_key: str, text: str, mod_root: Path) -> tuple[str, dict]:
    """Apply catalog publisher contracts to one generated map text payload."""
    publishers = load_content_catalog(mod_root).publishers
    owners: dict[str, list[PublisherContract]] = {}
    for publisher in publishers:
        if publisher.map_key != map_key:
            continue
        for trigger in publisher.triggers:
            if trigger["strategy"] in {"terminal_owner", "map_event_file"}:
                group = owners.setdefault(trigger["owner"], [])
                if not any(existing.key == publisher.key for existing in group):
                    group.append(publisher)
    audits: dict[str, dict] = {}
    for owner, grouped in owners.items():
        text, audit = _patch_declared_terminal_text(
            map_key, owner, tuple(grouped), text
        )
        audits[f"{map_key}:{owner}"] = audit
    from tools.maps.ap_map_generator import apply_runtime_map_correctives
    text = apply_runtime_map_correctives(text, map_key)
    return text, audits


def _unrelated_entity_diff_count(before: str, after: str, owners: set[str]) -> int:
    if before == after:
        return 0

    def blocks(text: str) -> dict[str, str]:
        result = {}
        pattern = re.compile(r"entity\s*\{\s*entityDef\s+([^\s{]+)")
        for match in pattern.finditer(text):
            start = match.start()
            if start and (text[start - 1].isalnum() or text[start - 1] == "_"):
                continue
            opening = text.find("{", start)
            end = _matching_brace(text, opening)
            result[match[1]] = text[start:end]
        return result

    original = blocks(before)
    patched = blocks(after)
    return sum(
        original[name] != patched.get(name)
        for name in original
        if name not in owners
    )


def _patch_mission_complete_maps_audits(contract_items, generated_maps, mod_root, publisher_contracts, retained_overrides, root, source_maps):
    audits: dict[str, dict] = {}
    terminal_audit: dict | None = None
    for name, contract in contract_items.items():
        strategy = contract.get("patch_strategy")
        if strategy == "logic_node_targets":
            audit = _patch_hell(contract, root, mod_root, retained_overrides=retained_overrides)
        elif strategy in {"entity_targets", "deferred_publishers"}:
            audit = _patch_exultia(
                contract, root, generated_maps[contract["map_key"]], publisher_contracts,
                source_maps=source_maps,
            )
        elif strategy == "terminal_publishers":
            audit = _patch_sentinel_prime_end(
                contract,
                publisher_contracts,
                root,
                generated_maps[contract["map_key"]],
                source_maps=source_maps,
            )
            terminal_audit = audit
        else:
            raise ValueError(f"{name}: unknown Mission Complete patch strategy {strategy!r}")
        audits[name] = audit
    for name, contract in contract_items.items():
        if contract["patch_strategy"] in {"terminal_publishers", "deferred_publishers"}:
            continue
        _append_standard_event_target(
            generated_maps[contract["map_key"]], contract["ap_check"], contract["location_id"]
        )
        audit = audits[name]
        text = generated_maps[contract["map_key"]].read_text(encoding="utf-8")
        expected_ap_target_references = 2 if "owner" in contract else 1
        if text.count(contract["ap_check"]) != expected_ap_target_references:
            raise ValueError(f"{contract['map_key']}: AP target definition/reference count drift")
        if text.count(f"AP_CHECK_EVENT_{contract['location_id']}") != 1:
            raise ValueError(f"{contract['map_key']}: standard AP event count drift")
        audit["event_target"] = f"ap_event_{contract['location_id']}"
        audit["owner_target_references"] = 1
    return audits, terminal_audit


def _patch_contract_master_exit(text, contract, stage, publishers):
    from tools.maps.master_levels import in_layer

    key, owner = contract["map_key"], stage["completion_owner"]
    grouped = map_publishers_for_owner(publishers, key, owner)
    text, audit = _patch_declared_terminal_text(key, owner, grouped, text)
    for name, layer in ((contract["ap_check"], stage["normal_layer"]), (owner, stage["layers"][0])):
        bounds = find_entity_block_bounds(text, name)
        if bounds is None:
            raise ValueError(f"{key}: missing mission completion relay {name}")
        start, end = bounds
        text = text[:start] + in_layer(text[start:end], layer) + text[end:]
    return text, {f"{key}:{owner}": audit}


def _patch_mission_complete_maps_return_audit(catalog, catalog_audit, contract_maps, generated_maps, project_stage_return, root):
    masters = load_master_levels(root)
    return_audit = {}
    for key, path in generated_maps.items():
        text = path.read_text(encoding="utf-8")
        patched, owners = text, {}
        if key not in contract_maps:
            patched, owners = patch_generated_map_text(key, text, root)
        elif stage := masters.get("ml_" + key):
            patched, owners = _patch_contract_master_exit(text, contract_maps[key], stage, catalog.publishers)
        catalog_audit.update(owners)
        projected, changed = project_stage_return(catalog, key, patched)
        if projected != text:
            path.write_text(projected, encoding="utf-8", newline="")
        return_audit[key] = changed
    unrelated_owners = {contract["owner"] for contract in contract_maps.values() if "owner" in contract}
    unrelated_owners.update(name for names in return_audit.values() for name in names)
    return return_audit, unrelated_owners


def _patch_mission_complete_maps_contracts(contract_path, generated_maps):
    contracts = json.loads(contract_path.read_text(encoding="utf-8"))
    if contracts.get("schema_version") != 1:
        raise ValueError("unsupported Mission Complete map contract schema")
    root = contract_path.parent.parent
    catalog = load_content_catalog(root)
    publisher_contracts = catalog.publishers
    contract_items = {
        name: value for name, value in contracts.items()
        if isinstance(value, dict) and "map_key" in value
    }
    unknown_keys = set(generated_maps) - set(catalog.maps)
    if unknown_keys:
        raise ValueError(f"unknown generated map input: {sorted(unknown_keys)}")
    contract_items = {
        name: contract
        for name, contract in contract_items.items()
        if contract["map_key"] in generated_maps
    }
    before_maps = {key: path.read_text(encoding="utf-8") for key, path in generated_maps.items()}
    return before_maps, contract_items, publisher_contracts, root


def patch_mission_complete_maps(
    contract_path: Path, generated_maps: dict[str, Path], mod_root: Path,
    *, source_maps: Mapping[str, str] | None = None,
    retained_overrides: Mapping[str, bytes] | None = None,
) -> dict:
    before_maps, contract_items, publisher_contracts, root = _patch_mission_complete_maps_contracts(contract_path, generated_maps)
    audits, terminal_audit = _patch_mission_complete_maps_audits(contract_items, generated_maps, mod_root, publisher_contracts, retained_overrides, root, source_maps)
    from tools.maps.unified_campaign import project_stage_return
    catalog = load_content_catalog(root)
    catalog_audit = {}
    contract_maps = {contract["map_key"]: contract for contract in contract_items.values()}
    return_audit, unrelated_owners = _patch_mission_complete_maps_return_audit(catalog, catalog_audit, contract_maps, generated_maps, project_stage_return, root)
    unrelated_owners.update(audit["owner"] for audit in catalog_audit.values())
    unrelated = sum(
        _unrelated_entity_diff_count(
            before_maps[key], path.read_text(encoding="utf-8"),
            unrelated_owners,
        )
        for key, path in generated_maps.items()
    )
    res = dict(audits)
    if terminal_audit is not None:
        res["campaign_goal"] = terminal_audit
    res["unrelated_generated_entity_diff_count"] = unrelated
    res["unified_campaign_returns"] = return_audit
    res["catalog_terminal_publishers"] = catalog_audit
    return res


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contracts", type=Path, required=True)
    parser.add_argument("--generated-map", action="append", default=[], metavar="KEY=PATH")
    parser.add_argument("--mod-root", type=Path, required=True)
    parser.add_argument("--audit-output", type=Path)
    args = parser.parse_args()
    generated_maps = {}
    for value in args.generated_map:
        key, separator, path = value.partition("=")
        if not key or not separator or not path:
            raise ValueError(f"invalid --generated-map: {value}")
        generated_maps[key] = Path(path)
    audit = patch_mission_complete_maps(args.contracts, generated_maps, args.mod_root)
    if args.audit_output:
        args.audit_output.parent.mkdir(parents=True, exist_ok=True)
        args.audit_output.write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(audit, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
