"""Bounded random access to local files and trusted HTTPS range sources."""

from __future__ import annotations

import hashlib
import io
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from ..errors import DownloadIntegrityError, NoCoverageError, ProviderUnavailableError
from . import HTTP_USER_AGENT
from .atomic import finalize_part

_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
# A shared cap prevents nested or simultaneous readers from multiplying requests.
_HTTP_CONNECTIONS = BoundedSemaphore(4)


class RandomAccessReader(Protocol):
    """Read exact byte ranges from a finite immutable object."""

    @property
    def size(self) -> int: ...

    def read(self, offset: int, length: int) -> bytes: ...


class RangeOpener(Protocol):
    def open(self, request: Request, timeout: float) -> Any: ...


@dataclass(frozen=True, slots=True)
class LocalRandomAccessReader:
    """Random access backed by one local file."""

    path: Path
    size: int

    @classmethod
    def open(cls, path: Path) -> LocalRandomAccessReader:
        return cls(path, path.stat().st_size)

    def read(self, offset: int, length: int) -> bytes:
        _validate_range(offset, length, self.size)
        with self.path.open("rb") as stream:
            stream.seek(offset)
            payload = stream.read(length)
        if len(payload) != length:
            raise DownloadIntegrityError("Local random-access read was truncated")
        return payload


