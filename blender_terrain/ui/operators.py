"""Blender operators that delegate ROI validation to the portable core."""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import bpy
from bpy.props import StringProperty

from ..catalog import DatasetKind, ProductRecord, discover_candidates, load_bundled_catalog
from ..core import (
    RESOURCE_PROFILES,
    BBoxWGS84,
    ImportPlan,
    RegionOfInterest,
    bbox_from_center_size,
    bounds_fully_covered,
    create_import_plan,
    export_prepared_rasters,
    format_bbox,
    inspect_local_elevation,
    inspect_local_imagery,
    parse_bbox,
    resolve_local_elevation_paths,
    subdivision_risk_message,
)
from ..core.planning import catalog_grid_options
from ..errors import BlenderTerrainError, PlanningLimitExceeded, UserInputError
from ..io.roi_files import read_roi_file
from ..io.roi_map_server import ROIMapSession
from ..providers.registry import projected_work_areas, supports_catalog_availability
from . import job_controller
from .properties import _imagery_kind, requested_elevation_resolution, requested_imagery_options
from .terrain_bake import bake_and_merge_terrain
from .terrain_builder import (
    collection_for_import,
    create_terrain_objects,
    pack_collection_images,
    terrain_import_exists,
)
from .terrain_controls import (
    apply_global_settings,
    apply_selected_settings,
    restore_selected_settings,
    select_import_objects,
    sync_selected_settings,
)

_active_map_session: ROIMapSession | None = None


