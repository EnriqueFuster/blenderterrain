"""Anonymous Terrarium terrain, restricted to published national source coverage."""

from __future__ import annotations

import gzip
import hashlib
import importlib
import json
import math
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

import numpy as np
from numpy.typing import NDArray
from PIL import Image
from pyproj import Transformer

from ... import assets
from ...catalog import DatasetKind, LayerRequest, ProductSelection, load_bundled_catalog
from ...core.acquisition import AcquiredRasterLayer
from ...core.delivery import TransferProgress
from ...core.planning import MAX_OUTPUT_TILES
from ...core.roi import BBoxWGS84
from ...core.spatial import PolygonMask
from ...errors import DownloadIntegrityError, JobCancelled, NoCoverageError, UserInputError
from ...io.elevation_window import elevation_window_is_valid, write_elevation_window
from ...io.wms_download import WMSOpener, build_wms_opener, download_wms_response
from ...models import ProjectedBounds

ENDPOINT = "https://tiles.mapterhorn.com"
_ORIGIN = math.pi * 6378137.0
_NODATA = -9999.0
_SOURCES = {"PT_MAPTERHORN_MDT": ("pt", 0.5), "PT_MAPTERHORN_MADEIRA_MDT": ("ptmadeira", 10.0)}


def decode_terrarium(rgb: NDArray[np.uint8]) -> NDArray[np.float32]:
    """Decode numerical heights in metres; RGB values are not visual colours."""
    if rgb.dtype != np.uint8 or rgb.ndim != 3 or rgb.shape[2] != 3:
        raise DownloadIntegrityError("Terrarium data must contain three UInt8 bands")
    values = rgb.astype(np.float32)
    return np.asarray(
        values[..., 0] * 256 + values[..., 1] + values[..., 2] / 256 - 32768, dtype=np.float32
    )


@lru_cache(maxsize=2)
def _coverage_data(source: str) -> tuple[int, tuple[NDArray[np.int64], ...], str]:
    if source not in {"pt", "ptmadeira"}:
        raise UserInputError("Unsupported Mapterhorn source footprint")
    asset = files(assets).joinpath(f"mapterhorn_{source}.json.gz")
    document = json.loads(gzip.decompress(asset.read_bytes()))
    clipper = importlib.import_module("pyclipper")
    paths = []
    for polygon in document["polygons"]:
        for index, deltas in enumerate(polygon):
            path = np.cumsum(np.asarray(deltas, dtype=np.int64), axis=0)[:-1]
            if bool(clipper.Orientation(path)) != (index == 0):
                path = path[::-1]
            paths.append(path)
    return document["epsg"], tuple(paths), document["source_tar_md5"]


def source_coverage(source: str, roi: BBoxWGS84) -> PolygonMask:
    """Clip in the native CRS before projecting potentially large source geometry."""
    epsg, paths, _ = _coverage_data(source)
    native = Transformer.from_crs(4326, epsg, always_xy=True)
    west, south, east, north = native.transform_bounds(
        roi.west,
        roi.south,
        roi.east,
        roi.north,
        densify_pts=21,
    )
    rectangle = [
        (round(x * 1000), round(y * 1000))
        for x, y in ((west, south), (east, south), (east, north), (west, north))
    ]
    clipper = importlib.import_module("pyclipper")
    engine = clipper.Pyclipper()
    engine.AddPaths(paths, clipper.PT_SUBJECT, True)
    engine.AddPath(rectangle, clipper.PT_CLIP, True)
    clipped = engine.Execute(clipper.CT_INTERSECTION, clipper.PFT_NONZERO, clipper.PFT_NONZERO)
    geographic = Transformer.from_crs(epsg, 4326, always_xy=True)
    output = []
    for path in clipped:
        coordinates = np.asarray(path, dtype=np.float64) / 1000
        lon, lat = geographic.transform(coordinates[:, 0], coordinates[:, 1], errcheck=True)
        output.append(
            tuple((round(x * 1e9), round(y * 1e9)) for x, y in zip(lon, lat, strict=True))
        )
    return PolygonMask(tuple(output))


