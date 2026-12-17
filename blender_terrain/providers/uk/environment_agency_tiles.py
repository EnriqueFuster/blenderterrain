"""Original 2022 composite GeoTIFFs from the official EA survey download portal."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from pyproj import Transformer

from ...catalog import ProductSelection
from ...core.acquisition import AcquiredRasterLayer
from ...core.delivery import TransferProgress
from ...core.roi import BBoxWGS84
from ...errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderContractChanged,
    ProviderUnavailableError,
)
from ...io import HTTP_USER_AGENT
from ...io.atomic import finalize_part, safe_destination
from ...io.bigtiff_tiles import open_float_tile_reader
from ...io.http_download import DownloadedAsset, download_public_zip
from .environment_agency import PROVIDER_ID, environment_agency_aerial_search_body

SEARCH_URL = "https://environment.data.gov.uk/tiles/collections/survey/search"
_PRODUCT_ID = "GB_ENG_EA_LIDAR_COMPOSITE_1M_DSM_LAST_RETURN"
_SURVEY_PRODUCT = "lidar_composite_last_return_dsm"
_MAX_SEARCH_BYTES = 16 * 1024 * 1024
_MAX_TIFF_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class CompositeTile:
    tile_id: str
    filename: str
    url: str


def parse_composite_tiles(payload: bytes, product: str) -> tuple[CompositeTile, ...]:
    """Accept only the exact composite edition and spacing used by the catalog."""
    if product != _SURVEY_PRODUCT:
        raise ValueError("Unsupported EA composite product")
    try:
        document = json.loads(payload)
        rows = document["results"]
        if not isinstance(rows, list) or document["count"] != len(rows):
            raise ValueError("Incomplete search")
        tiles = {}
        for row in rows:
            if (row["product"]["id"] != product or row["year"]["id"] != "2022"
                    or row["resolution"]["id"] != "1"):
                continue
            tile_id, label = row["tile"]["id"], row["tile"]["label"]
            if not isinstance(tile_id, str) or not tile_id.isalnum():
                raise ValueError("Invalid tile")
            expected = f"https://environment.data.gov.uk/tiles/collections/survey/{product}/2022/1/{tile_id}"
            if row["uri"] != expected:
                raise ValueError("Unexpected download URL")
            filename = f"{label}_LZ_DSM_1m.tif"
            safe_destination(Path.cwd(), filename)
            tiles[tile_id] = CompositeTile(tile_id, filename, expected)
    except (ValueError, KeyError, TypeError, DownloadIntegrityError) as exc:
        raise ProviderContractChanged("EA composite tile search changed or is incomplete") from exc
    if not tiles:
        raise NoCoverageError("EA has no published 2022 composite 1 m tiles for this area")
    return tuple(tiles[key] for key in sorted(tiles))


class EnvironmentAgencyTileClient:
    def search(self, product_id: str, roi: BBoxWGS84) -> tuple[CompositeTile, ...]:
        if product_id != _PRODUCT_ID:
            raise ValueError("Unsupported EA composite product")
        request = Request(SEARCH_URL, data=environment_agency_aerial_search_body(roi),
                          headers={"Content-Type":"application/geo+json",
                                   "User-Agent":HTTP_USER_AGENT})
        try:
            with urlopen(request, timeout=30) as response:
                payload = response.read(_MAX_SEARCH_BYTES + 1)
        except HTTPError as exc:
            raise ProviderUnavailableError(f"EA tile search returned HTTP {exc.code}") from None
        except (URLError, OSError) as exc:
            raise ProviderUnavailableError("Cannot reach EA tile search") from exc
        if len(payload) > _MAX_SEARCH_BYTES:
            raise ProviderContractChanged("EA composite search exceeds the response limit")
        return parse_composite_tiles(payload, _SURVEY_PRODUCT)

    def download(
        self, tile: CompositeTile, directory: Path, roi: BBoxWGS84,
        progress_callback: Callable[[int, int | None], None] | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> DownloadedAsset:
        directory.mkdir(parents=True, exist_ok=True)
        destination = safe_destination(directory, tile.filename)
        if destination.exists():
            self.validate(destination, roi)
            return DownloadedAsset(destination, destination.stat().st_size, True)
        archive = download_public_zip(
            tile.url, directory, f"{tile.tile_id}-2022-1m.zip",
            maximum_bytes=256 * 1024 * 1024, progress_callback=progress_callback,
            cancelled=cancelled,
        )
        part = destination.with_name(f"{destination.name}.{uuid4().hex}.part")
        try:
            with ZipFile(archive.path) as zipped:
                members = [info for info in zipped.infolist() if info.filename == tile.filename]
                if len(members) != 1 or not 0 < members[0].file_size <= _MAX_TIFF_BYTES:
                    raise DownloadIntegrityError("EA archive does not contain the expected GeoTIFF")
                # Extract only the expected TIFF; never trust archive paths or sidecars.
                with zipped.open(members[0]) as source, part.open("xb") as output:
                    while True:
                        if cancelled():
                            raise JobCancelled("EA composite acquisition was cancelled")
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
            self.validate(part, roi)
            finalize_part(part, destination)
        except BadZipFile as exc:
            raise DownloadIntegrityError("EA composite ZIP is corrupt") from exc
        finally:
            part.unlink(missing_ok=True)
        return DownloadedAsset(destination, destination.stat().st_size, archive.cached)

    @staticmethod
    def validate(path: Path, roi: BBoxWGS84) -> None:
        reader = open_float_tile_reader(path)
        geo = reader.georeference
        if (geo.epsg != 27700 or geo.pixel_width != 1 or geo.pixel_height != -1
                or reader.layout.width != 5000 or reader.layout.height != 5000):
            raise DownloadIntegrityError("EA composite must be a native 5 km, 1 m EPSG:27700 tile")
        bounds = geo.bounds(reader.layout.width, reader.layout.height)
        projected = Transformer.from_crs(4326, 27700, always_xy=True).transform_bounds(
            roi.west, roi.south, roi.east, roi.north,
        )
        if not (bounds[0] < projected[2] and bounds[2] > projected[0]
                and bounds[1] < projected[3] and bounds[3] > projected[1]):
            raise DownloadIntegrityError("EA composite tile does not intersect the requested area")
        reader.read_tile(0, 0)


def acquire_composite(
    selection: ProductSelection, roi: BBoxWGS84, cache_directory: Path,
    progress_callback: Callable[[TransferProgress], None] | None = None,
    cancellation_requested: Callable[[], bool] = lambda: False,
) -> AcquiredRasterLayer:
    """Feed original GeoTIFFs into the existing raster pipeline and cache."""
    if cancellation_requested():
        raise JobCancelled("Environment Agency acquisition was cancelled")
    client = EnvironmentAgencyTileClient()
    windows = client.search(selection.product_id, roi)
    target = cache_directory / PROVIDER_ID / selection.product_id / "composite-2022-native"
    paths: list[Path] = []
    cached_count = 0
    for index, window in enumerate(windows):
        if cancellation_requested():
            raise JobCancelled("Environment Agency acquisition was cancelled")

        def report(written: int, expected: int | None, *, _index: int = index) -> None:
            if progress_callback is not None:
                progress_callback(
                    TransferProgress(
                        selection.kind.value,
                        _index,
                        len(windows),
                        windows[_index].filename,
                        written,
                        expected,
                    )
                )

        result = client.download(window, target, roi, report, cancellation_requested)
        paths.append(result.path)
        cached_count += int(result.cached)
        if result.cached and progress_callback is not None:
            progress_callback(
                TransferProgress(
                    selection.kind.value,
                    index,
                    len(windows),
                    window.filename,
                    result.bytes,
                    result.bytes,
                    cached=True,
                )
            )
    manifest_data = {
        "provider_id": PROVIDER_ID, "product_id": selection.product_id,
        "edition": "2022", "native_resolution_m": 1, "crs_epsg": 27700,
        "sources": [{"tile": tile.tile_id, "url": tile.url,
                     "filename": tile.filename} for tile in windows],
    }
    encoded = json.dumps(manifest_data, indent=2)
    identity = hashlib.sha256(encoded.encode()).hexdigest()[:16]
    manifest = target / identity / "source_manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    part = manifest.with_name(f"{uuid4().hex}.part")
    try:
        part.write_text(encoded, encoding="utf-8")
        part.replace(manifest)
    finally:
        part.unlink(missing_ok=True)
    return AcquiredRasterLayer(
        PROVIDER_ID,
        selection.product_id,
        selection.kind,
        tuple(paths),
        cached_count,
        auxiliary_paths=(manifest,),
    )
