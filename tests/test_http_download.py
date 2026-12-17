from __future__ import annotations

import tomllib
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

from blender_terrain.errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderUnavailableError,
)
from blender_terrain.io.http_download import download_public_tiff

TIFF = b"II*\x00\x08\x00\x00\x00\x00"


def test_download_identifies_the_current_addon_version(tmp_path: Path) -> None:
    with (Path(__file__).parents[1] / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]

    class IdentifiedOpener:
        def open(self, request: Request, timeout: float) -> Response:
            assert request.get_header("User-agent") == (
                f"BlenderTerrain/{version} (+https://github.com/EnriqueFuster/blenderterrain)"
            )
            return Response(TIFF)

    result = download_public_tiff(
        "https://example.test/source.tif", tmp_path, "source.tif",
        maximum_bytes=100, opener=IdentifiedOpener(),
    )
    assert result.path.read_bytes() == TIFF


@pytest.mark.parametrize("cancel_first", [False, True])
def test_interleaved_downloads_own_their_temporaries(tmp_path, cancel_first):
    completed = []

    def competing_download(written, total):
        completed.append(download_public_tiff(
            "https://example.test/source.tif", tmp_path, "source.tif",
            maximum_bytes=100, opener=SequenceOpener([Response(TIFF)]),
        ))

    def first():
        return download_public_tiff(
            "https://example.test/source.tif", tmp_path, "source.tif",
            maximum_bytes=100, opener=SequenceOpener([Response(TIFF)]),
            progress_callback=competing_download,
            cancelled=lambda: cancel_first and bool(completed),
        )

    if cancel_first:
        with pytest.raises(JobCancelled):
            first()
    else:
        assert first().cached
    assert completed[0].path.read_bytes() == TIFF
    assert not list(tmp_path.glob("*.part"))


