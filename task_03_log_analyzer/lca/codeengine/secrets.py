"""Keep the GitLab token out of config files.

Order: the LCA_GITLAB_TOKEN environment variable, then the OS credential store (Windows
Credential Manager through advapi32, or the `keyring` package elsewhere if it is installed).
If neither store is available the token lives only in memory for the session.
"""
from __future__ import annotations

import os
import urllib.parse
from typing import Optional

SERVICE = "LogAnalyzer:gitlab:"
OLD_SERVICES = ("LogAnalyser:gitlab:", "logcatAnalizer:gitlab:")  # earlier names; still read


def _target(url: str, service: str = SERVICE) -> str:
    u = urllib.parse.urlparse(url)
    return service + (u.netloc or url)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _CRED(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _adv.CredWriteW.argtypes = [ctypes.POINTER(_CRED), wintypes.DWORD]
    _adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CRED))]
    _adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _adv.CredFree.argtypes = [ctypes.c_void_p]
    _GENERIC, _PERSIST_LOCAL = 1, 2

    def _store(target: str, secret: str) -> bool:
        blob = secret.encode("utf-8")
        buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        c = _CRED(Type=_GENERIC, TargetName=target, CredentialBlobSize=len(blob),
                  CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), Persist=_PERSIST_LOCAL,
                  UserName="LogAnalyzer")
        return bool(_adv.CredWriteW(ctypes.byref(c), 0))

    def _load(target: str) -> Optional[str]:
        p = ctypes.POINTER(_CRED)()
        if not _adv.CredReadW(target, _GENERIC, 0, ctypes.byref(p)):
            return None
        try:
            c = p.contents
            return bytes(c.CredentialBlob[:c.CredentialBlobSize]).decode("utf-8")
        finally:
            _adv.CredFree(p)

    def _delete(target: str) -> bool:
        return bool(_adv.CredDeleteW(target, _GENERIC, 0))

    BACKEND = "Windows Credential Manager"
else:
    try:
        import keyring  # type: ignore

        def _store(target, secret):
            keyring.set_password(target, "token", secret)
            return True

        def _load(target):
            return keyring.get_password(target, "token")

        def _delete(target):
            try:
                keyring.delete_password(target, "token")
                return True
            except Exception:
                return False

        BACKEND = "system keyring"
    except ImportError:
        _store = _load = _delete = None
        BACKEND = None

_session = {}


def save_token(url: str, token: str, persist: bool = True) -> str:
    """Returns where it was kept."""
    t = _target(url)
    _session[t] = token
    if persist and _store is not None and _store(t, token):
        return BACKEND
    return "this session only"


def load_token(url: str) -> Optional[str]:
    env = os.environ.get("LCA_GITLAB_TOKEN")
    if env:
        return env
    t = _target(url)
    if t in _session:
        return _session[t]
    if _load is None:
        return None
    for target in (t,) + tuple(_target(url, s) for s in OLD_SERVICES):
        found = _load(target)
        if found:
            return found
    return None


def delete_token(url: str) -> None:
    t = _target(url)
    _session.pop(t, None)
    if _delete is not None:
        _delete(t)
        for s in OLD_SERVICES:
            _delete(_target(url, s))