class BLENDERTERRAIN_OT_open_data_folder(bpy.types.Operator):
    """Reveal downloaded sources and intermediate files without modifying them."""

    bl_idname = "blender_terrain.open_data_folder"
    bl_label = "Open Dataset Folder"
    bl_description = "Open the folder containing downloaded rasters and intermediate data"

    def execute(self, context: bpy.types.Context) -> set[str]:
        try:
            directory = job_controller.configured_cache_directory(context)
            return bpy.ops.wm.path_open(filepath=str(directory))
        except (BlenderTerrainError, OSError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class BLENDERTERRAIN_OT_retry_job(bpy.types.Operator):
    """Retry the last persisted request while reusing valid cached sources."""

    bl_idname = "blender_terrain.retry_job"
    bl_label = "Retry Last Job"

    def execute(self, context: bpy.types.Context) -> set[str]:
        try:
            job_controller.retry_last_job(context)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, "Previous job restarted in the background")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_open_roi_map(bpy.types.Operator):
    """Open the authenticated browser map and wait without blocking Blender."""

    bl_idname = "blender_terrain.open_roi_map"
    bl_label = "Open Map Selector"
    bl_description = "Open a browser map to draw the area and return it to Blender"

    _timer: object | None = None

    def execute(self, context: bpy.types.Context) -> set[str]:
        global _active_map_session
        properties = context.scene.blender_terrain_roi
        mode = {
            "MAP_RECTANGLE": "RECTANGLE",
            "MAP_POLYGON": "POLYGON",
        }.get(properties.roi_input_mode)
        if mode is None:
            self.report({"ERROR"}, "Choose a map drawing ROI mode first")
            return {"CANCELLED"}
        shutdown_map_selector()
        try:
            bounds = None
            if properties.west < properties.east and properties.south < properties.north:
                bounds = BBoxWGS84(
                    properties.west, properties.south, properties.east, properties.north
                )
            _active_map_session = ROIMapSession(mode, bounds)
            url = _active_map_session.start()
            if bpy.ops.wm.url_open(url=url) != {"FINISHED"}:
                raise RuntimeError("Blender could not launch the default browser")
        except (BlenderTerrainError, OSError, RuntimeError) as exc:
            shutdown_map_selector()
            self.report({"ERROR"}, f"Cannot open the ROI map: {exc}")
            return {"CANCELLED"}
        self._timer = context.window_manager.event_timer_add(0.25, window=context.window)
        context.window_manager.modal_handler_add(self)
        properties.validation_message = "Waiting for an area from the browser map"
        self.report({"INFO"}, "ROI map opened in the default browser")
        return {"RUNNING_MODAL"}

    def modal(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        session = _active_map_session
        if event.type == "ESC":
            self._finish(context)
            shutdown_map_selector()
            self.report({"INFO"}, "ROI map selection cancelled")
            return {"CANCELLED"}
        if event.type != "TIMER" or session is None or not session.finished.is_set():
            return {"PASS_THROUGH"}
        self._finish(context)
        if session.cancelled:
            shutdown_map_selector()
            self.report({"INFO"}, "ROI map selection cancelled")
            return {"CANCELLED"}
        if session.result is None:
            message = session.error or "The browser returned no ROI geometry"
            shutdown_map_selector()
            self.report({"ERROR"}, message)
            return {"CANCELLED"}
        properties = context.scene.blender_terrain_roi
        result = session.result
        shutdown_map_selector()
        properties.product_availability_json = "[]"
        properties.product_availability_summary = ""
        _store_bounds(properties, result.bounds)
        properties.roi_geometry_json = json.dumps(
            result.to_geojson_geometry(), separators=(",", ":")
        )
        try:
            validation = bpy.ops.blender_terrain.validate_roi()
        except RuntimeError as exc:
            # Blender raises after an operator reports ERROR. The map selection
            # itself is valid and must remain available for adjusting the request.
            self.report({"WARNING"}, properties.validation_message or str(exc))
            return {"FINISHED"}
        if validation != {"FINISHED"}:
            return {"CANCELLED"}
        self.report({"INFO"}, "ROI received and validated from the browser map")
        return {"FINISHED"}

    def cancel(self, context: bpy.types.Context) -> None:
        self._finish(context)
        shutdown_map_selector()

    def _finish(self, context: bpy.types.Context) -> None:
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


def shutdown_map_selector() -> None:
    """Close an active browser-map callback server during cancellation or unload."""

    global _active_map_session
    if _active_map_session is not None:
        _active_map_session.close()
        _active_map_session = None


class BLENDERTERRAIN_OT_validate_roi(bpy.types.Operator):
    """Validate manual WGS84 bounds and calculate an offline estimate."""

    bl_idname = "blender_terrain.validate_roi"
    bl_label = "Validate ROI"
    bl_description = "Validate the bounding box without downloading data"

    def execute(self, context: bpy.types.Context) -> set[str]:
        """Validate scene properties through the portable domain layer."""

        properties = context.scene.blender_terrain_roi
        previous_validation_message = properties.validation_message
        properties.output_plan_ready = False
        properties.output_budget_message = ""
        properties.suggested_elevation_resolution = 0.0
        try:
            local_inspection = None
            if properties.elevation_source == "LOCAL":
                raw_path = bpy.path.abspath(properties.local_elevation_path)
                local_inspection = inspect_local_elevation(resolve_local_elevation_paths(raw_path))
                bounds = local_inspection.bounds_wgs84
                _store_bounds(properties, bounds)
                properties.roi_geometry_json = json.dumps(
                    RegionOfInterest.from_bbox(bounds).to_geojson_geometry(),
                    separators=(",", ":"),
                )
                if properties.local_imagery_path.strip():
                    local_imagery = inspect_local_imagery(
                        Path(bpy.path.abspath(properties.local_imagery_path))
                    )
                    if any(
                        projected.epsg != local_imagery.bounds.epsg
                        or not bounds_fully_covered(projected, (local_imagery.bounds,))
                        for projected in local_inspection.projected_bounds
                    ):
                        raise UserInputError(
                            "Local imagery must use the elevation CRS and cover its full extent"
                        )
                    properties.local_imagery_summary = (
                        f"{local_imagery.width:,} x {local_imagery.height:,} px, "
                        f"{local_imagery.gsd_metres:g} m, "
                        f"EPSG:{local_imagery.bounds.epsg}"
                    )
            else:
                bounds = _bounds_from_properties(properties, store_derived=True)
            if properties.elevation_source == "ONLINE":
                _refresh_available_products(
                    properties, RegionOfInterest.from_geojson_geometry(
                        json.loads(properties.roi_geometry_json)
                    )
                )
            catalog_product = load_bundled_catalog().product(properties.product)
            if (
                properties.elevation_source == "ONLINE"
                and supports_catalog_availability(catalog_product.provider_id)
                and _product_availability_status(properties, properties.product) == "NO_COVERAGE"
            ):
                raise UserInputError(
                    "The availability check found no coverage for this product and ROI"
                )
            if local_inspection is not None:
                properties.local_native_resolution = local_inspection.native_resolution_metres
            plan = _output_plan(
                properties, bounds, requested_elevation_resolution(properties),
                requested_imagery_options(properties)[0] and local_inspection is None,
                requested_imagery_options(properties)[1], local_inspection,
            )
        except BlenderTerrainError as exc:
            properties.is_valid = False
            properties.validation_message = str(exc)
            properties.crs_summary = ""
            properties.area_square_metres = 0.0
            properties.sample_count = 0
            properties.selected_resolution = 0.0
            properties.imagery_summary = ""
            properties.imagery_pixel_width = 0
            properties.imagery_pixel_height = 0
            properties.imagery_tile_count = 0
            properties.selected_imagery_gsd = 0.0
            properties.terrain_tile_count = 0
            properties.terrain_tile_summary = ""
            properties.estimated_memory_mib = 0.0
            properties.estimated_base_vertices = 0
            properties.estimated_texture_gpu_mib = 0.0
            properties.planning_warning = ""
            properties.local_elevation_summary = ""
            properties.local_native_resolution = 0.0
            properties.local_imagery_summary = ""
            if isinstance(exc, PlanningLimitExceeded) and properties.elevation_source == "ONLINE":
                # Coverage discovery does not allocate the requested output grid.
                properties.is_valid = True
                properties.validation_message = "Area validated"
                properties.output_budget_message = str(exc)
                properties.suggested_elevation_resolution = exc.suggested_resolution or 0.0
                if properties.job_state == "INVALID_DATA":
                    properties.job_state = ""
                    properties.job_message = ""
                    properties.job_progress = 0.0
                self.report({"WARNING"}, str(exc))
                job_controller.schedule_source_check(context)
                return {"FINISHED"}
            properties.job_state = "INVALID_DATA"
            properties.job_message = str(exc)
            properties.job_progress = 0.0
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        properties.is_valid = True
        properties.output_plan_ready = True
        if (
            properties.job_state == "INVALID_DATA"
            and properties.job_message == previous_validation_message
        ):
            properties.job_state = ""
            properties.job_message = ""
            properties.job_progress = 0.0
        properties.validation_message = (
            "Local elevation rasters are valid"
            if local_inspection is not None
            else "ROI is valid for offline planning"
        )
        if local_inspection is not None:
            properties.local_native_resolution = local_inspection.native_resolution_metres
            properties.local_elevation_summary = (
                f"{len(local_inspection.paths)} TIFF file(s), "
                f"{local_inspection.native_resolution_metres:g} m, "
                + ", ".join(f"EPSG:{epsg}" for epsg in local_inspection.epsg_codes)
            )
        properties.crs_summary = ", ".join(f"EPSG:{area.crs.epsg}" for area in plan.work_areas)
        properties.area_square_metres = plan.elevation.area_square_metres
        properties.sample_count = plan.elevation_sample_count
        properties.selected_resolution = plan.elevation_resolution_metres
        properties.selected_imagery_gsd = 0.0 if plan.imagery is None else plan.imagery.gsd_metres
        properties.imagery_pixel_width = 0 if plan.imagery is None else plan.imagery.pixel_width
        properties.imagery_pixel_height = 0 if plan.imagery is None else plan.imagery.pixel_height
        properties.imagery_tile_count = 0 if plan.imagery is None else plan.imagery.tile_count
        properties.terrain_tile_count = plan.terrain_tile_count
        terrain_tiles = tuple(
            tile
            for grid_index in range(len(plan.grids))
            for tile in plan.tiles_for_grid(grid_index)
        )
        largest_tile = max(terrain_tiles, key=lambda tile: tile.sample_count)
        properties.terrain_tile_summary = (
            f"Largest object: {largest_tile.columns} x {largest_tile.rows} cells"
        )
        properties.estimated_memory_mib = plan.estimated_combined_bytes / (1024 * 1024)
        properties.estimated_base_vertices = sum(
            (tile.rows + 1) * (tile.columns + 1) for tile in terrain_tiles
        )
        properties.estimated_texture_gpu_mib = plan.estimated_imagery_decoded_bytes / (1024 * 1024)
        warnings = list(plan.warnings)
        if properties.resource_profile == "LARGE":
            warnings.append("Saved Large resource profile can exhaust system or GPU memory")
        properties.planning_warning = " | ".join(warnings)
        imagery_name = (
            ""
            if properties.imagery_product == "NONE"
            else load_bundled_catalog().product(properties.imagery_product).name
        )
        properties.imagery_summary = (
            "Imagery disabled"
            if plan.imagery is None
            else (
                f"{imagery_name} "
                f"{plan.imagery.gsd_metres:g} m: "
                f"{plan.imagery.pixel_width:,} x {plan.imagery.pixel_height:,} px, "
                f"{plan.imagery.tile_count} provisional tile(s)"
            )
        )
        self.report({"INFO"}, properties.validation_message)
        job_controller.schedule_source_check(context)
        return {"FINISHED"}


def _output_plan(
    properties: object, bounds: BBoxWGS84, elevation_resolution: float | None,
    use_imagery: bool, imagery_resolution: float | None, local_inspection: object | None = None,
) -> ImportPlan:
    """Build the output plan with provider grids and inspected local raster metadata."""
    catalog = load_bundled_catalog()
    product = catalog.product(properties.product)
    elevation_limit, imagery_limit = RESOURCE_PROFILES[properties.resource_profile]
    return create_import_plan(
        bounds=bounds, product=product.id, elevation_resolution_metres=elevation_resolution,
        use_imagery=use_imagery, imagery_gsd_metres=imagery_resolution,
        manual_tile_rows=(
            properties.manual_tile_rows if properties.tiling_mode == "MANUAL" else None
        ),
        manual_tile_columns=(
            properties.manual_tile_columns if properties.tiling_mode == "MANUAL" else None
        ),
        maximum_elevation_samples=elevation_limit, maximum_imagery_pixels=imagery_limit,
        **catalog_grid_options(
            product,
            None if local_inspection is None else local_inspection.native_resolution_metres,
            None if local_inspection is None else local_inspection.projected_bounds[0].epsg,
        ),
        projected_bounds_override=(
            None if local_inspection is None else local_inspection.projected_bounds
        ),
        work_areas_override=(
            None if local_inspection is not None else projected_work_areas(product, bounds)
        ),
        imagery_native_resolution_metres=(
            0.25 if properties.imagery_product == "NONE"
            else catalog.product(properties.imagery_product).capabilities.native_resolution_m
        ),
    )


def _refresh_available_products(properties: object, bounds: BBoxWGS84 | RegionOfInterest) -> None:
    """Restrict the online product selector to catalog candidates covering the ROI."""

    catalog = load_bundled_catalog()
    elevation_sets = tuple(
        discover_candidates(catalog, bounds, kind) for kind in (DatasetKind.DTM, DatasetKind.DSM)
    )
    elevation_candidates = tuple(
        candidate
        for candidates in elevation_sets for candidate in candidates.valid
    )
    valid_ids = {candidate.product.id for candidate in elevation_candidates}
    if not valid_ids:
        raise UserInputError("No implemented elevation product covers this ROI")
    imagery_candidates = discover_candidates(catalog, bounds, DatasetKind.IMAGERY)
    imagery_ids = {
        candidate.product.id
        for candidate in imagery_candidates.valid
    }
    unavailable_imagery = [
        {
            "name": candidate.product.name,
            "coverage": candidate.coverage.value,
            "reason": _imagery_unavailable_reason(candidate.product),
        }
        for candidate in imagery_candidates.unavailable
    ]
    current = properties.product
    current_imagery = properties.imagery_product
    product_manual = properties.product_is_manual or (
        not properties.products_initialized and properties.is_property_set("product")
    )
    imagery_manual = properties.imagery_is_manual or (
        not properties.products_initialized and properties.is_property_set("imagery_product")
    )
    ordered_ids = list(dict.fromkeys(item.product.id for item in elevation_candidates))
    typed_ids = [item.product.id for item in elevation_candidates
                 if item.product.capabilities.kind.value.upper() == properties.elevation_kind]
    if not product_manual and not typed_ids:
        raise UserInputError(f"No usable {properties.elevation_kind} source for this ROI")
    selected_product = current if product_manual else typed_ids[0]
    typed_imagery = [item for item in imagery_candidates.valid
                     if _imagery_kind(item.product.id) == properties.imagery_kind]
    selected_imagery = (
        current_imagery if imagery_manual else (
            "NONE"
            if not typed_imagery
            else typed_imagery[0].product.id
        )
    )
    properties.internal_update = True
    try:
        # Widen both dynamic enums before changing their value, then restrict them.
        # This avoids transient invalid-enum states when the ROI changes country.
        properties.available_product_ids_json = "[]"
        properties.available_imagery_product_ids_json = "[]"
        properties.invalid_product_id = (
            current if product_manual and current not in valid_ids else ""
        )
        properties.invalid_imagery_product_id = (
            current_imagery if imagery_manual and current_imagery not in imagery_ids | {"NONE"}
            else ""
        )
        properties.product = selected_product
        properties.imagery_product = selected_imagery
        properties.elevation_kind = (
            catalog.product(selected_product).capabilities.kind.value.upper()
        )
        if imagery_manual:
            properties.imagery_kind = _imagery_kind(selected_imagery)
        properties.product_is_manual = product_manual
        properties.imagery_is_manual = imagery_manual
        properties.products_initialized = True
        properties.candidate_coverage_json = json.dumps({
            candidate.product.id: {
                "coverage": candidate.spatial_relation,
                "scope_partial": candidate.search_scope_partial,
                "fraction": candidate.coverage_fraction,
            }
            for candidates in (*elevation_sets, imagery_candidates)
            for candidate in (*candidates.valid, *candidates.rejected)
            if candidate.valid or candidate.product.jurisdiction == "global"
        })
        region = (
            bounds if isinstance(bounds, RegionOfInterest) else RegionOfInterest.from_bbox(bounds)
        )
        properties.candidate_diagnostics_json = json.dumps({
            "roi_geometry": region.fingerprint,
            "products": {
                item.product.id: {
                    "relation": item.spatial_relation,
                    "reasons": [reason.value for reason in item.rejection_reasons],
                    "explanation": item.explanation,
                    "evidence": [{
                        "kind": observation.kind.value, "source": observation.source,
                        "version": observation.version, "date": observation.date,
                        "exhaustive": observation.exhaustive, "uncertain": observation.uncertain,
                    } for observation in item.evidence],
                }
                for candidates in (*elevation_sets, imagery_candidates)
                for item in (*candidates.valid, *candidates.rejected)
            },
        })
        properties.available_product_ids_json = json.dumps(ordered_ids)
        properties.available_imagery_product_ids_json = json.dumps(sorted(imagery_ids))
        properties.candidate_roi_geometry_json = properties.roi_geometry_json
        properties.unavailable_imagery_json = json.dumps(unavailable_imagery)
    finally:
        properties.internal_update = False
    invalid = [item for item in (properties.invalid_product_id,
                                 properties.invalid_imagery_product_id) if item]
    if invalid:
        raise UserInputError(
            f"Selected product(s) {', '.join(invalid)} are not eligible for this ROI. "
            "The selection was preserved; choose another source or verify its coverage"
        )


def _imagery_unavailable_reason(product: ProductRecord) -> str:
    if product.capabilities.requires_auth:
        return "Provider account required"
    if any("ECW" in limitation for limitation in product.coverage.limitations):
        return "ECW decoder unavailable"
    return "Provider integration unavailable"


class BLENDERTERRAIN_OT_check_product_availability(bpy.types.Operator):
    """Check every official elevation product for the current ROI."""

    bl_idname = "blender_terrain.check_product_availability"
    bl_label = "Check Product Availability"
    bl_description = "Check which elevation products cover the current ROI"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        if not properties.roi_geometry_json:
            try:
                validation = bpy.ops.blender_terrain.validate_roi()
            except RuntimeError as exc:
                self.report({"ERROR"}, str(exc).removeprefix("Error: "))
                return {"CANCELLED"}
            if validation != {"FINISHED"}:
                return {"CANCELLED"}
        try:
            job_controller.start_availability(context)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, "Product availability check started in the background")
        return {"FINISHED"}


