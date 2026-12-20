"""SWISSIMAGE COG acquisition and texture preparation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from ...catalog import (
    Catalog,
    CoverageMatch,
    DatasetKind,
    LayerRequest,
    ProductSelection,
    load_bundled_catalog,
)
from ...core.acquisition import AcquiredRasterLayer
from ...core.delivery import TransferProgress
from ...core.imagery_processing import ProcessedImageryTile, process_imagery_windows
from ...core.planning import ImportPlan
from ...core.roi import BBoxWGS84
from ...errors import JobCancelled, NoCoverageError, RasterFormatError
from ...io.bigtiff_tiles import (
    BigTiffFloatTileReader,
    PixelWindow,
    open_float_tile_reader,
    split_pixel_window,
)
from ...io.imagery_window import imagery_window_is_valid, write_imagery_window
from ...io.random_access import HttpRangeReader
from ...models import ProjectedBounds
from .swisstopo import (
    ASSET_HOST,
    SWISSIMAGE_COLLECTION,
    SwisstopoAsset,
    SwisstopoCatalogClient,
    SwisstopoItem,
    intersect_projected_bounds,
    project_swiss_roi,
    raster_reader_bounds,
    select_latest_swisstopo_items,
    select_swisstopo_asset,
    write_swisstopo_json,
    write_swisstopo_manifest,
)

PRODUCT_ID = "CH_SWISSIMAGE_DOP10"
_SUPPORTED_RESOLUTIONS = frozenset({0.1, 2.0})
# Published 1 km RGB COGs can exceed 389 MB; reads remain windowed and bounded.
_MAXIMUM_SOURCE_BYTES = 1_000_000_000
_MAXIMUM_WINDOW_PIXELS = 16_777_216


class _ImageryReader(Protocol):
    georeference: Any
    layout: Any

    @property
    def nodata(self) -> float: ...

    def read_window(
        self, row: int, column: int, height: int, width: int
    ) -> NDArray[np.float32]: ...


ImageryReaderFactory = Callable[[SwisstopoAsset, Path], _ImageryReader]


def process_swissimage_imagery(
    source_paths: tuple[Path, ...],
    plan: ImportPlan,
    output_directory: Path,
    progress_callback: Callable[[int, int], None] | None = None,
    cancellation_requested: Callable[[], bool] = lambda: False,
) -> tuple[ProcessedImageryTile, ...]:
    """Project prepared SWISSIMAGE RGB samples without reflectance stretching."""

    return process_imagery_windows(
        source_paths,
        plan,
        output_directory,
        "swissimage",
        progress_callback,
        cancellation_requested,
        sample_encoding="uint8",
    )


class SwisstopoImageryAcquirer:
    """Read bounded RGB windows from the newest intersecting SWISSIMAGE COGs."""

    def __init__(
        self,
        catalog: Catalog | None = None,
        stac: SwisstopoCatalogClient | None = None,
        reader_factory: ImageryReaderFactory | None = None,
    ) -> None:
        self._catalog = catalog or load_bundled_catalog()
        self._stac = stac or SwisstopoCatalogClient()
        self._reader_factory = reader_factory

    def acquire(
        self,
        selection: ProductSelection,
        request: LayerRequest,
        roi: BBoxWGS84,
        cache_directory: Path,
        progress_callback: Callable[[TransferProgress], None] | None = None,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> AcquiredRasterLayer:
        started = perf_counter()
        timings = {"source_read_decode": 0.0, "window_write": 0.0}
        product = self._catalog.product(selection.product_id)
        if (
            product.id != PRODUCT_ID
            or selection.provider_id != "swisstopo"
            or product.provider_id != selection.provider_id
            or selection.kind is not DatasetKind.IMAGERY
            or request.kind is not DatasetKind.IMAGERY
            or product.capabilities.kind is not DatasetKind.IMAGERY
        ):
            raise ValueError("swisstopo imagery requires a compatible selection")
        if product.coverage.match(roi) is CoverageMatch.NONE:
            raise NoCoverageError("SWISSIMAGE does not intersect the requested ROI")
        items = select_latest_swisstopo_items(
            self._stac.search(SWISSIMAGE_COLLECTION, roi, _SUPPORTED_RESOLUTIONS)
        )
        if not items:
            raise NoCoverageError("SWISSIMAGE has no STAC items for the ROI")
        timings["discovery"] = perf_counter() - started

        key = hashlib.sha256(
            f"imagery-v3|{roi}|{request.target_resolution_m}".encode()
        ).hexdigest()[:20]
        target = cache_directory / selection.provider_id / product.id / key
        projected_roi = project_swiss_roi(roi)
        tasks: list[tuple[_ImageryReader | None, PixelWindow | None, Path, int]] = []
        window_indexes: dict[Path, list[str]] = {}
        used: list[tuple[SwisstopoItem, SwisstopoAsset]] = []
        for item in items:
            if cancellation_requested():
                raise JobCancelled("SWISSIMAGE acquisition was cancelled")
            asset = select_swisstopo_asset(item, request.target_resolution_m)
            identity = f"{item.id}|{asset.sha256}"
            stem = hashlib.sha256(identity.encode()).hexdigest()[:20]
            index_path = target / f"{stem}.windows.json"
            cached_paths = _cached_windows(index_path, stem)
            if cached_paths:
                tasks.extend((None, None, path, 1) for path in cached_paths)
                used.append((item, asset))
                continue
            # Raw bytes belong to an immutable asset, not to an ROI or output grid.
            ranges = cache_directory / selection.provider_id / product.id / "ranges" / stem
            source_reader = (
                self._reader_factory(asset, ranges)
                if self._reader_factory is not None
                else _remote_imagery_reader(asset, ranges, cancellation_requested)
            )
            _validate_imagery_reader(source_reader, asset)
            overlap = intersect_projected_bounds(
                projected_roi, raster_reader_bounds(source_reader)
            )
            if overlap is None:
                continue
            reduction = _reduction_factor(source_reader, asset, request.target_resolution_m)
            source_window = _aligned_source_window(source_reader, overlap, reduction)
            names = []
            for part, source_part in enumerate(
                split_pixel_window(
                    source_window, _MAXIMUM_WINDOW_PIXELS, alignment=reduction
                )
            ):
                path = target / f"{stem}_{reduction}_{part:03d}.npy"
                names.append(path.name)
                tasks.append(
                    (
                        source_reader,
                        source_part,
                        path,
                        reduction,
                    )
                )
            window_indexes[index_path] = names
            used.append((item, asset))

        timings["planning_and_cache_check"] = (
            perf_counter() - started - timings["discovery"]
        )
        paths: list[Path] = []
        cached_count = 0
        for index, (reader, window, path, reduction) in enumerate(tasks, start=1):
            if cancellation_requested():
                raise JobCancelled("SWISSIMAGE acquisition was cancelled")
            cached = imagery_window_is_valid(path)
            if not cached:
                if reader is None or window is None:
                    raise RasterFormatError("Cached SWISSIMAGE window changed; retry acquisition")
                read_started = perf_counter()
                data = reader.read_window(
                    window.row, window.column, window.height, window.width
                )
                exact = reader.georeference.window_bounds(window)
                if data.dtype != np.float32 or data.ndim != 3 or data.shape[2] not in {3, 4}:
                    raise RasterFormatError("SWISSIMAGE window must contain RGB or RGBA bands")
                if data.shape[2] == 4:
                    opaque = data[:, :, 3] > 0
                    data = data[:, :, :3].copy()
                    data[~opaque] = reader.nodata
                data = _reduce_rgb(data, reader.nodata, reduction)
                timings["source_read_decode"] += perf_counter() - read_started
                write_started = perf_counter()
                path.unlink(missing_ok=True)
                path.with_suffix(".npy.json").unlink(missing_ok=True)
                write_imagery_window(
                    path, data, exact, reader.nodata, ("B04", "B03", "B02")
                )
                timings["window_write"] += perf_counter() - write_started
            else:
                cached_count += 1
            paths.append(path)
            if progress_callback is not None:
                size = path.stat().st_size
                progress_callback(
                    TransferProgress(
                        DatasetKind.IMAGERY.value,
                        index,
                        len(tasks),
                        path.name,
                        size,
                        size,
                        cached=cached,
                    )
                )
        if not paths:
            raise NoCoverageError("SWISSIMAGE has no raster pixels for the ROI")
        for index_path, names in window_indexes.items():
            write_swisstopo_json(index_path, {
                "schema_version": 1, "window_count": len(names), "windows": names,
            })
        manifest = target / "source_manifest.json"
        write_swisstopo_manifest(
            manifest, product.id, used, vertical_reference=None
        )
        timings["total"] = perf_counter() - started
        write_swisstopo_json(target / "acquisition_timings.json", {
            "timings_seconds": timings,
            "cached_windows": cached_count,
            "total_windows": len(paths),
        })
        return AcquiredRasterLayer(
            selection.provider_id,
            product.id,
            DatasetKind.IMAGERY,
            tuple(paths),
            cached_count,
            (manifest,),
        )


def _cached_windows(index_path: Path, stem: str) -> tuple[Path, ...]:
    """Reuse a complete window set only for the current asset and request key."""

    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
        names = payload["windows"]
        if (
            payload["schema_version"] != 1 or not isinstance(names, list) or not names
            or payload["window_count"] != len(names)
        ):
            return ()
        paths = []
        for name in names:
            if (
                not isinstance(name, str) or Path(name).name != name
                or not name.startswith(stem + "_") or not name.endswith(".npy")
                or "/" in name or "\\" in name
            ):
                return ()
            path = index_path.parent / name
            if not imagery_window_is_valid(path):
                return ()
            paths.append(path)
        if len(set(paths)) != len(paths):
            return ()
        return tuple(paths)
    except (OSError, ValueError, KeyError, TypeError):
        return ()


def _remote_imagery_reader(
    asset: SwisstopoAsset, cache_directory: Path,
    cancellation_requested: Callable[[], bool] = lambda: False,
) -> BigTiffFloatTileReader:
    return open_float_tile_reader(
        HttpRangeReader(
            asset.url,
            cache_directory,
            allowed_hosts=frozenset({ASSET_HOST}),
            maximum_source_bytes=_MAXIMUM_SOURCE_BYTES,
            maximum_request_bytes=4 * 1024 * 1024,
            cancellation_requested=cancellation_requested,
            cache_key=asset.sha256,
        )
    )


def _validate_imagery_reader(reader: _ImageryReader, asset: SwisstopoAsset) -> None:
    reference = reader.georeference
    if (
        reference.epsg != 2056
        or abs(reference.pixel_width - asset.gsd) > 1e-6
        or abs(reference.pixel_height + asset.gsd) > 1e-6
    ):
        raise RasterFormatError("SWISSIMAGE asset grid changed")


def _reduction_factor(
    reader: _ImageryReader,
    asset: SwisstopoAsset,
    target_resolution_m: float | None,
) -> int:
    """Return an integer source reduction that never undersamples the target grid."""

    if target_resolution_m is None:
        return 1
    factor = max(1, int(target_resolution_m / asset.gsd + 1e-9))
    if reader.layout.width % factor or reader.layout.height % factor:
        return 1
    return factor


def _aligned_source_window(
    reader: _ImageryReader, bounds: ProjectedBounds, alignment: int
) -> PixelWindow:
    window = reader.georeference.enclosing_window(bounds)
    row = window.row - window.row % alignment
    column = window.column - window.column % alignment
    row_end = min(
        reader.layout.height,
        ((window.row + window.height + alignment - 1) // alignment) * alignment,
    )
    column_end = min(
        reader.layout.width,
        ((window.column + window.width + alignment - 1) // alignment) * alignment,
    )
    return PixelWindow(row, column, row_end - row, column_end - column)


def _reduce_rgb(
    data: NDArray[np.float32], nodata: float, factor: int
) -> NDArray[np.float32]:
    if factor == 1:
        return data
    height, width, bands = data.shape
    if height % factor or width % factor:
        raise RasterFormatError("SWISSIMAGE reduction window is not grid-aligned")
    blocks = data.reshape(height // factor, factor, width // factor, factor, bands)
    valid = np.any(data != nodata, axis=2).reshape(
        height // factor, factor, width // factor, factor
    )
    counts = valid.sum(axis=(1, 3))
    reduced = np.full((height // factor, width // factor, bands), nodata, np.float32)
    covered = counts > 0
    for band in range(bands):
        sums = np.asarray(
            np.sum(blocks[..., band], axis=(1, 3), where=valid, dtype=np.float32)
        )
        reduced[..., band][covered] = sums[covered] / counts[covered]
    return reduced
