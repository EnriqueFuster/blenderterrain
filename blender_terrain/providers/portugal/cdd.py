"""Anonymous CDD elevation discovery; metadata is not proof of raster access."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from pyproj import CRS
from pyproj.exceptions import CRSError

from ...core.roi import BBoxWGS84, RegionOfInterest
from ...core.spatial import PolygonMask
from ...errors import (
    JobCancelled,
    ProviderContractChanged,
    ProviderUnavailableError,
    UserInputError,
)
from ...io import HTTP_USER_AGENT
from ...io.wms_download import WMSOpener, build_wms_opener

SEARCH_URL = "https://cdd.dgterritorio.gov.pt/dgt-be/v1/search"
COLLECTION_RESOLUTIONS = {"MDT-50cm": 0.5, "MDT-2m": 2.0, "MDS-50cm": 0.5, "MDS-2m": 2.0}
COLLECTION_RESOLUTIONS.update({
    f"ACORES-{kind}-{resolution}": float(resolution)
    for kind in ("MDE", "MDS") for resolution in (1, 5, 10)
})
_LIMIT = 1000
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_REQUESTS = 64
_MAX_DEPTH = 6


def source_epsg_codes(collection: str) -> frozenset[int]:
    """Horizontal systems verified in the original mainland and island files."""
    return frozenset({32625, 32626, 5014, 5015} if collection.startswith("ACORES-") else {3763})


@dataclass(frozen=True, slots=True)
class CddTile:
    """Published source expectations, to be checked against the downloaded TIFF."""

    id: str
    collection: str
    version: str
    href: str = field(compare=False, repr=False)
    footprint: RegionOfInterest
    epsg: int
    resolution_m: float
    acquisition_date: str | None
    expected_bytes: int | None
    source_metadata: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def cache_key(self) -> str:
        # CDD regenerates download paths between searches. Tile identity and edition
        # remain stable; neither those paths nor their query tokens identify a version.
        identity = (self.collection, self.id, self.version)
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class CddClient:
    """Search actual footprints, failing explicitly if a bounded search is incomplete."""

    def __init__(self, *, opener: WMSOpener | None = None) -> None:
        self._opener = opener or build_wms_opener()

    def search(
        self,
        collection: str,
        roi: BBoxWGS84 | RegionOfInterest,
        *,
        cancellation_requested: Callable[[], bool] = lambda: False,
    ) -> tuple[CddTile, ...]:
        if collection not in COLLECTION_RESOLUTIONS:
            raise UserInputError("Unsupported DGT CDD elevation collection")
        region = RegionOfInterest.from_bbox(roi) if isinstance(roi, BBoxWGS84) else roi
        mask = PolygonMask.from_region(region)
        tiles: dict[str, CddTile] = {}
        request_count = 0

        def visit(bounds: BBoxWGS84, depth: int) -> None:
            nonlocal request_count
            if cancellation_requested():
                raise JobCancelled("DGT CDD discovery cancelled")
            if request_count >= _MAX_REQUESTS:
                raise ProviderUnavailableError("DGT CDD search incomplete: request limit reached")
            # Bound metadata queries independently of the portal's download quotas.
            area = PolygonMask.from_region(RegionOfInterest.from_bbox(bounds)).area_m2
            if area > 100_000_000:
                subdivide(bounds, depth)
                return
            request_count += 1
            document = self._query(collection, bounds)
            features = document.get("features")
            context = document.get("context", {})
            links = document.get("links", [])
            if (
                document.get("type") != "FeatureCollection"
                or "code" in document
                or not isinstance(features, list)
                or not isinstance(context, dict)
                or not isinstance(links, list)
            ):
                raise ProviderContractChanged("DGT CDD returned an invalid feature collection")
            matched, returned = context.get("matched"), context.get("returned")
            for value in (matched, returned):
                if value is not None and (type(value) is not int or value < 0):
                    raise ProviderContractChanged("DGT CDD returned invalid result counts")
            if returned is not None and returned != len(features):
                raise ProviderContractChanged("DGT CDD result count disagrees with its features")
            has_next = any(isinstance(link, dict) and link.get("rel") == "next" for link in links)
            if (
                has_next
                or len(features) >= _LIMIT
                or (matched is not None and matched > len(features))
            ):
                # Some CDD links expose an internal origin. Re-query the official endpoint
                # with smaller bounds rather than following arbitrary pagination hosts.
                subdivide(bounds, depth)
                return
            for feature in features:
                tile = _parse_tile(feature, collection)
                if not mask.intersection(PolygonMask.from_region(tile.footprint)).is_empty:
                    previous = tiles.get(tile.cache_key)
                    if previous is not None and previous != tile:
                        raise ProviderContractChanged("DGT CDD returned conflicting tile metadata")
                    tiles[tile.cache_key] = tile

        def subdivide(bounds: BBoxWGS84, depth: int) -> None:
            if depth >= _MAX_DEPTH:
                raise ProviderUnavailableError(
                    "DGT CDD search incomplete: subdivision limit reached"
                )
            if bounds.longitude_span >= bounds.latitude_span:
                middle = (bounds.west + bounds.east) / 2
                parts = (
                    BBoxWGS84(bounds.west, bounds.south, middle, bounds.north),
                    BBoxWGS84(middle, bounds.south, bounds.east, bounds.north),
                )
            else:
                middle = (bounds.south + bounds.north) / 2
                parts = (
                    BBoxWGS84(bounds.west, bounds.south, bounds.east, middle),
                    BBoxWGS84(bounds.west, middle, bounds.east, bounds.north),
                )
            for part in parts:
                visit(part, depth + 1)

        visit(region.bounds, 0)
        return tuple(sorted(tiles.values(), key=lambda tile: (tile.id, tile.version)))

    def _query(self, collection: str, bounds: BBoxWGS84) -> dict[str, Any]:
        body = json.dumps(
            {
                "bbox": [bounds.west, bounds.south, bounds.east, bounds.north],
                "collections": [collection],
                "limit": _LIMIT,
            }
        ).encode()
        request = Request(
            SEARCH_URL,
            data=body,
            headers={
                "User-Agent": HTTP_USER_AGENT,
                "Content-Type": "application/json",
                "Accept": "application/geo+json, application/json",
            },
        )
        try:
            with self._opener.open(request, timeout=30) as response:
                content = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            raise ProviderUnavailableError(f"DGT CDD search returned HTTP {exc.code}") from None
        except (URLError, OSError) as exc:
            raise ProviderUnavailableError("DGT CDD search could not reach the service") from exc
        if len(content) > _MAX_RESPONSE_BYTES:
            raise ProviderContractChanged("DGT CDD search exceeded the metadata response limit")
        try:
            document = json.loads(content)
        except (ValueError, UnicodeError) as exc:
            raise ProviderContractChanged("DGT CDD search did not return JSON") from exc
        if not isinstance(document, dict):
            raise ProviderContractChanged("DGT CDD search returned an invalid document")
        return document


def _parse_tile(feature: object, collection: str) -> CddTile:
    try:
        if not isinstance(feature, dict) or feature.get("collection") != collection:
            raise ValueError("collection")
        identifier = feature["id"]
        properties = feature["properties"]
        version = properties.get("version") or properties.get("published")
        asset = feature["assets"]["data"]
        href = asset["href"]
        parsed = urlsplit(href)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "cdd.dgterritorio.gov.pt"
            or not parsed.path.startswith("/dgt-be/v1/download/")
            or parsed.fragment
            or asset.get("type", "").split(";")[0] != "image/tiff"
            or "data" not in asset.get("roles", [])
        ):
            raise ValueError("asset")
        definition = properties["proj:projjson"]
        if definition.get("type"):
            reference = CRS.from_json_dict(definition)
            horizontal = reference.source_crs if reference.is_bound else reference
            if horizontal is None:
                raise ValueError("CRS")
            epsg = horizontal.to_epsg()
        else:
            identifier_crs = definition["id"]
            epsg = identifier_crs["code"] if identifier_crs["authority"] == "EPSG" else None
        if epsg not in source_epsg_codes(collection):
            raise ValueError("CRS")
        if not all(isinstance(value, str) and value for value in (identifier, version)):
            raise ValueError("identity")
        size = properties.get("file:size")
        if size is not None and (type(size) is not int or size <= 0):
            raise ValueError("size")
        date = properties.get("datetime")
        if date is not None and not isinstance(date, str):
            raise ValueError("date")
        footprint = RegionOfInterest.from_geojson_geometry(feature["geometry"])
        return CddTile(
            identifier,
            collection,
            version,
            href,
            footprint,
            epsg,
            COLLECTION_RESOLUTIONS[collection],
            date,
            size,
            {key: properties[key] for key in (
                "proj:projjson", "proj:wkt2", "proj:geometry", "eo:bands", "published", "datetime",
            ) if key in properties},
        )
    except (KeyError, TypeError, ValueError, AttributeError, CRSError, UserInputError) as exc:
        raise ProviderContractChanged("DGT CDD returned invalid elevation tile metadata") from exc
