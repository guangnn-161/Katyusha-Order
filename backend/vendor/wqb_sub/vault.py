"""Current-user Windows DPAPI storage. No password or plaintext file fallback."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time


_UNCONDITIONAL = object()


class VaultError(Exception):
    """A sanitized local session-storage failure."""


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(value: bytes):
    buffer = ctypes.create_string_buffer(value, len(value))
    return _Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _crypt(value: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise VaultError("Persistent authentication requires Windows DPAPI.")
    # User scope deliberately omits CRYPTPROTECT_LOCAL_MACHINE.
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
                                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                                           ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, source_buffer = _blob(value)
    entropy, entropy_buffer = _blob(b"WQB_Sub/session/v1")
    output = _Blob()
    try:
        if decrypt:
            ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(entropy),
                                            None, None, 1, ctypes.byref(output))
        else:
            ok = crypt32.CryptProtectData(ctypes.byref(source), "WQB_Sub session", ctypes.byref(entropy),
                                          None, None, 1, ctypes.byref(output))
        if not ok:
            raise VaultError("Windows could not protect or unlock this session for the current user.")
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        # Keep backing buffers alive through the native call; release native output.
        _ = source_buffer, entropy_buffer
        if output.pbData:
            if decrypt and output.cbData:
                ctypes.memset(output.pbData, 0, output.cbData)
            kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


class SessionVault:
    """An atomic encrypted session file bound to the signed-in Windows user."""

    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "session.dpapi"

    def _check_path(self):
        if self.state_dir.is_symlink() or self.path.is_symlink():
            raise VaultError("Session storage must not be a symbolic link.")

    def revision(self):
        try:
            stat = self.path.stat()
            return (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            return None
        except OSError:
            raise VaultError("The encrypted session metadata could not be read.") from None

    @contextmanager
    def _writer_lock(self):
        """Serialize CLI/server replacements; Windows releases this lock on exit."""
        if os.name != "nt":
            yield
            return
        import msvcrt
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / ".session.lock"
        if lock_path.is_symlink():
            raise VaultError("Session lock storage must not be a symbolic link.")
        with open(lock_path, "a+b") as file:
            file.seek(0)
            if not file.read(1):
                file.write(b"\0")
                file.flush()
            acquired = False
            try:
                for _ in range(20):
                    file.seek(0)
                    try:
                        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        time.sleep(0.05)
                if not acquired:
                    raise VaultError("Another process is updating the authentication session.")
                yield
            finally:
                if acquired:
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

    def load(self) -> dict | None:
        self._check_path()
        if not self.path.exists():
            return None
        try:
            if self.path.stat().st_size > self.MAX_BYTES:
                raise VaultError("The encrypted session file is too large.")
            value = json.loads(_crypt(self.path.read_bytes(), decrypt=True))
            if not isinstance(value, dict):
                raise VaultError("The encrypted session file has an unsupported format.")
            return value
        except VaultError:
            raise
        except (OSError, ValueError, TypeError):
            raise VaultError("The encrypted session file could not be read.") from None

    def save(self, value: dict, *, expected_revision=_UNCONDITIONAL) -> bool:
        self._check_path()
        try:
            plaintext = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(plaintext) > self.MAX_BYTES:
                raise VaultError("The session is too large to store.")
            ciphertext = _crypt(plaintext, decrypt=False)
            with self._writer_lock():
                if expected_revision is not _UNCONDITIONAL and self.revision() != expected_revision:
                    return False
                descriptor, temporary = tempfile.mkstemp(prefix=".session-", suffix=".dpapi.tmp", dir=self.state_dir)
                try:
                    with os.fdopen(descriptor, "wb") as file:
                        file.write(ciphertext)
                        file.flush()
                        os.fsync(file.fileno())
                    os.replace(temporary, self.path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                return True
        except VaultError:
            raise
        except (OSError, ValueError, TypeError):
            raise VaultError("The session could not be saved securely.") from None

    def clear(self) -> None:
        self._check_path()
        try:
            # Avoid creating storage just to clear a session which never existed.
            if self.path.exists():
                with self._writer_lock():
                    self.path.unlink(missing_ok=True)
        except OSError:
            raise VaultError("The local encrypted session could not be removed.") from None
