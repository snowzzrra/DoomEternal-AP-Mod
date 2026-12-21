"""Collect bounded native diagnostics for one qualified process identity."""
import json
import os
from pathlib import Path


def diagnostics_directory(config):
    return sentinel_directory(config, "diagnostics")


def sentinel_directory(config, leaf):
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) / "SentinelCore" / leaf if local else None
    selected = config.get("game_root") or config.get("doom_base_dir")
    prefix = config.get("proton_compat_data_dir")
    if not prefix:
        if not selected:
            return None
        game = Path(selected).expanduser().resolve()
        if game.name.casefold() == "base":
            game = game.parent
        prefix = game.parent.parent / "compatdata/782330"
    # home folders, Steam libraries and compatdata are often symlinks, which discovery refuses
    pfx = (Path(prefix).expanduser() / "pfx").resolve()
    return pfx / "drive_c/users/steamuser/AppData/Local/SentinelCore" / leaf


def _read_diagnostic_tail(path):
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        start = max(0, size - 1024 * 1024)
        stream.seek(start)
        if start:
            stream.readline(131073)
        raw = stream.read(1024 * 1024)
    return size, start, raw

def _matching_diagnostic_records(raw, pid, created, session):
    retained = []
    skipped = 0
    for line in raw.splitlines():
        if len(line) > 131072:
            skipped += 1
            continue
        record = json.loads(line)
        if (not isinstance(record, dict) or record.get("schema") != "sentinel-startup-v1"
                or record.get("pid") != pid or record.get("process_created") != created):
            continue
        admission = record.get("admission")
        record["correlation"] = {"build_matches": bool(session.get("build_id")) and record.get("build_id") == session["build_id"],
                                 "namespace_matches": isinstance(admission, dict) and bool(session.get("namespace_id"))
                                 and admission.get("namespace_id") == session["namespace_id"]}
        retained.append(record)
    return retained, skipped

def _diagnostic_file_record(files, path, size, start, skipped, retained):
    files.append({"source_filename": path.name, "source_size": size,
                  "truncated": bool(start or skipped or len(retained) > 64),
                  "records": retained[-64:]})

def collect(config, session, *, latest_only=False):
    pid, created = session.get("pid"), str(session.get("process_created", ""))
    if type(pid) is not int or pid <= 0 or not created.isdecimal():
        return {"status": "unavailable", "reason": "process_identity_unknown"}
    root = diagnostics_directory(config)
    if root is None:
        return {"status": "unavailable", "reason": "native_log_location_unavailable"}
    records = []
    issues = []
    files = []
    for suffix in ((".latest.json",) if latest_only else (".jsonl.previous", ".jsonl", ".latest.json")):
        path = root / f"{pid}-{created}{suffix}"
        try:
            size, start, raw = _read_diagnostic_tail(path)
            retained, skipped = _matching_diagnostic_records(raw, pid, created, session)
            _diagnostic_file_record(files, path, size, start, skipped, retained)
            records.extend(retained[-64:])
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeError) as error:
            issues.append({"file": path.name, "error": type(error).__name__})
    return {"status": "collected" if records else "unavailable", "records": records[-64:],
            "files": files, "issues": issues}