class MapterhornAcquirer:
    """Cache original WebP tiles and masked Float32 windows for the common worker."""

    def __init__(self, *, opener: WMSOpener | None = None) -> None:
        self._opener = opener or build_wms_opener()

    def acquire(
        self,
        selection: ProductSelection,
        request: LayerRequest,
        roi: BBoxWGS84,
        cache_directory: Path,
        progress_callback: Callable[[TransferProgress], None] | None = None,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> AcquiredRasterLayer:
        if cancellation_requested():
            raise JobCancelled("Mapterhorn acquisition cancelled")
        if (
            selection.provider_id != "mapterhorn"
            or selection.product_id not in _SOURCES
            or selection.kind is not DatasetKind.DTM
            or request.kind is not DatasetKind.DTM
        ):
            raise UserInputError("Unsupported Mapterhorn terrain selection")
        source, native_resolution = _SOURCES[selection.product_id]
        resolution = request.target_resolution_m or native_resolution
        if resolution < native_resolution:
            raise UserInputError("Mapterhorn output cannot be finer than its national source")
        # Native keeps the finest available pyramid. Coarser output is an explicit choice.
        latitude = min(abs(roi.south), abs(roi.north))
        zoom = min(
            17,
            max(
                0,
                math.ceil(
                    math.log2(2 * _ORIGIN * math.cos(math.radians(latitude)) / (512 * resolution))
                ),
            ),
        )
        spacing = 2 * _ORIGIN / (512 * 2**zoom)
        mercator = Transformer.from_crs(4326, 3857, always_xy=True)
        west, south, east, north = mercator.transform_bounds(
            roi.west,
            roi.south,
            roi.east,
            roi.north,
            densify_pts=21,
        )
        # Include a sampling halo around the requested area and aligned terrain bounds.
        padding = max(spacing * 2, resolution * 4)
        geographic = Transformer.from_crs(3857, 4326, always_xy=True)
        padded = geographic.transform_bounds(
            west - padding, south - padding, east + padding, north + padding
        )
        mask = source_coverage(source, BBoxWGS84(*padded))
        if mask.is_empty:
            raise NoCoverageError("Selected area has no published national Mapterhorn terrain")
        width = spacing * 512
        xmin, xmax = (
            math.floor((west - padding + _ORIGIN) / width),
            math.floor((east + padding + _ORIGIN) / width),
        )
        ymin, ymax = (
            math.floor((_ORIGIN - north - padding) / width),
            math.floor((_ORIGIN - south + padding) / width),
        )
        total = (xmax - xmin + 1) * (ymax - ymin + 1)
        if total > MAX_OUTPUT_TILES:
            raise UserInputError(
                f"This area requires {total:,} Mapterhorn source tiles. "
                "Process smaller areas to preserve the selected resolution."
            )
        _, _, checksum = _coverage_data(source)
        target = cache_directory / "mapterhorn" / selection.product_id / checksum
        originals: list[Path] = []
        paths: list[Path] = []
        cached_count = 0
        for y in range(ymin, ymax + 1):
            for x in range(xmin, xmax + 1):
                if cancellation_requested():
                    raise JobCancelled("Mapterhorn acquisition cancelled")
                key = f"{zoom}_{x}_{y}"
                path, original = target / f"{key}.npy", target / f"{key}.webp"
                tile_west, tile_north = -_ORIGIN + x * width, _ORIGIN - y * width
                tile_bounds = geographic.transform_bounds(
                    tile_west, tile_north - width, tile_west + width, tile_north
                )
                tile_mask = mask.intersection(_rectangle_mask(BBoxWGS84(*tile_bounds)))
                if tile_mask.is_empty:
                    continue
                cached = elevation_window_is_valid(path)
                if not cached:
                    # A cached tile must be reusable by a different ROI in the same tile.
                    tile_mask = source_coverage(source, BBoxWGS84(*tile_bounds))
                    self._download(
                        original,
                        f"{ENDPOINT}/{zoom}/{x}/{y}.webp",
                        progress_callback,
                        len(paths),
                        total,
                        cancellation_requested,
                    )
                    with Image.open(original) as image:
                        values = decode_terrarium(np.asarray(image.convert("RGB"), dtype=np.uint8))
                    xx, yy = np.meshgrid(
                        tile_west + (np.arange(512) + 0.5) * spacing,
                        tile_north - (np.arange(512) + 0.5) * spacing,
                    )
                    longitude, latitude_array = geographic.transform(xx, yy, errcheck=True)
                    values[~tile_mask.contains_xy(longitude, latitude_array)] = _NODATA
                    path.unlink(missing_ok=True)
                    path.with_suffix(".npy.json").unlink(missing_ok=True)
                    write_elevation_window(
                        path,
                        values,
                        ProjectedBounds(
                            tile_west,
                            tile_north - width,
                            tile_west + width,
                            tile_north,
                            3857,
                        ),
                        _NODATA,
                    )
                paths.append(path)
                originals.append(original)
                cached_count += int(cached)
                if cached and progress_callback is not None:
                    size = path.stat().st_size
                    progress_callback(
                        TransferProgress(
                            "dtm", len(paths) - 1, total, path.name, size, size, cached=True
                        )
                    )
        if not paths:
            raise NoCoverageError("No Mapterhorn tiles intersect national source coverage")
        originals = [path for path in originals if path.is_file()]
        product = load_bundled_catalog().product(selection.product_id)
        identity = f"{roi}|{zoom}|{resolution}"
        manifest = (
            target / hashlib.sha256(identity.encode()).hexdigest()[:20] / "source_manifest.json"
        )
        manifest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "provider_id": "mapterhorn",
            "product_id": selection.product_id,
            "source": source,
            "source_archive_md5": checksum,
            "zoom": zoom,
            "national_source_resolution_m": native_resolution,
            "requested_output_resolution_m": resolution,
            "tile_pixel_spacing_3857": spacing,
            "source_format": "Terrarium RGB WebP",
            "tile_url_template": ENDPOINT + "/{z}/{x}/{y}.webp",
            "derived_reprojected_data": True,
            "vertical_quantization_m": 1 / 256,
            "horizontal_crs": "EPSG:3857",
            "coverage_mask": "Published valid-data source footprint; no global gap filling",
            "license": product.license.identifier,
            "attribution": product.license.attribution_text,
            "originals": [str(path) for path in originals],
            "retrieved_at_utc": datetime.fromtimestamp(
                max(path.stat().st_mtime for path in (originals or paths)), UTC
            ).isoformat(),
        }
        part = manifest.with_name(manifest.name + f".{uuid4().hex}.part")
        try:
            part.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            part.replace(manifest)
        finally:
            part.unlink(missing_ok=True)
        return AcquiredRasterLayer(
            "mapterhorn",
            selection.product_id,
            DatasetKind.DTM,
            tuple(paths),
            cached_count,
            (*originals, manifest),
        )

    def _download(
        self,
        path: Path,
        url: str,
        callback: Callable[[TransferProgress], None] | None,
        index: int,
        total: int,
        cancelled: Callable[[], bool],
    ) -> None:
        def validate(candidate: Path) -> None:
            try:
                with Image.open(candidate) as image:
                    if image.format != "WEBP" or image.size != (512, 512) or image.mode != "RGB":
                        raise ValueError("Invalid Terrarium tile contract")
                    image.load()
            except (OSError, ValueError) as exc:
                raise DownloadIntegrityError(
                    "Mapterhorn returned an invalid elevation tile"
                ) from exc

        if path.is_file():
            try:
                validate(path)
                return
            except DownloadIntegrityError:
                path.unlink()

        def report(written: int, expected: int | None) -> None:
            if callback is not None:
                callback(TransferProgress("dtm", index, total, path.name, written, expected))

        download_wms_response(
            url,
            path.parent,
            path.name,
            content_type="image/webp",
            maximum_bytes=2 * 1024 * 1024,
            validator=validate,
            cancellation_requested=cancelled,
            progress_callback=report,
            opener=self._opener,
        )


def _rectangle_mask(bounds: BBoxWGS84) -> PolygonMask:
    from ...core.roi import RegionOfInterest

    return PolygonMask.from_region(RegionOfInterest.from_bbox(bounds))
