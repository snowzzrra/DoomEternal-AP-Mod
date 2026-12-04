import json
import re

from doom_eap.content.content_catalog import REPO_ROOT, load_content_catalog
from doom_eap.content.master_levels import load_master_levels
from tools.maps.ap_map_generator import (
    append_target_to_named_entity,
    apply_entity_edits,
    bind_parent_from_source,
    build_independent_targets,
    build_universal_physical_policy,
    entity_definition_index,
    extract_target_names,
    find_entity_block_bounds,
    generate_automap_location_helper,
    generate_check_event,
    generate_event_relay,
    generate_independent_pickup_trigger,
    generate_inert_location_visual,
    generate_pickup_notification,
    remove_target_references,
    replace_targets_block,
)
from tools.maps.mission_complete_map_patcher import _render_relay


def in_layer(block, layer):
    block = re.sub(r'\blayers\s*\{[^}]*\}\s*', '', block, count=1)
    return block.replace('entity {', f'entity {{\n\tlayers {{ "{layer}" }}', 1)


def require_layer(block, layer):
    membership = re.match(r'entity \{\s*layers\s*\{([^}]*?)\s*\}', block)
    if not membership:
        return block.replace('entity {', f'entity {{\n\tlayers {{ "{layer}" }}', 1)
    if f'"{layer}"' in membership[1]:
        return block
    end = membership.end(1)
    return block[:end] + f'\n\t\t"{layer}"' + block[end:]


def normal_check_assemblies(config):
    policies = config.get("target_policies", {})
    for check, code in config.get("entities", {}).items():
        source = check.removeprefix("AP_CHECK_").lower()
        policy = policies.get(source, {})
        trigger = policy.get("independent_entity_name", "ap_independent_" + source)
        visual = policy.get("independent_visual") or {}
        names = {
            trigger, check, f"ap_automap_location_{code}", f"ap_notify_location_{code}", f"ap_event_{code}",
            visual.get("entity_name", f"ap_location_visual_{code}"),
            visual.get("cleanup_entity", f"ap_remove_location_visual_{code}"),
            visual.get("reconciliation_entity", f"ap_hide_location_visual_{code}"),
        }
        if policy.get("preserve_original_visual"):
            names.add(source)
        yield code, trigger, names
    for encounter in config.get("secret_encounters", []):
        code = encounter["location_id"]
        yield code, None, {f"ap_automap_location_{code}"}


def gate_normal_checks(text, config, layer):
    index = entity_definition_index(text)
    changes = []
    for _, _, names in normal_check_assemblies(config):
        for name in names.intersection(index):
            start, end = find_entity_block_bounds(text, name, index=index)
            changes.append((start, end, require_layer(text[start:end], layer)))
    return apply_entity_edits(text, changes)


def omit_inactive_normal_checks(text, map_key, inactive, root):
    if "ml_" + map_key not in load_master_levels(root):
        return text
    config = json.loads((root / "content/maps" / map_key / "locations.json").read_bytes())
    index = entity_definition_index(text)
    removed = set()
    for code, trigger, names in normal_check_assemblies(config):
        if code not in inactive:
            continue
        bounds = find_entity_block_bounds(text, trigger, index=index)
        if bounds and set(extract_target_names(text[slice(*bounds)])) - names:
            # some pickup triggers also open doors or start encounters.
            names.remove(trigger)
        removed.update(names)
    if not removed:
        return text
    changes = [(*find_entity_block_bounds(text, name, index=index), "") for name in removed.intersection(index)]
    return remove_target_references(apply_entity_edits(text, changes), removed)


def _omit_retired_pickup(text, code):
    prefixes = ("ap_independent_ml_", "ap_location_visual_", "ap_remove_location_visual_",
                "ap_hide_location_visual_", "ap_automap_location_", "AP_CHECK_ML_", "ap_event_", "ap_notify_location_")
    if f"entityDef ap_independent_ml_{code} {{" not in text:
        return text
    index = entity_definition_index(text)
    bounds = (find_entity_block_bounds(text, prefix + str(code), index=index) for prefix in prefixes)
    return apply_entity_edits(text, [(*span, "") for span in bounds if span])


