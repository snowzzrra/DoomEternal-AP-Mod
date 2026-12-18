"""Freeze body recipes while native commands retain encounter scheduling."""

import hashlib
import json
import math
import re
import struct
from collections import Counter
from fractions import Fraction
from importlib.resources import files

from .enemy_options import BALANCE_PRESETS, ENEMY_RECIPES, SPECIES_GROUPS, uses_protected_opening
from .enemy_plan import (
    BASE_COMBAT_COST,
    _density_weights,
    _limit_suffix,
    _random_for,
    effective_special_limits,
    enemy_combat_cost,
    sample_instance_attributes,
    sample_species,
)
from .enemy_species import enemy_spawn_mask, enemy_speed_capabilities, enemy_tracking_suffix, selected_spawn_type

NATIVE_FAMILIES = {"immediate": "i", "group": "g", "staggered": "t", "maintenance": "m", "archvile": "a",
                   "spirit": "s", "possessed": "p", "buff_pod": "b", "independent_actor": "d", "summon": "u", "direct_point": "f"}
AMMO_FODDER = frozenset({"zombie_tier_1", "zombie_tier_3", "imp", "gargoyle", "hell_soldier"})


def _ammunition_sources_groups(finite, fodder_types, origins, spawn_types):
    def ammunition_pool(source):
        types = set(source.get('logical_types', []))
        return bool(types & spawn_types) and types <= fodder_types
    def group(source):
        binding = source.get('binding') or {}
        label = next((argument['string'] for argument in binding.get('arguments', []) if 'string' in argument), '')
        return binding.get('owner', binding.get('entity', source['id'])), label
    groups = {group(source) for source in origins if source.get('family') == 'maintenance'
              and (source.get('maximum_emissions') == 0 or (finite
                   and source.get('maximum_emissions', 0) > source.get('logical_count', 0)))
              and ammunition_pool(source)
              and not source.get('protected_reason') and not source.get('inactive_reason')}
    return ammunition_pool, group, groups


def ammunition_sources(origins, catalog, *, finite=False):
    original_suppliers = AMMO_FODDER | {'shotgun_soldier', 'chaingun_soldier', 'stone_imp', 'zombie_maykr'}
    spawn_types = {catalog['species'][species]['spawn_type'] for species in original_suppliers if species in catalog['species']}
    fodder = AMMO_FODDER | {'prowler', 'shotgun_soldier', 'chaingun_soldier', 'demonic_trooper',
                           'stone_imp', 'zombie_maykr', 'lost_soul', 'zombie_t1_screecher'}
    fodder_types = {row['spawn_type'] for species, row in catalog['species'].items() if species in fodder}
    ammunition_pool, group, groups = _ammunition_sources_groups(finite, fodder_types, origins, spawn_types)
    return {source['id'] for source in origins if group(source) in groups and ammunition_pool(source)}


def _body_hitpoints_isfinite(attributes, field, result, species):
    value = species.get("hitpoints", {}).get(field)
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (field == "max" and value == 0):
        raise ValueError("Native body needs qualified health inputs")
    percent = attributes["health_percent"]
    # match the entity writer before the native float conversion.
    scaled = float(format(value * (percent / 100), ".9g")) if percent != 100 else value
    try:
        result[field] = struct.unpack("<f", struct.pack("<f", scaled))[0]
    except (OverflowError, struct.error) as error:
        raise ValueError("Native body health exceeds float range") from error


def _body_hitpoints(species, attributes):
    result = {}
    for field in ("max", "starting"):
        _body_hitpoints_isfinite(attributes, field, result, species)
        if not math.isfinite(result[field]) or (field == "max" and result[field] <= 0):
            raise ValueError("Native body health exceeds float range")
    if result["starting"] > result["max"]:
        raise ValueError("Native body starts above its maximum health")
    return result


def _health_metadata(recipe):
    encoded = []
    for body in recipe["bodies"]:
        values = body["hitpoints"]
        maximum, starting = values["max"], values["starting"]
        if (any(type(value) not in (int, float) or not math.isfinite(value) for value in (maximum, starting))
                or not 0 < maximum <= 3.4028234663852886e38 or not 0 <= starting <= maximum):
            raise ValueError("Invalid native body health metadata")
        for value in (maximum, starting):
            encoded.append(f"{struct.unpack('<I', struct.pack('<f', value))[0]:08x}")
    return "".join(encoded)


def _native_call_fields_fullmatch(entity, first, second):
    if not isinstance(entity, str) or len(entity) > 191 or re.fullmatch(r"[A-Za-z0-9_./-]*", entity) is None:
        raise ValueError("Invalid native recipe call entity")
    if any(not isinstance(value, str) or "\0" in value or len(value.encode("utf-8")) > 1024 for value in (first, second)):
        raise ValueError("Invalid native recipe call label")


def _native_call_fields(recipe):
    binding = recipe["binding"]
    args = binding.get("arguments", [])
    entity, first, second, hosts, flag = "", "", "", 0, False
    if args:
        family = recipe["family"]
        if family == "spirit":
            offset = 1 if binding["event_def"] == "spawnSpirit" else 4
            hosts, first, flag = (enemy_spawn_mask(args[offset]["eEncounterSpawnType_t"]),
                                 args[offset + 1]["string"], args[offset + 2]["bool"])
        elif family == "archvile":
            entity, first, second = args[1]["entity"], args[2]["string"], args[3]["string"]
        elif family == "buff_pod":
            first, second = args[1]["string"], args[2]["string"]
        elif family == "possessed":
            first = args[2]["string"]
    if type(flag) is not bool or type(hosts) is not int or not 0 <= hosts < 1 << 45:
        raise ValueError("Invalid native recipe call flags")
    _native_call_fields_fullmatch(entity, first, second)
    return [entity, first.encode("utf-8").hex(), second.encode("utf-8").hex(), f"{hosts:016x}", f"{int(flag):02x}"]


def _native_recipe_quantities_selected_spawn_type(lines, mask, origin, owner, recipe, source, values):
    if enemy_spawn_mask(recipe["selected_spawn_type"]) != mask:
        raise ValueError("Native recipe logical identity differs")
    ratio = recipe.get("quantity_ratio", [values[1], values[0]])
    if (not isinstance(ratio, list) or len(ratio) != 2 or
            any(type(value) is not int or not 0 <= value <= 0x7fffffff for value in ratio) or not ratio[1]):
        raise ValueError("Invalid native recipe quantity ratio")
    lines.append("|".join([origin, NATIVE_FAMILIES[recipe["family"]], source, owner, f"{mask:016x}",
                           *(f"{value:08x}" for value in values), *_native_call_fields(recipe), _health_metadata(recipe),
                           "".join(f"{value:08x}" for value in ratio)]))


def _native_recipe_quantities_mask(recipe, values):
    if values[3] > values[0] or bool(values[3]) != bool(values[2]) or (not values[1] and values[2]):
        raise ValueError("Invalid native recipe final credit")
    if values[2] and ((values[2] - 1) * values[0] + values[3]) % values[1]:
        raise ValueError("Native recipe quota has fractional original units")
    mask = recipe["logical_mask"]
    return mask


def _native_recipe_quantities(lines, origin, owner, recipe, source, values):
    if any(type(value) is not int or not 0 <= value <= 0x7fffffff for value in values) or not values[0]:
        raise ValueError("Invalid native recipe library quantity")
    mask = _native_recipe_quantities_mask(recipe, values)
    if type(mask) is not int or mask <= 0 or mask >= 1 << 44 or mask & (mask - 1):
        raise ValueError("Invalid native recipe logical type")
    _native_recipe_quantities_selected_spawn_type(lines, mask, origin, owner, recipe, source, values)


def _native_recipe_source_binding(recipe, seen):
    binding = recipe.get("binding")
    if not isinstance(binding, dict) or binding.get("mode") not in {"event", "independent_actor", "summon", "direct_point"}:
        raise ValueError("Native recipe needs a source binding")
    source = binding["reference"] if binding["mode"] in {"event", "direct_point"} else binding["entity"]
    owner = binding.get("owner", "")
    if any(not isinstance(value, str) or len(value) > 191 or re.fullmatch(r"[A-Za-z0-9_./-]*", value) is None
           for value in (source, owner)):
        raise ValueError("Invalid native recipe source identity")
    origin = recipe["origin"]
    if re.fullmatch(r"[0-9a-f]{20}", origin) is None or origin in seen:
        raise ValueError("Invalid or duplicate native recipe origin")
    return origin, owner, source


def _native_recipe_source(recipe, seen):
    origin, owner, source = _native_recipe_source_binding(recipe, seen)
    seen.add(origin)
    values = [recipe[field] for field in ("logical_count", "physical_count", "maximum_emissions", "final_credit_units")]
    return origin, owner, source, values


def _native_recipe_metadata_fullmatch(map_key, plan):
    if re.fullmatch(r"[0-9a-f]{64}", plan["fingerprint"]) is None or re.fullmatch(r"[a-z0-9_]+", map_key) is None:
        raise ValueError("Invalid native recipe library identity")
    if plan["fingerprint"] != native_recipe_fingerprint(plan):
        raise ValueError("Native recipe fingerprint differs from its contents")
    runtime_map = plan["maps"][map_key].get("runtime_map", map_key)
    if not isinstance(runtime_map, str) or not runtime_map or len(runtime_map) > 191 or re.fullmatch(r"[A-Za-z0-9_./-]+", runtime_map) is None:
        raise ValueError("Invalid native recipe runtime map")
    identity = plan.get('source_fingerprint', plan['fingerprint'])
    if re.fullmatch(r"[0-9a-f]{64}", identity) is None:
        raise ValueError("Invalid native recipe source identity")
    lines = [f"EAP4|{identity}|{runtime_map}"]
    seen = set()
    for recipe in plan["maps"][map_key]["recipes"]:
        origin, owner, source, values = _native_recipe_source(recipe, seen)
        _native_recipe_quantities(lines, origin, owner, recipe, source, values)
    return lines


def native_recipe_metadata(plan, map_key):
    lines = _native_recipe_metadata_fullmatch(map_key, plan)
    metadata = "\n".join(lines) + "\n"
    if len(metadata) > 64 * 1024 * 1024:
        raise ValueError("Native recipe metadata exceeds the supported size")
    return metadata


