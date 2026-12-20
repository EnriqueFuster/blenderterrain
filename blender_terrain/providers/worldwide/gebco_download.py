"""Bounded subsets from GEBCO's official web download application.

This is the public application's observed contract, not a versioned API. Resolve
product identifiers by name and reject changed grids instead of substituting data.
"""

from __future__ import annotations

import io
import json
import math
import re
import time
import zipfile
from collections.abc import Callable
from typing import Any, cast
from urllib.error import URLError
from urllib.request import Request, urlopen

import numpy as np
from numpy.typing import NDArray

from ...errors import DownloadIntegrityError, JobCancelled, ProviderUnavailableError
from ...io import HTTP_USER_AGENT
from ...models import ProjectedBounds

BASE_URL = "https://download.gebco.net/api/"
MAXIMUM_BYTES = 24_000_000
TID_CODES = frozenset({0, *range(10, 18), *range(40, 49), *range(70, 73)})


def download_subset(
    bounds: ProjectedBounds,
    shape: tuple[int, int],
    cancellation_requested: Callable[[], bool] = lambda: False,
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    """Request the same native elevation and TID cells without a global download."""

    def check_cancelled() -> None:
        if cancellation_requested():
            raise JobCancelled("GEBCO acquisition was cancelled")

    check_cancelled()
    grids = _json("grids")
    formats = _json("formats")
    try:
        grid = next(item for item in grids if item["name"] == "gebco_2026_global")
        if grid["projection"] != "EPSG:4326":
            raise ValueError("unexpected projection")
        sources = {item["name"]: item["id"] for item in grid["data_sources"]}
        ascii_format = next(item["id"] for item in formats if item["name"] == "ascii")
        item = {
            "id": 0,
            "grid_id": grid["id"],
            "data_source_ids": [sources["gebco_2026"], sources["gebco_2026_tid"]],
            "formats": [ascii_format],
            "left": bounds.west,
            "right": bounds.east,
            "bottom": bounds.south,
            "top": bounds.north,
        }
    except (KeyError, TypeError, StopIteration, ValueError) as exc:
        raise DownloadIntegrityError("GEBCO download catalog contract changed") from exc
    check_cancelled()
    # Submit once: retrying a POST could create duplicate server-side jobs.
    response = _json("queue", {"id": "0", "email": None, "items": [item]})
    basket = response.get("basketId") if isinstance(response, dict) else None
    if not isinstance(basket, str) or not re.fullmatch(r"GEBCO_[A-Za-z0-9_]+", basket):
        raise DownloadIntegrityError("GEBCO returned an invalid subset identifier")
    deadline = time.monotonic() + 180.0
    while True:
        check_cancelled()
        status = _json(f"queue/status/{basket}")
        state = status.get("status") if isinstance(status, dict) else None
        if state == "finished":
            break
        if state not in {"new", "processing"}:
            raise ProviderUnavailableError(f"GEBCO subset preparation failed: {state}")
        if time.monotonic() >= deadline:
            raise ProviderUnavailableError("GEBCO subset preparation timed out after 180 seconds")
        for _ in range(8):
            check_cancelled()
            time.sleep(0.25)
    check_cancelled()
    payload = _request(f"queue/download/{basket}", maximum_bytes=MAXIMUM_BYTES)
    check_cancelled()
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if len(members) > 32 or sum(m.file_size for m in members) > MAXIMUM_BYTES:
                raise DownloadIntegrityError("GEBCO subset archive exceeds the byte limit")
            arrays = []
            for name in ("gebco_2026", "gebco_2026_tid"):
                matches = [
                    m for m in members if re.fullmatch(rf"{name}_n[^/]+_ascii\.asc", m.filename)
                ]
                if len(matches) != 1:
                    raise DownloadIntegrityError("GEBCO subset is missing a unique native grid")
                arrays.append(_read_grid(archive.read(matches[0]), bounds, shape))
    except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
        raise DownloadIntegrityError("GEBCO returned an invalid subset archive") from exc
    elevation, tid = arrays
    if not set(np.unique(tid)).issubset(TID_CODES):
        raise DownloadIntegrityError("GEBCO subset contains unknown TID codes")
    return elevation, tid


def _read_grid(
    payload: bytes, bounds: ProjectedBounds, shape: tuple[int, int]
) -> NDArray[np.float32]:
    try:
        stream = io.StringIO(payload.decode("ascii"))
        fields = dict(stream.readline().lower().split() for _ in range(6))
        if (
            int(fields["nrows"]) != shape[0]
            or int(fields["ncols"]) != shape[1]
            or not math.isclose(float(fields["cellsize"]), 1 / 240, rel_tol=0, abs_tol=1e-12)
            or not math.isclose(float(fields["xllcorner"]), bounds.west, rel_tol=0, abs_tol=1e-9)
            or not math.isclose(float(fields["yllcorner"]), bounds.south, rel_tol=0, abs_tol=1e-9)
        ):
            raise ValueError("unexpected grid")
        data = np.loadtxt(stream, dtype=np.float32, ndmin=2)
        if (
            data.shape != shape
            or not np.all(np.isfinite(data))
            or np.any(data == float(fields["nodata_value"]))
        ):
            raise ValueError("invalid cells")
        return data
    except (UnicodeDecodeError, KeyError, ValueError) as exc:
        raise DownloadIntegrityError(
            "GEBCO subset does not match the requested native grid"
        ) from exc


def _json(route: str, data: dict[str, Any] | None = None) -> Any:
    try:
        return json.loads(_request(route, data=data, maximum_bytes=1_000_000))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DownloadIntegrityError("GEBCO download service returned invalid JSON") from exc


def _request(route: str, *, data: dict[str, Any] | None = None, maximum_bytes: int) -> bytes:
    request = Request(
        BASE_URL + route,
        data=None if data is None else json.dumps(data).encode("utf-8"),
        headers={"User-Agent": HTTP_USER_AGENT, "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = cast(bytes, response.read(maximum_bytes + 1))
    except (URLError, TimeoutError, OSError) as exc:
        raise ProviderUnavailableError(f"GEBCO official subset service failed: {exc}") from exc
    if len(payload) > maximum_bytes:
        raise DownloadIntegrityError("GEBCO subset response exceeds the byte limit")
    return payload
