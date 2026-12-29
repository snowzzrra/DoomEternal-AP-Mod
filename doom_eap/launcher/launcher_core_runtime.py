"""Select and cache the official, compatible Core distribution."""

import contextlib
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import zipfile
from pathlib import Path

from doom_eap.contracts.core_distribution import validate_manifest, verify_bytes, verify_runtime, version_key
from doom_eap.launcher.launcher_injector import CoreFileError, UrlDownloadTransport, _core_file_error, probe_core
from doom_eap.launcher.launcher_platform import ProcessInspectionError, detect_doom_processes
from doom_eap.launcher.ui.strings import text as player_text

RELEASES_URL = "https://api.github.com/repos/snowzzrra/Sentinel-Core/releases?per_page=100"


@contextlib.contextmanager
def _runtime_file(path):
    try:
        yield
    except OSError as error:
        failed = getattr(error, "filename2", None) or error.filename or path
        raise _core_file_error(Path(failed), error) from error


class CoreRuntime:
    def __init__(self, root, *, transport=None, emit=None):
        self.root = Path(root)
        self.transport = transport or UrlDownloadTransport(timeout=15, max_retries=0)
        self.emit = emit or (lambda *args, **kwargs: None)
        self._lock = threading.RLock()
        self.checked = False
        self._download_error = None

    def _record_rate_limit(self, error):
        if error.code in (403, 429, 503):
            delay = error.headers.get("Retry-After", "60")
            reset = error.headers.get("X-RateLimit-Reset", "0")
            from email.utils import parsedate_to_datetime
            try:
                retry = time.time() + int(delay) if delay.isdecimal() else parsedate_to_datetime(delay).timestamp()
            except (ValueError, TypeError, OverflowError):
                retry = time.time() + 60
            retry = max(time.time(), retry, int(reset) if reset.isdecimal() else 0)
            (self.root / "retry.json").write_text(json.dumps({"after": retry}))

    def _metadata_cache(self, saved):
        try:
            cached = json.loads(saved.read_text()) if saved.exists() else {}
            if not isinstance(cached, dict):
                cached = {}
        except (OSError, ValueError):
            cached = {}
        headers = {"Accept": "application/vnd.github+json"}
        if cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        return cached, headers

    def _metadata(self, url):
        key = hashlib.sha256(url.encode()).hexdigest()
        saved = self.root / (key + ".json")
        cached, headers = self._metadata_cache(saved)
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            path = Path(directory) / "response"
            try:
                response = self.transport.fetch(url, path, headers=headers)
            except urllib.error.HTTPError as error:
                if error.code == 304 and cached:
                    return cached["value"], cached.get("next")
                self._record_rate_limit(error)
                raise
            value = json.loads(path.read_text(encoding="utf-8"))
            received = {name.lower(): value for name, value in (response.headers or {}).items()}
            link = re.search(r'<([^>]+)>; rel="next"', received.get("link", ""))
            next_url = link.group(1) if link else None
            if next_url and not next_url.startswith(RELEASES_URL.split("?")[0] + "?"):
                raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
            temporary = saved.with_suffix(".incoming")
            temporary.write_text(json.dumps({"value": value, "etag": received.get("etag"), "next": next_url}))
            temporary.replace(saved)
            return value, next_url

    def cached(self, *, errors=None):
        result = []
        for path in self.root.glob("*/distribution.json"):
            # a download in progress uses a temporary folder here
            if not re.fullmatch(r"[0-9a-f]{64}", path.parent.name):
                continue
            try:
                manifest, _ = verify_runtime(path, bootstrap_from_archive=True)
                if manifest["channel"] == "stable":
                    result.append((manifest, path))
            except OSError as error:
                if errors is not None:
                    errors.append((path, error))
            except (ValueError, KeyError, TypeError, zipfile.BadZipFile):
                continue
        return sorted(result, key=lambda row: version_key(row[0]["version"]), reverse=True)

    def _release_pages(self):
        releases, url, visited = [], RELEASES_URL, set()
        while url:
            if url in visited:
                raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
            visited.add(url)
            page, url = self._metadata(url)
            if not isinstance(page, list):
                raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
            releases.extend(page)
        return releases

    def _stable_release(self, assets, candidates, release):
        try:
            manifest, _ = self._metadata(assets["distribution.json"])
            validate_manifest(manifest)
            if manifest["channel"] == "stable":
                candidates.append((manifest, assets))
        except (ValueError, KeyError, TypeError) as error:
            self.emit("core_update_status", state="skipped",
                      technical_message='Game connection release {value_0} skipped: {value_1}'.format(value_0=f"{release.get('tag_name', 'unknown')}", value_1=f'{error}'))

    def _release_candidates(self, releases):
        candidates = []
        for release in releases:
            if release.get("draft") or release.get("prerelease"):
                continue
            assets = {asset["name"]: asset["browser_download_url"] for asset in release.get("assets", [])}
            if "distribution.json" not in assets or "sentinel-runtime.zip" not in assets:
                continue
            if any(not assets[name].startswith("https://github.com/snowzzrra/Sentinel-Core/releases/download/") for name in ("distribution.json", "sentinel-runtime.zip")):
                raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
            self._stable_release(assets, candidates, release)
        return candidates

    def _update_deferred(self):
        retry = self.root / "retry.json"
        try:
            deferred_until = json.loads(retry.read_text()).get("after", 0) if retry.exists() else 0
        except (OSError, ValueError):
            return False
        return isinstance(deferred_until, int | float) and deferred_until > time.time()

    def _download_releases(self, preferred_build):
        candidates = self._release_candidates(self._release_pages())
        if not candidates:
            return
        manifest, assets = max(candidates, key=lambda row: version_key(row[0]["version"]))
        self._download(manifest, assets)
        for manifest, assets in candidates:
            if manifest["build_id"] == preferred_build:
                self._download(manifest, assets)
                break

    def check(self, *, preferred_build=None):
        with self._lock:
            self.checked = True
            if self._update_deferred():
                self.emit("core_update_status", state="deferred", message='Update service is busy. Try again later.')
                return
            self._download_error = None
            self.emit("core_update_status", state="checking", message=player_text("launcher.core_runtime", "checking_for_game_connection_updates"))
            try:
                with _runtime_file(self.root):
                    self.root.mkdir(parents=True, exist_ok=True)
                self._download_releases(preferred_build)
                self.emit("core_update_status", state="checked", message=player_text("launcher.core_runtime", "update_check_finished"))
            except CoreFileError as error:
                self._download_error = error
                self.emit("core_update_status", state="deferred", code=error.code,
                          message=str(error), user_message=str(error),
                          technical_message=str(error.__cause__ or error))
            except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
                self.emit("core_update_status", state="deferred", message='Update check failed. Retry later.', technical_message=str(error))

    def _download(self, manifest, assets):
        identity = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        destination = self.root / identity
        if (destination / "distribution.json").exists():
            try:
                verify_runtime(destination / "distribution.json", bootstrap_from_archive=True)
                return
            except (FileNotFoundError, ValueError, zipfile.BadZipFile):
                pass
            except OSError as error:
                raise _core_file_error(Path(error.filename or destination / "distribution.json"), error) from error
        self.emit("core_update_status", state="downloading", message=player_text("launcher.core_runtime", "downloading_game_connection_files_value_0", value_0=str(manifest["version"])))
        with _runtime_file(self.root):
            temporary = tempfile.TemporaryDirectory(dir=self.root)
        with temporary as directory:
            stage = Path(directory)
            archive = stage / "sentinel-runtime.zip"
            self._fetch_archive(assets[archive.name], archive)
            with _runtime_file(archive):
                self._extract_runtime(manifest, stage, archive)
                self._publish_runtime(stage, destination)

    def _fetch_archive(self, url, archive):
        try:
            self.transport.fetch(url, archive)
        except urllib.error.URLError:
            raise
        except OSError as error:
            if not error.filename:
                raise
            raise _core_file_error(archive, error) from error

    @staticmethod
    def _extract_runtime(manifest, stage, archive):
        records = {item["path"]: item for item in manifest["artifacts"]}
        verify_bytes(archive.name, archive.read_bytes(), records[archive.name])
        with zipfile.ZipFile(archive) as package:
            if set(package.namelist()) != set(records) - {archive.name} or len(package.namelist()) != len(records) - 1:
                raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
            for name in package.namelist():
                if package.getinfo(name).file_size != records[name]["size"]:
                    raise ValueError('The game connection download could not be checked. Retry later. If it continues, select Help -> SAVE SUPPORT REPORT.')
                data = package.read(name)
                verify_bytes(name, data, records[name])
                if name == "msimg32.dll":
                    continue
                path = stage / name
                with _runtime_file(path):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
        path = stage / "distribution.json"
        with _runtime_file(path):
            path.write_text(json.dumps(manifest), encoding="utf-8")
            verify_runtime(path, bootstrap_from_archive=True)

    @staticmethod
    def _publish_runtime(stage, destination):
        destination.mkdir(parents=True, exist_ok=True)
        for path in stage.rglob("*"):
            if path.is_file():
                target = destination / path.relative_to(stage)
                with _runtime_file(target):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(path, target)

    def _verified_selection(self, selected, installed, errors):
        if selected:
            try:
                manifest, _ = verify_runtime(Path(str(selected)), bootstrap_from_archive=True)
                if not installed.ok or manifest["build_id"] != installed.details["build_id"]:
                    selected = None
            except OSError as error:
                errors.append((Path(str(selected)), error))
                selected = None
            except (ValueError, KeyError, TypeError, zipfile.BadZipFile):
                selected = None
        return selected

    def _cached_runtime_available(self, selected, installed, hold):
        available = selected or any(
            not installed.ok or (row[0]["build_id"] == installed.details["build_id"] if hold else
                                version_key(row[0]["version"]) >= version_key(installed.details["version"]))
            for row in self.cached())
        return available

    def _matching_runtime_candidates(self, installed, hold, candidates):
        if installed.ok:
            if hold:
                candidates = [row for row in candidates if row[0]["build_id"] == installed.details["build_id"]]
            else:
                candidates = [row for row in candidates if version_key(row[0]["version"]) >= version_key(installed.details["version"])]
        return candidates

    def _override_runtime(self, config):
        override = config.get("core_runtime_manifest")
        if override:
            path = Path(str(override)).expanduser().resolve()
            if path.is_dir():
                path /= "distribution.json"
            with _runtime_file(path):
                verify_runtime(path, bootstrap_from_archive=True)
            return path

    def _hold_installed_runtime(self, installed, config, refresh):
        try:
            running = bool(detect_doom_processes())
        except ProcessInspectionError:
            running = True
        hold = installed.ok and (running or (not config.get("core_auto_update", True) and not refresh))
        return hold

    def _select_cached_runtime(self, available, installed, hold, selected, errors):
        with self._lock if not available else contextlib.nullcontext():
            candidates = self.cached(errors=errors)
        candidates = self._matching_runtime_candidates(installed, hold, candidates)
        if candidates:
            return candidates[0][1]
        if selected:
            return Path(str(selected))
        if self._download_error is not None:
            raise self._download_error
        if errors:
            path, error = errors[-1]
            raise _core_file_error(Path(error.filename or path), error) from error
        raise RuntimeError('Game connection files are unavailable. Open Help and select Repair Game Connection.')

    def resolve(self, config, game_root, *, refresh=False):
        override = self._override_runtime(config)
        if override is not None:
            return override
        installed = probe_core(game_root)
        selected = config.get("selected_core_runtime_manifest")
        errors = []
        selected = self._verified_selection(selected, installed, errors)
        hold = self._hold_installed_runtime(installed, config, refresh)
        if hold and selected and not refresh:
            return Path(str(selected))
        preferred_build = installed.details["build_id"] if installed.ok and not config.get("core_auto_update", True) else None
        available = self._cached_runtime_available(selected, installed, hold)
        if refresh or (not self.checked and not available):
            self.check(preferred_build=preferred_build)
        return self._select_cached_runtime(available, installed, hold, selected, errors)
