from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import ClassVar

from doom_eap.contracts.core_distribution import read_manifest, version_key
from doom_eap.launcher.sentinel_diagnostics import sentinel_directory

_LIMIT = 4096
_FORMAT = {"schema": 1, "transport": 1, "wire": 2}
_WIDTHS = {"key": 32, "run_id": 16, "publication_id": 16, "namespace": 32,
           "control_sha256": 32, "core_build_id": 32}


def client_path(config):
    directory = sentinel_directory(config, "DoomEternalAP")
    if directory is None or not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Missing or invalid Sentinel profile")
    return directory / "client.json"


def version_bytes(version):
    version_key(version)
    raw = version.encode("ascii")
    if len(raw) >= 32:
        raise ValueError("Core version too long")
    return raw.ljust(32, b"\0")


def preparation(config, control, namespace):
    root = Path(config.get("game_root") or config["doom_base_dir"]).expanduser()
    if root.name.casefold() == "base":
        root = root.parent
    marker = root / "sentinel-prelaunch.txt"
    _plain(marker, stat.S_ISREG)
    with marker.open("rb") as stream:
        raw = stream.read(65537)
    match = re.match(rb"sentinel-run-v1\nrun=([0-9a-f]{32})\n", raw)
    if not match or len(raw) > 65536 or control["namespace_id"] != namespace:
        raise ValueError("Invalid room preparation")
    digest = hashlib.sha256(raw).hexdigest()
    selected = Path(config.get("core_runtime_manifest") or config["selected_core_runtime_manifest"])
    manifest = read_manifest((selected if selected.is_dir() else selected.parent) / "distribution.json")
    if digest != control["control_sha256"] or manifest["build_id"] != control["build_id"]:
        raise ValueError("Prepared installation changed")
    identity = dict(namespace=namespace, run_id=match[1].decode("ascii"),
                    control_sha256=digest, core_build_id=manifest["build_id"])
    return client_path(config), identity, version_bytes(manifest["version"])


def _user_token():
    token = ctypes.create_string_buffer(256)
    size = ctypes.c_ulong()
    # -4 is the current process token pseudo-handle
    if not ctypes.windll.advapi32.GetTokenInformation(ctypes.c_void_p(-4), 1, token, len(token), ctypes.byref(size)):
        raise ctypes.WinError()
    return token


def _create_windows_directory(path, sid):
    api = ctypes.windll.advapi32
    free = ctypes.windll.kernel32.LocalFree
    name = ctypes.c_wchar_p()
    descriptor = ctypes.c_void_p()
    if not api.ConvertSidToStringSidW(sid, ctypes.byref(name)):
        raise ctypes.WinError()
    try:
        sddl = f"O:{name.value}D:P(A;OICI;FA;;;{name.value})"
        if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError()
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, 0)
        if not ctypes.windll.kernel32.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            raise ctypes.WinError()
    finally:
        free(descriptor)
        free(name)


def _own_windows_file(path):
    # an elevated process creates files owned by the Administrators group
    api = ctypes.windll.advapi32
    descriptor = ctypes.create_string_buffer(64)
    sid = ctypes.c_void_p.from_buffer(_user_token())
    if not (api.InitializeSecurityDescriptor(descriptor, 1)
            and api.SetSecurityDescriptorOwner(descriptor, sid, 0)
            and api.SetFileSecurityW(str(path), 1, descriptor)):
        raise ctypes.WinError()


class _SecurityAttributes(ctypes.Structure):
    _fields_: ClassVar[list] = [("length", ctypes.c_ulong), ("descriptor", ctypes.c_void_p), ("inherit", ctypes.c_int)]


def _windows_private(path, create=False):
    api = ctypes.windll.advapi32
    token = _user_token()
    sid = ctypes.c_void_p.from_buffer(token)
    if create:
        _create_windows_directory(path, sid)
    descriptor = ctypes.create_string_buffer(8192)
    owner, acl = ctypes.c_void_p(), ctypes.c_void_p()
    present, defaulted = ctypes.c_int(), ctypes.c_int()
    if not api.GetFileSecurityW(str(path), 5, descriptor, len(descriptor), ctypes.byref(ctypes.c_ulong())):
        raise ctypes.WinError()
    if not api.GetSecurityDescriptorOwner(descriptor, ctypes.byref(owner), ctypes.byref(defaulted)):
        raise ctypes.WinError()
    if not api.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)):
        raise ctypes.WinError()
    if not owner or not api.EqualSid(owner, sid) or not present.value or not acl:
        raise PermissionError("Unsafe Sentinel owner or DACL")
    _check_ace(api, acl, sid)


