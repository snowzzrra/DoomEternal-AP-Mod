"""Run the mod CI checks locally before committing.

Usage:
    python -m tools.validation.ci_checks          # everything CI runs except the native build
    python -m tools.validation.ci_checks --fast   # skip the pillar test suites
    python -m tools.validation.ci_checks --fix    # regenerate projections and pins, then check

Expects the APWorld at ../Archipelago and Sentinel-Core at ../Sentinel-Core, like CI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ARCHIPELAGO = ROOT.parent / "Archipelago"
APWORLD = ARCHIPELAGO / "worlds" / "doometernal"
CORE = ROOT.parent / "Sentinel-Core"
RESOURCES = ROOT / "packaging" / "room_resources" / "v0.8.1"
PINS = ROOT / "tests" / "fixtures" / "generation_cases.json"
SCRATCH = ROOT / "build" / "ci-checks"
PY = sys.executable

GENERATED = [
    ("protocol projection", [PY, "../Sentinel-Core/tools/generate_protocol.py", "--check"]),
    ("transport protocol", [PY, "-m", "tools.content.project_transport_protocol", "--check", "--core-root", "../Sentinel-Core"]),
    ("version sync", [PY, "../Archipelago/worlds/doometernal/sync_version.py", "--check", "--mod-root", "."]),
    ("options schema", [PY, "-m", "tools.content.compile_options_schema", "--check"]),
    ("player strings", [PY, "-m", "tools.content.compile_player_strings", "--check"]),
    ("start inventory", [PY, "-m", "tools.content.compile_start_inventory_catalog", "--check"]),
    ("content catalog", [PY, "-m", "tools.content.compile_content_catalog", "--source-only", "--check"]),
    ("authored data", [PY, "-m", "tools.validation.authorial", "--check-authorial"]),
    ("player literals", [PY, "-m", "tools.validation.player_literals"]),
]
# Sentinel-Core projections belong to the Core repository and are not rewritten here.
REGENERATE = [
    [PY, "-m", "tools.content.project_transport_protocol", "--core-root", "../Sentinel-Core"],
    [PY, "../Archipelago/worlds/doometernal/sync_version.py", "--mod-root", "."],
    [PY, "-m", "tools.content.compile_options_schema"],
    [PY, "-m", "tools.content.compile_player_strings"],
    [PY, "-m", "tools.content.compile_start_inventory_catalog"],
    [PY, "-m", "tools.content.compile_content_catalog", "--source-only"],
]
LINT = [
    ("mod complexity", [PY, "-m", "tools.validation.function_complexity"]),
    ("APWorld complexity", [PY, "-m", "tools.validation.function_complexity", "--apworld-root", str(APWORLD)]),
    ("ruff", [PY, "-m", "ruff", "check", "doom_eap", "tools", "tests", "scripts", str(APWORLD)]),
    ("mod whitespace", ["git", "diff", "--check"]),
    ("APWorld whitespace", ["git", "-C", str(ARCHIPELAGO), "diff", "--check"]),
]


def run(label: str, command: list[str], env: dict[str, str] | None = None) -> bool:
    print(f"-- {label}", flush=True)
    pipe_options = {}
    if len(command) >= 3 and command[:2] == [PY, "-m"] and command[2].startswith("tools."):
        env = dict(os.environ if env is None else env, PYTHONIOENCODING="utf-8")
        pipe_options = {"encoding": "utf-8", "errors": "replace"}
    result = subprocess.run(command, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, **pipe_options)
    if result.returncode:
        print(result.stdout.rstrip())
        print(f"FAIL {label}")
    return result.returncode == 0


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stale_pins() -> dict[str, str]:
    pinned = json.loads(PINS.read_text(encoding="utf-8"))["resource_sha256"]
    return {name: sha256(RESOURCES / name) for name, value in pinned.items() if sha256(RESOURCES / name) != value}


def check_pins() -> bool:
    print("-- room resource pins", flush=True)
    stale = stale_pins()
    for name in stale:
        print(f"FAIL {PINS.relative_to(ROOT)} pins an old {name}; run with --fix")
    return not stale


def fix_pins() -> None:
    stale = stale_pins()
    if not stale:
        return
    text = PINS.read_text(encoding="utf-8")
    pinned = json.loads(text)["resource_sha256"]
    for name, current in stale.items():
        text = text.replace(pinned[name], current)
    PINS.write_text(text, encoding="utf-8", newline="\n")
    print(f"updated pins for {', '.join(stale)}")


def test_env() -> dict[str, str]:
    scratch = SCRATCH / "tmp"
    shutil.rmtree(SCRATCH, ignore_errors=True)
    scratch.mkdir(parents=True)
    decompressor = os.environ.get("IDFILE_DECOMPRESSOR") or str(ROOT.parent / "Tools" / "idFileDeCompressor")
    return dict(
        os.environ, TEMP=str(scratch), TMP=str(scratch), AP_TEST_WORLDS="doometernal",
        ARCHIPELAGO_SOURCE=str(ARCHIPELAGO), DOOMEAP_ROOM_RESOURCES=str(RESOURCES), IDFILE_DECOMPRESSOR=decompressor,
    )


def pillars() -> list[bool]:
    env = test_env()
    pytest = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    return [
        run("mod pillars", [*pytest, "tests", "--basetemp", str(SCRATCH / "mod-tests")], env),
        run("APWorld pillars", [*pytest, str(APWORLD / "test"), "--basetemp", str(SCRATCH / "ap-tests")], env),
    ]


def push_order_notice() -> None:
    dirty = subprocess.run(["git", "-C", str(ARCHIPELAGO), "status", "--porcelain", "--", "worlds/doometernal"],
                           stdout=subprocess.PIPE, text=True).stdout.strip()
    ahead = subprocess.run(["git", "-C", str(ARCHIPELAGO), "rev-list", "--count", "@{upstream}..HEAD"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()
    if dirty or ahead not in ("", "0"):
        print("NOTE the APWorld has uncommitted or unpushed changes; mod CI uses the pushed APWorld branch, so push it first")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fast", action="store_true", help="skip the pillar test suites")
    parser.add_argument("--fix", action="store_true", help="regenerate projections and resource pins first")
    args = parser.parse_args(argv)
    for path in (APWORLD, CORE):
        if not path.is_dir():
            print(f"missing {path}")
            return 2
    if args.fix:
        for command in REGENERATE:
            run(f"regenerate {' '.join(command[1:3])}", command)
        fix_pins()
    results = checks(args.fast)
    push_order_notice()
    failed = results.count(False)
    print(f"{'PASS' if not failed else 'FAIL'} {len(results) - failed}/{len(results)} checks (native build not included)")
    return 1 if failed else 0


def checks(fast: bool) -> list[bool]:
    results = [run(label, command) for label, command in GENERATED]
    if shutil.which("node"):
        results.append(run("report backend", ["node", "tools/report_backend/test_server.cjs"]))
    else:
        print("SKIP report backend (node not found)")
    results.append(run("room resources", [PY, "-m", "tools.release.prebuilt_room_resources", "--check"]))
    results.append(check_pins())
    results += [run(label, command) for label, command in LINT]
    if not fast:
        results += pillars()
    return results


if __name__ == "__main__":
    raise SystemExit(main())
