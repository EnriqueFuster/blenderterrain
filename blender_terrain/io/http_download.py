"""Bounded cached downloads for trusted public raster assets."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from ..errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderUnavailableError,
)
from . import HTTP_USER_AGENT
from .atomic import finalize_part, safe_destination
from .tiff_validation import validate_tiff_header

_CHUNK_SIZE = 1024 * 1024
_TIFF_CONTENT_TYPES = {
    "application/geotiff",
    "application/octet-stream",
    "application/tiff",
    "binary/octet-stream",
    "image/tif",
    "image/tiff",
}
_RETRYABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


class _Response(Protocol):
    headers: Message

    def read(self, amount: int = -1) -> bytes: ...

    def __enter__(self) -> _Response: ...

    def __exit__(self, *args: object) -> None: ...


class _Opener(Protocol):
    def open(self, request: Request, timeout: float) -> _Response: ...


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class _RetryableDownloadError(Exception):
    def __init__(self, message: str, *, retry_after: float = 0, rate_limited: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.rate_limited = rate_limited


@dataclass(frozen=True, slots=True)
class DownloadedAsset:
    path: Path
    bytes: int
    cached: bool


def download_public_tiff(
    url: str,
    cache_directory: Path,
    filename: str,
    *,
    maximum_bytes: int,
    timeout_seconds: float = 30.0,
    retries: int = 2,
    progress_callback: Callable[[int, int | None], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    opener: _Opener | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    not_found_is_no_coverage: bool = False,
    trusted_http_hosts: frozenset[str] = frozenset(),
) -> DownloadedAsset:
    """Download a TIFF; plain HTTP requires an explicit trusted host."""

    return _download_public_asset(
        url, cache_directory, filename, maximum_bytes=maximum_bytes,
        timeout_seconds=timeout_seconds, retries=retries, progress_callback=progress_callback,
        cancelled=cancelled, opener=opener, sleeper=sleeper,
        not_found_is_no_coverage=not_found_is_no_coverage, trusted_http_hosts=trusted_http_hosts,
    )


def download_public_zip(
    url: str, cache_directory: Path, filename: str, *, maximum_bytes: int,
    progress_callback: Callable[[int, int | None], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> DownloadedAsset:
    """Use the same bounded atomic transport for official ZIP archives."""
    return _download_public_asset(
        url, cache_directory, filename, maximum_bytes=maximum_bytes,
        progress_callback=progress_callback, cancelled=cancelled,
        content_types=frozenset({"application/zip", "application/octet-stream",
                                 "application/x-zip-compressed"}),
        validator=_validate_zip,
    )


def _validate_zip(path: Path) -> None:
    from zipfile import is_zipfile

    if not is_zipfile(path):
        raise DownloadIntegrityError("Source did not return a ZIP archive")


def _download_public_asset(
    url: str,
    cache_directory: Path,
    filename: str,
    *,
    maximum_bytes: int,
    timeout_seconds: float = 30.0,
    retries: int = 2,
    progress_callback: Callable[[int, int | None], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    opener: _Opener | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    not_found_is_no_coverage: bool = False,
    trusted_http_hosts: frozenset[str] = frozenset(),
    content_types: frozenset[str] = frozenset(_TIFF_CONTENT_TYPES),
    validator: Callable[[Path], object] = validate_tiff_header,
) -> DownloadedAsset:
    """Download a TIFF; plain HTTP requires an explicit trusted host."""

    _validate_request(url, maximum_bytes, timeout_seconds, retries, trusted_http_hosts)
    cache_directory.mkdir(parents=True, exist_ok=True)
    destination = safe_destination(cache_directory, filename)
    if destination.exists():
        size = destination.stat().st_size
        if size > maximum_bytes:
            raise DownloadIntegrityError("Cached raster exceeds the configured byte limit")
        validator(destination)
        return DownloadedAsset(destination, size, True)

    part_path = destination.with_name(f"{destination.name}.{uuid4().hex}.part")
    client = opener or cast(_Opener, build_opener(_NoRedirects()))
    for attempt in range(retries + 1):
        try:
            written = _download_once(
                client,
                url,
                part_path,
                maximum_bytes,
                timeout_seconds,
                progress_callback,
                cancelled,
                not_found_is_no_coverage,
                content_types,
            )
            validator(part_path)
            try:
                finalize_part(part_path, destination)
            except DownloadIntegrityError:
                if not destination.is_file():
                    raise
                # Another request may have published the same cached resource.
                size = destination.stat().st_size
                if size > maximum_bytes:
                    raise DownloadIntegrityError(
                        "Cached raster exceeds the configured byte limit"
                    ) from None
                validator(destination)
                part_path.unlink(missing_ok=True)
                return DownloadedAsset(destination, size, True)
            return DownloadedAsset(destination, written, False)
        except _RetryableDownloadError as exc:
            part_path.unlink(missing_ok=True)
            source = urlsplit(url).hostname
            if attempt == retries:
                raise ProviderUnavailableError(
                    f"Raster source at {source}: {exc}; failed after {attempt + 1} attempts. "
                    "Try again later"
                ) from exc
            delay = max(exc.retry_after, (30 if exc.rate_limited else 0.25) * (2**attempt))
            if delay > 120:
                raise ProviderUnavailableError(
                    f"Raster source at {source}: {exc}; retry after {delay:g} seconds"
                ) from exc
            # Keep cancellation responsive while respecting the server's cooldown.
            while delay > 0:
                if cancelled is not None and cancelled():
                    raise JobCancelled("Public raster download was cancelled") from None
                interval = min(1.0, delay)
                sleeper(interval)
                delay -= interval
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
    raise AssertionError("Download retry loop did not terminate")


def _download_once(
    opener: _Opener,
    url: str,
    part_path: Path,
    maximum_bytes: int,
    timeout_seconds: float,
    progress_callback: Callable[[int, int | None], None] | None,
    cancelled: Callable[[], bool] | None,
    not_found_is_no_coverage: bool,
    content_types: frozenset[str],
) -> int:
    request = Request(
        url,
        headers={"User-Agent": HTTP_USER_AGENT, "Accept": ", ".join(sorted(content_types))},
    )
    try:
        with opener.open(request, timeout=timeout_seconds) as response:
            declared_bytes = _declared_size(response.headers, maximum_bytes)
            content_type = response.headers.get_content_type().lower()
            if content_type not in content_types:
                raise DownloadIntegrityError("Raster source returned an unsupported content type")
            written = 0
            with part_path.open("xb") as stream:
                while True:
                    if cancelled is not None and cancelled():
                        raise JobCancelled("Public raster download was cancelled")
                    chunk = response.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > maximum_bytes:
                        raise DownloadIntegrityError(
                            "Downloaded raster exceeds the configured byte limit"
                        )
                    stream.write(chunk)
                    if progress_callback is not None:
                        progress_callback(written, declared_bytes)
            if declared_bytes is not None and written != declared_bytes:
                raise DownloadIntegrityError(
                    "Downloaded raster size does not match Content-Length"
                )
            return written
    except HTTPError as exc:
        if exc.code == 404 and not_found_is_no_coverage:
            raise NoCoverageError("Raster source has no data for this area") from None
        if 300 <= exc.code < 400:
            raise DownloadIntegrityError("Raster source attempted a redirect") from None
        if exc.code in _RETRYABLE_HTTP_STATUS:
            retry_after = _retry_after_seconds(exc.headers.get("Retry-After"))
            message = f"HTTP {exc.code}"
            if exc.code == 429:
                message += " (too many requests)"
            raise _RetryableDownloadError(
                message, retry_after=retry_after, rate_limited=exc.code == 429,
            ) from exc
        raise ProviderUnavailableError(f"Raster source returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise _RetryableDownloadError("Network connection failed or timed out") from exc


def _retry_after_seconds(value: str | None) -> float:
    if value is None:
        return 0
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return 0


def _declared_size(headers: Message, maximum_bytes: int) -> int | None:
    value = headers.get("Content-Length")
    if value is None:
        return None
    try:
        declared = int(value)
    except ValueError as exc:
        raise DownloadIntegrityError("Content-Length is not an integer") from exc
    if declared < 0 or declared > maximum_bytes:
        raise DownloadIntegrityError("Declared raster size exceeds the configured byte limit")
    return declared


def _validate_request(
    url: str, maximum_bytes: int, timeout_seconds: float, retries: int,
    trusted_http_hosts: frozenset[str] = frozenset(),
) -> None:
    parsed = urlsplit(url)
    permitted_http = parsed.scheme == 'http' and parsed.hostname in trusted_http_hosts
    if (
        (parsed.scheme != "https" and not permitted_http)
        or not parsed.hostname or parsed.username or parsed.password
    ):
        raise ValueError("Public raster URL must be an HTTPS URL without credentials")
    if maximum_bytes <= 0 or timeout_seconds <= 0 or retries < 0:
        raise ValueError("Download limits, timeout, and retry count are invalid")
