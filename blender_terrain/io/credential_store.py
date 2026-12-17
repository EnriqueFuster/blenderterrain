"""OS-protected secrets; no plaintext or application-managed encryption fallback."""

from __future__ import annotations

import shutil
import subprocess
import sys
from functools import cache
from typing import Protocol

from ..errors import BlenderTerrainError


class CredentialStoreError(BlenderTerrainError):
    """The operating system could not access its secure credential store."""


class SecretStore(Protocol):
    def get(self, service: str) -> str | None: ...
    def set(self, service: str, value: str) -> None: ...
    def delete(self, service: str) -> None: ...


class SecretToolStore:
    """Use the desktop Secret Service, passing secret contents over stdin only."""

    def __init__(self, executable: str) -> None:
        self._executable = executable

    def _run(self, action: str, service: str, value: str | None = None) -> bytes | None:
        command = [self._executable, action]
        if action == "store":
            command.append("--label=BlenderTerrain account")
        command += ["application", "BlenderTerrain", "service", service]
        try:
            result = subprocess.run(
                command, input=None if value is None else value.encode("utf-8"),
                capture_output=True, shell=False, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            raise CredentialStoreError("Cannot access the desktop password manager") from None
        if result.returncode == 0:
            return result.stdout
        if action in {"lookup", "clear"} and result.returncode == 1 and not result.stderr:
            return None
        raise CredentialStoreError("Unlock the desktop password manager and retry")

    def get(self, service: str) -> str | None:
        value = self._run("lookup", service)
        return value.decode("utf-8") if value else None

    def set(self, service: str, value: str) -> None:
        self._run("store", service, value)

    def delete(self, service: str) -> None:
        self._run("clear", service)


def available() -> bool:
    return sys.platform in {"win32", "darwin"} or shutil.which("secret-tool") is not None


@cache
def _backend() -> SecretStore:
    system: str = sys.platform
    if system == "win32":
        from .windows_credentials import WindowsCredentialStore

        return WindowsCredentialStore()
    if system == "darwin":
        from .macos_credentials import MacKeychainStore

        return MacKeychainStore()
    executable = shutil.which("secret-tool")
    if executable:
        return SecretToolStore(executable)
    raise CredentialStoreError(
        "Secure account storage requires a Secret Service password manager and secret-tool"
    )


def get_secret(service: str) -> str | None:
    try:
        return _backend().get(service)
    except (OSError, ValueError, AttributeError):
        raise CredentialStoreError("Cannot read the saved account securely") from None


def set_secret(service: str, value: str) -> None:
    try:
        _backend().set(service, value)
    except (OSError, ValueError, AttributeError):
        raise CredentialStoreError(
            "Cannot save the account in the system password manager"
        ) from None


def delete_secret(service: str) -> None:
    try:
        _backend().delete(service)
    except (OSError, AttributeError):
        raise CredentialStoreError(
            "Cannot remove the account from the system password manager"
        ) from None
