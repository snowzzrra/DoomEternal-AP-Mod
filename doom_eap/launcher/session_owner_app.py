"""Prepare one offline campaign in the game's Proton prefix."""

import errno
import json
import subprocess
import sys
from pathlib import Path

from doom_eap.launcher.launcher_core import RoomSnapshot
from doom_eap.launcher.launcher_injector import restore_standard_streams
from doom_eap.launcher.launcher_session import SESSION_PIPE_LIMIT, APSessionOwner


def respond(document):
    try:
        print(json.dumps(document, ensure_ascii=True), flush=True)
    except OSError as error:
        # windows can report a closed pipe as EINVAL
        if error.errno != errno.EPIPE and not (sys.platform == "win32" and error.errno == errno.EINVAL):
            raise
        sys.stdout = None
        raise SystemExit(1) from None


def failure_response(owner, error):
    from doom_eap.launcher.launcher_integration import setup_failure_payload

    return {"error": str(error), "failure": setup_failure_payload(error),
            "status": owner.status if owner else {"state": "not_prepared", "ready": False}}


def prepare(raw):
    owner = None
    try:
        if len(raw) > SESSION_PIPE_LIMIT:
            raise ValueError("Session request is too large")
        request = json.loads(raw)
        if request["action"] != "prepare":
            raise ValueError("Unsupported session action")
        owner = APSessionOwner(Path(request["client_dir"]), Path(request["data_dir"]), Path(request["state_dir"]))
        snapshot = RoomSnapshot.from_event(request["room"])
        status = owner.prepare(snapshot, request["config"], recover_prelaunch=bool(request.get("recover_prelaunch")))
        return {"status": status}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        return failure_response(owner, error)


def main():
    restore_standard_streams(require_pipes=True)
    if len(sys.argv) != 1:
        return 2
    respond(prepare(sys.stdin.buffer.readline(SESSION_PIPE_LIMIT + 1)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