class RandomAccessIO(io.RawIOBase):
    """Expose a bounded random-access reader as a seekable binary stream."""

    def __init__(self, reader: RandomAccessReader) -> None:
        self.reader = reader
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        origins = {
            io.SEEK_SET: 0,
            io.SEEK_CUR: self._position,
            io.SEEK_END: self.reader.size,
        }
        if whence not in origins:
            raise ValueError("Unsupported seek mode")
        position = origins[whence] + offset
        if position < 0:
            raise ValueError("Cannot seek before the start of the source")
        self._position = position
        return position

    def read(self, size: int = -1) -> bytes:
        remaining = max(0, self.reader.size - self._position)
        amount = remaining if size is None or size < 0 else min(size, remaining)
        if amount == 0:
            return b""
        payload = self.reader.read(self._position, amount)
        self._position += len(payload)
        return payload


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class HttpRangeReader:
    """Read and cache fixed-size blocks from one allowlisted HTTPS object."""

    def __init__(
        self,
        url: str,
        cache_directory: Path,
        *,
        allowed_hosts: frozenset[str],
        maximum_source_bytes: int,
        block_bytes: int = 65_536,
        timeout_seconds: float = 30.0,
        opener: RangeOpener | None = None,
        cache_key: str | None = None,
    ) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in allowed_hosts
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Remote raster URL is not an allowlisted HTTPS source")
        if maximum_source_bytes <= 0 or block_bytes <= 0 or timeout_seconds <= 0:
            raise ValueError("Remote random-access limits must be positive")
        self.url = url
        if cache_key is not None and not cache_key:
            raise ValueError("Remote random-access cache key cannot be empty")
        self._cache_directory = (
            cache_directory / hashlib.sha256((cache_key or url).encode()).hexdigest()
        )
        self._maximum_source_bytes = maximum_source_bytes
        self._block_bytes = block_bytes
        self._timeout_seconds = timeout_seconds
        self._opener = opener or build_opener(_NoRedirects())
        first, total = self._fetch(0, block_bytes)
        self.size = total
        self._store_block(0, first)

    def read(self, offset: int, length: int) -> bytes:
        return self.read_ranges(((offset, length),))[0]

    def read_ranges(self, ranges: tuple[tuple[int, int], ...]) -> tuple[bytes, ...]:
        """Fetch independent ranges together, sharing blocks and preserving order."""

        required_blocks: set[int] = set()
        for offset, length in ranges:
            _validate_range(offset, length, self.size)
            first = offset // self._block_bytes
            last = (offset + length - 1) // self._block_bytes
            required_blocks.update(range(first, last + 1))
        blocks: dict[int, bytes] = {}
        batches: list[list[int]] = []
        # Merge adjacent misses to amortize HTTP/TLS latency without overfetching.
        maximum_batch_blocks = max(1, 1_048_576 // self._block_bytes)
        for index in sorted(required_blocks):
            path = self._block_path(index)
            expected = min(self._block_bytes, self.size - index * self._block_bytes)
            if path.is_file() and path.stat().st_size == expected:
                blocks[index] = path.read_bytes()
            elif (
                batches and batches[-1][-1] == index - 1
                and len(batches[-1]) < maximum_batch_blocks
            ):
                batches[-1].append(index)
            else:
                batches.append([index])
        if len(batches) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(batches))) as executor:
                for fetched in executor.map(self._fetch_blocks, batches):
                    blocks.update(fetched)
        elif batches:
            blocks.update(self._fetch_blocks(batches[0]))
        outputs = []
        for offset, length in ranges:
            first = offset // self._block_bytes
            last = (offset + length - 1) // self._block_bytes
            payload = b"".join(blocks[index] for index in range(first, last + 1))
            relative = offset - first * self._block_bytes
            outputs.append(payload[relative : relative + length])
        return tuple(outputs)

    def _fetch_blocks(self, indices: list[int]) -> dict[int, bytes]:
        offset = indices[0] * self._block_bytes
        length = min(len(indices) * self._block_bytes, self.size - offset)
        payload, total = self._fetch(offset, length)
        if total != self.size:
            raise DownloadIntegrityError("Remote raster size changed during range access")
        blocks = {}
        for position, index in enumerate(indices):
            block = payload[position * self._block_bytes : (position + 1) * self._block_bytes]
            self._store_block(index, block)
            blocks[index] = block
        return blocks

    def _fetch(self, offset: int, length: int) -> tuple[bytes, int]:
        request = Request(
            self.url,
            headers={
                "User-Agent": HTTP_USER_AGENT,
                "Range": f"bytes={offset}-{offset + length - 1}",
                "Accept-Encoding": "identity",
            },
        )
        try:
            with _HTTP_CONNECTIONS, self._opener.open(
                request, timeout=self._timeout_seconds
            ) as response:
                status = getattr(response, "status", None)
                content_range = response.headers.get("Content-Range", "")
                match = _CONTENT_RANGE.fullmatch(content_range)
                payload = response.read(length + 1)
        except HTTPError as exc:
            if exc.code == 404:
                raise NoCoverageError("Remote raster has no data for this area") from None
            raise ProviderUnavailableError(
                f"Remote raster range request returned HTTP {exc.code}"
            ) from None
        except OSError as exc:
            raise ProviderUnavailableError("Remote raster range request failed") from exc
        if status != 206 or match is None:
            raise DownloadIntegrityError("Remote raster source did not honor HTTP Range")
        start, end, total = (int(value) for value in match.groups())
        if total > self._maximum_source_bytes:
            raise DownloadIntegrityError(
                f'Remote raster exceeds the source size limit '
                f'({total:,} bytes > {self._maximum_source_bytes:,} bytes)'
            )
        expected = min(length, total - offset)
        if (
            start != offset
            or end != offset + expected - 1
            or len(payload) != expected
        ):
            raise DownloadIntegrityError("Remote raster returned an invalid byte range")
        return payload, total

    def _store_block(self, block_index: int, payload: bytes) -> None:
        path = self._block_path(block_index)
        if path.is_file() and path.stat().st_size == len(payload):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{uuid4().hex}.part")
        part.unlink(missing_ok=True)
        part.write_bytes(payload)
        try:
            finalize_part(part, path)
        except DownloadIntegrityError:
            if not path.is_file() or path.read_bytes() != payload:
                raise
        finally:
            part.unlink(missing_ok=True)

    def _block_path(self, block_index: int) -> Path:
        return self._cache_directory / f"{block_index:012d}.bin"


def _validate_range(offset: int, length: int, size: int) -> None:
    if offset < 0 or length <= 0 or offset + length > size:
        raise ValueError("Random-access range is outside the source")