def native_recipe_fingerprint(plan):
    return hashlib.sha256(json.dumps({key: value for key, value in plan.items() if key != "fingerprint"},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def recipe_token(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]


def native_event_identity(recipe):
    binding = recipe["binding"] or {}
    if binding.get("mode") != "event":
        return None
    match = re.search(r"(?:^|\.)entityEvents\.item\[(\d+)\]\.events\.item\[(\d+)\]\.eventCall$", binding.get("path", ""))
    return f"{binding['entity']}/{match[1]}/{match[2]}" if match else None


def _secret_timers_costs(catalog, key, maps, record, timers):
    if key not in maps:
        return
    costs = {origin["id"]: Fraction(origin["combat_cost"]) for origin in catalog["maps"][key]["origins"]
             if "combat_cost" in origin}
    timers[key] = {}
    for timer in record["timers"]:
        baseline = sum((BASE_COMBAT_COST[species] * count
                        for species, count in timer["original_enemies"].items()), Fraction(0))
        actual = baseline
        for recipe in maps[key]["recipes"]:
            if recipe["binding"].get("owner") == timer["manager"]:
                actual -= costs[recipe["id"]]
                actual += sum((enemy_combat_cost(body["species"], body["attributes"])
                               for body in recipe["bodies"]), Fraction(0))
        duration = max(1, math.ceil(timer["duration_ms"] * actual / baseline))
        if duration > 0x7fffffff:
            raise ValueError("Enemy settings require a Secret Encounter timer outside the game's range")
        timers[key][timer["entity"]] = duration


def _secret_timers(maps, catalog):
    timers = {}
    for key, record in load_secret_encounter_timers()["maps"].items():
        _secret_timers_costs(catalog, key, maps, record, timers)
    return timers


def native_body_name(origin, ordinal, logical_count, physical_count, logical_type, body, settings, *, credit_units=None):
    tracking = enemy_tracking_suffix(logical_type, body["spawn_type"])
    limits = {**settings, **({'population_limits': body['population_limits']} if 'population_limits' in body else {})}
    if 'special_limits' in body:
        limits['special_limits'] = body['special_limits']
    suffix = _limit_suffix(limits, body["species"]) + f"__ap_v070_s{body['attributes']['speed_percent']:05d}"
    credit = f"_w{credit_units:08x}" if credit_units is not None else ""
    name = f"ap_v070_ai_r{origin}_{ordinal:08x}_q{logical_count:08x}{physical_count:08x}{credit}{tracking}{suffix}"
    if not name.isascii() or len(name) >= 512:
        raise ValueError('Native recipe body name exceeds the supported ASCII size')
    return name


def _revision_one_bodies_eligible(candidates, draw_key, ordinal, roster, seed, selected, settings, shared):
    source = roster[ordinal % len(roster)]
    eligible = [species for species in candidates if species in source['allowed_species']] if source.get('allowed_species') else candidates
    if not eligible:
        raise ValueError(f"Native spawn has no enabled compatible species: {source['id']}")
    individual = _random_for(seed, draw_key, "variety").randrange(100) < settings["variety"]
    species = sample_species(selected, eligible, seed=seed, instance_key=draw_key) if individual or shared not in eligible else shared
    return eligible, individual, source, species


def _revision_one_bodies_draws(budget, draw_key, eligible, individual, seed, selected, settings, stage_count, stage_index):
    draws = {candidate: sample_instance_attributes(settings, candidate, seed=seed,
        instance_key=draw_key, stage_index=stage_index, stage_count=stage_count) for candidate in eligible}
    costs = {candidate: enemy_combat_cost(candidate, attrs) for candidate, attrs in draws.items()}
    fitting = [candidate for candidate in eligible if costs[candidate] <= budget]
    if not fitting:
        fitting = [candidate for candidate in eligible if costs[candidate] == min(costs.values())]
    species = sample_species(selected, fitting, seed=seed, instance_key=draw_key)
    attributes, cost = draws[species], costs[species]
    if not individual:
        pass
    return attributes, cost, species


def _legacy_phase_roster(candidates, key, seed, settings, sources, stage_count, stage_index):
    roster = [source for source in sources for _ in range(source["logical_count"])]
    _random_for(seed, key, "positions").shuffle(roster)
    reserved = settings.get('_challenge_counts', {}).get(key[1], 0)
    fixed = (max(0, ((len(roster) + reserved) * settings["count_multiplier"] + 99) // 100 - reserved)
             if settings["count_mode"] == "multiplier" else None)
    selected = settings if fixed is not None else {**settings, "weights": _density_weights(
        settings, candidates, seed=seed, phase=key, stage_index=stage_index, stage_count=stage_count)}
    if fixed is not None and (drawn := settings.get('_challenge_draws')):
        from .native_enemy_balance import repetition_weights
        selected = {**settings, 'weights': repetition_weights(candidates, drawn, settings)}
    shared = sample_species(selected, candidates, seed=seed, instance_key=[key, "group"])
    return fixed, roster, selected, shared


def _revision_one_bodies(sources, candidates, settings, intensity, *, seed, key, catalog, stage_index, stage_count):
    bodies = {source["id"]: [] for source in sources}
    if not candidates:
        return bodies
    fixed, roster, selected, shared = _legacy_phase_roster(candidates, key, seed, settings, sources, stage_count, stage_index)
    budget = sum((Fraction(source["combat_cost"]) for source in sources), Fraction(0)) * intensity
    spent, ordinal = Fraction(0), 0
    while ordinal < fixed if fixed is not None else ordinal == 0 or spent < budget:
        draw_key = [key, ordinal]
        eligible, individual, source, species = _revision_one_bodies_eligible(candidates, draw_key, ordinal, roster, seed, selected, settings, shared)
        attributes = sample_instance_attributes(settings, species, seed=seed, instance_key=draw_key,
            stage_index=stage_index, stage_count=stage_count)
        cost = enemy_combat_cost(species, attributes)
        if fixed is None and spent + cost > budget:
            if ordinal:
                break
            attributes, cost, species = _revision_one_bodies_draws(budget, draw_key, eligible, individual, seed, selected, settings, stage_count, stage_index)
        bodies[source["id"]].append({"species": species, "attributes": attributes,
            "spawn_type": catalog["species"][species]["spawn_type"], "ai": dict(catalog["species"][species]["ai"]),
            "hitpoints": _body_hitpoints(catalog["species"][species], attributes)})
        spent += cost
        ordinal += 1
    return bodies


def _revision_two_bodies_draws(allowance, candidates, draw_key, individual, seed, selected, settings, stage_count, stage_index):
    draws = {candidate: sample_instance_attributes(settings, candidate, seed=seed,
        instance_key=draw_key, stage_index=stage_index, stage_count=stage_count) for candidate in candidates}
    costs = {candidate: enemy_combat_cost(candidate, attrs) for candidate, attrs in draws.items()}
    fitting = [candidate for candidate in candidates if costs[candidate] <= allowance]
    if not fitting:
        fitting = [candidate for candidate in candidates if costs[candidate] == min(costs.values())]
    species = sample_species(selected, fitting, seed=seed, instance_key=draw_key)
    attributes, cost = draws[species], costs[species]
    if not individual:
        pass
    return attributes, cost, species


def _density_phase_roster(candidates, key, seed, settings, sources, stage_count, stage_index):
    roster = [source for source in sources
              for _ in range((source['logical_count'] * max(100, settings['density']) + 99) // 100)]
    _random_for(seed, key, 'positions').shuffle(roster)
    selected = {**settings, 'weights': _density_weights(settings, candidates, seed=seed, phase=key,
        stage_index=stage_index, stage_count=stage_count)}
    shared = sample_species(selected, candidates, seed=seed, instance_key=[key, 'group'])
    return roster, selected, shared


def _remaining_draw_allowance(budget, ordinal, roster, settings, spent):
    remaining = budget - spent
    allowance = remaining / len(roster) if settings['variety'] == 0 and ordinal == 0 else remaining
    return allowance


def _revision_two_bodies(sources, candidates, settings, intensity, *, seed, key, catalog, stage_index, stage_count):
    if settings['count_mode'] == 'multiplier':
        return _revision_one_bodies(sources, candidates, settings, intensity, seed=seed, key=key,
            catalog=catalog, stage_index=stage_index, stage_count=stage_count)
    bodies = {source['id']: [] for source in sources}
    if not candidates:
        return bodies
    roster, selected, shared = _density_phase_roster(candidates, key, seed, settings, sources, stage_count, stage_index)
    budget = sum((Fraction(source['combat_cost']) for source in sources), Fraction(0)) * intensity
    spent = Fraction(0)
    for ordinal, source in enumerate(roster):
        draw_key = [key, ordinal]
        individual = _random_for(seed, draw_key, 'variety').randrange(100) < settings['variety']
        species = sample_species(selected, candidates, seed=seed, instance_key=draw_key) if individual else shared
        attributes = sample_instance_attributes(settings, species, seed=seed, instance_key=draw_key,
            stage_index=stage_index, stage_count=stage_count)
        cost = enemy_combat_cost(species, attributes)
        allowance = _remaining_draw_allowance(budget, ordinal, roster, settings, spent)
        if cost > allowance and (settings['variety'] != 0 or ordinal == 0):
            attributes, cost, species = _revision_two_bodies_draws(allowance, candidates, draw_key, individual, seed, selected, settings, stage_count, stage_index)
        bodies[source['id']].append({'species': species, 'attributes': attributes,
            'spawn_type': catalog['species'][species]['spawn_type'], 'ai': dict(catalog['species'][species]['ai']),
            'hitpoints': _body_hitpoints(catalog['species'][species], attributes)})
        spent += cost
    return bodies


def _phase_roster(key, revision, seed, settings, sources, supply_sources):
    if revision >= 8:
        roster = [source for source in sources for _ in range(source['logical_count'])]
        density_draw = _random_for(seed, key, 'density')
        expandable = [source for source in roster if source['id'] not in supply_sources] if revision >= 9 else roster
        reserved = settings.get('_challenge_counts', {}).get(key[1], 0) if expandable else 0
        base = len(expandable) + reserved
        count, remainder = divmod(base * max(100, settings['density']), 100)
        count += density_draw.randrange(100) < remainder
        roster += density_draw.choices(expandable, k=count - base)
    else:
        roster = [source for source in sources
                  for _ in range((source['logical_count'] * max(100, settings['density']) + 99) // 100)]
    _random_for(seed, key, 'positions').shuffle(roster)
    return roster


def _phase_target_cost(balanced, candidates, intensity, revision, settings, stage_count, stage_index):
    neutral = sorted(BASE_COMBAT_COST[species] for species in candidates)[len(candidates) // 2]
    target = (1 + (neutral - 1) * Fraction(stage_index, max(1, stage_count - 1))
              if balanced and settings['progressive'] else neutral) * intensity
    if balanced and revision >= 5:
        progress = Fraction(stage_index, max(1, stage_count - 1)) if settings['progressive'] else 0
        target = Fraction(neutral, 2) * (1 + progress) * intensity
        if revision >= 7:
            target = Fraction(3 * neutral, 4) * (1 + progress) * intensity
        if revision >= 9 and settings['progressive']:
            target = neutral * (Fraction(settings['intensity'][0], 400) * (1 - progress)
                                + Fraction(3 * settings['intensity'][1], 100) * progress)
    target_numerator, target_denominator = target.numerator ** 2, target.denominator ** 2
    return target, target_denominator, target_numerator


def _attribute_cost_profiles_base_costs(candidates, representatives, revision):
    base_costs = {species: BASE_COMBAT_COST[species] * (
        12 if (revision >= 6 and species == 'buff_pod') or (revision >= 7 and species == 'zombie_t1_screecher') else 1)
        for species in candidates}
    cost_scales = {species: base_costs[species] / base_costs[representatives[species]] for species in candidates}
    return cost_scales


def _attribute_cost_profiles(candidates, revision, settings):
    attribute_groups = {}
    representatives = {}
    for species in candidates:
        profile = tuple(tuple(tuple(bounds[stage]) for stage in ('early', 'late'))
                        for ranges in (settings['attributes'][name] for name in ('health', 'damage', 'speed', 'size'))
                        for bounds in [ranges['species'].get(species, ranges['global'])])
        profile += (enemy_speed_capabilities().get(species) == 'qualified',
                    species in settings['size_variation_exclusions'])
        representatives[species] = attribute_groups.setdefault(profile, species)
    cost_scales = _attribute_cost_profiles_base_costs(candidates, representatives, revision)
    return attribute_groups, cost_scales, representatives


def _phase_fodder_slots_spawn_type(catalog, fodder_slots, key, roster, seed, slots, sources, supply_sources):
    if len(roster) >= 4 or any(source['id'] in supply_sources or any(
            catalog['species'][species]['spawn_type'] in source.get('logical_types', [])
            for species in AMMO_FODDER if species in catalog['species']) for source in sources):
        _random_for(seed, key, 'ammunition').shuffle(slots)
        fodder_slots.update(slots[:(len(roster) + 3) // 4])


def _phase_fodder_slots(candidates, catalog, key, revision, roster, seed, sources, supply_sources):
    fodder_slots = set()
    if revision >= 9:
        slots = [index for index, source in enumerate(roster)
                 if any(species in AMMO_FODDER and (not source.get('allowed_species')
                        or species in source['allowed_species']) for species in candidates)]
        _phase_fodder_slots_spawn_type(catalog, fodder_slots, key, roster, seed, slots, sources, supply_sources)
    return fodder_slots


def _eligible_phase_species_eligible(candidates, costs, opening):
    eligible = candidates
    if opening:
        eligible = [species for species in eligible if costs[species][0] <= 5 * costs[species][1] and species not in
                    {'spirit', 'blood_angel', 'stone_imp', 'marauder', 'archvile', 'buff_pod', 'zombie_t1_screecher'}]
        if not eligible:
            raise ValueError('Starting encounters need an enabled enemy that the initial arsenal can handle')
    return eligible


def _eligible_phase_species_allowance(costs, eligible, ordinal, remaining, revision, roster, target):
    allowance = min(target * 3, remaining * 2 / (len(roster) - ordinal)) if revision >= 9 else target * (3 if revision >= 5 else 6)
    fitted = [species for species in eligible if costs[species][0] * allowance.denominator
              <= allowance.numerator * costs[species][1]]
    eligible = fitted or [min(eligible, key=lambda species: (Fraction(*costs[species]), species))]
    return eligible


def _restrict_spawn_species(eligible, revision, source):
    if revision >= 6 and source.get('allowed_species'):
        eligible = [species for species in eligible if species in source['allowed_species']]
        if not eligible:
            raise ValueError(f"Native spawn has no enabled compatible species: {source['id']}")
    return eligible


def _eligible_phase_species(balanced, candidates, costs, fodder_slots, opening, ordinal, remaining, revision, roster, source, supply_sources, target):
    eligible = _eligible_phase_species_eligible(candidates, costs, opening)
    eligible = _restrict_spawn_species(eligible, revision, source)
    if source['id'] in supply_sources or ordinal in fodder_slots:
        eligible = [species for species in eligible if species in AMMO_FODDER]
        if not eligible:
            raise ValueError(f"Ammunition source requires an enabled chainsaw fodder species: {source['id']}")
    elif balanced and (revision < 7 or revision >= 9):
        eligible = _eligible_phase_species_allowance(costs, eligible, ordinal, remaining, revision, roster, target)
    return eligible


def _phase_species_weights(balanced, costs, drawn, eligible, revision, target, target_denominator, target_numerator, weights):
    selected_weights = {}
    for species in eligible:
        cost_numerator, cost_denominator = costs[species]
        target_units = target_numerator * cost_denominator ** 2
        penalty_units = cost_numerator ** 2 * target_denominator
        if balanced and revision >= 5:
            numerator = cost_numerator * target.denominator
            denominator = target.numerator * cost_denominator
            if numerator > denominator:
                numerator, denominator = denominator, numerator
            if revision >= 9:
                numerator, denominator = numerator ** 2, denominator ** 2
                denominator *= 1 + drawn.get(species, 0)
            selected_weights[species] = max(1, weights[species] * numerator * 1000000 // denominator)
        else:
            selected_weights[species] = max(1, weights[species] * target_units * 1000000 // (target_units + penalty_units))
    return selected_weights


def _sample_phase_costs(attribute_groups, candidates, draw_key, representatives, seed, settings, stage_count, stage_index):
    random_draws = {}
    samples = {species: sample_instance_attributes(settings, species, seed=seed, instance_key=draw_key,
        stage_index=stage_index, stage_count=stage_count, random_draws=random_draws)
        for species in attribute_groups.values()}
    draws = {species: samples[representatives[species]] for species in candidates}
    return draws, samples


def _phase_combat_costs(candidates, cost_scales, representatives, revision, samples):
    profile_costs = {species: enemy_combat_cost(species, attributes, buff_totems=revision >= 6,
                                              screechers=revision >= 7) for species, attributes in samples.items()}
    costs = {species: (profile_costs[representatives[species]].numerator * cost_scales[species].numerator,
                       profile_costs[representatives[species]].denominator * cost_scales[species].denominator)
             for species in candidates}
    return costs


def _multiplier_phase_bodies(balanced, candidates, catalog, intensity, key, revision, seed, settings, sources, stage_count, stage_index, supply_sources):
    bodies = _revision_one_bodies(sources, candidates, settings, intensity, seed=seed, key=key,
        catalog=catalog, stage_index=stage_index, stage_count=stage_count)
    suppliers = [source for source in sources if source['id'] in supply_sources]
    if suppliers:
        bodies.update(_phase_bodies(suppliers, candidates, {**settings, 'count_mode': 'auto', 'density': 100}, intensity,
            seed=seed, key=key, catalog=catalog, stage_index=stage_index, stage_count=stage_count,
            balanced=balanced, supply_sources=supply_sources, revision=revision))
    return bodies


def _phase_bodies(sources, candidates, settings, intensity, *, seed, key, catalog, stage_index, stage_count,
                  balanced=False, supply_sources=frozenset(), revision=4, opening=False):
    if settings['count_mode'] == 'multiplier':
        return _multiplier_phase_bodies(balanced, candidates, catalog, intensity, key, revision, seed, settings, sources, stage_count, stage_index, supply_sources)
    bodies = {source['id']: [] for source in sources}
    if not candidates:
        return bodies
    roster = _phase_roster(key, revision, seed, settings, sources, supply_sources)
    weights = _density_weights(settings, candidates, seed=seed, phase=key,
        stage_index=stage_index, stage_count=stage_count)
    target, target_denominator, target_numerator = _phase_target_cost(balanced, candidates, intensity, revision, settings, stage_count, stage_index)
    attribute_groups, cost_scales, representatives = _attribute_cost_profiles(candidates, revision, settings)
    fodder_slots = _phase_fodder_slots(candidates, catalog, key, revision, roster, seed, sources, supply_sources)
    remaining = target * len(roster)
    drawn = Counter(settings.get('_challenge_draws'))
    shared = None
    for ordinal, source in enumerate(roster):
        draw_key = [key, ordinal]
        draws, samples = _sample_phase_costs(attribute_groups, candidates, draw_key, representatives, seed, settings, stage_count, stage_index)
        costs = _phase_combat_costs(candidates, cost_scales, representatives, revision, samples)
        eligible = _eligible_phase_species(balanced, candidates, costs, fodder_slots, opening, ordinal, remaining, revision, roster, source, supply_sources, target)
        selected_weights = _phase_species_weights(balanced, costs, drawn, eligible, revision, target, target_denominator, target_numerator, weights)
        selected = {**settings, 'weights': selected_weights}
        individual = _random_for(seed, draw_key, 'variety').randrange(100) < settings['variety']
        if shared not in eligible or individual:
            species = sample_species(selected, eligible, seed=seed, instance_key=draw_key)
            if shared is None or revision >= 7:
                shared = species
        else:
            species = shared
        attributes = draws[species]
        if revision >= 9:
            remaining -= Fraction(*costs[species])
            drawn[species] = drawn.get(species, 0) + 1
        bodies[source['id']].append({'species': species, 'attributes': attributes,
            'spawn_type': catalog['species'][species]['spawn_type'], 'ai': dict(catalog['species'][species]['ai']),
            'hitpoints': _body_hitpoints(catalog['species'][species], attributes)})
    return bodies


def _balanced_population_maximum(large, nightmare, opening, profile, progress, revision, settings, swarm):
    maximum = 6 + round((6 if settings['balance_preset'] == 'icons_wrath' else 4) * progress)
    maximum += 2 * large
    if swarm:
        maximum += 4
    maximum = max(2, min(128, maximum * settings['density'] // 100))
    heavy_cap = 0
    if revision >= 11:
        rank = tuple(BALANCE_PRESETS).index(settings['balance_preset'])
        maximum = max(3, (4 + (rank >= 3) + 2 * large + round(3 * progress)) * settings['density'] // 100)
        heavy_cap = min(maximum - 2, 1 + int(large) + round((1 + (rank >= 3)) * progress))
        if opening and nightmare:
            heavy_cap = 1
            maximum = min(maximum, 5)
    heavy_limit = 1 if progress < Fraction(1, 5) else profile['superheavy']
    if not large or progress < Fraction(3, 5):
        heavy_limit = min(2, heavy_limit)
    return heavy_cap, heavy_limit, maximum


def _balanced_population_draw(arena, large, nightmare, opening, profile, progress, revision, seed, settings):
    draw = _random_for(seed, arena['key'], 'population')
    swarm = large and progress >= Fraction(1, 4) and draw.randrange(10) == 0
    mixed = large and progress >= Fraction(3, 5) and not swarm and draw.randrange(100) < (
        30 if settings['balance_preset'] == 'icons_wrath' else 10 if settings['balance_preset'] == 'hells_vanguard' else 3)
    heavy_cap, heavy_limit, maximum = _balanced_population_maximum(large, nightmare, opening, profile, progress, revision, settings, swarm)
    population = dict(maximum=maximum, superheavy=heavy_limit,
                      pressure=min(maximum, 3 + round(4 * progress)), mixed=int(mixed), scope=arena['scope'])
    if revision >= 11:
        population['heavy'] = heavy_cap
        if opening:
            population['superheavy'] = 0
        composition = {
            'uac_patrol': ((92, 8, 0, 0), (78, 20, 1, 1)),
            'sentinel_training': ((86, 14, 0, 0), (65, 31, 3, 1)),
            'slayers_path': ((80, 20, 0, 0), (53, 38, 7, 2)),
            'hells_vanguard': ((72, 28, 0, 0), (39, 45, 12, 4)),
            'icons_wrath': ((65, 35, 0, 0), (28, 50, 16, 6)),
        }
        profile = {**profile, 'groups': composition[settings['balance_preset']]}
    return mixed, population, profile, swarm


def _balanced_population(arena, intensity, nightmare, opening, revision, seed, settings, stage_count, stage_index):
    profile = BALANCE_PRESETS[settings['balance_preset']]
    progress = Fraction(stage_index, max(1, stage_count - 1)) if settings['progressive'] else Fraction(1)
    if opening:
        progress = min(progress, Fraction(1, 10))
    large = arena['peak'] >= 8
    mixed, population, profile, swarm = _balanced_population_draw(arena, large, nightmare, opening, profile, progress, revision, seed, settings)
    groups = [early * (1 - progress) + late * progress
              for early, late in zip(*profile['groups'], strict=False)]
    expected_intensity = sum(value * part for value, part in zip(ENEMY_RECIPES[settings['balance_preset']].intensity,
                                                               (1 - progress, progress), strict=False)) / 100
    for group in (1, 2, 3):
        groups[group] *= intensity / expected_intensity
    if swarm:
        groups = [80, 20, 0, 0]
    roles = {species: min(index, 3) for index, members in enumerate(SPECIES_GROUPS.values()) for species in members}
    roles.update(buff_pod=3, zombie_t1_screecher=3)
    return groups, large, mixed, population, progress, roles


def _balanced_roster_count_mode(key, roster, seed, settings, sources, supply_sources):
    if settings['count_mode'] == 'multiplier':
        roster = [source for source in sources for _ in range(source['logical_count'] if source['id'] in supply_sources
                  or source['family'] == 'maintenance' else max(1, round(source['logical_count'] * settings['count_multiplier'] / 100)))]
    _random_for(seed, key, 'positions').shuffle(roster)
    bodies = {source['id']: [] for source in sources}
    ammunition = max(1, (len(roster) + 3) // 4) if len(roster) >= 4 else 0
    available_ammo = [index for index, source in enumerate(roster) if source['id'] in supply_sources]
    return ammunition, available_ammo, bodies, roster


def _balanced_roster(candidates, extras, key, seed, settings, sources, supply_sources):
    roster = [source for source in sources for _ in range(source['logical_count'] + extras.get(source['id'], 0))]
    ammunition, available_ammo, bodies, roster = _balanced_roster_count_mode(key, roster, seed, settings, sources, supply_sources)
    slots = [index for index, source in enumerate(roster) if any(species in AMMO_FODDER and
             (not source.get('allowed_species') or species in source['allowed_species']) for species in candidates)]
    _random_for(seed, key, 'ammunition').shuffle(slots)
    ammo_slots = set(available_ammo)
    for index in slots:
        if len(ammo_slots) >= ammunition:
            break
        ammo_slots.add(index)
    return ammo_slots, bodies, roster


def _balanced_sources_eligible_sources(_compatible_family, candidates, catalog, opening, progress, revision, roles, settings, sources):
    def _compatible_eligible(_compatible_family, catalog, eligible, progress, revision, roles, source):
        eligible = _compatible_family(eligible, progress, roles, source)
        if revision >= 11 and source['family'] == 'maintenance' and all(
                any(catalog['species'][s]['spawn_type'] == kind for s in SPECIES_GROUPS['fodder'] if s in catalog['species'])
                for kind in source['logical_types']):
            eligible = [s for s in eligible if roles[s] == 0]
        return eligible


    def _compatible_ceiling(eligible, settings):
        ceiling = 12 if settings['balance_preset'] == 'slayers_path' else 14
        eligible = [s for s in eligible if BASE_COMBAT_COST[s] <= ceiling]
        return eligible


    def compatible(source):
        eligible = [species for species in candidates if not source.get('allowed_species')
                    or species in source['allowed_species']]
        eligible = _compatible_eligible(_compatible_family, catalog, eligible, progress, revision, roles, source)
        if revision >= 11:
            if progress < Fraction(7, 20):
                eligible = [s for s in eligible if roles[s] < 2]
            if opening:
                eligible = _compatible_ceiling(eligible, settings)
        return eligible
    eligible_sources = {source['id']: compatible(source) for source in sources}
    return eligible_sources


def _balanced_sources(candidates, catalog, opening, progress, revision, roles, settings, sources):
    def _compatible_family(eligible, progress, roles, source):
        if progress < Fraction(1, 4):
            eligible = [s for s in eligible if s not in {'spirit', 'blood_angel', 'stone_imp', 'cursed_prowler',
                                                        'armored_baron', 'tyrant', 'pain_elemental'}]
        if source['family'] == 'maintenance' and (not source.get('maximum_emissions')
                or source['maximum_emissions'] > source['logical_count'] * 2):
            eligible = [s for s in eligible if roles[s] < 2]
        return eligible


    eligible_sources = _balanced_sources_eligible_sources(_compatible_family, candidates, catalog, opening, progress, revision, roles, settings, sources)
    return eligible_sources


def _allows_superheavy_population(s, groups, mixed, population, roles, roster, superheavies, supports):
    return groups[roles[s]] > 0 and (roles[s] != 2 or (len(roster) >= 4 and superheavies < population['superheavy'] and (not supports or mixed)))


def _population_eligible_species(eligible, groups, large, mixed, population, roles, roster, superheavies, supports):
    eligible = [s for s in eligible if _allows_superheavy_population(s, groups, mixed, population, roles, roster, superheavies, supports) and (roles[s] != 3 or (large and supports < 1 and (not superheavies or mixed)))]
    return eligible


def _eligible_balanced_species(ammo_slots, eligible_sources, groups, heavy_slots, large, mixed, ordinal, population, revision, roles, roster, source, superheavies, supply_sources, supports):
    eligible = eligible_sources[source['id']]
    if ordinal in ammo_slots:
        eligible = [s for s in eligible if s in AMMO_FODDER]
    else:
        eligible = _population_eligible_species(eligible, groups, large, mixed, population, roles, roster, superheavies, supports)
    if revision >= 11:
        eligible = [s for s in eligible if (roles[s] == 1) == (ordinal in heavy_slots)]
    if not eligible:
        if source['id'] in supply_sources:
            raise ValueError(f"Ammunition source has no eligible chainsaw fodder: {source['id']}")
        raise ValueError(f"No compatible enemy for balanced spawn: {source['id']}")
    return eligible


def _balanced_species_weights(ammo_slots, drawn, eligible, groups, ordinal, roles, settings):
    totals = {group: sum(settings['weights'][s] for s in eligible if roles[s] == group) for group in range(4)}
    weights = {}
    for species in eligible:
        group = roles[species]
        chance = Fraction(1) if ordinal in ammo_slots else Fraction(groups[group])
        chance *= Fraction(settings['weights'][species], max(1, totals[group]))
        if species in {'marauder', 'archvile', 'tyrant', 'doom_hunter', 'armored_baron'}:
            chance *= Fraction({'marauder': 40, 'archvile': 30, 'tyrant': 50,
                                'doom_hunter': 70, 'armored_baron': 80}[species], 100)
        chance /= 1 + drawn.get(species, 0) * Fraction(settings['variety'], 25)
        weights[species] = max(1, round(chance * 1000000))
    return weights


def _balanced_role_species(draw_key, eligible, groups, revision, roles, seed):
    if revision >= 11:
        role_weights = [max(0, round(groups[group] * 1000)) if any(roles[s] == group for s in eligible) else 0
                        for group in range(4)]
        roll = _random_for(seed, draw_key, 'role').randrange(sum(role_weights))
        selected_role = 0
        while roll >= role_weights[selected_role]:
            roll -= role_weights[selected_role]
            selected_role += 1
        eligible = [s for s in eligible if roles[s] == selected_role]
    return eligible


def _balanced_phase_bodies(sources, candidates, settings, intensity, *, seed, key, catalog,
                          stage_index, stage_count, supply_sources, extras, arena, opening=False,
                          revision=10, nightmare=False):
    groups, large, mixed, population, progress, roles = _balanced_population(arena, intensity, nightmare, opening, revision, seed, settings, stage_count, stage_index)
    ammo_slots, bodies, roster = _balanced_roster(candidates, extras, key, seed, settings, sources, supply_sources)
    drawn, superheavies, supports = {}, 0, 0
    heavy_budget = len(roster) * groups[1] // 100
    if revision == 11 and opening:
        heavy_budget = min(heavy_budget, 1 if settings['balance_preset'] == 'slayers_path' else 2)
    eligible_sources = _balanced_sources(candidates, catalog, opening, progress, revision, roles, settings, sources)
    heavy_slots = [i for i, source in enumerate(roster) if i not in ammo_slots and
                   any(roles[s] == 1 for s in eligible_sources[source['id']])]
    _random_for(seed, key, 'heavy_positions').shuffle(heavy_slots)
    heavy_slots = set(heavy_slots[:int(heavy_budget)])
    for ordinal, source in enumerate(roster):
        eligible = _eligible_balanced_species(ammo_slots, eligible_sources, groups, heavy_slots, large, mixed, ordinal, population, revision, roles, roster, source, superheavies, supply_sources, supports)
        weights = _balanced_species_weights(ammo_slots, drawn, eligible, groups, ordinal, roles, settings)
        draw_key = [key, ordinal]
        eligible = _balanced_role_species(draw_key, eligible, groups, revision, roles, seed)
        species = sample_species({**settings, 'weights': weights}, eligible, seed=seed, instance_key=draw_key)
        attributes = sample_instance_attributes(settings, species, seed=seed, instance_key=draw_key,
            stage_index=stage_index, stage_count=stage_count)
        bodies[source['id']].append(dict(species=species, attributes=attributes,
            spawn_type=catalog['species'][species]['spawn_type'], ai=dict(catalog['species'][species]['ai']),
            hitpoints=_body_hitpoints(catalog['species'][species], attributes), population_limits=dict(population)))
        drawn[species] = drawn.get(species, 0) + 1
        superheavies += roles[species] == 2
        supports += roles[species] == 3
    return bodies


def _excluded_peak_species(heavy, mode, support):
    return (mode == 'ordinary' and (heavy or support)) or (mode == 'superheavy' and support and (not heavy))


def _exceeds_peak_pressure(heavy, mode, support):
    return _excluded_peak_species(heavy, mode, support) or (mode == 'support' and heavy)


def _ordinary_peak_full(limits, ordinary, ordinary_heavies):
    return ordinary and limits.get('heavy') and (ordinary_heavies >= limits['heavy'])


def _peak_population_heavies(limits, mobile, mode, ordered, special, superheavy):
    selected, heavies, supports, ordinary_heavies = [], 0, 0, 0
    for body in ordered:
        species = body['species']
        heavy, support = species in superheavy, species in special
        ordinary = species in SPECIES_GROUPS['heavy'] or (mobile and species in {'super_tentacle', 'turret'})
        if _ordinary_peak_full(limits, ordinary, ordinary_heavies):
            continue
        if (_exceeds_peak_pressure(heavy, mode, support) or (heavy and heavies >= limits['superheavy'])):
            continue
        ceiling = limits['maximum'] if mode == 'ordinary' else limits['pressure']
        if len(selected) >= ceiling:
            break
        selected.append(body)
        heavies += heavy
        supports += support
        ordinary_heavies += ordinary
    return selected


def _peak_population(limits, mobile, mode, ordered, peaks, special, superheavy):
    selected = _peak_population_heavies(limits, mobile, mode, ordered, special, superheavy)
    peaks.append((sum(enemy_combat_cost(body['species'], body['attributes'], buff_totems=True,
                                       screechers=True) for body in selected), len(selected)))


def _wave_peak(bodies, *, mobile=False):
    limits = next((body['population_limits'] for body in bodies if body.get('population_limits')), None)
    if not limits:
        return {}
    superheavy = {'baron', 'armored_baron', 'doom_hunter', 'tyrant', 'marauder', 'archvile'}
    special = {'marauder', 'archvile', 'spirit', 'buff_pod', 'zombie_t1_screecher'}
    ordered = sorted(bodies, key=lambda body: enemy_combat_cost(body['species'], body['attributes'],
                     buff_totems=True, screechers=True), reverse=True)
    peaks = []
    for mode in ('ordinary', 'superheavy', 'support', 'mixed'):
        if mode == 'mixed' and not limits['mixed']:
            continue
        _peak_population(limits, mobile, mode, ordered, peaks, special, superheavy)
    cost, count = max(peaks)
    return dict(peak_cost=float(cost), peak_bodies=count, population_maximum=limits['maximum'],
                superheavy_maximum=limits['superheavy'])


def _source_logical_type(source, seed, key):
    logical_types = source['logical_types']
    if not logical_types or len(logical_types) != len(set(logical_types)):
        raise ValueError(f"Native origin needs distinct logical types: {source['id']}")
    selected_type = logical_types[_random_for(seed, key, 'logical_type').randrange(len(logical_types))]
    selected_spawn_type({'spawn_type': source['spawn_type'], 'selected_spawn_type': selected_type})
    return selected_type


def _source_body_pattern(source, bodies, catalog):
    ratio = [len(bodies), source['logical_count']]
    if source.get('runtime_only'):
        bodies = bodies[:len(catalog['species'])]
        if bodies and all(body == bodies[0] for body in bodies):
            bodies = bodies[:1]
    if len(bodies) > 0x7fffffff:
        raise ValueError(f"Native recipe has an invalid physical quantity: {source['id']}")
    return bodies, ratio


def _source_quota(source, bodies):
    logical_count = source['logical_count']
    maximum = source.get('maximum_emissions', logical_count)
    if type(maximum) is not int or maximum < 0:
        raise ValueError(f"Invalid native emission maximum: {source['id']}")
    physical_maximum = (maximum * len(bodies) + logical_count - 1) // logical_count if maximum else 0
    if physical_maximum > 0x7fffffff:
        raise ValueError(f"Native recipe exceeds the engine's emission range: {source['id']}")
    final_credit = maximum * len(bodies) - (physical_maximum - 1) * logical_count if physical_maximum else 0
    return maximum, physical_maximum, final_credit


def _name_recipe_bodies(recipe, settings):
    bodies = recipe['bodies']
    logical, maximum, credit = (recipe[name] for name in ('logical_count', 'maximum_emissions', 'final_credit_units'))
    for ordinal, body in enumerate(bodies):
        body['definition'] = native_body_name(recipe['origin'], ordinal, logical, len(bodies),
                                               recipe['selected_spawn_type'], body, settings)
        if 0 < credit < logical and ordinal == (maximum - 1) % len(bodies):
            body['tail_definition'] = native_body_name(recipe['origin'], ordinal, logical, len(bodies),
                recipe['selected_spawn_type'], body, settings, credit_units=credit)


def _build_source_recipe(source, bodies, supplies, vanilla_balance, seed, map_key, catalog, settings, revision):
    key = [map_key, source['id']]
    token = recipe_token([str(seed), key])
    selected_type = _source_logical_type(source, seed, key)
    if source['id'] in supplies and not bodies and not vanilla_balance:
        raise ValueError(f"Ammunition source has no eligible chainsaw fodder: {source['id']}")
    bodies, ratio = _source_body_pattern(source, bodies, catalog)
    maximum, physical_maximum, final_credit = _source_quota(source, bodies)
    recipe = {'id': source['id'], 'origin': token,
        **({'wave': source.get('wave', source.get('phase', source['id']))} if revision >= 5 else {}),
        'family': source['family'], 'selected_spawn_type': selected_type,
        'runtime_only': source.get('runtime_only', False), 'quantity_ratio': ratio,
        'logical_mask': enemy_spawn_mask(selected_type), 'logical_count': source['logical_count'],
        'physical_count': len(bodies), 'maximum_emissions': physical_maximum,
        'renewable': source.get('renewable', maximum == 0) if vanilla_balance else maximum == 0,
        'final_credit_units': final_credit,
        'binding': dict(source['binding']) if 'binding' in source else None, 'bodies': bodies}
    _name_recipe_bodies(recipe, settings)
    return recipe


def _compatible_origins(origins, candidates):
    return [{**source, "protected_reason": "native spawn has no enabled compatible species"}
            if source.get("allowed_species") and not set(source["allowed_species"]).intersection(candidates)
            else source for source in origins]


def _stage_recipes(origins, phase_bodies, supplies, vanilla_balance, seed, map_key, catalog, settings, revision):
    recipes, protected, inactive = [], [], []
    for source in origins:
        if source.get('protected_reason'):
            protected.append({'id': source['id'], 'reason': source['protected_reason']})
        elif source.get('inactive_reason'):
            inactive.append({'id': source['id'], 'reason': source['inactive_reason']})
        else:
            recipes.append(_build_source_recipe(source, phase_bodies[source['id']], supplies,
                vanilla_balance, seed, map_key, catalog, settings, revision))
    return recipes, protected, inactive


def _campaign_kill_estimates_identity(cohorts, opening_cohorts, opening_phases, recipe, vanilla_balance):
    identity = native_event_identity(recipe)
    owner, script = identity.rsplit('/', 2)[:2] if identity else (recipe['id'], '0')
    targets = [cohorts]
    if vanilla_balance and recipe['wave'] in opening_phases:
        targets.append(opening_cohorts)
    for target_cohorts in targets:
        cohort = target_cohorts.setdefault(owner, {}).setdefault(script, [0, 0, 0])
        if recipe['renewable']:
            cohort[2] += recipe['physical_count']
        else:
            cohort[0] += recipe['maximum_emissions']
            cohort[1] += (min(recipe['maximum_emissions'], recipe['physical_count'] * 2)
                          if recipe['family'] == 'maintenance' else recipe['maximum_emissions'])


def _campaign_kill_estimates(active, combat_costs, map_key, opening_phases, vanilla_balance, waves):
    cohorts, opening_cohorts = {}, {}
    for recipe in active:
        _campaign_kill_estimates_identity(cohorts, opening_cohorts, opening_phases, recipe, vanilla_balance)
    finite = sum(max(value[0] for value in scripts.values()) for scripts in cohorts.values())
    estimated = sum(max(value[1] + value[2] * 2 for value in scripts.values()) for scripts in cohorts.values())
    combat_costs[map_key]['campaign'].update(waves=waves, finite_spawns=finite,
        estimated_kills=estimated, effort=estimated + len(waves) * 4)
    if vanilla_balance and opening_phases:
        combat_costs[map_key]['campaign']['opening_estimated_kills'] = sum(
            max(value[1] + value[2] * 2 for value in scripts.values()) for scripts in opening_cohorts.values())


def _campaign_wave_costs_get(active, enemies, revision, waves):
    if revision >= 10 and enemies.get('balance_preset'):
        maintenance = {}
        for recipe in active:
            if recipe['family'] == 'maintenance':
                maintenance.setdefault(recipe['wave'].rsplit('/', 2)[0], []).extend(recipe['bodies'])
        for wave in waves:
            bodies = [body for recipe in active if recipe['wave'] == wave['id']
                      and recipe['family'] != 'maintenance' for body in recipe['bodies']]
            bodies += maintenance.get(wave['id'].rsplit('/', 2)[0], [])
            wave.update(_wave_peak(bodies, mobile=revision >= 14))


def _campaign_wave_costs(active, combat_costs, enemies, map_key, opening_phases, phase_progression, revision, vanilla_balance, wave_bodies, wave_costs):
    if revision >= 5:
        waves = [{'id': phase, 'cost': float(cost),
                  'bodies': wave_bodies[phase],
                  'progression': phase_progression[phase]} for phase, cost in sorted(wave_costs.items())]
        _campaign_wave_costs_get(active, enemies, revision, waves)
        if opening_phases:
            combat_costs[map_key]['campaign']['opening_waves'] = [wave for wave in waves if wave['id'] in opening_phases]
            combat_costs[map_key]['campaign']['opening_species'] = sorted({body['species']
                for recipe in active if recipe['wave'] in opening_phases for body in recipe['bodies']})
        _campaign_kill_estimates(active, combat_costs, map_key, opening_phases, vanilla_balance, waves)


def _campaign_combat_costs_wave_bodies(active, by_id, origins, revision):
    wave_costs, wave_bodies = {}, {}
    for recipe in active:
        source = by_id[recipe['id']]
        phase = recipe['wave'] if revision >= 5 else source.get('phase', source['id'])
        wave_costs[phase] = wave_costs.get(phase, Fraction(0)) + sum(
            (enemy_combat_cost(body['species'], body['attributes'], buff_totems=revision >= 6, screechers=revision >= 7) for body in recipe['bodies']), Fraction(0))
        wave_bodies[phase] = wave_bodies.get(phase, 0) + len(recipe['bodies'])
    ordered = sorted(wave_costs.values())
    present = {body['species'] for recipe in active for body in recipe['bodies']}
    if revision >= 4 and any(source.get('protected_reason') and source.get('family') == 'spirit' for source in origins):
        present.add('spirit')
    return ordered, present, wave_bodies, wave_costs


def _campaign_combat_costs(combat_costs, enemies, map_key, opening_phases, origins, phase_progression, recipes, revision, vanilla_balance):
    if revision >= 3:
        by_id = {source['id']: source for source in origins}
        active = [recipe for recipe in recipes if not recipe['runtime_only'] and not (
            by_id[recipe['id']].get('layers') and all('master' in layer.lower()
            for layer in by_id[recipe['id']]['layers']))]
        ordered, present, wave_bodies, wave_costs = _campaign_combat_costs_wave_bodies(active, by_id, origins, revision)
        combat_costs[map_key]['campaign'] = dict(
            actual=float(sum(ordered, Fraction(0))), bodies=sum(len(recipe['bodies']) for recipe in active),
            wave_p90=float(ordered[max(0, math.ceil(len(ordered) * .9) - 1)]) if ordered else 0,
            species=sorted(present))
        _campaign_wave_costs(active, combat_costs, enemies, map_key, opening_phases, phase_progression, revision, vanilla_balance, wave_bodies, wave_costs)


def _phase_progression(enemies, intensity, phase, phase_progression, revision, stage_count, stage_index, wave_order):
    phase_index, phase_count, phase_intensity = stage_index, stage_count, intensity
    if revision >= 5 and enemies['progressive']:
        owner, _, number = phase.rpartition('/')
        order = sorted(wave_order.get(owner, ()))
        fraction = Fraction(order.index(int(number)), len(order) - 1) if len(order) > 1 else Fraction(1, 2)
        denominator = max(1, stage_count - 1) * 1000
        position = fraction if stage_count == 1 else stage_index + fraction - Fraction(1, 2)
        phase_index = max(0, min(denominator, round(position * 1000)))
        phase_count = denominator + 1
        phase_intensity = Fraction(enemies['intensity'][0] * (denominator - phase_index)
            + enemies['intensity'][1] * phase_index, 100 * denominator)
    if revision >= 5:
        phase_progression[phase] = [phase_index, phase_count]
    return phase_count, phase_index, phase_intensity


def _generate_phase_bodies_generate_bodies(revision):
    generate_bodies = _revision_one_bodies if revision == 1 else _revision_two_bodies if revision == 2 else _phase_bodies
    return generate_bodies


def _generate_phase_bodies(arenas, campaign, candidates, catalog, enemies, extras, intensity, map_key, opening_phases, phase_bodies, phase_progression, phases, revision, seed, settings, stage_count, stage_index, supplies, vanilla_balance, wave_order):
    for phase, sources in phases.items():
        phase_count, phase_index, phase_intensity = _phase_progression(enemies, intensity, phase, phase_progression, revision, stage_count, stage_index, wave_order)
        if vanilla_balance:
            continue
        if revision >= 10 and enemies.get('balance_preset'):
            generated = _balanced_phase_bodies(sources, candidates, settings, phase_intensity, seed=seed,
                key=[map_key, phase], catalog=catalog, stage_index=phase_index, stage_count=phase_count,
                supply_sources=supplies, extras=extras, arena=arenas[phase.rsplit('/', 2)[0]], opening=phase in opening_phases,
                revision=revision, nightmare=campaign.get('difficulty') == 3)
        else:
            generate_bodies = _generate_phase_bodies_generate_bodies(revision)
            generated = generate_bodies(sources, candidates, settings, phase_intensity, seed=seed,
                key=[map_key, phase], catalog=catalog, stage_index=phase_index, stage_count=phase_count,
                **({'balanced': True, 'supply_sources': supplies, 'revision': revision,
                    'opening': phase in opening_phases} if revision >= 4 else {}))
        phase_bodies.update(generated)


def _arena_extras_scope(arena, enemies, revision, stage_count, stage_index, supplies):
    scope = 14695981039346656037
    for character in arena['key'][1].encode('utf-8'):
        scope = ((scope ^ character) * 1099511628211) & 0xffffffffffffffff
    arena['scope'] = scope
    eligible = [source for source in arena['sources'] if source['family'] in {'immediate', 'group', 'staggered'}
                and not source.get('runtime_only') and source['id'] not in supplies]
    slots = [source['id'] for source in eligible for _ in range(source['logical_count'])]
    progress = Fraction(stage_index, max(1, stage_count - 1)) if enemies['progressive'] else 1
    count = len(slots) * (enemies['length'] - 100) // 100
    if revision >= 11:
        count = int(count * progress)
    return count, slots


def _arena_extras(enemies, map_key, phases, revision, seed, stage_count, stage_index, supplies, vanilla_balance):
    arenas, extras = {}, {}
    if revision >= 10 and enemies.get('balance_preset') and not vanilla_balance:
        for phase, sources in phases.items():
            owner = phase.rsplit('/', 2)[0]
            arena = arenas.setdefault(owner, dict(key=[map_key, owner], peak=0, sources=[]))
            arena['peak'] = max(arena['peak'], sum(source['logical_count'] for source in sources))
            arena['sources'].extend(sources)
        for arena in arenas.values():
            count, slots = _arena_extras_scope(arena, enemies, revision, stage_count, stage_index, supplies)
            if slots:
                for source_id in _random_for(seed, arena['key'], 'length').choices(slots, k=count):
                    extras[source_id] = extras.get(source_id, 0) + 1
    return arenas, extras


def _native_phases_origins(origins, phases, revision):
    for source in origins:
        if not source.get("protected_reason") and not source.get("inactive_reason"):
            count = source["logical_count"]
            if type(count) is not int or not 0 < count <= 0x7fffffff:
                raise ValueError(f"Invalid native request quantity: {source['id']}")
            phase = source.get('wave', source.get('phase', source['id'])) if revision >= 5 else source.get('phase', source['id'])
            phases.setdefault(phase, []).append(source)


def _challenge_supply(origins, seed):
    draws, counts = Counter(), Counter()
    for source in origins:
        if not (pool := source.get('challenge_species')):
            continue
        phase = source.get('wave', source.get('phase', source['id']))
        counts[phase] += source['logical_count']
        draw = _random_for(seed, source['id'], 'vanilla_pool')
        for _ in range(source['logical_count']):
            draws[draw.choice(pool)] += 1
    return draws, counts


def _native_phases(origins, phases, revision):
    _native_phases_origins(origins, phases, revision)
    wave_order = {}
    if revision >= 5:
        for phase in phases:
            owner, _, number = phase.rpartition('/')
            if number.isdigit():
                wave_order.setdefault(owner, set()).add(int(number))
    return wave_order


def _vanilla_origins_lifetimes(SPECIAL_SPECIES, catalog, map_key, origins, revision, vanilla_profile):
    lifetimes = {slot['source_id']: slot['renewable'] for wave in vanilla_profile(catalog, map_key)['waves']
                 for slot in wave['slots']}
    origins = [{**source, 'renewable': lifetimes[source['id']]} if source['id'] in lifetimes else source
               for source in origins]
    stationary = ({'cueball'} if revision >= 14 else set(SPECIES_GROUPS['stationary']) - SPECIAL_SPECIES)
    return origins, stationary


def _vanilla_origin(source, catalog, native_source_identity, reference_source, source_species, stationary):
    if reference_source(source) and native_source_identity(source, catalog)['status'] == 'unknown_native_choice':
        return {**source, 'protected_reason': 'unknown native population choice', 'vanilla_unknown': True}
    if reference_source(source, catalog) and source_species(source, catalog) and (set(source_species(source, catalog)) <= stationary):
        return {**source, 'protected_reason': 'native stationary spawn', 'vanilla_stationary': True}
    if not source.get('runtime_only') and (not source.get('protected_reason')) and (not source.get('inactive_reason')) and (not reference_source(source, catalog)):
        return {**source, 'protected_reason': 'spawn outside the campaign reference'}
    return source


def _classify_vanilla_origins(catalog, native_source_identity, origins, reference_source, source_species, stationary):
    origins = [_vanilla_origin(source, catalog, native_source_identity, reference_source, source_species, stationary) for source in origins]
    return origins


def _train_origin(map_key, source):
    if (map_key == 'e1m4_boss' and (source.get('binding') or {}).get('owner') == 'train_encounter_manager_intro_train_1' and (source.get('logical_types') == ['ENCOUNTER_SPAWN_MANCUBUS'])) or (source.get('family') == 'group' and (source.get('binding') or {}).get('owner') == 'game_encounter_manager_traindepot_1' and (not (source.get('binding') or {}).get('reference'))):
        return {**source, 'protected_reason': 'native train entry geometry', 'vanilla_passthrough': True}
    return source


def _protect_train_origins(map_key, origins):
    origins = [_train_origin(map_key, source) for source in origins]
    return origins


def _vanilla_origins(catalog, map_key, origins, revision, vanilla_balance):
    if vanilla_balance:
        from .vanilla_enemy_profiles import (
            SPECIAL_SPECIES,
            native_source_identity,
            reference_source,
            source_species,
            vanilla_profile,
        )
        origins, stationary = _vanilla_origins_lifetimes(SPECIAL_SPECIES, catalog, map_key, origins, revision, vanilla_profile)
        origins = _classify_vanilla_origins(catalog, native_source_identity, origins, reference_source, source_species, stationary)
        origins = _protect_train_origins(map_key, origins)
    return origins


def _scripted_origin_intersection(FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, candidates, map_key, source):
    if (source.get('binding') or {}).get('reference') in FLYING_SPAWN_POINTS.get(map_key, ()) and (not FLYING_REPLACEMENTS.intersection(candidates)):
        return {**source, 'protected_reason': 'airborne spawn requires a flying species'}
    if (source.get('binding') or {}).get('reference') in FLYING_SPAWN_POINTS.get(map_key, ()):
        return {**source, 'allowed_species': sorted(FLYING_REPLACEMENTS)}
    return source


def _scripted_origin(source, CINEMATIC_BOSS_ACTORS, FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, SCRIPTED_BOSS_ACTORS, candidates, map_key, revision):
    if (source.get('binding') or {}).get('entity') in SCRIPTED_BOSS_ACTORS.get(map_key, ()) or (revision >= 13 and (source.get('binding') or {}).get('entity') in CINEMATIC_BOSS_ACTORS.get(map_key, ())):
        return {**source, 'protected_reason': 'scripted boss acquisition actor'}
    return _scripted_origin_intersection(FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, candidates, map_key, source)


def _protect_scripted_origins(CINEMATIC_BOSS_ACTORS, FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, SCRIPTED_BOSS_ACTORS, candidates, map_key, origins, revision):
    origins = [_scripted_origin(source, CINEMATIC_BOSS_ACTORS, FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, SCRIPTED_BOSS_ACTORS, candidates, map_key, revision)
               for source in origins]
    return origins


def _ground_origin(source, GROUND_ENCOUNTERS, SMALL_GROUND_ENEMIES, map_key, revision):
    if 'ENCOUNTER_SPAWN_TENTACLE' in source.get('logical_types', ()) if revision < 13 else source.get('logical_types') == ['ENCOUNTER_SPAWN_TENTACLE']:
        return {**source, 'allowed_species': sorted(SMALL_GROUND_ENEMIES)}
    if (map_key, (source.get('binding') or {}).get('owner')) in GROUND_ENCOUNTERS:
        return {**source, 'allowed_species': sorted(GROUND_ENCOUNTERS[map_key, source['binding']['owner']])}
    return source


def _restrict_ground_origins(GROUND_ENCOUNTERS, SMALL_GROUND_ENEMIES, map_key, origins, revision):
    origins = [_ground_origin(source, GROUND_ENCOUNTERS, SMALL_GROUND_ENEMIES, map_key, revision) for source in origins]
    return origins


def _protect_native_origins(candidates, map_key, origins, revision):
    if revision >= 6:
        from .native_enemy_safety import (
            CINEMATIC_BOSS_ACTORS,
            FLYING_REPLACEMENTS,
            FLYING_SPAWN_POINTS,
            SCRIPTED_BOSS_ACTORS,
        )
        origins = _protect_scripted_origins(CINEMATIC_BOSS_ACTORS, FLYING_REPLACEMENTS, FLYING_SPAWN_POINTS, SCRIPTED_BOSS_ACTORS, candidates, map_key, origins, revision)
    if revision >= 11:
        from .native_enemy_safety import GROUND_ENCOUNTERS, SMALL_GROUND_ENEMIES
        origins = _restrict_ground_origins(GROUND_ENCOUNTERS, SMALL_GROUND_ENEMIES, map_key, origins, revision)
    return origins


def _protect_opening_zombies(origins, map_key):
    opening_zombies = {
        f'{map_key}/barge_encounter_manager_priest_room_{variant}/'
        f'encounterComponent.entityEvents.item[0].events.item[{event}].eventCall'
        for variant in ('no_gk', 'after_cp') for event in range(3)
    }
    return [{**source, 'protected_reason': 'opening tutorial zombies', 'vanilla_passthrough': True}
            if source['id'] in opening_zombies else source for source in origins]


def _stage_origins(candidates, catalog, map_key, revision, vanilla_balance):
    origins = _compatible_origins(
        [*catalog["maps"][map_key]["origins"], *catalog["maps"][map_key].get("runtime_origins", [])], candidates)
    if 14 <= revision < 19 and map_key == 'e5m4_boss':
        phantom_types = {catalog['species'][name]['spawn_type'] for name in
                         ('hell_knight', 'mancubus', 'baron', 'tyrant')}
        origins.extend({**source, 'id': source['id'].replace('/native_summons/', '/darklord_phantoms/'),
            'binding': {**source['binding'], 'entity': 'ap_darklord_phantoms'}, 'darklord_phantom': True}
            for source in catalog['maps'][map_key].get('runtime_origins', [])
            if source['spawn_type'] in phantom_types)
    origins = _protect_native_origins(candidates, map_key, origins, revision)
    origins = _vanilla_origins(catalog, map_key, origins, revision, vanilla_balance)
    if map_key == 'e1m1_intro':
        origins = _protect_opening_zombies(origins, map_key)
    if vanilla_balance and revision >= 17:
        from .native_enemy_balance import prepare_encounter_sources
        origins = prepare_encounter_sources(origins, catalog, map_key)
    if revision >= 20:
        from .native_enemy_safety import preserve_challenge_sources
        origins = preserve_challenge_sources(origins, map_key, catalog)
    return origins


def _stage_progression_stage_count(campaign_stage_count, catalog, enemies, map_key, revision):
    stage_count = campaign_stage_count
    if map_key not in catalog["maps"]:
        raise ValueError(f"Missing native recipe map: {map_key}")
    if catalog["maps"][map_key].get("unresolved"):
        raise ValueError(f"Unresolved native origin: {catalog['maps'][map_key]['unresolved'][0]['id']}")
    vanilla_balance = revision >= 13 and enemies.get('balance_preset')
    return stage_count, vanilla_balance


def _stage_progression_pure_boss_maps(map_key, revision, sequence, stage_count, stage_index):
    from .native_enemy_balance import PURE_BOSS_MAPS
    pure_boss_maps = PURE_BOSS_MAPS - {'e3m4_boss'} if revision >= 15 else PURE_BOSS_MAPS
    combat_sequence = [key for key in sequence if key not in pure_boss_maps]
    if map_key in combat_sequence:
        stage_index, stage_count = combat_sequence.index(map_key), len(combat_sequence)
    return stage_count, stage_index


def _stage_progression(campaign, campaign_stage_count, catalog, composition_bands, enemies, mai, map_key, revision, sequence, stage_index):
    stage_count, vanilla_balance = _stage_progression_stage_count(campaign_stage_count, catalog, enemies, map_key, revision)
    if vanilla_balance:
        from .vanilla_enemy_profiles import CANONICAL_ORDER
        if mai and map_key in CANONICAL_ORDER:
            stage_index, stage_count = CANONICAL_ORDER.index(map_key), len(CANONICAL_ORDER)
        elif not mai:
            stage_count, stage_index = _stage_progression_pure_boss_maps(map_key, revision, sequence, stage_count, stage_index)
    elif mai and revision >= 8:
        stage_index = campaign["enemy_progression_bands"][map_key]
    elif composition_bands is not None:
        stage_index = composition_bands[map_key]
    elif mai:
        stage_index = campaign["enemy_progression_bands"][map_key]
    return stage_count, stage_index, vanilla_balance


def _build_native_stage_inactive(candidates, catalog, map_key, revision, vanilla_balance):
    _recipes, _protected, _inactive = [], [], []
    phases = {}
    origins = _stage_origins(candidates, catalog, map_key, revision, vanilla_balance)
    supplies = ammunition_sources(origins, catalog, finite=revision >= 9) if revision >= 4 else frozenset()
    if vanilla_balance:
        ammo_types = {catalog['species'][species]['spawn_type'] for species in AMMO_FODDER
                      if species in catalog['species']}
        supplies = {source['id'] for source in origins if source['id'] in supplies and
                    set(source.get('logical_types', ())) <= ammo_types}
    return origins, phases, supplies


def _build_native_stage_recipes(catalog, enemies, map_key, maps, phase_progression, phases, revision, seed, vanilla_reference):
    if revision >= 5:
        maps[map_key]['wave_progression'] = phase_progression
    if vanilla_reference is not None:
        maps[map_key]['vanilla_reference'] = vanilla_reference
    from .native_enemy_safety import resolve_native_stage
    resolve_native_stage(maps[map_key], map_key, enemies, seed, catalog)
    recipes = maps[map_key]['recipes']
    original_cost = sum((Fraction(source["combat_cost"]) for sources in phases.values() for source in sources
                         if not source.get("runtime_only")), Fraction(0))
    actual_cost = sum((enemy_combat_cost(body["species"], body["attributes"], buff_totems=revision >= 6, screechers=revision >= 7)
                       for recipe in recipes if not recipe["runtime_only"] for body in recipe["bodies"]), Fraction(0))
    return actual_cost, original_cost, recipes


def _build_native_stage_opening_phases(campaign, map_key, phases, revision):
    from .native_enemy_safety import opening_source
    opening_phases = {phase for phase, sources in phases.items()
                      if ((revision >= 11 and map_key in campaign.get('starting_stages', ())) or
                          (campaign.get('opening_stage') == map_key and
                          any(opening_source(map_key, source) for source in sources)))}
    return opening_phases, opening_source


def _build_native_stage_protected_opening_phases(campaign, map_key, opening_phases, opening_source, phases, vanilla_balance):
    protected_opening_phases = opening_phases
    if vanilla_balance:
        opening_phases = {phase for phase, sources in phases.items() if
            (map_key in campaign.get('starting_stages', ()) or campaign.get('opening_stage') == map_key)
            and any(opening_source(map_key, source, verified=True) for source in sources)}
    return opening_phases, protected_opening_phases


def _enabled_stage_species(enemies, limits, species):
    return enemies['weights'].get(species, 0) > 0 and limits.get(species, 1) > 0 and (species not in {'buff_pod', 'zombie_t1_screecher'} or (species == 'zombie_t1_screecher' and enemies.get('revision', 2) < 4) or limits['archvile'] > 0)


def _stage_candidates(catalog, enemies, limits):
    candidates = sorted(species for species in catalog["species"]
                        if _enabled_stage_species(enemies, limits, species) and ((species not in {'marauder', 'archvile', 'spirit', 'buff_pod'} and (not (species == 'zombie_t1_screecher' and enemies.get('revision', 2) >= 4))) or limits['combined_special'] > 0))
    return candidates


def _build_native_stage(campaign, campaign_stage_count, catalog, combat_costs, composition_bands, enemies, mai, map_key, maps, revision, seed, sequence, stage_index):
    stage_count, stage_index, vanilla_balance = _stage_progression(campaign, campaign_stage_count, catalog, composition_bands, enemies, mai, map_key, revision, sequence, stage_index)
    denominator = max(1, stage_count - 1)
    intensity = Fraction(enemies["intensity"][0] * (denominator - stage_index)
                         + enemies["intensity"][1] * stage_index, 100 * denominator)
    limits = effective_special_limits(enemies, stage_index, stage_count)
    settings = {**enemies, "special_limits": limits}
    candidates = _stage_candidates(catalog, enemies, limits)
    origins, phases, supplies = _build_native_stage_inactive(candidates, catalog, map_key, revision, vanilla_balance)
    settings['_challenge_draws'], settings['_challenge_counts'] = _challenge_supply(origins, seed)
    wave_order = _native_phases(origins, phases, revision)
    phase_bodies = {}
    phase_progression = {}
    arenas, extras = _arena_extras(enemies, map_key, phases, revision, seed, stage_count, stage_index, supplies, vanilla_balance)
    opening_phases, opening_source = _build_native_stage_opening_phases(campaign, map_key, phases, revision)
    opening_phases, protected_opening_phases = _build_native_stage_protected_opening_phases(campaign, map_key, opening_phases, opening_source, phases, vanilla_balance)
    vanilla_reference = None
    if vanilla_balance:
        from .native_enemy_balance import build_vanilla_stage
        phase_bodies, limits, vanilla_reference = build_vanilla_stage(origins, settings, campaign, catalog,
            seed=seed, map_key=map_key, stage_index=stage_index, stage_count=stage_count,
            supplies=supplies, opening_sources={source['id'] for phase, sources in phases.items()
                if phase in protected_opening_phases for source in sources}, hitpoints=_body_hitpoints,
            recipe_revision=revision)
        settings = {**settings, 'special_limits': limits}
    _generate_phase_bodies(arenas, campaign, candidates, catalog, enemies, extras, intensity, map_key, opening_phases, phase_bodies, phase_progression, phases, revision, seed, settings, stage_count, stage_index, supplies, vanilla_balance, wave_order)
    recipes, protected, inactive = _stage_recipes(origins, phase_bodies, supplies, vanilla_balance,
        seed, map_key, catalog, settings, revision)
    maps[map_key] = {"source_sha256": catalog["maps"][map_key]["source_sha256"],
                     "runtime_map": catalog["maps"][map_key].get("runtime_map", map_key),
                     "recipes": recipes, "protected": protected, "inactive": inactive,
                     "progression": [stage_index, stage_count], "special_limits": limits}
    actual_cost, original_cost, recipes = _build_native_stage_recipes(catalog, enemies, map_key, maps, phase_progression, phases, revision, seed, vanilla_reference)
    combat_costs[map_key] = {"original": float(original_cost), "target": float(original_cost * intensity),
                           "actual": float(actual_cost)}
    _campaign_combat_costs(combat_costs, enemies, map_key, opening_phases, origins, phase_progression, recipes, revision, vanilla_balance)


def _campaign_progression_composition_bands(campaign, enemies, revision, sequence):
    composition_bands = campaign.get('composition_bands') if revision >= 3 else None
    if campaign.get('opening_stage') is not None:
        from .native_enemy_safety import OPENING_REGIONS
        if (revision < 8 or campaign['opening_stage'] not in OPENING_REGIONS
                or campaign['opening_stage'] not in sequence or not (enemies['count_mode'] == 'auto'
                    or (revision >= 16 and uses_protected_opening(enemies)))):
            raise ValueError('Native recipe opening needs a supported mission and progressive enemy count')
    return composition_bands


def _campaign_progression_maps(campaign, catalog, revision, sequence):
    if (not isinstance(sequence, list) or not sequence or len(sequence) > len(catalog["maps"])
            or any(not isinstance(key, str) or key not in catalog["maps"] for key in sequence)
            or len(sequence) != len(set(sequence))):
        raise ValueError("Native recipe campaign needs distinct source maps")
    mai = campaign.get("mode") == "mission_access_as_items" or (
        revision >= 8 and campaign.get("mode") == "Mission Access as Items")
    return mai


def _campaign_progression_stage_count(campaign, composition_bands, mai, revision, sequence):
    if composition_bands is not None and (not isinstance(composition_bands, dict) or set(composition_bands) != set(sequence)
            or any(type(value) is not int for value in composition_bands.values())
            or sorted(composition_bands.values()) != list(range(len(sequence)))):
        raise ValueError('Native recipe composition bands are invalid')
    stage_count = (max(campaign['enemy_progression_bands'].values()) + 1 if revision >= 9 else 5) if mai else len(sequence)
    return stage_count


def _campaign_progression(campaign, catalog, enemies, revision):
    sequence = campaign.get("sequence") if isinstance(campaign, dict) else None
    mai = _campaign_progression_maps(campaign, catalog, revision, sequence)
    if mai:
        bands = campaign.get("enemy_progression_bands")
        maximum = len(sequence) - 1 if revision >= 9 else 4
        if (not isinstance(bands, dict) or any(type(bands.get(key)) is not int or not 0 <= bands[key] <= maximum for key in sequence)):
            raise ValueError("Native recipe campaign progression is invalid")
    composition_bands = _campaign_progression_composition_bands(campaign, enemies, revision, sequence)
    stage_count = _campaign_progression_stage_count(campaign, composition_bands, mai, revision, sequence)
    campaign_stage_count = stage_count
    return campaign_stage_count, composition_bands, mai, sequence


def _freeze_native_plan(campaign, catalog, combat_costs, composition_bands, mai, maps, revision, seed, sequence):
    frozen_campaign = {"sequence": list(sequence), "mode": campaign.get("mode", "linear")}
    if revision >= 11:
        frozen_campaign['starting_stages'] = list(campaign.get('starting_stages', ()))
        frozen_campaign['difficulty'] = campaign.get('difficulty', 1)
    if campaign.get('opening_stage'):
        frozen_campaign['opening_stage'] = campaign['opening_stage']
    if composition_bands is not None:
        frozen_campaign['composition_bands'] = dict(composition_bands)
    if mai:
        frozen_campaign["enemy_progression_bands"] = {key: campaign["enemy_progression_bands"][key] for key in sequence}
    plan = {"kind": "native_recipes", "revision": revision, "seed": str(seed), "campaign": frozen_campaign, "maps": maps,
            "secret_timers": _secret_timers(maps, catalog), "combat_costs": combat_costs}
    plan["fingerprint"] = native_recipe_fingerprint(plan)
    return plan


def _build_native_recipes_enabled(campaign, catalog, enemies, revision, seed):
    if not enemies["enabled"]:
        return None
    seed = str(seed)
    if catalog is None:
        catalog = json.loads(files(__package__).joinpath("native_enemy_catalog.json").read_bytes())
    if catalog.get("schema_version") != 1:
        raise ValueError("Unsupported native recipe catalog")
    if revision <= 4:
        catalog = {**catalog, 'maps': {key: {**stage, 'origins': [
            {**{field: source[field] for field in ('id', 'family', 'layers')},
             'protected_reason': source['legacy_protected_reason']} if source.get('legacy_protected_reason') else source
            for source in stage['origins']]} for key, stage in catalog['maps'].items()}}
    maps, combat_costs = {}, {}
    campaign_stage_count, composition_bands, mai, sequence = _campaign_progression(campaign, catalog, enemies, revision)
    for stage_index, map_key in enumerate(sequence):
        _build_native_stage(campaign, campaign_stage_count, catalog, combat_costs, composition_bands, enemies, mai, map_key, maps, revision, seed, sequence, stage_index)
    return _freeze_native_plan(campaign, catalog, combat_costs, composition_bands, mai, maps, revision, seed, sequence)


def build_native_recipes(enemies, campaign, *, seed, catalog=None, revision=21):
    if type(revision) is not int or revision not in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21):
        raise ValueError('Unsupported native recipe revision')
    return _build_native_recipes_enabled(campaign, catalog, enemies, revision, seed)


def _resolved_population(population, species_refs):
    from .slot_data_contract import Population

    if not population:
        return None
    counter = population.get('counter')
    return Population(f"{population['scope']:016x}", population['maximum'], population.get('heavy', 0),
        population['superheavy'], population['pressure'], int(population['mixed']), population.get('strict', False),
        species_refs[counter] if counter is not None else None,
        tuple(sorted((species_refs[name], count) for name, count in population.get('species', {}).items())))


def _resolved_body(body, stage_limits, refs):
    from .recipe_codec import Body
    from .slot_data_contract import LimitSet

    special = body.get('special_limits', stage_limits)
    limits = LimitSet(tuple(special[name] for name in ('marauder', 'archvile', 'spirit', 'combined_special')),
                      _resolved_population(body.get('population_limits'), refs['species']))
    attributes = body['attributes']
    return Body(refs['templates'][body['species']], *(attributes[name + '_percent']
                for name in ('health', 'damage', 'speed', 'size')), limits)


def _resolved_row(recipe, role, stage_id, stage, refs):
    from .recipe_codec import ResolvedRow

    ratio = recipe['quantity_ratio']
    return ResolvedRow(refs['sources'][stage_id, recipe['id'], role], refs['roles'][role],
        refs['spawn_types'][recipe['selected_spawn_type']],
        tuple(_resolved_body(body, stage['special_limits'], refs) for body in recipe['bodies']),
        recipe['logical_count'], recipe['maximum_emissions'], recipe['final_credit_units'],
        recipe['renewable'], *ratio)


def _resolved_recipe_map(stage, stage_id, catalog, refs):
    from .recipe_codec import ResolvedMap

    decisions = {ref for ref, row in catalog['sources'].items() if row['stage_id'] == stage_id}
    passthrough = {refs['sources'][stage_id, row['id'], 'primary'] for row in stage['protected']}
    rows = tuple(_resolved_row(recipe, role, stage_id, stage, refs)
                 for role, key in (('primary', 'recipes'), ('compatibility', 'compatibility_recipes'),
                                   ('counter', 'counter_recipes')) for recipe in stage.get(key, ()))
    disabled = decisions - passthrough - {row.source_ref for row in rows}
    return ResolvedMap(rows, tuple(sorted(passthrough)), tuple(sorted(disabled)))


def _resolved_timer_duration(duration, easier):
    from .slot_data_contract import StructureError

    duration = max(duration * 5 // 4, duration + 5000)
    if easier:
        duration = duration * 3 // 2
    if not 1 <= duration <= 0x7fffffff:
        raise StructureError("Secret Encounter duration exceeds the game's range")
    return duration


def _resolved_timers(plan, catalog, active, easier):
    frozen = (plan or {}).get('secret_timers', {})
    return tuple((ref, _resolved_timer_duration(
        frozen.get(timer['stage_id'], {}).get(timer['entity'], timer['duration_ms']), easier))
        for ref, timer in catalog['timers'].items() if timer['stage_id'] in active)


def encode_native_recipes(plan, catalog=None, *, active_maps, easier_secret_encounters=True):
    """Pack final producer decisions using frozen catalog references without drawing randomness."""
    from .recipe_codec import ResolvedRecipes, encode_recipes, recipe_references
    from .slot_data_contract import ReferenceError, catalog_tables, load_slot_catalog

    catalog = catalog_tables(load_slot_catalog() if catalog is None else catalog)
    try:
        refs = recipe_references(catalog)
        stages = (plan or {}).get('maps', {})
        maps = {key: _resolved_recipe_map(stages.get(key, _passthrough_stage(key, catalog)), key, catalog, refs)
                for key in active_maps}
        return encode_recipes(ResolvedRecipes(plan is not None, maps,
            _resolved_timers(plan, catalog, active_maps, easier_secret_encounters)))
    except KeyError as error:
        raise ReferenceError(f'Resolved recipe has no catalog reference: {error}') from error


def _passthrough_stage(stage_id, catalog):
    return {'recipes': [], 'protected': [{'id': row['source_id']} for row in catalog['sources'].values()
            if row['stage_id'] == stage_id and row.get('role', 'primary') == 'primary']}


def load_secret_encounter_timers() -> dict:
    path = files(__package__).joinpath("secret_encounter_timers.json")
    return json.loads(path.read_text(encoding="utf-8"))
