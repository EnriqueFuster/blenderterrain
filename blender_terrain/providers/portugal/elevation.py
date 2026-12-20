"""Original CDD elevation tiles, validated before atomic cache publication."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import numpy as np
from pyproj import Transformer

from ...catalog import DatasetKind, LayerRequest, ProductSelection, load_bundled_catalog
from ...core.acquisition import AcquiredRasterLayer
from ...core.delivery import TransferProgress
from ...core.roi import BBoxWGS84
from ...errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderContractChanged,
    ProviderUnavailableError,
    RasterFormatError,
    UserInputError,
)
from ...io.atomic import finalize_part
from ...io.bigtiff_tiles import open_float_tile_reader
from ...io.http_download import download_public_tiff
from ...io.wms_download import WMSOpener
from .account import current_session
from .auth import CddAccessExpired
from .cdd import CddClient, CddTile, source_epsg_codes

PRODUCT_COLLECTIONS = {
    "PT_DGT_MDT_50CM": "MDT-50cm", "PT_DGT_MDS_50CM": "MDS-50cm",
    "PT_DGT_MDT_2M": "MDT-2m", "PT_DGT_MDS_2M": "MDS-2m",
    **{f"PT_DGT_ACORES_{kind}_{resolution}M": f"ACORES-{kind}-{resolution}"
       for kind in ("MDE", "MDS") for resolution in (1, 5, 10)},
}
_MAXIMUM_FILE_BYTES = 512 * 1024 * 1024


class CddElevationAcquirer:
    def __init__(self, *, opener: WMSOpener | None = None, client: CddClient | None = None):
        self._opener = opener or current_session()
        self._client = client or CddClient(opener=self._opener)

    def acquire(
        self, selection: ProductSelection, request: LayerRequest, roi: BBoxWGS84,
        cache_directory: Path,
        progress_callback: Callable[[TransferProgress], None] | None = None,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> AcquiredRasterLayer:
        collection = PRODUCT_COLLECTIONS.get(selection.product_id)
        kind = DatasetKind.DSM if collection and "MDS" in collection else DatasetKind.DTM
        if (
            collection is None or selection.provider_id != "dgt_cdd"
            or selection.kind is not kind or request.kind is not kind
        ):
            raise UserInputError("Unsupported DGT CDD elevation selection")
        tiles = self._client.search(collection, roi, cancellation_requested=cancellation_requested)
        if not tiles:
            raise NoCoverageError(f"DGT CDD has no published {collection} tiles for this area")
        directory = cache_directory / "dgt_cdd" / collection
        directory.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        reused = 0
        sources = []
        for index, tile in enumerate(tiles):
            if cancellation_requested():
                raise JobCancelled("DGT CDD acquisition cancelled")
            path = directory / (tile.cache_key + ".tif")
            cached = False
            if path.is_file():
                try:
                    validate_source(path, tile, cancellation_requested)
                    cached = True
                except (RasterFormatError, DownloadIntegrityError, OSError, ValueError):
                    path.unlink()
            def report(
                written: int, expected: int | None, *, cached: bool = False,
                index: int = index, tile: CddTile = tile,
            ) -> None:
                if progress_callback is not None:
                    progress_callback(TransferProgress(
                        kind.value, index, len(tiles), tile.id + ".tif", written,
                        expected or tile.expected_bytes, cached,
                    ))
            if cached:
                reused += 1
                report(path.stat().st_size, tile.expected_bytes, cached=True)
            else:
                if self._opener is None:
                    raise UserInputError(
                        "Connect a free DGT CDD account in BlenderTerrain preferences "
                        "to download original Portuguese elevation data"
                    )
                # The shared downloader checks HTTP/content/size/TIFF integrity.
                # Publish into the durable cache only after the provider contract passes.
                # The shared downloader adds its own suffix. Keep this temporary
                # name short enough for Blender's Windows path-length limit.
                candidate = directory / (uuid4().hex[:16] + ".part")
                try:
                    download_tile = tile
                    for attempt in range(2):
                        try:
                            downloaded = download_public_tiff(
                                download_tile.href, directory, candidate.name,
                                maximum_bytes=_MAXIMUM_FILE_BYTES,
                                opener=self._opener, progress_callback=report, retries=0,
                                cancelled=cancellation_requested,
                            )
                            break
                        except (ProviderUnavailableError, CddAccessExpired):
                            if attempt:
                                raise
                            # CDD asset addresses can be single-use. A transfer retry
                            # needs a fresh official catalog URL, not a replayed token.
                            refreshed = self._client.search(
                                collection, roi, cancellation_requested=cancellation_requested,
                            )
                            match = next(
                                (t for t in refreshed if t.cache_key == tile.cache_key), None,
                            )
                            if match is None or match != tile:
                                raise ProviderContractChanged(
                                    "DGT CDD source changed while renewing its download address"
                                ) from None
                            download_tile = match
                    validate_source(downloaded.path, tile, cancellation_requested)
                    if not path.exists():
                        finalize_part(downloaded.path, path)
                    else:
                        validate_source(path, tile, cancellation_requested)
                finally:
                    candidate.unlink(missing_ok=True)
            paths.append(path)
            reader = open_float_tile_reader(path)
            discrepancies = []
            if reader.georeference.epsg != tile.epsg:
                discrepancies.append("GeoTIFF horizontal CRS takes precedence over STAC CRS")
            if tile.expected_bytes is not None and path.stat().st_size != tile.expected_bytes:
                discrepancies.append("Published STAC size differs from the original GeoTIFF size")
            bands = tile.source_metadata.get("eo:bands", [])
            if (bands and bands[0].get("noDataValue") is not None
                    and reader.nodata != float(bands[0]["noDataValue"])):
                discrepancies.append("GeoTIFF NoData takes precedence over STAC NoData")
            sources.append({
                "id": tile.id, "collection": tile.collection, "version": tile.version,
                "epsg": reader.georeference.epsg, "published_epsg": tile.epsg,
                "native_resolution_m": tile.resolution_m,
                "acquisition_date": tile.acquisition_date, "bytes": path.stat().st_size,
                "path": str(path), "metadata": tile.source_metadata,
                "published_bytes": tile.expected_bytes, "geotiff_nodata": reader.nodata,
                "metadata_discrepancies": discrepancies,
            })
        product = load_bundled_catalog().product(selection.product_id)
        manifest_directory = directory / "requests" / uuid4().hex
        manifest_directory.mkdir(parents=True)
        manifest = manifest_directory / "source_manifest.json"
        part = manifest.with_suffix(".part")
        try:
            part.write_text(json.dumps({
                "provider_id": "dgt_cdd", "product_id": selection.product_id,
                "roi": asdict(roi), "sources": sources, "license": product.license.identifier,
                "attribution": product.license.attribution_text,
                "retrieved_at_utc": datetime.fromtimestamp(
                    max(p.stat().st_mtime for p in paths), UTC
                ).isoformat(),
                "vertical_reference": "Original source values; no vertical datum conversion",
            }, sort_keys=True), encoding="utf-8")
            finalize_part(part, manifest)
        finally:
            part.unlink(missing_ok=True)
        return AcquiredRasterLayer("dgt_cdd", selection.product_id, kind, tuple(paths),
                                   reused, (manifest,))


def validate_source(
    path: Path, tile: CddTile, cancelled: Callable[[], bool] = lambda: False,
) -> None:
    """Check every original scanline and its published native geometry."""
    # STAC sizes and NoData can lag behind the original files. The exact HTTP
    # Content-Length is checked by the downloader; TIFF geometry and decoded
    # samples establish raster integrity. Keep the catalog discrepancies in provenance.
    if path.stat().st_size > _MAXIMUM_FILE_BYTES:
        raise DownloadIntegrityError("DGT CDD source exceeds the raster byte limit")
    reader = open_float_tile_reader(path)
    reference = reader.georeference
    if (
        reference.epsg not in source_epsg_codes(tile.collection)
        or reference.pixel_width != tile.resolution_m
        or reference.pixel_height != -tile.resolution_m
    ):
        raise DownloadIntegrityError("DGT CDD raster CRS or native resolution changed")
    # CDD's proj:geometry contains WGS84 coordinates in the verified collections,
    # despite its STAC field name. Use the explicitly WGS84 feature footprint;
    # allow only its published seven-decimal coordinate rounding, not a pixel shift.
    points = np.asarray([point for polygon in tile.footprint.polygons
                         for point in polygon.exterior], dtype=np.float64)
    x, y = Transformer.from_crs(4326, reference.epsg, always_xy=True).transform(
        points[:, 0], points[:, 1]
    )
    expected = (np.min(x), np.min(y), np.max(x), np.max(y))
    actual = reference.bounds(reader.layout.width, reader.layout.height)
    if not np.allclose(actual, expected, rtol=0, atol=0.05):
        raise DownloadIntegrityError("DGT CDD raster extent differs from published footprint")
    bands = tile.source_metadata.get("eo:bands", [])
    if bands and (len(bands) != 1 or bands[0].get("unit") not in {None, "metre", "meter"}):
        raise DownloadIntegrityError("DGT CDD elevation band or units changed")
    found = False
    for row in range(0, reader.layout.height, 128):
        if cancelled():
            raise JobCancelled("DGT CDD validation cancelled")
        data = reader.read_window(row, 0, min(128, reader.layout.height-row), reader.layout.width)
        if data.ndim != 2 or not np.isfinite(data).all():
            raise DownloadIntegrityError("DGT CDD returned invalid elevation samples")
        found = found or bool(np.any(data != reader.nodata))
    if not found:
        raise NoCoverageError("DGT CDD elevation tile contains only NoData")
