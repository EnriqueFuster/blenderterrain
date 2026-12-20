from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from pathlib import Path
from threading import Event, Lock
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from blender_terrain.errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderUnavailableError,
)
from blender_terrain.io.random_access import HttpRangeReader, RandomAccessIO


class RangeResponse(BytesIO):
    def __init__(self, payload: bytes, start: int, total: int, status: int = 206) -> None:
        super().__init__(payload)
        self.status = status
        self.headers = Message()
        self.headers["Content-Range"] = f"bytes {start}-{start + len(payload) - 1}/{total}"

    def __enter__(self) -> RangeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class BytesRangeOpener:
    def __init__(self, payload: bytes, *, honor_range: bool = True) -> None:
        self.payload = payload
        self.honor_range = honor_range
        self.calls: list[tuple[int, int]] = []

    def open(self, request: Request, timeout: float) -> RangeResponse:
        value = request.get_header("Range")
        assert value is not None
        start_text, end_text = value.removeprefix("bytes=").split("-")
        start, end = int(start_text), min(int(end_text), len(self.payload) - 1)
        self.calls.append((start, end))
        status = 206 if self.honor_range else 200
        return RangeResponse(self.payload[start : end + 1], start, len(self.payload), status)


@pytest.mark.parametrize("failure", [
    TimeoutError("timed out"),
    HTTPError("https://data.example.test/source.tif", 503, "Unavailable", {}, None),
])
def test_recovers_a_transient_range_failure_without_losing_cached_bytes(tmp_path, failure):
    payload = bytes(range(128))

    class FlakyOpener(BytesRangeOpener):
        fail_next = False
        attempts = 0

        def open(self, request, timeout):
            self.attempts += 1
            if self.fail_next:
                self.fail_next = False
                raise failure
            return super().open(request, timeout)

    opener = FlakyOpener(payload)
    waits = []
    reader = HttpRangeReader(
        "https://data.example.test/source.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}), maximum_source_bytes=1024,
        block_bytes=16, opener=opener, sleeper=waits.append,
    )
    opener.fail_next = True
    assert reader.read(0, 32) == payload[:32]
    assert reader.read(0, 32) == payload[:32]
    assert opener.attempts == 3
    assert opener.calls == [(0, 15), (16, 31)]
    assert waits == [0.5]


def test_reports_host_and_timeout_after_bounded_range_retries(tmp_path):
    calls = []
    waits = []

    class Offline:
        def open(self, request, timeout):
            calls.append(request)
            raise TimeoutError("timed out")

    with pytest.raises(
        ProviderUnavailableError, match=r"data\.example\.test.*3 attempts.*timed out",
    ):
        HttpRangeReader(
            "https://data.example.test/source.tif", tmp_path,
            allowed_hosts=frozenset({"data.example.test"}), maximum_source_bytes=1024,
            opener=Offline(), sleeper=waits.append,
        )
    assert len(calls) == 3
    assert waits == [0.5, 1.0]
    assert not list(tmp_path.rglob("*.bin"))


def test_larger_range_batches_preserve_existing_cache_blocks(tmp_path):
    payload = bytes(range(256)) * 20_480  # Five MiB, independent of the batching policy.
    opener = BytesRangeOpener(payload)
    reader = HttpRangeReader(
        "https://data.example.test/source.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}), maximum_source_bytes=len(payload),
        opener=opener, maximum_request_bytes=4 * 1024 * 1024,
    )
    assert reader.read(0, len(payload)) == payload
    assert len(opener.calls) == 3  # Header, four MiB, remaining bytes.
    assert max(end-start+1 for start, end in opener.calls) == 4 * 1024 * 1024
    previous = len(opener.calls)
    assert reader.read(32_000, 2_000_000) == payload[32_000:2_032_000]
    assert len(opener.calls) == previous


