"""Windows Credential Manager access through the system WinCred API."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


class WindowsCredentialStore:
    def __init__(self) -> None:
        api: Any = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        pointer = ctypes.POINTER(_Credential)
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(pointer)]
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = [pointer, wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        api.CredFree.restype = None
        self._api = api

    def get(self, service: str) -> str | None:
        pointer = ctypes.POINTER(_Credential)()
        if not self._api.CredReadW(service, 1, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == 1168:  # ERROR_NOT_FOUND
                return None
            raise OSError("Windows Credential Manager read failed")
        try:
            record = pointer.contents
            encoded = ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize)
            return encoded.decode("utf-8")
        finally:
            self._api.CredFree(pointer)

    def set(self, service: str, value: str) -> None:
        encoded = value.encode("utf-8")
        if len(encoded) > 2560:
            raise ValueError("Account exceeds the Windows credential size limit")
        blob = (ctypes.c_ubyte * len(encoded)).from_buffer_copy(encoded)
        record = _Credential()
        record.Type = 1  # CRED_TYPE_GENERIC
        record.TargetName = service
        record.UserName = "BlenderTerrain"
        record.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
        record.CredentialBlobSize = len(encoded)
        record.Persist = 2  # Current user, subsequent logons on this computer.
        if not self._api.CredWriteW(ctypes.byref(record), 0):
            raise OSError("Windows Credential Manager write failed")

    def delete(self, service: str) -> None:
        if not self._api.CredDeleteW(service, 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError("Windows Credential Manager deletion failed")