def test_cancelling_one_transfer_keeps_the_other_active(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_ready, second_ready, release_first, release_second, cancelled = (
        Event() for _ in range(5)
    )

    def transfer(ready, release, cancellation):
        def progress(written, total):
            ready.set()
            assert release.wait(5)

        return download_public_tiff(
            "https://example.test/source.tif", tmp_path, "source.tif",
            maximum_bytes=100, opener=SequenceOpener([Response(TIFF)]),
            progress_callback=progress, cancelled=cancellation,
        )

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(transfer, first_ready, release_first, cancelled.is_set)
        second = None
        try:
            assert first_ready.wait(5)
            second = pool.submit(transfer, second_ready, release_second, lambda: False)
            assert second_ready.wait(5)
            cancelled.set()
            release_first.set()
            with pytest.raises(JobCancelled):
                first.result(timeout=5)
            assert not second.done()
        finally:
            release_first.set()
            release_second.set()
        assert second.result(timeout=5).path.read_bytes() == TIFF
    assert not list(tmp_path.glob("*.part"))


def test_plain_http_requires_explicit_host_permission(tmp_path):
    url='http://ftpcdd.cnig.es/source.tif'
    with pytest.raises(ValueError):
        download_public_tiff(url,tmp_path,'source.tif',maximum_bytes=100)
    result=download_public_tiff(url,tmp_path,'source.tif',maximum_bytes=100,
        trusted_http_hosts=frozenset({'ftpcdd.cnig.es'}),opener=SequenceOpener([Response(TIFF)]))
    assert result.path.read_bytes()==TIFF
    with pytest.raises(ValueError):
        download_public_tiff('http://other.invalid/source.tif',tmp_path,'other.tif',
            maximum_bytes=100,trusted_http_hosts=frozenset({'ftpcdd.cnig.es'}))


class Response(BytesIO):
    def __init__(self, payload: bytes, content_type: str = "image/tiff") -> None:
        super().__init__(payload)
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["Content-Length"] = str(len(payload))

    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class SequenceOpener:
    def __init__(self, outcomes: list[Response | Exception]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    def open(self, request: object, timeout: float) -> Response:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_downloads_atomically_and_reuses_valid_cache(tmp_path: Path) -> None:
    opener = SequenceOpener([Response(TIFF)])
    progress: list[tuple[int, int | None]] = []
    (tmp_path / "source.tif.part").write_bytes(b"interrupted download")

    downloaded = download_public_tiff(
        "https://example.test/source.tif",
        tmp_path,
        "source.tif",
        maximum_bytes=100,
        opener=opener,
        progress_callback=lambda written, total: progress.append((written, total)),
    )
    cached = download_public_tiff(
        "https://example.test/source.tif",
        tmp_path,
        "source.tif",
        maximum_bytes=100,
        opener=SequenceOpener([]),
    )

    assert downloaded.path.read_bytes() == TIFF
    assert not downloaded.cached
    assert cached.cached
    assert progress == [(len(TIFF), len(TIFF))]
    assert (tmp_path / "source.tif.part").read_bytes() == b"interrupted download"


def test_cached_file_still_obeys_size_limit(tmp_path: Path) -> None:
    (tmp_path / "source.tif").write_bytes(TIFF)

    with pytest.raises(DownloadIntegrityError, match="Cached raster exceeds"):
        download_public_tiff(
            "https://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=8,
        )


def test_retries_a_transient_network_failure(tmp_path: Path) -> None:
    opener = SequenceOpener([URLError("offline"), Response(TIFF)])
    delays: list[float] = []

    result = download_public_tiff(
        "https://example.test/source.tif",
        tmp_path,
        "source.tif",
        maximum_bytes=100,
        retries=1,
        opener=opener,
        sleeper=delays.append,
    )

    assert result.path.is_file()
    assert opener.calls == 2
    assert delays == [0.25]


@pytest.mark.parametrize("retry_after,expected_wait", [
    (None, 30), ("45", 45), ("invalid", 30),
    ("Thu, 01 Jan 1970 00:00:45 GMT", 45),
])
def test_rate_limit_waits_before_retrying(tmp_path, monkeypatch, retry_after, expected_wait):
    monkeypatch.setattr("blender_terrain.io.http_download.time.time", lambda: 0)
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    blocked = HTTPError("https://example.test/source.tif", 429, "Too Many Requests", headers, None)
    opener = SequenceOpener([blocked, Response(TIFF)])
    delays = []

    result = download_public_tiff(
        blocked.url, tmp_path, "source.tif", maximum_bytes=100,
        opener=opener, sleeper=delays.append,
    )

    assert result.path.read_bytes() == TIFF
    assert sum(delays) == expected_wait
    assert max(delays) <= 1


def test_persistent_rate_limit_explains_the_provider_failure(tmp_path):
    blocked = HTTPError("https://example.test/source.tif", 429, "Too Many Requests", {}, None)
    opener = SequenceOpener([blocked, blocked, blocked])
    delays = []
    with pytest.raises(ProviderUnavailableError, match=r"example\.test.*HTTP 429.*Try again later"):
        download_public_tiff(
            blocked.url, tmp_path, "source.tif", maximum_bytes=100,
            opener=opener, sleeper=delays.append,
        )
    assert sum(delays) == 90
    assert not list(tmp_path.glob("*.part"))


def test_long_retry_after_stops_without_retrying_early(tmp_path):
    blocked = HTTPError("https://example.test/source.tif", 429, "Too Many Requests",
                        {"Retry-After": "900"}, None)
    opener = SequenceOpener([blocked])
    with pytest.raises(ProviderUnavailableError, match="900 seconds"):
        download_public_tiff(
            blocked.url, tmp_path, "source.tif", maximum_bytes=100, opener=opener,
            sleeper=lambda delay: pytest.fail("Do not keep a job waiting for 15 minutes"),
        )
    assert opener.calls == 1


def test_cancellation_interrupts_rate_limit_wait(tmp_path):
    blocked = HTTPError("https://example.test/source.tif", 429, "Too Many Requests", {}, None)
    opener = SequenceOpener([blocked])
    delays = []
    with pytest.raises(JobCancelled):
        download_public_tiff(
            blocked.url, tmp_path, "source.tif", maximum_bytes=100, opener=opener,
            sleeper=delays.append, cancelled=lambda: bool(delays),
        )
    assert sum(delays) == 1
    assert opener.calls == 1


def test_rejects_declared_or_actual_oversize(tmp_path: Path) -> None:
    with pytest.raises(DownloadIntegrityError, match="Declared"):
        download_public_tiff(
            "https://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=8,
            opener=SequenceOpener([Response(TIFF)]),
        )

    response = Response(TIFF)
    del response.headers["Content-Length"]
    with pytest.raises(DownloadIntegrityError, match="exceeds"):
        download_public_tiff(
            "https://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=8,
            opener=SequenceOpener([response]),
        )
    assert not (tmp_path / "source.tif.part").exists()


def test_cancellation_removes_partial_file(tmp_path: Path) -> None:
    with pytest.raises(JobCancelled):
        download_public_tiff(
            "https://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=100,
            opener=SequenceOpener([Response(TIFF)]),
            cancelled=lambda: True,
        )

    assert not (tmp_path / "source.tif.part").exists()


def test_rejects_non_tiff_response_and_unsafe_url(tmp_path: Path) -> None:
    with pytest.raises(DownloadIntegrityError, match="content type"):
        download_public_tiff(
            "https://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=100,
            opener=SequenceOpener([Response(b"<html>", "text/html")]),
        )
    with pytest.raises(ValueError, match="HTTPS"):
        download_public_tiff(
            "http://example.test/source.tif",
            tmp_path,
            "source.tif",
            maximum_bytes=100,
        )


def test_can_treat_a_missing_deterministic_tile_as_no_coverage(tmp_path: Path) -> None:
    missing = HTTPError("https://example.test/missing.tif", 404, "missing", {}, None)

    with pytest.raises(NoCoverageError, match="no data"):
        download_public_tiff(
            "https://example.test/missing.tif",
            tmp_path,
            "missing.tif",
            maximum_bytes=100,
            opener=SequenceOpener([missing]),
            not_found_is_no_coverage=True,
        )