def test_cancellation_stops_retries_after_a_range_timeout(tmp_path):
    attempts = []
    waits = []

    class Offline:
        def open(self, request, timeout):
            attempts.append(request)
            raise TimeoutError("timed out")

    with pytest.raises(JobCancelled):
        HttpRangeReader(
            "https://data.example.test/source.tif", tmp_path,
            allowed_hosts=frozenset({"data.example.test"}), maximum_source_bytes=1024,
            opener=Offline(), sleeper=waits.append, cancellation_requested=lambda: bool(waits),
        )
    assert len(attempts) == 1


def test_reports_source_size_limit_separately_from_invalid_http_ranges(tmp_path: Path) -> None:
    opener = BytesRangeOpener(bytes(range(32)))
    with pytest.raises(DownloadIntegrityError, match='size limit'):
        HttpRangeReader(
            'https://data.example.test/global.tif', tmp_path,
            allowed_hosts=frozenset({'data.example.test'}),
            maximum_source_bytes=16, block_bytes=8, opener=opener,
        )


def test_exposes_random_access_reader_as_seekable_stream() -> None:
    payload = b"0123456789"
    source = type(
        "MemoryReader",
        (),
        {
            "size": len(payload),
            "read": lambda self, offset, length: payload[offset : offset + length],
        },
    )()
    stream = RandomAccessIO(source)

    assert stream.read(3) == b"012"
    assert stream.seek(-2, 2) == 8
    assert stream.read() == b"89"
    assert stream.seek(4) == 4
    assert stream.read(2) == b"45"


def test_reads_across_cached_http_blocks(tmp_path: Path) -> None:
    payload = bytes(range(100))
    opener = BytesRangeOpener(payload)
    reader = HttpRangeReader(
        "https://data.example.test/global.tif",
        tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=1_000,
        block_bytes=16,
        opener=opener,
    )

    assert reader.size == 100
    assert reader.read(12, 12) == payload[12:24]
    assert reader.read(12, 12) == payload[12:24]
    assert opener.calls == [(0, 15), (16, 31)]


