"""Reduce launcher events into Play state and the current UI projection; no I/O."""

from dataclasses import dataclass, replace

from doom_eap.launcher.ui.strings import text as player_text

from ..events import (
    ActionId,
    ConnectionChanged,
    ConnectionState,
    DiagnosticsReady,
    DiscoveryChanged,
    ExternalActionRequired,
    InstallationChanged,
    InstallationState,
    LauncherEvent,
    NativeHealthChanged,
    ResyncProgress,
    RoomAccepted,
    SessionChanged,
    Tone,
)
from ..setup_progress import SetupAction, SetupProgress, SetupProgressView


def _refusal_key(reason):
    if reason in {
        "recovery_external_payload_change", "recovery_target_extra_payload_conflict",
        "recovery_auxiliary_pair_incomplete", "recovery_selection_changed", "remote_unknown_payload",
    }:
        return "files_changed"
    if reason in {
        "recovery_concurrent_target_change", "remote_changed_during_read", "remote_size_mismatch",
        "remote_cache_size_mismatch", "remote_cache_entry_missing", "remote_sdk_entry_missing",
        "remote_missing", "remote_size_unavailable", "remote_short_read", "remote_scan_deadline",
        "remote_payload_deadline", "remote_directory_unavailable", "remote_read_failed",
    }:
        return "steam_sync"
    if reason in {
        "invalid", "recovery_archive_verification_failed", "recovery_previous_archive_verification_failed",
        "recovery_archive_checkpoint_mismatch", "remote_parse_error", "remote_empty_payload",
    }:
        return "checkpoint_damaged"
    return "refused"


def _session_message(event):
    if event.mod_not_started:
        return player_text("launcher.save", "mod_not_started")
    if event.recovery_state in {"refused", "blocked"}:
        return player_text("launcher.save", _refusal_key(event.recovery_reason))
    if event.recovery_state == "recovering":
        return player_text("launcher.save", "recovering")
    key = {"interrupted_save_recovered": "recovered",
           "previous_checkpoint_restored": "previous_restored"}.get(event.recovery_state)
    if event.confirmed and event.recovery_reason == "recovery_native_payload_verified":
        key = "previous_restored"
    if not key:
        return ""
    message = player_text("launcher.save", key)
    if event.files_preserved:
        message += " " + player_text("launcher.save", "copy_kept")
    return message


@dataclass(frozen=True)
class PlayModel:
    game_found: bool = False
    game_path: str = ""
    server: str = ""
    player: str = ""
    connecting: bool = False
    game_connection_ready: bool = False
    room_connected: bool = False
    installation: InstallationState = InstallationState.CHECKING
    session_prepared: bool = False
    game_confirmed: bool = False
    game_loading: bool = False
    action: ActionId = ActionId.WAIT
    tone: Tone = Tone.NEUTRAL
    launch_option: str = ""
    progress: SetupProgressView | None = None
    recovery_message: str = ""
    new_save_available: bool = False

    @property
    def ready_to_play(self) -> bool:
        return (self.room_connected and self.installation is InstallationState.VERIFIED
                and self.game_connection_ready and self.session_prepared)


