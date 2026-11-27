"""Secure storage of the Synode session (access + refresh token) of the add-in.

* Windows: encrypted with DPAPI for the current Windows user (CryptProtectData), stored in
  %APPDATA%\\SynodeGlbExporter\\session.bin - outside the add-in folder, so reinstalling the
  add-in keeps the session and the file cannot be decrypted by another user or computer.
* Other systems: ~/.synode_glb/session.json readable by the current user only (chmod 600).

The password of the user is never stored (the plugin never sees it).
"""

import json
import os
import sys
import tempfile
import time
from typing import Optional

_ENTROPY = b"SynodeGlbExporter.session.v1"
_DPAPI_DESCRIPTION = "Synode for Autodesk Fusion session"
SESSION_VERSION = 1
_CRYPTPROTECT_UI_FORBIDDEN = 0x1  # never show a DPAPI prompt (Fusion has no console for it)
DEFAULT_EXPIRES_IN_SECONDS = 900.0  # assumed access token lifetime when the server omits `expires_in`
MAX_EXPIRES_IN_SECONDS = 30 * 24 * 3600.0  # upper bound so a bogus `expires_in` cannot keep a token forever


# --------------------------------------------------------------------- DPAPI
_dpapi_cache = None


def _dpapi():
    """Private ctypes bindings (does not change ctypes.windll used by other add-ins)."""
    global _dpapi_cache
    if _dpapi_cache is None:
        import ctypes
        from ctypes import wintypes

        class DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_pointer = ctypes.POINTER(DataBlob)
        crypt32.CryptProtectData.argtypes = [blob_pointer, wintypes.LPCWSTR, blob_pointer, ctypes.c_void_p,
                                             ctypes.c_void_p, wintypes.DWORD, blob_pointer]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.argtypes = [blob_pointer, ctypes.c_void_p, blob_pointer, ctypes.c_void_p,
                                               ctypes.c_void_p, wintypes.DWORD, blob_pointer]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        _dpapi_cache = (ctypes, DataBlob, crypt32, kernel32)
    return _dpapi_cache


def _blob(ctypes, DataBlob, data: bytes):
    buffer = ctypes.create_string_buffer(data, len(data))
    return DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _dpapi_call(protect: bool, data: bytes) -> bytes:
    ctypes, DataBlob, crypt32, kernel32 = _dpapi()
    # The buffers must stay referenced until the call returns (the blobs only hold raw pointers).
    in_blob, _in_buffer = _blob(ctypes, DataBlob, data)
    entropy_blob, _entropy_buffer = _blob(ctypes, DataBlob, _ENTROPY)
    out_blob = DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(in_blob), _DPAPI_DESCRIPTION, ctypes.byref(entropy_blob), None,
                                      None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, ctypes.byref(entropy_blob), None, None,
                                        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob))
    if not ok:
        error = ctypes.get_last_error()
        raise OSError(error, "{} failed (Windows error {})".format(
            "CryptProtectData" if protect else "CryptUnprotectData", error))
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


# --------------------------------------------------------------------- store
def default_session_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "SynodeGlbExporter", "session.bin")
    return os.path.join(os.path.expanduser("~"), ".synode_glb", "session.json")


class TokenStore:
    """Loads / saves / clears the session dictionary."""

    def __init__(self, path: Optional[str] = None, encrypt: Optional[bool] = None):
        self.path = path or default_session_path()
        self.encrypted = (sys.platform == "win32") if encrypt is None else encrypt

    def load(self) -> Optional[dict]:
        """Returns the stored session, or None if there is none or it cannot be read (e.g. copied from another user)."""
        try:
            with open(self.path, "rb") as handle:
                data = handle.read()
        except OSError:  # includes FileNotFoundError: no session yet
            return None
        try:
            if self.encrypted:
                data = _dpapi_call(False, data)
            session = json.loads(data.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(session, dict) or session.get("version") != SESSION_VERSION:
            return None
        if not isinstance(session.get("access_token"), str) or not session["access_token"]:
            return None
        return session

    def save(self, session: dict) -> None:
        data = json.dumps(dict(session, version=SESSION_VERSION), separators=(",", ":")).encode("utf-8")
        if self.encrypted:
            data = _dpapi_call(True, data)
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, mode=0o700, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".session-", suffix=".tmp", dir=folder)  # created with mode 0600
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            if not self.encrypted:
                os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def clear(self) -> None:
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass


def expiry_from_response(expires_in, now: Optional[float] = None) -> float:
    """Absolute expiry time (epoch seconds) from the `expires_in` of a token response."""
    now = time.time() if now is None else now
    try:
        seconds = float(expires_in)
    except (TypeError, ValueError):
        seconds = DEFAULT_EXPIRES_IN_SECONDS
    if seconds != seconds or seconds < 0:  # NaN or negative
        seconds = 0.0
    return now + min(seconds, MAX_EXPIRES_IN_SECONDS)
