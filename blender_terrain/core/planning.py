"""Build a bounded, offline import plan from user-facing options."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TypedDict

from ..catalog.loader import load_bundled_catalog
from ..catalog.models import ProductRecord
from ..errors import PlanningLimitExceeded, RasterAlignmentError, UserInputError
from ..models import ProjectedBounds
from .crs import (
    ProjectedWorkArea,
    split_bbox_by_wgs84_utm_zone,
    work_area_for_crs,
)
from .estimates import ROIEstimate, estimate_bbox
from .grid import (
    DEFAULT_MAX_TILE_CELLS,
    GridSpec,
    GridTile,
    align_projected_grid,
    tile_grid,
    tile_grid_manual,
)
from .projection import project_work_area_bounds
from .roi import BBoxWGS84

ELEVATION_RESOLUTIONS = (0.5, 2.0, 5.0, 10.0, 20.0, 25.0, 50.0, 100.0, 200.0)
IMAGERY_RESOLUTIONS = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0)
MAX_ELEVATION_SAMPLES = 16_777_216
PLANNING_WMS_TILE_DIMENSION = 4_096
MAX_IMAGERY_PIXELS = 67_108_864
MAX_OUTPUT_TILES = 16_384
ELEVATION_WORKING_BYTES_PER_SAMPLE = 11
IMAGERY_DECODED_BYTES_PER_PIXEL = 4
RESOURCE_PROFILES = {
    "CONSERVATIVE": (4_194_304, 16_777_216),
    "BALANCED": (MAX_ELEVATION_SAMPLES, MAX_IMAGERY_PIXELS),
    "LARGE": (67_108_864, 268_435_456),
}


class CatalogGridOptions(TypedDict):
    native_resolution_override: float | None
    use_global_utm: bool
    working_crs_epsg: int | None


def catalog_grid_options(
    product: ProductRecord,
    local_native_resolution: float | None = None,
    local_epsg: int | None = None,
) -> CatalogGridOptions:
    """Share catalog grid policy between preview and confirmed execution.

    Local raster metadata takes precedence over catalog defaults. Provider work
    areas remain supplied by the registry rather than coupling this core to it.
    """
    return {
        "native_resolution_override": (
            product.capabilities.native_resolution_m
            if local_native_resolution is None else local_native_resolution
        ),
        "use_global_utm": product.jurisdiction == "global" and local_epsg is None,
        "working_crs_epsg": (
            local_epsg if local_epsg is not None
            else (None if product.wms is None else product.wms.crs_epsg)
        ),
    }


def resolve_imagery_options(
    product_id: str, resolution: str, *, local: bool = False, use_local: bool = False
) -> tuple[bool, float | None]:
    """Resolve imagery presence before inspecting any product or spacing value.

    Local imagery keeps its inspected grid; Auto is resolved by the planner,
    whereas Native requests the selected catalog product's actual spacing.
    """
    if local:
        return use_local, None
    if product_id == "NONE":
        return False, None
    if resolution == "AUTO":
        return True, None
    if resolution == "NATIVE":
        return True, load_bundled_catalog().product(product_id).capabilities.native_resolution_m
    return True, float(resolution)


@dataclass(frozen=True, slots=True)
class ImageryEstimate:
    """Estimated imagery output before live provider discovery."""

    gsd_metres: float
    pixel_width: int
    pixel_height: int
    tile_columns: int
    tile_rows: int

    @property
    def pixel_count(self) -> int:
        """Return the total number of requested texture pixels."""

        return self.pixel_width * self.pixel_height

    @property
    def tile_count(self) -> int:
        """Return the provisional number of WMS requests."""

        return self.tile_columns * self.tile_rows


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """A validated offline plan suitable for later provider discovery."""

    bounds: BBoxWGS84
    work_areas: tuple[ProjectedWorkArea, ...]
    product: str
    elevation_resolution_metres: float
    elevation: ROIEstimate
    imagery: ImageryEstimate | None
    grids: tuple[GridSpec, ...]
    maximum_imagery_pixels: int
    manual_tile_rows: int | None = None
    manual_tile_columns: int | None = None
    maximum_elevation_samples: int = MAX_ELEVATION_SAMPLES

    @property
    def crosses_utm_zones(self) -> bool:
        """Return whether processing must be divided by projected CRS."""

        return len(self.work_areas) > 1

    @property
    def terrain_tile_columns(self) -> int:
        """Return the provisional number of terrain objects from west to east."""

        if self.manual_tile_columns is not None:
            return self.manual_tile_columns * len(self.grids)
        return sum(math.ceil(grid.columns / DEFAULT_MAX_TILE_CELLS) for grid in self.grids)

    @property
    def terrain_tile_rows(self) -> int:
        """Return the provisional number of terrain objects from north to south."""

        if self.manual_tile_rows is not None:
            return self.manual_tile_rows
        return max(math.ceil(grid.rows / DEFAULT_MAX_TILE_CELLS) for grid in self.grids)

    @property
    def terrain_tile_count(self) -> int:
        """Return the provisional number of terrain objects."""

        return sum(len(self.tiles_for_grid(index)) for index in range(len(self.grids)))

    def tiles_for_grid(self, grid_index: int) -> tuple[GridTile, ...]:
        """Return automatic or explicitly configured tiles for one projected grid."""

        grid = self.grids[grid_index]
        if self.manual_tile_rows is None or self.manual_tile_columns is None:
            return tile_grid(grid)
        return tile_grid_manual(grid, self.manual_tile_rows, self.manual_tile_columns)

    @property
    def elevation_sample_count(self) -> int:
        """Return the exact cell count after projection and grid alignment."""

        return sum(grid.sample_count for grid in self.grids)

    @property
    def estimated_elevation_working_bytes(self) -> int:
        """Estimate elevation arrays, mask, provenance, and one Float32 scratch grid."""

        return self.elevation_sample_count * ELEVATION_WORKING_BYTES_PER_SAMPLE

    @property
    def estimated_imagery_decoded_bytes(self) -> int:
        """Estimate a four-byte decoded color buffer, excluding GPU copies."""

        return (
            0
            if self.imagery is None
            else self.imagery.pixel_count * IMAGERY_DECODED_BYTES_PER_PIXEL
        )

    @property
    def estimated_combined_bytes(self) -> int:
        """Return a lower-bound combined planning footprint."""

        return self.estimated_elevation_working_bytes + self.estimated_imagery_decoded_bytes

    @property
    def warnings(self) -> tuple[str, ...]:
        """Return actionable limitations discovered during offline planning."""

        warnings: list[str] = []
        if self.elevation_sample_count > self.maximum_elevation_samples:
            warnings.append(
                f"Full-detail elevation: {self.elevation_sample_count:,} cells across "
                f"{self.terrain_tile_count:,} objects; resolution is preserved"
            )
        if self.imagery is not None and self.imagery.pixel_count > self.maximum_imagery_pixels:
            warnings.append(
                f"Full-detail imagery: {self.imagery.gsd_metres:g} m/pixel, approximately "
                f"{self.estimated_imagery_decoded_bytes / 1024**3:.2f} GiB decoded in total; "
                "processed in separate texture tiles"
            )
        if self.crosses_utm_zones:
            warnings.append("ROI crosses UTM zones and will create sibling terrain groups")
            if self.manual_tile_rows is not None:
                warnings.append("Manual terrain rows and columns apply separately to each CRS")
        return tuple(warnings)


def create_import_plan(
    bounds: BBoxWGS84,
    product: str,
    elevation_resolution_metres: float | None,
    use_imagery: bool,
    imagery_gsd_metres: float | None,
    manual_tile_rows: int | None = None,
    manual_tile_columns: int | None = None,
    maximum_elevation_samples: int = MAX_ELEVATION_SAMPLES,
    maximum_imagery_pixels: int = MAX_IMAGERY_PIXELS,
    native_resolution_override: float | None = None,
    projected_bounds_override: tuple[ProjectedBounds, ...] | None = None,
    use_global_utm: bool = False,
    imagery_native_resolution_metres: float = 0.25,
    working_crs_epsg: int | None = None,
    work_areas_override: tuple[ProjectedWorkArea, ...] | None = None,
) -> ImportPlan:
    """Validate output choices and calculate bounded elevation and imagery demand."""

    if maximum_elevation_samples <= 0 or maximum_imagery_pixels <= 0:
        raise UserInputError("Resource limits must be positive")
    if native_resolution_override is None:
        raise UserInputError("Native elevation resolution must be provided by the data source")
    native_resolution = native_resolution_override
    if not math.isfinite(native_resolution) or native_resolution <= 0.0:
        raise UserInputError("Native elevation resolution must be positive")
    _validate_manual_tiles(manual_tile_rows, manual_tile_columns)
    projection_options = sum(
        (working_crs_epsg is not None, use_global_utm, work_areas_override is not None)
    )
    if projection_options > 1:
        raise UserInputError("Only one working-area strategy may be provided")
    work_areas = (
        work_areas_override
        if work_areas_override is not None
        else (
            (work_area_for_crs(bounds, working_crs_epsg),)
            if working_crs_epsg is not None
            else split_bbox_by_wgs84_utm_zone(bounds)
        )
    )
    if not work_areas:
        raise UserInputError("The working-area strategy returned no areas")
    if projected_bounds_override is not None and {
        projected.epsg for projected in projected_bounds_override
    } != {area.crs.epsg for area in work_areas}:
        raise UserInputError("Local raster CRS coverage does not match its WGS84 envelope")
    elevation_resolution, elevation, grids = _select_elevation_resolution(
        bounds,
        work_areas,
        elevation_resolution_metres,
        native_resolution,
        manual_tile_rows,
        manual_tile_columns,
        maximum_elevation_samples,
        projected_bounds_override,
    )
    imagery = (
        _estimate_imagery(
            bounds,
            imagery_gsd_metres,
            maximum_imagery_pixels,
            imagery_native_resolution_metres,
        )
        if use_imagery
        else None
    )
    return ImportPlan(
        bounds=bounds,
        work_areas=work_areas,
        product=product,
        elevation_resolution_metres=elevation_resolution,
        elevation=elevation,
        imagery=imagery,
        grids=grids,
        maximum_imagery_pixels=maximum_imagery_pixels,
        manual_tile_rows=manual_tile_rows,
        manual_tile_columns=manual_tile_columns,
        maximum_elevation_samples=maximum_elevation_samples,
    )


def _validate_manual_tiles(rows: int | None, columns: int | None) -> None:
    if (rows is None) != (columns is None):
        raise UserInputError("Manual terrain rows and columns must be provided together")
    if rows is None or columns is None:
        return
    if (
        isinstance(rows, bool)
        or isinstance(columns, bool)
        or not 1 <= rows <= 64
        or not 1 <= columns <= 64
    ):
        raise UserInputError("Manual terrain rows and columns must be between 1 and 64")


def _select_elevation_resolution(
    bounds: BBoxWGS84,
    work_areas: tuple[ProjectedWorkArea, ...],
    requested: float | None,
    native_resolution: float,
    manual_tile_rows: int | None,
    manual_tile_columns: int | None,
    maximum_samples: int,
    projected_bounds_override: tuple[ProjectedBounds, ...] | None,
) -> tuple[float, ROIEstimate, tuple[GridSpec, ...]]:
    available = tuple(
        sorted(
            {
                native_resolution,
                *(value for value in ELEVATION_RESOLUTIONS if value >= native_resolution),
            }
        )
    )
    candidates = available if requested is None else (requested,)
    if requested is not None and requested not in available:
        raise UserInputError("Unsupported elevation resolution")
    grids: tuple[GridSpec, ...] = ()
    tile_count = 0
    for resolution in candidates:
        estimate = estimate_bbox(bounds, resolution)
        if projected_bounds_override is None:
            grids = tuple(
                align_projected_grid(project_work_area_bounds(work_area), resolution)
                for work_area in work_areas
            )
        else:
            try:
                grids = tuple(
                    _exact_local_grid(projected, resolution)
                    for projected in sorted(
                        projected_bounds_override, key=lambda bounds: bounds.epsg
                    )
                )
            except RasterAlignmentError:
                continue
        tile_count = (
            len(grids) * manual_tile_rows * manual_tile_columns
            if manual_tile_rows is not None and manual_tile_columns is not None
            else sum(math.ceil(grid.rows / DEFAULT_MAX_TILE_CELLS)
                     * math.ceil(grid.columns / DEFAULT_MAX_TILE_CELLS) for grid in grids)
        )
        if (
            (requested is not None or sum(grid.sample_count for grid in grids) <= maximum_samples)
            and tile_count <= MAX_OUTPUT_TILES
            and _manual_layout_is_safe(grids, manual_tile_rows, manual_tile_columns)
        ):
            return resolution, estimate, grids
    if not grids:
        raise PlanningLimitExceeded("The output resolution does not align with the local raster.")
    if tile_count > MAX_OUTPUT_TILES:
        raise PlanningLimitExceeded(
            f"This output needs more than {MAX_OUTPUT_TILES:,} terrain objects. "
            "Process the area in separate jobs to preserve this resolution."
        )
    if requested is None and sum(grid.sample_count for grid in grids) > maximum_samples:
        raise PlanningLimitExceeded(
            "Auto cannot fit this output within its sample budget. "
            "Use Native for full-detail tiled output, or process a smaller area."
        )
    raise PlanningLimitExceeded(
        "The chosen object grid creates oversized terrain objects. "
        "Use Automatic Object Grid or increase its rows and columns."
    )


def _exact_local_grid(bounds: ProjectedBounds, resolution: float) -> GridSpec:
    """Build a source-anchored grid without expanding beyond local raster coverage."""

    columns = round((bounds.east - bounds.west) / resolution)
    rows = round((bounds.north - bounds.south) / resolution)
    return GridSpec(bounds, resolution, columns, rows)


def _manual_layout_is_safe(
    grids: tuple[GridSpec, ...], rows: int | None, columns: int | None
) -> bool:
    if rows is None or columns is None:
        return True
    try:
        for grid in grids:
            tile_grid_manual(grid, rows, columns)
    except RasterAlignmentError:
        return False
    return True


def _estimate_imagery(
    bounds: BBoxWGS84,
    requested_gsd: float | None,
    maximum_pixels: int,
    native_resolution: float,
) -> ImageryEstimate:
    if not math.isfinite(native_resolution) or native_resolution <= 0.0:
        raise UserInputError("Native imagery resolution must be positive")
    # Blender RNA floats round to Float32 before crossing the worker boundary.
    if requested_gsd is not None:
        for supported in (native_resolution, *IMAGERY_RESOLUTIONS):
            if math.isclose(requested_gsd, supported, rel_tol=1e-7, abs_tol=0.0):
                requested_gsd = supported
                break
    physical = estimate_bbox(bounds)
    candidates = (
        tuple(gsd for gsd in IMAGERY_RESOLUTIONS if gsd >= native_resolution)
        if requested_gsd is None
        else (requested_gsd,)
    )
    if (
        requested_gsd is not None
        and requested_gsd not in IMAGERY_RESOLUTIONS
        and requested_gsd != native_resolution
    ):
        raise UserInputError("Unsupported imagery resolution")
    if requested_gsd is not None and requested_gsd < native_resolution:
        raise UserInputError("Imagery resolution cannot be finer than the source data")
    for gsd in candidates:
        pixel_width = math.ceil(physical.width_metres / gsd)
        pixel_height = math.ceil(physical.height_metres / gsd)
        estimate = ImageryEstimate(
            gsd_metres=gsd,
            pixel_width=pixel_width,
            pixel_height=pixel_height,
            tile_columns=math.ceil(pixel_width / texture_tile_dimension(maximum_pixels)),
            tile_rows=math.ceil(pixel_height / texture_tile_dimension(maximum_pixels)),
        )
        if (requested_gsd is not None or estimate.pixel_count <= maximum_pixels) and (
            estimate.tile_count <= MAX_OUTPUT_TILES
        ):
            return estimate
    if estimate.tile_count > MAX_OUTPUT_TILES:
        raise PlanningLimitExceeded(
            f"This output needs more than {MAX_OUTPUT_TILES:,} texture tiles. "
            "Process the area in separate jobs to preserve this resolution."
        )
    raise PlanningLimitExceeded(
        "Imagery output exceeds the safe texture limit even at 100 m GSD"
        if requested_gsd is None
        else (
            f"Imagery output exceeds the safe texture limit: {estimate.pixel_count:,} pixels "
            f"at {requested_gsd:g} m/pixel (limit {maximum_pixels:,}). "
            "Use Auto, a coarser imagery resolution, or a smaller area"
        )
    )


def texture_tile_dimension(maximum_pixels: int) -> int:
    """Bound each decoded texture, independently of total ROI pixel count."""
    return min(PLANNING_WMS_TILE_DIMENSION, math.isqrt(maximum_pixels))