class PlayPresenter:
    def __init__(self, *, windows: bool, installer_wait_seconds: int, **progress_options):
        self.progress = SetupProgress(windows=windows, installer_wait_seconds=installer_wait_seconds, **progress_options)
        self.model = PlayModel()
        self.attempt = None

    def activate(self, generation, room, attempt=None) -> None:
        scope = (generation, room)
        if scope != self.progress.scope or attempt != self.attempt:
            self.model = PlayModel(game_found=self.model.game_found, game_path=self.model.game_path)
        self.attempt = attempt
        self.progress.activate(generation, room)

    def room_details(self, server, player):
        self.model = replace(self.model, server=server, player=player)

    def observe(self, event: LauncherEvent) -> dict | None:
        if not self.accepts(event):
            return None
        generation, room = self.progress.scope or (None, None)
        projection = event.projection()
        if event.kind == "ap_save_inspection" and projection["inspection"]["status"] == "save_interrupted":
            projection["message"] = player_text('launcher.save', 'interrupted')
        session = event.session if isinstance(event, NativeHealthChanged) else event
        if isinstance(session, SessionChanged):
            projection["offer_new_save"] = session.new_save_available and not self.model.new_save_available
        if isinstance(event, RoomAccepted):
            projection.update(launcher_job_generation=generation, setup_progress_room=room)
            self._accepted(projection)
        self.progress.observe({**projection, "launcher_job_generation": generation, "setup_progress_room": room})
        self._reduce(event)
        projection["recovery_message"] = self.model.recovery_message
        self.present()
        return projection

    def _accepted(self, projection):
        self.model = replace(self.model, game_found=True, room_connected=True, connecting=False,
                             server=str(projection.get("endpoint") or self.model.server),
                             player=str(projection.get("slot_name") or projection.get("player_name") or self.model.player))

    def accepts(self, event: LauncherEvent) -> bool:
        generation, room = self.progress.scope or (None, None)
        context = event.context
        return ((context.generation is None or context.generation == generation)
                and (context.room is None or context.room == room)
                and (context.attempt is None or context.attempt == self.attempt))

    def _reduce(self, event: LauncherEvent) -> None:
        if isinstance(event, ConnectionChanged):
            self._connection(event)
        elif isinstance(event, InstallationChanged):
            tone = {InstallationState.FAILED: Tone.FAILURE, InstallationState.BLOCKED: Tone.ATTENTION,
                    InstallationState.VERIFIED: Tone.SUCCESS}.get(event.state, Tone.PROGRESS)
            self.model = replace(self.model, installation=event.state, tone=tone,
                                 launch_option=event.launch_option or self.model.launch_option, action=ActionId.WAIT,
                                 game_connection_ready=self.model.game_connection_ready if event.connection_ready is None else event.connection_ready)
        elif isinstance(event, ExternalActionRequired):
            self.model = replace(self.model, action=event.action, tone=Tone.ATTENTION)
        else:
            self._reduce_observation(event)

    def _connection(self, event):
        if event.state in {ConnectionState.STOPPED, ConnectionState.FAILED}:
            self.model = PlayModel(game_found=self.model.game_found, game_path=self.model.game_path,
                                   tone=Tone.FAILURE if event.state is ConnectionState.FAILED else Tone.NEUTRAL)
        elif event.state is ConnectionState.CONNECTING:
            data = event.projection()
            self.model = replace(self.model, connecting=True, server=str(data.get("endpoint") or self.model.server))

    def _reduce_observation(self, event: LauncherEvent) -> None:
        if isinstance(event, SessionChanged):
            self._session(event)
        elif isinstance(event, NativeHealthChanged):
            self._session(event.session)
            self.model = replace(self.model, game_connection_ready=event.connection_ready)
        elif isinstance(event, ResyncProgress):
            self.model = replace(self.model, tone=event.tone, action=event.action)
        elif isinstance(event, DiscoveryChanged):
            self.model = replace(self.model, game_found=event.game_found,
                                 game_path=str(event.projection().get("game_root") or ""))
        elif isinstance(event, DiagnosticsReady) and event.ok is not None:
            self.model = replace(self.model, tone=Tone.SUCCESS if event.ok else Tone.ATTENTION)

    def _session(self, event: SessionChanged) -> None:
        message = _session_message(event)
        self.model = replace(self.model, session_prepared=event.prepared, game_confirmed=event.confirmed,
                             game_loading=event.game_loading,
                             tone=Tone.ATTENTION if event.blocked else self.model.tone,
                             recovery_message=message, new_save_available=event.new_save_available)

    def present(self) -> PlayModel:
        progress = self.progress.present()
        actions = {SetupAction.WAIT: ActionId.WAIT, SetupAction.FINISH_INSTALL: ActionId.FINISH_INSTALL,
                   SetupAction.CONFIRM_INSTALL: ActionId.CONFIRM_INSTALL, SetupAction.DIAGNOSE: ActionId.DIAGNOSE}
        action = self.model.action
        if progress and action is not ActionId.CONSENT:
            action = actions[progress.next_action]
        self.model = replace(self.model, progress=progress, action=action)
        return self.model

    @staticmethod
    def guidance(model):
        if model.recovery_message:
            return model.recovery_message
        if model.game_confirmed or model.game_loading:
            return ""
        if model.ready_to_play:
            return player_text("launcher.play", "ready_guidance")
        if model.connecting:
            return player_text("launcher.play", "connecting_guidance", server=model.server)
        if model.room_connected and model.installation is InstallationState.REQUIRED:
            return player_text("launcher.play", "install_guidance")
        if model.room_connected and model.installation is InstallationState.VERIFIED:
            return player_text("launcher.play", "ready_guidance")
        return player_text("launcher.play", "connect_guidance")
