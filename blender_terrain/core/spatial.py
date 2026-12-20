"""Polygon set operations on non-wrapping WGS84 GeoJSON components.

Clipper uses an explicit 1e-9 degree integer lattice (at most about 0.12 mm
at the equator). This is coordinate quantization, not a metre buffer or a
simplification tolerance. Antimeridian crossings must use separate components,
as required by the existing ROI contract. No user ring validation is bypassed.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from pyproj import Geod

from ..errors import UserInputError
from .roi import LinearRingWGS84, RegionOfInterest

_SCALE = 1_000_000_000
_clipper = importlib.import_module("pyclipper")
_GEOD = Geod(ellps="WGS84")
IntegerPath = tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class PolygonMask:
    """Immutable flat paths: positive exteriors, negative holes, nonzero fill."""

    paths: tuple[IntegerPath, ...] = ()

    @classmethod
    def from_region(cls, region: RegionOfInterest) -> PolygonMask:
        return cls.from_polygons(polygon.coordinates() for polygon in region.polygons)

    @classmethod
    def from_polygons(cls, polygons: Iterable[Iterable[LinearRingWGS84]]) -> PolygonMask:
        """Read already validated ROI rings or externally prepared resource rings."""
        paths = []
        for polygon in polygons:
            for index, ring in enumerate(polygon):
                path = tuple((round(x * _SCALE), round(y * _SCALE)) for x, y in ring[:-1])
                if len(set(path)) < 3 or _twice_area(path) == 0:
                    raise UserInputError("Polygon falls below the spatial coordinate precision")
                if (_twice_area(path) > 0) != (index == 0):
                    path = tuple(reversed(path))
                paths.append(path)
        return cls(tuple(paths)).union(cls())

    @property
    def is_empty(self) -> bool:
        return not self.paths

    @property
    def planar_area(self) -> float:
        """Diagnostic area in square degrees, never metres or physical coverage."""
        return abs(sum(_twice_area(path) for path in self.paths)) / (2 * _SCALE**2)

    @property
    def area_m2(self) -> float:
        """Approximate physical area for percentages, not topological decisions."""
        return abs(
            math.fsum(
                _GEOD.polygon_area_perimeter(
                    [x / _SCALE for x, _ in path], [y / _SCALE for _, y in path]
                )[0]
                for path in self.paths
            )
        )

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(self.paths, separators=(",", ":")).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()

    def intersection(self, other: PolygonMask) -> PolygonMask:
        if self.is_empty or other.is_empty:
            return PolygonMask()
        return self._execute(other, _clipper.CT_INTERSECTION)

    def difference(self, other: PolygonMask) -> PolygonMask:
        if self.is_empty or other.is_empty:
            return self
        return self._execute(other, _clipper.CT_DIFFERENCE)

    def union(self, other: PolygonMask) -> PolygonMask:
        if self.is_empty and other.is_empty:
            return self
        return self._execute(other, _clipper.CT_UNION)

    def covers(self, other: PolygonMask) -> bool:
        return other.difference(self).is_empty

    def contains_xy(
        self, longitude: NDArray[np.float64], latitude: NDArray[np.float64]
    ) -> NDArray[np.bool_]:
        """Rasterize a clipped mask at WGS84 points, retaining boundary points."""

        if longitude.shape != latitude.shape:
            raise ValueError("Mask coordinate arrays must have matching shapes")
        winding = np.zeros(longitude.shape, dtype=np.int16)
        boundary = np.zeros(longitude.shape, dtype=bool)
        for path in self.paths:
            ring = np.asarray(path, dtype=np.float64) / _SCALE
            inside = np.zeros(longitude.shape, dtype=bool)
            previous = ring[-1]
            for current in ring:
                ax, ay = previous
                bx, by = current
                if ay != by:
                    crosses = (ay > latitude) != (by > latitude)
                    inside ^= crosses & (longitude < (bx-ax)*(latitude-ay)/(by-ay)+ax)
                cross = (longitude-ax)*(by-ay) - (latitude-ay)*(bx-ax)
                boundary |= (
                    (np.abs(cross) <= 1e-14)
                    & (longitude >= min(ax, bx)) & (longitude <= max(ax, bx))
                    & (latitude >= min(ay, by)) & (latitude <= max(ay, by))
                )
                previous = current
            winding += inside.astype(np.int16) * (1 if _twice_area(path) > 0 else -1)
        return np.asarray((winding > 0) | boundary, dtype=np.bool_)

    def _execute(self, other: PolygonMask, operation: int) -> PolygonMask:
        engine = _clipper.Pyclipper()
        if self.paths:
            engine.AddPaths(self.paths, _clipper.PT_SUBJECT, True)
        if other.paths:
            engine.AddPaths(other.paths, _clipper.PT_CLIP, True)
        output = engine.Execute(operation, _clipper.PFT_NONZERO, _clipper.PFT_NONZERO)
        return PolygonMask(tuple(tuple((int(x), int(y)) for x, y in ring) for ring in output))


def _twice_area(path: IntegerPath) -> int:
    return sum(
        x * next_y - next_x * y
        for (x, y), (next_x, next_y) in zip(path, (*path[1:], path[0]), strict=True)
    )
