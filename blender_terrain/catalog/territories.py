"""Offline administrative hints, independent from product coverage evidence.

The prepared resource is validated outside Blender. Loading it must not invoke
the quadratic validation intended for user-drawn ROI rings.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from ..core.roi import LinearRingWGS84, _point_in_ring
from ..core.spatial import PolygonMask


@dataclass(frozen=True, slots=True)
class TerritoryComponent:
    bounds: tuple[float, float, float, float]
    rings: tuple[LinearRingWGS84, ...]


@dataclass(frozen=True, slots=True)
class WorldTerritory:
    id: str
    iso_a2: str
    name: str
    components: tuple[TerritoryComponent, ...]


@cache
def load_world_territories() -> tuple[WorldTerritory, ...]:
    """Load immutable, prepared Admin 0 geometry once without network access."""
    package = __package__.rsplit(".", 1)[0]
    resource = files(package).joinpath("assets/world_territories.geojson.gz")
    document = json.loads(gzip.decompress(resource.read_bytes()))
    territories = []
    for feature in document["features"]:
        properties = feature["properties"]
        components = tuple(
            TerritoryComponent(
                tuple(bounds),
                tuple(tuple((float(x), float(y)) for x, y in ring) for ring in polygon),
            )
            for bounds, polygon in zip(
                properties["component_bounds"], feature["geometry"]["coordinates"], strict=True
            )
        )
        territories.append(WorldTerritory(
            properties["id"], properties["iso_a2"], properties["name"], components
        ))
    return tuple(territories)


def territories_at_point(longitude: float, latitude: float) -> tuple[WorldTerritory, ...]:
    """Locate a point in the generalized map; never infer ROI/product coverage.

    Country candidates for an entire ROI need polygon intersection and boundary
    uncertainty handling. A centroid lookup is deliberately not that filter.
    """
    point = longitude, latitude
    matches = []
    for territory in load_world_territories():
        for component in territory.components:
            west, south, east, north = component.bounds
            if not (west <= longitude <= east and south <= latitude <= north):
                continue
            if _point_in_ring(point, component.rings[0]) and not any(
                _point_in_ring(point, ring) for ring in component.rings[1:]
            ):
                matches.append(territory)
                break
    return tuple(matches)


@cache
def territory_mask(identifiers: tuple[str, ...]) -> PolygonMask:
    """Union prepared country components without constructing dense user ROIs."""
    requested = set(identifiers)
    selected = tuple(t for t in load_world_territories() if t.id in requested)
    if {t.id for t in selected} != requested:
        raise ValueError("Unknown Natural Earth territorial reference")
    return PolygonMask.from_polygons(
        component.rings for territory in selected for component in territory.components
    )
