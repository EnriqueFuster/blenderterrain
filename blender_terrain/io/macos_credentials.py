"""macOS Keychain access without a password-bearing command line or dependencies."""

from __future__ import annotations

import ctypes
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


class MacKeychainStore:
    def __init__(self) -> None:
        self._security: Any = ctypes.CDLL(
            "/System/Library/Frameworks/Security.framework/Security"
        )
        self._cf: Any = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        ptr = ctypes.c_void_p
        self._cf.CFStringCreateWithCString.argtypes = [ptr, ctypes.c_char_p, ctypes.c_uint32]
        self._cf.CFStringCreateWithCString.restype = ptr
        self._cf.CFDataCreate.argtypes = [ptr, ctypes.c_char_p, ctypes.c_ssize_t]
        self._cf.CFDataCreate.restype = ptr
        self._cf.CFDictionaryCreateMutable.argtypes = [ptr, ctypes.c_ssize_t, ptr, ptr]
        self._cf.CFDictionaryCreateMutable.restype = ptr
        self._cf.CFDictionarySetValue.argtypes = [ptr, ptr, ptr]
        self._cf.CFDictionarySetValue.restype = None
        self._key_callbacks = ctypes.addressof(
            ctypes.c_ubyte.in_dll(self._cf, "kCFTypeDictionaryKeyCallBacks")
        )
        self._value_callbacks = ctypes.addressof(
            ctypes.c_ubyte.in_dll(self._cf, "kCFTypeDictionaryValueCallBacks")
        )
        self._cf.CFDataGetLength.argtypes = [ptr]
        self._cf.CFDataGetLength.restype = ctypes.c_ssize_t
        self._cf.CFDataGetBytePtr.argtypes = [ptr]
        self._cf.CFDataGetBytePtr.restype = ptr
        self._cf.CFRelease.argtypes = [ptr]
        self._cf.CFRelease.restype = None
        for name, args in (
            ("SecItemCopyMatching", [ptr, ctypes.POINTER(ptr)]),
            ("SecItemAdd", [ptr, ptr]), ("SecItemUpdate", [ptr, ptr]),
            ("SecItemDelete", [ptr]),
        ):
            function = getattr(self._security, name)
            function.argtypes, function.restype = args, ctypes.c_int32

    def _constant(self, name: str) -> int:
        library = self._cf if name.startswith("kCF") else self._security
        value = ctypes.c_void_p.in_dll(library, name).value
        if value is None:
            raise OSError("Keychain constant unavailable")
        return value

    @contextmanager
    def _query(self, service: str, value: str | None = None) -> Iterator[tuple[int, int | None]]:
        references: list[int] = []
        try:
            text = self._cf.CFStringCreateWithCString(None, service.encode("utf-8"), 0x08000100)
            if not text:
                raise OSError("Keychain string allocation failed")
            references.append(text)
            data = None
            if value is not None:
                encoded = value.encode("utf-8")
                data = self._cf.CFDataCreate(None, encoded, len(encoded))
                if not data:
                    raise OSError("Keychain data allocation failed")
                references.append(data)
            # Constant keys live for the process; locally allocated values remain
            # alive until the synchronous Security framework call has returned.
            query = self._cf.CFDictionaryCreateMutable(
                None, 0, self._key_callbacks, self._value_callbacks,
            )
            if not query:
                raise OSError("Keychain dictionary allocation failed")
            references.append(query)
            self._cf.CFDictionarySetValue(query, self._constant("kSecClass"),
                                         self._constant("kSecClassGenericPassword"))
            self._cf.CFDictionarySetValue(query, self._constant("kSecAttrService"), text)
            self._cf.CFDictionarySetValue(query, self._constant("kSecAttrAccount"), text)
            yield query, data
        finally:
            for reference in reversed(references):
                self._cf.CFRelease(reference)

    def get(self, service: str) -> str | None:
        with self._query(service) as (query, _):
            self._cf.CFDictionarySetValue(query, self._constant("kSecReturnData"),
                                         self._constant("kCFBooleanTrue"))
            result = ctypes.c_void_p()
            status = self._security.SecItemCopyMatching(query, ctypes.byref(result))
            if status == -25300:  # errSecItemNotFound
                return None
            if status or not result.value:
                raise OSError("Keychain read failed")
            try:
                length = self._cf.CFDataGetLength(result)
                if not 0 <= length <= 16384:
                    raise OSError("Saved account is too large")
                return ctypes.string_at(self._cf.CFDataGetBytePtr(result), length).decode("utf-8")
            finally:
                self._cf.CFRelease(result)

    def set(self, service: str, value: str) -> None:
        with self._query(service, value) as (query, data):
            # Update rather than delete first, preserving the old item on failure.
            updates = self._cf.CFDictionaryCreateMutable(
                None, 0, self._key_callbacks, self._value_callbacks,
            )
            if not updates:
                raise OSError("Keychain dictionary allocation failed")
            try:
                self._cf.CFDictionarySetValue(updates, self._constant("kSecValueData"), data)
                status = self._security.SecItemUpdate(query, updates)
                if status == -25300:  # errSecItemNotFound
                    self._cf.CFDictionarySetValue(query, self._constant("kSecValueData"), data)
                    status = self._security.SecItemAdd(query, None)
                if status:
                    raise OSError("Keychain write failed")
            finally:
                self._cf.CFRelease(updates)

    def delete(self, service: str) -> None:
        with self._query(service) as (query, _):
            if self._security.SecItemDelete(query) not in {0, -25300}:
                raise OSError("Keychain deletion failed")