def _share_pickup(text, primary, checks, placements, notifications):
    trigger = f"ap_independent_ml_{primary}"
    visual = f"ap_location_visual_{primary}"
    remove = f"ap_remove_location_visual_{primary}"
    hide = f"ap_hide_location_visual_{primary}"
    index = entity_definition_index(text)

    def span(name):
        bounds = find_entity_block_bounds(text, name, index=index)
        if bounds is None:
            raise ValueError(f"Shared Master Level pickup entity missing: {name}")
        return bounds

    # a partial server acknowledgement must leave the same pickup available for another touch.
    trigger_block = text[slice(*span(trigger))].replace("triggerOnce = true;", "triggerOnce = false;")
    targets = [name for name in extract_target_names(trigger_block) if name not in (remove, f"AP_CHECK_ML_{primary}")]
    targets.extend(f"AP_CHECK_ML_{code}" for code in checks)
    cleanup = replace_targets_block(text[slice(*span(remove))], [visual, trigger])
    edits = [(*span(trigger), replace_targets_block(trigger_block, targets)), (*span(remove), ""),
             (*span(hide), cleanup.replace(f"entityDef {remove} ", f"entityDef {hide} "))]
    additions = []
    for code in checks:
        check = f"AP_CHECK_ML_{code}"
        relay = generate_event_relay(check, code, "", include_notification=notifications)
        relay = relay.replace("count = 1;", "count = 1;\n\t\t\treuseable = true;")
        if code == primary:
            edits.append((*span(check), relay))
        else:
            additions.extend((relay, generate_check_event(code)))
            if notifications:
                additions.append(generate_pickup_notification(code, placements.get(code)))
    text = apply_entity_edits(text, edits) + "".join(additions)
    # separate names keep an individual pickup's saved removal from consuming the shared one.
    return re.sub(rf"\b(?:{trigger}|{visual})\b", lambda match: match[0] + "_shared", text)


def project_retired_pickups(text, map_key, reservations, active, *, placements=None, notifications=True, root=REPO_ROOT):
    shared = {}
    for retired, row in reservations.items():
        if row["map_key"] != map_key or "replacement_id" not in row:
            continue
        text = _omit_retired_pickup(text, retired)
        if retired in active:
            shared.setdefault(row["replacement_id"], []).append(retired)
    stage = load_master_levels(root).get("ml_" + map_key, {})
    text = _project_pickup_overrides(text, stage, shared)
    for primary, extra in shared.items():
        checks = [code for code in (primary, *extra) if code in active]
        text = _share_pickup(text, primary, checks, placements or {}, notifications)
    return text


def _project_room_pickups(text, manifest, stage, placements, root, notifications):
    if not placements:
        return _project_pickup_overrides(text, stage, {}), manifest
    reserved = load_content_catalog(root).reserved_location_ids
    key = stage["map_key"]
    text = project_retired_pickups(text, key, reserved, placements, placements=placements, notifications=notifications, root=root)
    manifest.update({f"AP_CHECK_ML_{code}": code for code in placements.keys() & reserved.keys()
                     if reserved[code]["map_key"] == key and "replacement_id" in reserved[code]})
    return text, manifest


def pickup_entities(source, pickup, stage, model, placements, notifications):
    code, check = pickup["location_id"], pickup["ap_check"]
    source = in_layer(source, stage["layers"][0])
    policy = build_universal_physical_policy(check, code, source, model,
        policy={key: pickup[key] for key in ("reveal_entity", "gate_relay") if key in pickup})
    policy.update({key: pickup[key] for key in ("reveal_entity", "gate_relay") if key in pickup})
    policy["independent_entity_name"] = f"ap_independent_ml_{code}"
    policy["independent_targets"] = build_independent_targets(source, check, policy)
    if not pickup.get("static_position"):
        policy = bind_parent_from_source(policy, source)
    result = generate_independent_pickup_trigger(pickup["source_entity"], check, source, policy)
    result += generate_inert_location_visual(source, policy, bind_helpers=False)
    result += in_layer(generate_automap_location_helper(source, code, policy), stage["layers"][0])
    result += generate_event_relay(check, code, "", completion_targets=policy["completion_targets"],
                                    include_notification=notifications)
    result += generate_check_event(code)
    if notifications:
        result += generate_pickup_notification(code, placements.get(code))
    return result