def test_batches_adjacent_ranges_and_reuses_cached_bytes(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 1024
    opener = BytesRangeOpener(payload)
    reader = HttpRangeReader(
        "https://data.example.test/global.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=len(payload), block_bytes=16_384, opener=opener,
    )

    assert reader.read(0, len(payload)) == payload
    # One header block and one contiguous transfer, rather than sixteen requests.
    assert sorted(opener.calls) == [(0, 16_383), (16_384, len(payload) - 1)]
    calls = len(opener.calls)
    assert reader.read(8_000, 90_000) == payload[8_000:98_000]
    assert len(opener.calls) == calls


def test_reads_multiple_ranges_without_fetching_gaps_or_shared_blocks_twice(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 1024
    opener = BytesRangeOpener(payload)
    reader = HttpRangeReader(
        "https://data.example.test/global.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=len(payload), block_bytes=16_384, opener=opener,
    )
    opener.calls.clear()
    ranges = ((20_000, 20_000), (35_000, 5_000), (150_000, 10_000))
    actual = reader.read_ranges(ranges)
    assert actual == tuple(payload[start:start + length] for start, length in ranges)
    assert sorted(opener.calls) == [(16_384, 49_151), (147_456, 163_839)]
    opener.calls.clear()
    assert reader.read_ranges(ranges) == actual
    assert opener.calls == []


def test_parallel_range_transfers_share_a_four_connection_limit(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 16_384
    four_active = Event()
    release = Event()
    lock = Lock()
    counts = {"active": 0, "peak": 0}

    class BlockingResponse(RangeResponse):
        def read(self, size=-1):
            with lock:
                counts["active"] += 1
                counts["peak"] = max(counts["peak"], counts["active"])
                if counts["active"] == 4:
                    four_active.set()
            try:
                assert release.wait(5), "Test did not release the transfers"
                return super().read(size)
            finally:
                with lock:
                    counts["active"] -= 1

    class BlockingOpener(BytesRangeOpener):
        blocking = False

        def open(self, request, timeout):
            response = super().open(request, timeout)
            if not self.blocking:
                return response
            start = int(request.get_header("Range")[6:].split("-", maxsplit=1)[0])
            return BlockingResponse(response.getvalue(), start, len(payload))

    opener = BlockingOpener(payload)
    readers = [
        HttpRangeReader(
            f"https://data.example.test/{index}.tif", tmp_path,
            allowed_hosts=frozenset({"data.example.test"}),
            maximum_source_bytes=len(payload), opener=opener,
        )
        for index in range(2)
    ]
    opener.blocking = True
    ranges = ((65_536, len(payload) - 65_536),)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(reader.read_ranges, ranges) for reader in readers]
        try:
            assert four_active.wait(5), "Independent transfers did not overlap"
            assert counts["active"] == 4
        finally:
            release.set()
        for future in futures:
            assert future.result() == (payload[65_536:],)
    assert counts["peak"] == 4


def test_range_batches_are_bounded_and_do_not_redownload_cached_gaps(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 12_288
    opener = BytesRangeOpener(payload)
    reader = HttpRangeReader(
        "https://data.example.test/global.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=len(payload), opener=opener,
    )
    assert reader.read(1_048_576, 65_536) == payload[1_048_576:1_114_112]
    opener.calls.clear()

    assert reader.read(0, len(payload)) == payload
    assert all(end - start + 1 <= 1_048_576 for start, end in opener.calls)
    assert all(end < 1_048_576 or start >= 1_114_112 for start, end in opener.calls)
    assert len(opener.calls) == 3


def test_rejects_truncated_batched_transfer_before_caching_it(tmp_path: Path) -> None:
    class TruncatedOpener(BytesRangeOpener):
        def open(self, request: Request, timeout: float) -> RangeResponse:
            response = super().open(request, timeout)
            if len(self.calls) > 1:
                return RangeResponse(response.getvalue()[:-1], self.calls[-1][0], len(self.payload))
            return response

    reader = HttpRangeReader(
        "https://data.example.test/global.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=1000, block_bytes=16,
        opener=TruncatedOpener(bytes(range(100))),
    )
    with pytest.raises(DownloadIntegrityError, match="invalid byte range"):
        reader.read(0, 100)
    assert len(list(tmp_path.rglob("*.bin"))) == 1


def test_stable_cache_key_reuses_blocks_across_signed_urls(tmp_path: Path) -> None:
    payload = bytes(range(32))
    first_opener = BytesRangeOpener(payload)
    first = HttpRangeReader(
        "https://data.example.test/global.tif?signature=first",
        tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=1_000,
        block_bytes=16,
        opener=first_opener,
        cache_key="official-resource",
    )
    assert first.read(0, 16) == payload[:16]

    second_opener = BytesRangeOpener(payload)
    second = HttpRangeReader(
        "https://data.example.test/global.tif?signature=second",
        tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=1_000,
        block_bytes=16,
        opener=second_opener,
        cache_key="official-resource",
    )
    assert second.read(0, 16) == payload[:16]
    assert second_opener.calls == [(0, 15)]


def test_rejects_servers_that_ignore_range(tmp_path: Path) -> None:
    with pytest.raises(DownloadIntegrityError, match="did not honor"):
        HttpRangeReader(
            "https://data.example.test/global.tif",
            tmp_path,
            allowed_hosts=frozenset({"data.example.test"}),
            maximum_source_bytes=1_000,
            opener=BytesRangeOpener(b"remote raster", honor_range=False),
        )


def test_rejects_untrusted_hosts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="allowlisted"):
        HttpRangeReader(
            "https://untrusted.example/global.tif",
            tmp_path,
            allowed_hosts=frozenset({"data.example.test"}),
            maximum_source_bytes=1_000,
        )


def test_reports_a_missing_remote_object_as_no_coverage(tmp_path: Path) -> None:
    class MissingOpener:
        def open(self, request: Request, timeout: float):
            raise HTTPError(request.full_url, 404, "missing", {}, None)

    with pytest.raises(NoCoverageError, match="no data"):
        HttpRangeReader(
            "https://data.example.test/missing.tif",
            tmp_path,
            allowed_hosts=frozenset({"data.example.test"}),
            maximum_source_bytes=1_000,
            opener=MissingOpener(),
        )
