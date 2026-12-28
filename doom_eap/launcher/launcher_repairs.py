"""Existing repair decisions with explicit Doctor/configuration/install adapters."""

from pathlib import Path

from doom_eap.launcher.launcher_injector import CoreFileError, GameLinkResult, probe_core
from doom_eap.launcher.launcher_platform import validate_game_root


def install_game_link(config, workflow, emit, force_repair: bool = False) -> GameLinkResult:
    """Acquire, verify, and install supported Game Link runtime library."""
    game_root = config.get("game_root") or config.get("doom_base_dir")
    if not game_root:
        raise RuntimeError('Choose the game folder.')
    root = validate_game_root(Path(str(game_root)))
    local_key = "core_runtime_manifest"
    local_value = config.get(local_key)
    local_artifact = Path(str(local_value)).expanduser() if local_value else None
    result = workflow.ensure_game_link(
        root,
        local_artifact=local_artifact,
        force_repair=force_repair,
    )
    emit(
        "game_link_status",
        state=result.state,
        message=result.message,
        path=result.path,
        sha256=result.sha256,
        ownership=result.ownership,
        backup_path=result.backup_path,
    )
    return result


def repair_idfile_decompressor(workflow, emit) -> str:
    installed = workflow.repair_idfile_decompressor()
    emit(
        "repair_complete",
        action="repair_idfile_decompressor",
        state="verified",
        path=installed.executable,
        sha256=installed.artifact_sha256,
    )
    return 'Mod-building tool repaired.'


def remove_idfile_decompressor(workflow, emit) -> str:
    removed = workflow.remove_idfile_decompressor()
    emit("repair_complete", action="remove_idfile_decompressor", removed=removed)
    return 'Downloaded tool removed.' if removed else 'Downloaded tool is not installed.'


def _repair_game_link(config, workflow, emit, action_key):
    result = install_game_link(config, workflow, emit, force_repair=action_key == "repair_game_link")
    game_root = config.get("game_root") or config.get("doom_base_dir")
    root = validate_game_root(Path(str(game_root))) if game_root else None
    post_probe = probe_core(root)
    if not post_probe.ok:
        emit(
            "repair_failed",
            action=action_key,
            state=result.state,
            message='post-repair probe failed: {value_0}'.format(value_0=f'{post_probe.message}'),
        )
        if post_probe.details.get("code") == "core_file_error":
            raise CoreFileError(post_probe.message)
        raise RuntimeError('Game connection repair could not be checked. Select Help -> SAVE SUPPORT REPORT.')
    emit(
        "repair_complete",
        action=action_key,
        state="repaired",
        path=result.path,
        sha256=result.sha256,
        probe=post_probe.message,
    )
    return 'Game connection repaired.'

def apply_repair(action_key: str, *, doctor, config, workflow, emit, start_room_setup) -> str:
    """Apply selected Doctor action. Room changes require connected-room setup."""
    if action_key == "archive_unfinished_install_record":
        backup = doctor.archive_unfinished_install_record()
        emit("repair_complete", action=action_key, backup=str(backup))
        return str(backup)
    actions = {action.key: action for action in doctor.repair_actions()}
    action = actions.get(action_key)
    if action is None:
        raise ValueError('This repair is unavailable. Run Check Setup again.')
    if action_key == "archive_stale_install_record":
        backup = doctor.archive_stale_install_record()
        emit("repair_complete", action=action_key, backup=str(backup))
        return str(backup)
    if action_key in {"rebuild_room_package", "update_room_package", "reinstall_room_mod"}:
        if not start_room_setup():
            raise RuntimeError('Connect to the room before rebuilding its mod.')
        emit("repair_started", action=action_key)
        return 'Rebuilding room mod…'
    if action_key in {"install_game_link", "repair_game_link"}:
        return _repair_game_link(config, workflow, emit, action_key)
    if action_key == "repair_idfile_decompressor":
        return repair_idfile_decompressor(workflow, emit)
    if action_key == "remove_idfile_decompressor":
        return remove_idfile_decompressor(workflow, emit)
    raise ValueError('This repair is unavailable. Run Check Setup again.')