def reveal_pickup(text, pickup, shared, gate_callers):
    if "reveal_entity" not in pickup:
        return text
    if caller := gate_callers.get(pickup["gate_relay"]):
        text = append_target_to_named_entity(text, caller, pickup["gate_relay"])
    code, source = pickup["location_id"], pickup["source_entity"]
    bounds = find_entity_block_bounds(text, pickup["reveal_entity"])
    if bounds is None:
        raise ValueError(f"Master Level pickup reveal missing: {source}")
    block = text[slice(*bounds)]
    targets = [target for target in extract_target_names(block) if shared or target != source]
    targets.append(f"ap_location_visual_{code}")
    block = replace_targets_block(block, targets)
    if pickup["gate_relay"] == pickup["reveal_entity"]:
        name = pickup["reveal_entity"]
        native = name + "_ap_native_reveal"
        block = block.replace("entityDef " + name + " {", "entityDef " + native + " {", 1)
        # checkpoint starts and encounter scripts must enable the same hidden trigger.
        block += _render_relay(name, [native, f"ap_independent_ml_{code}"], 0)
        return text[:bounds[0]] + block + text[bounds[1]:]
    text = text[:bounds[0]] + block + text[bounds[1]:]
    return append_target_to_named_entity(text, pickup["gate_relay"], f"ap_independent_ml_{code}")


def _restore_bound_pickup(text, code, stage, restore, shared):
    relay = f"ap_restore_ml_{code}"
    trigger = f"ap_independent_ml_{code}"
    visual = f"ap_location_visual_{code}"
    start, end = find_entity_block_bounds(text, restore["remove"])
    block = text[start:end]
    targets = [name for name in extract_target_names(block) if name not in (trigger, visual)]
    if not shared:
        targets.extend((trigger, visual))
    text = text[:start] + replace_targets_block(block, targets) + text[end:]
    if f"entityDef {relay} {{" in text:
        return text
    start, end = find_entity_block_bounds(text, restore["source_entity"])
    text = text[:start] + require_layer(text[start:end], stage["normal_layer"]) + text[end:]
    bounds = find_entity_block_bounds(text, trigger)
    mover = bind_parent_from_source({}, text[slice(*bounds)])["bind_parent"]
    # the checkpoint hides the crane and disables the bomb that would raise the bound pickup.
    text = append_target_to_named_entity(text, restore["activate"], relay)
    text = append_target_to_named_entity(text, restore["show"], visual)
    return text + _render_relay(relay, [mover], 0, stage["layers"][0])


def _project_pickup_overrides(text, stage, shared):
    for pickup in stage.get("pickups", ()):
        code = pickup["location_id"]
        if position := pickup.get("marker_position"):
            start, end = find_entity_block_bounds(text, f"ap_automap_location_{code}")
            helper = generate_automap_location_helper("", code, {"independent_position": position})
            text = text[:start] + in_layer(helper.rstrip(), stage["layers"][0]) + text[end:]
        if restore := pickup.get("reload"):
            text = _restore_bound_pickup(text, code, stage, restore, code in shared)
    return text


def compile_master_pickups(text, source, config, model, placements, root, notifications):
    manifest = {}
    for stage in load_master_levels(root).values():
        if stage["map_key"] != config["map_key"]:
            continue
        text = gate_normal_checks(text, config, stage["normal_layer"])
        source_index = entity_definition_index(source)
        for pickup in stage["pickups"]:
            name = pickup["source_entity"]
            bounds = find_entity_block_bounds(source, name, index=source_index)
            if bounds is None:
                raise ValueError(f"Master Level pickup source missing: {name}")
            original = source[bounds[0]:bounds[1]]
            shared = stage["layers"][0] not in original
            text = reveal_pickup(text, pickup, shared, config.get("master_level_gate_callers", {}))
            present = find_entity_block_bounds(text, name)
            if present is not None:
                replacement = require_layer(text[slice(*present)], stage["normal_layer"]) if shared else ""
                text = text[:present[0]] + replacement + text[present[1]:]
            text += pickup_entities(original, pickup, stage, model, placements, notifications)
            manifest[pickup["ap_check"]] = pickup["location_id"]
        return _project_room_pickups(text, manifest, stage, placements, root, notifications)
    return text, manifest
