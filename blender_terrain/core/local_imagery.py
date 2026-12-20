"""Validate local imagery with embedded GeoTIFF metadata or geospatial sidecars."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from pyproj import CRS
from pyproj.exceptions import CRSError

from ..errors import RasterFormatError, UserInputError
from ..io.bigtiff_tiles import georeference_from_tags
from ..models import ProjectedBounds
from .crs import crs_from_epsg


@dataclass(frozen=True, slots=True)
class LocalImageryInspection:
    """Validated local image metadata ready for a delivery result."""

    path: Path
    bounds: ProjectedBounds
    width: int
    height: int
    gsd_metres: float


def inspect_local_imagery(path: Path) -> LocalImageryInspection:
    """Validate a readable image and its square, north-up projected pixel grid."""

    resolved = path.expanduser().resolve()
    world_extensions = {
        ".png": {".pgw", ".pngw", ".wld"},
        ".jpg": {".jgw", ".jpgw", ".wld"},
        ".jpeg": {".jgw", ".jpegw", ".wld"},
        ".tif": {".tfw", ".tifw", ".wld"},
        ".tiff": {".tfw", ".tiffw", ".wld"},
        ".bmp": {".bpw", ".bmpw", ".wld"},
        ".webp": {".wld"},
    }
    if not resolved.is_file() or resolved.suffix.lower() not in world_extensions:
        raise UserInputError("Choose a georeferenced PNG, JPEG, TIFF, BMP or WebP image")
    try:
        with Image.open(resolved) as image:
            width, height = image.size
            image.load()
            tags = getattr(image, "tag_v2", {})
            if image.format == "TIFF" and 34735 in tags:
                reference = georeference_from_tags({
                    key: tags[key] for key in (33550, 33922, 34264, 34735) if key in tags
                })
                crs_from_epsg(reference.epsg)
                _validate_pixel_grid(reference.pixel_width, reference.pixel_height)
                bounds = ProjectedBounds(*reference.bounds(width, height), reference.epsg)
                return LocalImageryInspection(
                    resolved, bounds, width, height, reference.pixel_width
                )
    except (
        OSError, ValueError, UnidentifiedImageError, RasterFormatError,
        Image.DecompressionBombError,
    ) as exc:
        raise UserInputError(f"Cannot read local imagery: {exc}") from exc
    world_path = _sidecar(resolved, world_extensions[resolved.suffix.lower()])
    projection_path = _sidecar(resolved, {".prj"})
    if world_path is None:
        raise UserInputError("Local imagery requires a same-name world file (.pgw or .wld for PNG)")
    if projection_path is None:
        raise UserInputError("Local imagery requires a same-name .prj file")
    values = _world_values(world_path)
    pixel_x, rotation_y, rotation_x, pixel_y, center_x, center_y = values
    if not math.isclose(rotation_x, 0.0, abs_tol=1e-12) or not math.isclose(
        rotation_y, 0.0, abs_tol=1e-12
    ):
        raise UserInputError("Rotated local imagery world files are not supported")
    _validate_pixel_grid(pixel_x, pixel_y)
    epsg = _projected_epsg(projection_path)
    west = center_x - pixel_x / 2.0
    north = center_y - pixel_y / 2.0
    bounds = ProjectedBounds(
        west,
        north + height * pixel_y,
        west + width * pixel_x,
        north,
        epsg,
    )
    return LocalImageryInspection(resolved, bounds, width, height, pixel_x)


def _validate_pixel_grid(pixel_x: float, pixel_y: float) -> None:
    if pixel_x <= 0 or pixel_y >= 0 or not math.isclose(
        pixel_x, -pixel_y, rel_tol=1e-9, abs_tol=1e-9
    ):
        raise UserInputError("Local imagery must use square north-up pixels")


def _sidecar(path: Path, suffixes: set[str]) -> Path | None:
    for candidate in path.parent.iterdir():
        if (
            candidate.is_file()
            and candidate.stem.casefold() == path.stem.casefold()
            and candidate.suffix.lower() in suffixes
        ):
            return candidate
    return None


def _world_values(path: Path) -> tuple[float, float, float, float, float, float]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        values = tuple(float(line.strip()) for line in lines if line.strip())
    except (OSError, UnicodeError, ValueError) as exc:
        raise UserInputError("Local imagery world file is not valid numeric text") from exc
    if len(values) != 6 or not all(math.isfinite(value) for value in values):
        raise UserInputError("Local imagery world file must contain six finite numbers")
    return values


def _projected_epsg(path: Path) -> int:
    try:
        wkt = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise UserInputError("Local imagery projection file cannot be read") from exc
    try:
        epsg = CRS.from_wkt(wkt).to_epsg()
    except CRSError:
        matches = re.findall(
            r'(?:AUTHORITY|ID)\s*\[\s*["\']EPSG["\']\s*,\s*["\']?(\d+)',
            wkt,
            re.IGNORECASE,
        )
        epsg = int(matches[-1]) if matches else None
    if epsg is None:
        raise UserInputError("Local imagery CRS has no recognized EPSG identifier")
    crs_from_epsg(epsg)
    return epsg
