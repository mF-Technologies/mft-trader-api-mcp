"""Keep staged account credentials private and preserve Windows file ACLs."""

import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from .config import ConfigError


class AccountRecoveryError(ConfigError):
    def __init__(self, backup: Path) -> None:
        self.backup = backup
        super().__init__(f"Could not restore the original account file. Backup retained: {backup}")


if sys.platform == "win32":
    from ctypes import WinDLL, WinError, c_void_p, get_last_error
    from ctypes.wintypes import BOOL, DWORD, LPCWSTR

    _win32api = import_module("win32api")
    _win32con = import_module("win32con")
    _win32file = import_module("win32file")
    _security = import_module("win32security")
    _win_error = import_module("pywintypes").error
    _win_codes = import_module("winerror")

    def _private_windows_security(parent: Path, *, directory: bool) -> Any:
        volume = _win32file.GetVolumePathName(str(parent))
        _, _, _, flags, _ = _win32api.GetVolumeInformation(volume)
        if not flags & _win32con.FILE_PERSISTENT_ACLS:
            raise ConfigError(
                "Choose an account folder on a Windows volume that supports file ACLs."
            )
        token = _security.OpenProcessToken(_win32api.GetCurrentProcess(), _win32con.TOKEN_QUERY)
        try:
            owner = _security.ConvertSidToStringSid(
                _security.GetTokenInformation(token, _security.TokenUser)[0],
            )
        finally:
            token.Close()
        inheritance = "OICI" if directory else ""
        attributes = _security.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = (
            _security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"D:P(A;{inheritance};FA;;;{owner})", _security.SDDL_REVISION_1,
            )
        )
        return attributes

    def _create_windows_account_directory(parent: Path, prefix: str) -> Path:
        parent = parent.resolve()
        directory = parent / f"{prefix}{uuid4().hex}"
        try:
            attributes = _private_windows_security(parent, directory=True)
            _win32file.CreateDirectory(str(directory), attributes)
        except _win_error as exc:
            raise ConfigError("Could not create a protected account directory.") from exc
        return directory

    def _remove_windows_account_directory(directory: Path) -> None:
        if not directory.is_symlink() and directory.resolve(strict=False) == directory:
            shutil.rmtree(directory)

    def _replace_windows_file(source: Path, target: Path, backup: Path) -> None:
        # ReplaceFileW preserves the destination ACL and can move the old file to backup
        # even when the new file cannot be moved into place.
        replace = WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = [LPCWSTR, LPCWSTR, LPCWSTR, DWORD, c_void_p, c_void_p]
        replace.restype = BOOL
        if not replace(str(target), str(source), str(backup), 0, None, None):
            raise WinError(get_last_error())


@contextmanager
def private_account_directory(parent: Path) -> Iterator[Path]:
    if sys.platform == "win32":
        directory = _create_windows_account_directory(parent, ".env.account-")
        cleanup = True
        try:
            yield directory
        except AccountRecoveryError as exc:
            cleanup = not exc.backup.is_relative_to(directory)
            raise
        finally:
            if cleanup:
                _remove_windows_account_directory(directory)
    else:
        with TemporaryDirectory(dir=parent, prefix=".env.account-") as directory:
            yield Path(directory)


def create_private_account_file(path: Path, contents: bytes) -> None:
    if sys.platform == "win32":
        try:
            attributes = _private_windows_security(path.parent, directory=False)
            handle = _win32file.CreateFile(
                str(path), _win32con.GENERIC_WRITE, 0, attributes, _win32con.CREATE_NEW,
                _win32con.FILE_ATTRIBUTE_NORMAL, None,
            )
            try:
                _win32file.WriteFile(handle, contents)
            finally:
                handle.Close()
        except _win_error as exc:
            if exc.winerror in {_win_codes.ERROR_FILE_EXISTS, _win_codes.ERROR_ALREADY_EXISTS}:
                raise FileExistsError(path) from exc
            raise ConfigError("Could not create a private account file.") from exc
    else:
        with path.open("xb") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(contents)


def replace_account_file(source: Path, target: Path) -> None:
    if sys.platform == "win32":
        directory = _create_windows_account_directory(target.parent, ".env.account-recovery-")
        backup = directory / ".env.backup"
        cleanup = False
        try:
            try:
                _replace_windows_file(source, target, backup)
            except OSError as exc:
                try:
                    if backup.exists():
                        # Windows rename refuses to overwrite a file created at target.
                        backup.rename(target)
                except OSError as restore_error:
                    raise AccountRecoveryError(backup) from restore_error
                cleanup = True
                raise ConfigError(
                    "Could not replace the account file while preserving its permissions."
                ) from exc
            cleanup = True
        finally:
            if cleanup:
                _remove_windows_account_directory(directory)
    else:
        source.chmod(0o600)
        source.replace(target)
