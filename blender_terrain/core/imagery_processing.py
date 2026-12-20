"""Reproject cached geographic RGBNIR windows into Blender-ready PNG tiles."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
from numpy.typing import NDArray

from ..errors import JobCancelled, NoCoverageError
from ..io.imagery_window import ImageryWindowReader
from ..io.png_validation import validate_png, write_rgb_png
from ..models import ProjectedBounds
from .crs import CRSInfo
from .imagery import plan_texture_tiles
from .planning import ImportPlan

_BLACK_REFLECTANCE = 0.02
_WHITE_REFLECTANCE = 0.40


@dataclass(frozen=True, slots=True)
class ProcessedImageryTile:
    path: Path
    bounds: ProjectedBounds
    width: int
    height: int
    gsd_metres: float


def process_imagery_windows(
    source_paths: tuple[Path, ...],
    plan: ImportPlan,
    output_directory: Path,
    filename_prefix: str,
    progress_callback: Callable[[int, int], None] | None = None,
    cancellation_requested: Callable[[], bool] = lambda: False,
    sample_encoding: Literal["reflectance", "uint8"] = "reflectance",
) -> tuple[ProcessedImageryTile, ...]:
    """Reproject cached reflectance windows onto planned texture grids."""

    if sample_encoding not in {"reflectance", "uint8"}:
        raise ValueError("Imagery sample encoding is unsupported")

    readers = tuple(ImageryWindowReader(path) for path in source_paths)
    requests = plan_texture_tiles(plan, filename_prefix)
    outputs: list[ProcessedImageryTile] = []
    if progress_callback is not None:
        progress_callback(0, len(requests))
    for completed, request in enumerate(requests, start=1):
        if cancellation_requested():
            raise JobCancelled("Imagery processing was cancelled")
        path = output_directory / request.filename
        if path.is_file():
            validate_png(path, request.width, request.height)
        else:
            try:
                pixels = _reproject_request(
                    readers,
                    request.bounds,
                    request.width,
                    request.height,
                    plan.work_areas[request.zone_index].crs,
                    sample_encoding,
                )
            except NoCoverageError:
                if progress_callback is not None:
                    progress_callback(completed, len(requests))
                continue
            write_rgb_png(path, pixels)
        outputs.append(
            ProcessedImageryTile(
                path, request.bounds, request.width, request.height, request.gsd_metres
            )
        )
        if progress_callback is not None:
            progress_callback(completed, len(requests))
    if not outputs:
        raise NoCoverageError("Imagery source has no usable pixels for the texture grid")
    return tuple(outputs)


def _reproject_request(
    readers: tuple[ImageryWindowReader, ...],
    bounds: ProjectedBounds,
    width: int,
    height: int,
    crs: CRSInfo,
    sample_encoding: Literal["reflectance", "uint8"],
) -> NDArray[np.uint8]:
    # Sources sharing the output CRS can be rejected without transforming pixels.
    # Keep other CRSs for the per-block check; transformed corner bounds alone
    # would not reliably enclose a curved projected edge.
    sources = []
    for reader in readers:
        extent = reader.georeference.bounds(reader.data.shape[1], reader.data.shape[0])
        west, south, east, north = extent
        if reader.georeference.epsg == crs.epsg and (
            east <= bounds.west or west >= bounds.east
            or north <= bounds.south or south >= bounds.north
        ):
            continue
        sources.append((reader, extent))
    output = np.zeros((height, width, 3), dtype=np.uint8)
    covered = np.zeros((height, width), dtype=np.bool_)
    eastings = bounds.west + (np.arange(width, dtype=np.float64) + 0.5) * (
        (bounds.east - bounds.west) / width
    )
    block_rows = 256
    from pyproj import Transformer

    transformers = {
        epsg: Transformer.from_crs(crs.epsg, epsg, always_xy=True)
        for epsg in {reader.georeference.epsg for reader, _ in sources}
        if epsg != crs.epsg
    }
    for start in range(0, height, block_rows):
        stop = min(height, start + block_rows)
        northings = bounds.north - (np.arange(start, stop, dtype=np.float64) + 0.5) * (
            (bounds.north - bounds.south) / height
        )
        x, y = np.meshgrid(eastings, northings)
        coordinates = {crs.epsg: (x, y)}
        coordinate_extents = {}
        block = output[start:stop]
        block_covered = covered[start:stop]
        for reader, extent in sources:
            if block_covered.all():
                break
            geo = reader.georeference
            if geo.epsg not in coordinates:
                coordinates[geo.epsg] = transformers[geo.epsg].transform(x, y)
            source_x, source_y = coordinates[geo.epsg]
            if geo.epsg not in coordinate_extents:
                coordinate_extents[geo.epsg] = (
                    source_x.min(), source_y.min(), source_x.max(), source_y.max()
                )
            left, bottom, right, top = coordinate_extents[geo.epsg]
            west, south, east, north = extent
            if (
                right < west or left > east or top < south or bottom > north
            ):
                continue
            columns = np.rint((source_x - geo.origin_x) / geo.pixel_width - 0.5).astype(int)
            rows = np.rint((geo.origin_y - source_y) / -geo.pixel_height - 0.5).astype(int)
            valid = (
                (rows >= 0)
                & (columns >= 0)
                & (rows < reader.data.shape[0])
                & (columns < reader.data.shape[1])
                & ~block_covered
            )
            if not valid.any():
                continue
            samples = np.asarray(reader.data[rows[valid], columns[valid]], dtype=np.float32)
            bands = reader.metadata.bands
            rgb_indices = tuple(bands.index(name) for name in ("B04", "B03", "B02"))
            rgb_linear = samples[:, rgb_indices]
            source_valid = np.any(rgb_linear != reader.metadata.nodata, axis=1)
            if "SCL" in bands:
                source_valid &= ~np.isin(
                    np.rint(samples[:, bands.index("SCL")]).astype(np.int16),
                    (0, 1, 3, 8, 9, 10, 11),
                )
            if not source_valid.any():
                continue
            locations = np.flatnonzero(valid)[source_valid]
            valid_rgb = rgb_linear[source_valid]
            block.reshape(-1, 3)[locations] = (
                _natural_colour_rgb(valid_rgb)
                if sample_encoding == "reflectance"
                else np.rint(np.clip(valid_rgb, 0.0, 255.0)).astype(np.uint8)
            )
            block_covered.reshape(-1)[locations] = True
    if not covered.any():
        raise NoCoverageError("Imagery source does not cover this texture tile")
    return output


def _natural_colour_rgb(reflectance: NDArray[np.float32]) -> NDArray[np.uint8]:
    """Apply one fixed natural-colour stretch without introducing tile seams."""

    normalized = (reflectance - _BLACK_REFLECTANCE) / (
        _WHITE_REFLECTANCE - _BLACK_REFLECTANCE
    )
    srgb = np.power(np.clip(normalized, 0.0, 1.0), 1.0 / 2.2)
    return np.asarray(np.rint(srgb * 255.0), dtype=np.uint8)
