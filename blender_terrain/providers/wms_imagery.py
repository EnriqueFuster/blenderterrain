"""Bounded RGB WMS acquisition for explicitly registered imagery products."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
from uuid import uuid4

import numpy as np
from PIL import Image

from ..catalog import (
    DatasetKind,
    LayerRequest,
    ProductRecord,
    ProductSelection,
    discover_candidates,
    load_bundled_catalog,
)
from ..core.acquisition import AcquiredRasterLayer
from ..core.crs import work_area_for_crs
from ..core.delivery import TransferProgress
from ..core.grid import align_projected_grid, tile_grid
from ..core.imagery_processing import ProcessedImageryTile, process_imagery_windows
from ..core.planning import ImportPlan
from ..core.projection import project_work_area_bounds
from ..core.roi import BBoxWGS84
from ..errors import (
    DownloadIntegrityError,
    JobCancelled,
    NoCoverageError,
    ProviderContractChanged,
    ProviderUnavailableError,
    RasterFormatError,
    UserInputError,
)
from ..io import HTTP_USER_AGENT
from ..io.imagery_window import imagery_window_is_valid, write_imagery_window
from ..io.png_validation import validate_png
from ..io.wms_capabilities import WMSCapabilities, parse_wms_capabilities
from ..io.wms_download import WMSOpener, build_wms_opener, download_wms_response

_NODATA = -9999.0


class PublicWmsImageryAcquirer:
    """Keep rendered PNG originals and bounded, georeferenced RGB intermediates."""

    def __init__(self, product_ids: tuple[str, ...], *, opener: WMSOpener | None = None) -> None:
        self._opener = opener or build_wms_opener()
        self._product_ids = product_ids
        self._capabilities: dict[str, WMSCapabilities] = {}

    def _service(self, product: ProductRecord) -> WMSCapabilities:
        if product.id not in self._capabilities:
            contract = product.wms
            assert contract is not None
            query = urlencode(
                {"SERVICE": "WMS", "VERSION": contract.version, "REQUEST": "GetCapabilities"}
            )
            request = Request(
                f"{product.endpoint}?{query}", headers={"User-Agent": HTTP_USER_AGENT}
            )
            try:
                with self._opener.open(request, timeout=30) as response:
                    content = response.read(2 * 1024 * 1024 + 1)
            except HTTPError as exc:
                raise ProviderUnavailableError(
                    f"WMS capabilities returned HTTP {exc.code}"
                ) from None
            except OSError:
                raise ProviderUnavailableError("WMS capabilities request failed") from None
            if len(content) > 2 * 1024 * 1024:
                raise ProviderContractChanged("WMS capabilities exceeds its size limit")
            capabilities = parse_wms_capabilities(
                content, contract.layer, maximum_dimension_if_unspecified=contract.maximum_dimension
            )
            if f"EPSG:{contract.crs_epsg}" not in capabilities.crs:
                raise ProviderContractChanged(f"WMS no longer advertises EPSG:{contract.crs_epsg}")
            self._capabilities[product.id] = capabilities
        return self._capabilities[product.id]

    def acquire(
        self,
        selection: ProductSelection,
        request: LayerRequest,
        roi: BBoxWGS84,
        cache_directory: Path,
        progress_callback: Callable[[TransferProgress], None] | None = None,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> AcquiredRasterLayer:
        if (
            selection.product_id not in self._product_ids
            or selection.kind is not DatasetKind.IMAGERY
            or request.kind is not selection.kind
        ):
            raise UserInputError("WMS requires a registered confirmed RGB imagery product")
        catalog = load_bundled_catalog()
        product = catalog.product(selection.product_id)
        if product.provider_id != selection.provider_id:
            raise UserInputError("WMS imagery provider does not match the selected product")
        candidates = discover_candidates(catalog, roi, DatasetKind.IMAGERY)
        if not any(item.product.id == product.id for item in candidates.valid):
            raise NoCoverageError("Selected WMS imagery is not available for this region")
        contract = product.wms
        assert contract is not None
        resolution = request.target_resolution_m or product.capabilities.native_resolution_m
        if resolution < product.capabilities.native_resolution_m:
            raise UserInputError("Requested resolution is finer than the source")
        bounds = project_work_area_bounds(work_area_for_crs(roi, contract.crs_epsg))
        grid = align_projected_grid(bounds, resolution)
        tiles = tile_grid(grid, contract.maximum_dimension)
        target = cache_directory / product.provider_id / product.id
        target.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        originals: list[Path] = []
        cached_count = 0
        for index, tile in enumerate(tiles):
            if cancellation_requested():
                raise JobCancelled("imagery acquisition was cancelled")
            identity = f"{product.version}|{tile.bounds}|{tile.columns}|{tile.rows}"
            stem = hashlib.sha256(identity.encode()).hexdigest()[:20]
            path, png = target / f"{stem}.npy", target / f"{stem}.png"
            cached = imagery_window_is_valid(path)
            if not cached:

                def validate_image(
                    candidate: Path,
                    width: int = tile.columns,
                    height: int = tile.rows,
                ) -> None:
                    validate_png(candidate, width, height)
                    try:
                        with Image.open(candidate) as image:
                            image.verify()
                    except (OSError, ValueError) as exc:
                        raise DownloadIntegrityError("WMS PNG is corrupt") from exc

                if png.is_file():
                    try:
                        validate_image(png)
                    except DownloadIntegrityError:
                        png.unlink()
                if not png.is_file():
                    capabilities = self._service(product)
                    if tile.columns > capabilities.max_width or tile.rows > capabilities.max_height:
                        raise ProviderContractChanged(
                            "WMS image dimensions are no longer supported"
                        )
                    bounds = tile.bounds
                    query = urlencode(
                        {
                            "SERVICE": "WMS",
                            "VERSION": contract.version,
                            "REQUEST": "GetMap",
                            "LAYERS": contract.layer,
                            "STYLES": contract.style,
                            "CRS": f"EPSG:{contract.crs_epsg}",
                            "BBOX": f"{bounds.west},{bounds.south},{bounds.east},{bounds.north}",
                            "WIDTH": tile.columns,
                            "HEIGHT": tile.rows,
                            "FORMAT": contract.format,
                            "TRANSPARENT": "TRUE",
                        }
                    )

                    def report(
                        written: int,
                        expected: int | None,
                        file_index: int = index,
                        filename: str = png.name,
                    ) -> None:
                        if progress_callback is not None:
                            progress_callback(
                                TransferProgress(
                                    "imagery",
                                    file_index,
                                    len(tiles),
                                    filename,
                                    written,
                                    expected,
                                )
                            )

                    download_wms_response(
                        f"{product.endpoint}?{query}",
                        target,
                        png.name,
                        content_type="image/png",
                        maximum_bytes=tile.columns * tile.rows * 4 + 1_048_576,
                        validator=validate_image,
                        progress_callback=report,
                        cancellation_requested=cancellation_requested,
                        opener=self._opener,
                    )
                try:
                    with Image.open(png) as image:
                        rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8)
                except (OSError, ValueError) as exc:
                    raise RasterFormatError("WMS image cannot be decoded") from exc
                opaque = rgba[:, :, 3] > 0
                if not opaque.any():
                    continue
                rgb = rgba[:, :, :3].astype(np.float32)
                rgb[~opaque] = _NODATA
                path.unlink(missing_ok=True)
                path.with_suffix(".npy.json").unlink(missing_ok=True)
                write_imagery_window(path, rgb, tile.bounds, _NODATA, ("B04", "B03", "B02"))
            paths.append(path)
            if png.is_file():
                originals.append(png)
            cached_count += int(cached)
            if cached and progress_callback is not None:
                size = path.stat().st_size
                progress_callback(
                    TransferProgress(
                        "imagery", index, len(tiles), path.name, size, size, cached=True
                    )
                )
        if not paths:
            raise NoCoverageError("orthophoto has no valid pixels for this area")
        key = hashlib.sha256(str(paths).encode()).hexdigest()[:20]
        manifest = target / key / "source_manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        retrieved = max(path.stat().st_mtime for path in (originals or paths))
        payload = {
            "provider_id": product.provider_id,
            "product_id": product.id,
            "edition": product.version,
            "retrieved_at_utc": datetime.fromtimestamp(retrieved, UTC).isoformat(),
            "source_format": "WMS rendered PNG",
            "source_gsd_metres": product.capabilities.native_resolution_m,
            "output_gsd_metres": resolution,
            "horizontal_crs": f"EPSG:{contract.crs_epsg}",
            "layer": contract.layer,
            "edition_notes": list(product.coverage.limitations),
            "license": product.license.identifier,
            "attribution": product.license.attribution_text,
            "original_rgbnir_geotiff": False,
            "originals": [path.name for path in originals],
        }
        part = manifest.with_name(f"{manifest.name}.{uuid4().hex}.part")
        try:
            part.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            part.replace(manifest)
        finally:
            part.unlink(missing_ok=True)
        return AcquiredRasterLayer(
            product.provider_id,
            product.id,
            DatasetKind.IMAGERY,
            tuple(paths),
            cached_count,
            (*originals, manifest),
        )


def process_public_wms_imagery(
    source_paths: tuple[Path, ...],
    plan: ImportPlan,
    output_directory: Path,
    progress_callback: Callable[[int, int], None] | None = None,
    cancellation_requested: Callable[[], bool] = lambda: False,
) -> tuple[ProcessedImageryTile, ...]:
    return process_imagery_windows(
        source_paths,
        plan,
        output_directory,
        "wms",
        progress_callback,
        cancellation_requested,
        sample_encoding="uint8",
    )