def _check_ace(api, acl, sid):
    ace = ctypes.c_void_p()
    if not api.GetAce(acl, 0, ctypes.byref(ace)) or api.GetAce(acl, 1, ctypes.byref(ctypes.c_void_p())):
        raise PermissionError("Expected a single private ACE")
    # the SID follows the ACCESS_ALLOWED_ACE header and mask
    if ctypes.c_ubyte.from_address(ace.value).value != 0 or not api.EqualSid(ctypes.c_void_p(ace.value + 8), sid):
        raise PermissionError("Unexpected Sentinel access grant")


def _plain(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("Unexpected Sentinel path")
    return info


def _private(path, kind, mode):
    info = _plain(path, kind)
    if os.name == "nt":
        _windows_private(path)
    elif info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
        raise PermissionError("Unsafe Sentinel permissions")
    return info


def _directory(directory, create):
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Expected an absolute profile path")
    for parent in reversed(directory.parents):
        if create and parent == directory.parent:
            parent.mkdir(mode=0o700, exist_ok=True)
        _plain(parent, stat.S_ISDIR)
    if create and not directory.exists():
        if os.name == "nt":
            _windows_private(directory, create=True)
        else:
            directory.mkdir(mode=0o700)
    _private(directory, stat.S_ISDIR, 0o700)


@contextmanager
def _file(path, *, create=False, exclusive=False):
    flags = os.O_RDWR if create else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    if create:
        flags |= os.O_CREAT
    if exclusive:
        flags |= os.O_EXCL
    else:
        with suppress(FileNotFoundError):
            _private(path, stat.S_ISREG, 0o600)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "r+b" if create else "rb") as stream:
        if create and os.name == "nt":
            _own_windows_file(path)
        info = _private(path, stat.S_ISREG, 0o600)
        if info.st_nlink != 1 or not os.path.samestat(info, os.fstat(fd)):
            raise PermissionError("Unexpected Sentinel file identity")
        yield stream


def _validate(data):
    if not isinstance(data, dict) or set(data) != _FORMAT.keys() | _WIDTHS.keys() | {"port", "expires_at"}:
        raise ValueError("Invalid discovery fields")
    for name, value in _FORMAT.items():
        if type(data[name]) is not int or data[name] != value:
            raise ValueError("Incompatible discovery version")
    for name, width in _WIDTHS.items():
        if not isinstance(data[name], str) or not re.fullmatch(f"[0-9a-f]{{{2 * width}}}", data[name]):
            raise ValueError("Invalid discovery identity")
    _numbers(data)


def _numbers(data):
    for name, high in (("port", 65535), ("expires_at", 2**63 - 1)):
        if type(data[name]) is not int or not 1 <= data[name] <= high:
            raise ValueError("Invalid discovery number")


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate discovery field")
    return data


def read_client(path):
    _directory(path.parent, False)
    with _file(path) as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Oversized publication")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _validate(data)
    if data["expires_at"] <= time.time():
        raise ValueError("Expired publication")
    return data


def _lock(stream):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _replace(path, raw):
    if len(raw) > _LIMIT:
        raise ValueError("Oversized publication")
    with suppress(FileNotFoundError):
        with _file(path):
            pass
    temp = path.with_name(f".client-{secrets.token_hex(16)}.tmp")
    created = False
    try:
        with _file(temp, create=True, exclusive=True) as stream:
            created = True
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if created:
            temp.unlink(missing_ok=True)


@contextmanager
def publish(path, identity, port):
    _directory(path.parent, True)
    with _file(path.with_suffix(".lock"), create=True) as lock:
        _lock(lock)
        data = dict(_FORMAT, **identity, port=port, key=secrets.token_hex(32),
                    publication_id=secrets.token_hex(16), expires_at=int(time.time()) + 86400)
        _validate(data)
        raw = json.dumps(data, separators=(",", ":")).encode("ascii")
        _replace(path, raw)
        try:
            yield data, lock
        finally:
            with suppress(FileNotFoundError):
                with _file(path) as stream:
                    ours = secrets.compare_digest(stream.read(_LIMIT + 1), raw)
                if ours:
                    path.unlink()