def _product_availability_status(properties: object, product: str) -> str | None:
    try:
        entries = json.loads(properties.product_availability_json)
    except (AttributeError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if isinstance(entry, dict) and entry.get("product") == product:
            status = entry.get("status")
            return status if isinstance(status, str) else None
    return None


class BLENDERTERRAIN_OT_update_bbox_from_center(bpy.types.Operator):
    """Calculate WGS84 bounds from the current centre and metric dimensions."""

    bl_idname = "blender_terrain.update_bbox_from_center"
    bl_label = "Update Bounding Box"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            bounds = bbox_from_center_size(
                properties.center_longitude,
                properties.center_latitude,
                properties.roi_width_metres,
                properties.roi_height_metres,
            )
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        _store_bounds(properties, bounds)
        self.report({"INFO"}, "Bounding box updated from metric dimensions")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_copy_bbox(bpy.types.Operator):
    """Copy the current WGS84 bounds as four comma-separated coordinates."""

    bl_idname = "blender_terrain.copy_bbox"
    bl_label = "Copy BBox"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            bounds = _bounds_from_properties(properties)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        context.window_manager.clipboard = format_bbox(bounds)
        self.report({"INFO"}, "Bounding box copied")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_paste_bbox(bpy.types.Operator):
    """Replace the current WGS84 bounds from clipboard text."""

    bl_idname = "blender_terrain.paste_bbox"
    bl_label = "Paste BBox"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            bounds = parse_bbox(context.window_manager.clipboard)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        properties.roi_input_mode = "BOUNDING_BOX"
        _store_bounds(properties, bounds)
        self.report({"INFO"}, "Bounding box pasted")
        return {"FINISHED"}


def _bounds_from_properties(properties: object, *, store_derived: bool = False) -> BBoxWGS84:
    if properties.roi_input_mode == "NONE":
        raise UserInputError("Define an area of interest first")
    if properties.roi_input_mode == "FILE":
        path = Path(bpy.path.abspath(properties.roi_file_path))
        layer_name = (
            properties.gpkg_layer
            if path.suffix.lower() == ".gpkg" and properties.gpkg_layer != "__NONE__"
            else None
        )
        region = read_roi_file(path, layer_name)
        if store_derived:
            _store_bounds(properties, region.bounds)
            properties.roi_geometry_json = json.dumps(
                region.to_geojson_geometry(), separators=(",", ":")
            )
        return region.bounds
    if properties.roi_input_mode in {"MAP_RECTANGLE", "MAP_POLYGON"}:
        if not properties.roi_geometry_json:
            raise UserInputError("Open the map and select an area first")
        try:
            serialized = json.loads(properties.roi_geometry_json)
        except json.JSONDecodeError as exc:
            raise UserInputError("Stored map geometry is invalid; select the area again") from exc
        region = RegionOfInterest.from_geojson_geometry(serialized)
        return region.bounds
    if properties.roi_input_mode == "CENTER_SIZE":
        bounds = bbox_from_center_size(
            properties.center_longitude,
            properties.center_latitude,
            properties.roi_width_metres,
            properties.roi_height_metres,
        )
        if store_derived:
            _store_bounds(properties, bounds)
            properties.roi_geometry_json = json.dumps(
                RegionOfInterest.from_bbox(bounds).to_geojson_geometry(),
                separators=(",", ":"),
            )
        return bounds
    bounds = BBoxWGS84(properties.west, properties.south, properties.east, properties.north)
    if store_derived:
        properties.roi_geometry_json = json.dumps(
            RegionOfInterest.from_bbox(bounds).to_geojson_geometry(),
            separators=(",", ":"),
        )
    return bounds


def _store_bounds(properties: object, bounds: BBoxWGS84) -> None:
    properties.internal_update = True
    try:
        properties.west = bounds.west
        properties.south = bounds.south
        properties.east = bounds.east
        properties.north = bounds.north
    finally:
        properties.internal_update = False


class BLENDERTERRAIN_OT_discover_sources(bpy.types.Operator):
    """Launch source discovery without blocking Blender's interface."""

    bl_idname = "blender_terrain.discover_sources"
    bl_label = "Discover Sources"
    bl_description = (
        "Check product coverage, source availability and estimated size without "
        "downloading the complete datasets"
    )

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        if not properties.is_valid or (
            not properties.output_plan_ready and not properties.output_budget_message
        ):
            try:
                validation = bpy.ops.blender_terrain.validate_roi()
            except RuntimeError as exc:
                self.report({"ERROR"}, str(exc).removeprefix("Error: "))
                return {"CANCELLED"}
            if validation != {"FINISHED"}:
                self.report({"ERROR"}, "Correct the area or data settings before discovery")
                return {"CANCELLED"}
        try:
            job_controller.start_discovery(context)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report(
            {"INFO"},
            (
                "Source discovery started in the background"
                if properties.job_active
                else (
                    "Source windows estimated; coverage checked during download"
                    if not supports_catalog_availability(
                        load_bundled_catalog().product(properties.product).provider_id
                    )
                    else "Source discovery started in the background"
                )
            ),
        )
        return {"FINISHED"}


class BLENDERTERRAIN_OT_cancel_discovery(bpy.types.Operator):
    """Request cooperative cancellation of the active background job."""

    bl_idname = "blender_terrain.cancel_discovery"
    bl_label = "Cancel Job"

    def execute(self, context: bpy.types.Context) -> set[str]:
        try:
            job_controller.cancel_discovery()
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


class BLENDERTERRAIN_OT_download_data(bpy.types.Operator):
    """Download the confirmed elevation, imagery, and bathymetry sources."""

    bl_idname = "blender_terrain.download_data"
    bl_label = "Download Data"
    bl_description = "Download and validate the required elevation and imagery files"

    def execute(self, context: bpy.types.Context) -> set[str]:
        try:
            job_controller.start_delivery(context)
        except (BlenderTerrainError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, "Data download started in the background")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_create_terrain(bpy.types.Operator):
    """Create Blender terrain objects from the completed delivery result."""

    bl_idname = "blender_terrain.create_terrain"
    bl_label = "Create Terrain"
    bl_description = "Create one georeferenced mesh object per processed terrain tile"

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        """Warn before deliberately creating another copy of the same import."""

        import_id = context.scene.blender_terrain_roi.import_id
        if import_id and terrain_import_exists(import_id):
            return context.window_manager.invoke_confirm(
                self,
                event,
                title="Duplicate Terrain Import",
                message=(
                    "This terrain already exists in the scene. Create another independent copy?"
                ),
                confirm_text="Create Copy",
                icon="QUESTION",
            )
        return self.execute(context)

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        window_manager = context.window_manager

        def report_progress(progress: float, message: str) -> None:
            window_manager.progress_update(progress * 100.0)
            if context.workspace is not None:
                context.workspace.status_text_set(text=message)

        window_manager.progress_begin(0.0, 100.0)
        try:
            objects = create_terrain_objects(
                context,
                Path(properties.delivery_result_path),
                1.0,
                properties.pack_imagery,
                properties.full_resolution_mesh,
                report_progress,
            )
        except (BlenderTerrainError, OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        finally:
            window_manager.progress_end()
            if context.workspace is not None:
                context.workspace.status_text_set(text=None)
        properties.terrain_created = True
        properties.show_imported_section = True
        properties.active_import_id = properties.import_id
        properties.imagery_packed = properties.pack_imagery and properties.imagery_available
        clip_summary = ""
        if properties.adjust_viewport_clip_end:
            viewport_count, clip_end = _adjust_viewport_clip_end(context, objects)
            if viewport_count:
                clip_summary = f"; Clip End at least {clip_end:g} m"
        self.report({"INFO"}, f"Created {len(objects)} terrain object(s){clip_summary}")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_export_prepared_rasters(bpy.types.Operator):
    """Export prepared terrain arrays as georeferenced GeoTIFF files."""

    bl_idname = "blender_terrain.export_prepared_rasters"
    bl_label = "Export Prepared Rasters"
    bl_description = "Export prepared elevation, marine masks, and imagery as GeoTIFF"

    directory: StringProperty(name="Export Directory", subtype="DIR_PATH")

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        properties = context.scene.blender_terrain_roi
        if not properties.delivery_ready or not properties.delivery_result_path:
            self.report({"ERROR"}, "Download and process data before exporting rasters")
            return {"CANCELLED"}
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        destination = Path(bpy.path.abspath(self.directory))
        window_manager = context.window_manager

        def report_progress(progress: float, message: str) -> None:
            window_manager.progress_update(progress * 100.0)
            if context.workspace is not None:
                context.workspace.status_text_set(text=f"{progress:.0%} - {message}")

        window_manager.progress_begin(0.0, 100.0)
        try:
            exported = export_prepared_rasters(
                Path(properties.delivery_result_path), destination, report_progress
            )
        except (BlenderTerrainError, OSError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        finally:
            window_manager.progress_end()
            if context.workspace is not None:
                context.workspace.status_text_set(text=None)
        self.report(
            {"INFO"},
            f"Exported {len(exported.paths) - 1} GeoTIFF file(s) to {exported.directory}",
        )
        return {"FINISHED"}


def _adjust_viewport_clip_end(
    context: bpy.types.Context, objects: tuple[bpy.types.Object, ...]
) -> tuple[int, float]:
    """Set every open 3D viewport to a large fixed clipping distance."""

    if not objects:
        return 0, 0.0
    target = 1.0e12
    updated = 0
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type == "VIEW_3D":
                    space.clip_end = target
                    updated += 1
    return updated, target


class BLENDERTERRAIN_OT_select_import_objects(bpy.types.Operator):
    """Select all mesh objects belonging to the active terrain import."""

    bl_idname = "blender_terrain.select_import_objects"
    bl_label = "Select Terrain Objects"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            count = select_import_objects(context, properties.active_import_id)
            sync_selected_settings(context, properties, force=True)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Selected {count} terrain object(s)")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_bake_and_merge_terrain(bpy.types.Operator):
    """Bake the active terrain import into one object with materials and UVs."""

    bl_idname = "blender_terrain.bake_and_merge_terrain"
    bl_label = "Bake and Merge Terrain"
    bl_options: ClassVar[set[str]] = {"REGISTER", "UNDO"}
    bl_description = (
        "Apply the evaluated terrain modifiers and merge all tiles into one object; "
        "the editable source tiles are removed after a successful bake"
    )

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        return context.window_manager.invoke_confirm(
            self,
            event,
            title="Bake and Merge Terrain",
            message=(
                "Create one non-editable mesh from the current terrain? "
                "The editable tiles will be removed after a successful bake."
            ),
            confirm_text="Bake and Merge",
            icon="WARNING",
        )

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            result = bake_and_merge_terrain(context, properties.active_import_id)
        except (BlenderTerrainError, RuntimeError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        properties.active_import_representation = "BAKED"
        self.report({"INFO"}, f"Created {result.name}; editable terrain tiles were removed")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_apply_import_settings(bpy.types.Operator):
    """Apply shared displacement settings to the complete active import."""

    bl_idname = "blender_terrain.apply_import_settings"
    bl_label = "Apply to Entire Terrain"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            count = apply_global_settings(properties)
            sync_selected_settings(context, properties, force=True)
        except (BlenderTerrainError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        risk = subdivision_risk_message(
            properties.terrain_subdivision_viewport,
            properties.terrain_subdivision_render,
        )
        self.report(
            {"WARNING"} if risk else {"INFO"},
            risk or f"Updated {count} terrain object(s)",
        )
        return {"FINISHED"}


class BLENDERTERRAIN_OT_apply_selected_settings(bpy.types.Operator):
    """Apply local displacement overrides to selected terrain objects."""

    bl_idname = "blender_terrain.apply_selected_settings"
    bl_label = "Apply to Selected Objects"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            count, seams = apply_selected_settings(context, properties)
            sync_selected_settings(context, properties, force=True)
        except (BlenderTerrainError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        risk = subdivision_risk_message(
            properties.selected_subdivision_viewport,
            properties.selected_subdivision_render,
        )
        if seams or risk:
            warnings = []
            if seams:
                warnings.append(f"{seams} shared edge(s) may be discontinuous")
            if risk:
                warnings.append(risk)
            self.report(
                {"WARNING"},
                f"Updated {count} object(s); " + "; ".join(warnings),
            )
        else:
            self.report({"INFO"}, f"Updated {count} terrain object(s)")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_restore_selected_settings(bpy.types.Operator):
    """Restore selected terrain objects to their import-wide settings."""

    bl_idname = "blender_terrain.restore_selected_settings"
    bl_label = "Restore Selected to Global"

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        try:
            count = restore_selected_settings(context, properties)
            sync_selected_settings(context, properties, force=True)
        except BlenderTerrainError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.report({"INFO"}, f"Restored {count} terrain object(s)")
        return {"FINISHED"}


class BLENDERTERRAIN_OT_pack_imagery(bpy.types.Operator):
    """Pack external images used by the current terrain into the blend file."""

    bl_idname = "blender_terrain.pack_imagery"
    bl_label = "Pack Terrain Images"
    bl_description = "Store copies of this terrain's external images inside the blend file"

    def invoke(self, context: bpy.types.Context, event: bpy.types.Event) -> set[str]:
        size = context.scene.blender_terrain_roi.imagery_size_mib
        return context.window_manager.invoke_confirm(
            self,
            event,
            title="Pack Terrain Images",
            message=(
                f"Embed approximately {size:.1f} MiB in the blend file? "
                "The external cache files will be kept."
            ),
            confirm_text="Pack Images",
            icon="PACKAGE",
        )

    def execute(self, context: bpy.types.Context) -> set[str]:
        properties = context.scene.blender_terrain_roi
        collection = collection_for_import(properties.import_id)
        if collection is None:
            self.report({"ERROR"}, "The current terrain import is not present in the scene")
            return {"CANCELLED"}
        try:
            images = pack_collection_images(collection)
        except RuntimeError as exc:
            self.report({"ERROR"}, f"Cannot pack terrain images: {exc}")
            return {"CANCELLED"}
        if not images:
            self.report({"WARNING"}, "This terrain has no external images to pack")
            return {"CANCELLED"}
        properties.imagery_packed = True
        self.report({"INFO"}, f"Packed {len(images)} terrain image(s) into the blend file")
        return {"FINISHED"}
