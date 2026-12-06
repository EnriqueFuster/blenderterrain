"""Collapsible workflow panels for the BlenderTerrain extension."""

from __future__ import annotations

import json
import textwrap
from typing import ClassVar

import bpy

from ..catalog.loader import load_bundled_catalog
from ..providers.registry import (
    supports_imagery_discovery,
)
from .properties import has_roi_input
from .terrain_controls import (
    has_selected_terrain_objects,
    request_selected_settings_sync,
)


class BLENDERTERRAIN_PT_main(bpy.types.Panel):
    """Display acquisition as an independent sidebar panel."""

    bl_idname = "BLENDERTERRAIN_PT_main"
    bl_label = "1. Data Acquisition"
    bl_category = "Terrain"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 0

    def draw_header(self, context: bpy.types.Context) -> None:
        properties = context.scene.blender_terrain_roi
        self.layout.label(
            icon="WORLD_DATA" if properties.elevation_source == "ONLINE" else "FILE_FOLDER"
        )

    def draw(self, context: bpy.types.Context) -> None:
        _draw_data_section(self.layout, context)


class BLENDERTERRAIN_PT_creation(bpy.types.Panel):
    """Display terrain creation as an independent sidebar panel."""

    bl_idname = "BLENDERTERRAIN_PT_creation"
    bl_label = "2. Terrain Creation"
    bl_category = "Terrain"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 1
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}

    def draw_header(self, context: bpy.types.Context) -> None:
        self.layout.label(icon="MESH_GRID")

    def draw(self, context: bpy.types.Context) -> None:
        _draw_creation_section(self.layout, context)


class BLENDERTERRAIN_PT_imported(bpy.types.Panel):
    """Display imported terrain controls as an independent sidebar panel."""

    bl_idname = "BLENDERTERRAIN_PT_imported"
    bl_label = "3. Imported Terrain"
    bl_category = "Terrain"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 2
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}

    def draw_header(self, context: bpy.types.Context) -> None:
        self.layout.label(icon="MOD_DISPLACE")

    def draw(self, context: bpy.types.Context) -> None:
        _draw_imported_section(self.layout, context)


class BLENDERTERRAIN_PT_cache(bpy.types.Panel):
    """Display cache controls as an independent sidebar panel."""

    bl_idname = "BLENDERTERRAIN_PT_cache"
    bl_label = "4. Cache"
    bl_category = "Terrain"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 3
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}

    def draw_header(self, context: bpy.types.Context) -> None:
        self.layout.label(icon="DISK_DRIVE")

    def draw(self, context: bpy.types.Context) -> None:
        _draw_cache_section(self.layout, context)



def _draw_area_settings(layout: bpy.types.UILayout, context: bpy.types.Context) -> None:
    properties = context.scene.blender_terrain_roi
    inputs = layout.column()
    inputs.enabled = not properties.job_active
    inputs.prop(properties, "roi_input_mode")
    if properties.roi_input_mode == "NONE":
        inputs.label(text="Define an area of interest to begin", icon="INFO")
        return
    if properties.roi_input_mode == "CENTER_SIZE":
        row = inputs.row(align=True)
        row.prop(properties, "center_longitude")
        row.prop(properties, "center_latitude")
        row = inputs.row(align=True)
        row.prop(properties, "roi_width_metres")
        row.prop(properties, "roi_height_metres")
        inputs.operator("blender_terrain.update_bbox_from_center", icon="FILE_REFRESH")
        inputs.label(
            text=(
                f"BBox: {properties.west:.6f}, {properties.south:.6f}, "
                f"{properties.east:.6f}, {properties.north:.6f}"
            )
        )
    elif properties.roi_input_mode == "BOUNDING_BOX":
        row = inputs.row(align=True)
        row.prop(properties, "west")
        row.prop(properties, "east")
        row = inputs.row(align=True)
        row.prop(properties, "south")
        row.prop(properties, "north")
    elif properties.roi_input_mode == "FILE":
        inputs.prop(properties, "roi_file_path")
        if properties.roi_file_path.lower().endswith(".gpkg"):
            inputs.prop(properties, "gpkg_layer")
            if properties.gpkg_inspection_message:
                inputs.label(text=properties.gpkg_inspection_message, icon="INFO")
        else:
            inputs.label(text="GeoJSON, KML, SHP + PRJ, or GPKG", icon="INFO")
    else:
        inputs.operator("blender_terrain.open_roi_map", icon="URL")
        if properties.roi_geometry_json:
            inputs.label(
                text=(
                    f"Selected: {properties.west:.6f}, {properties.south:.6f}, "
                    f"{properties.east:.6f}, {properties.north:.6f}"
                ),
                icon="CHECKMARK",
            )
        else:
            inputs.label(text="The selector opens in your browser", icon="INFO")
    if properties.roi_input_mode != "FILE":
        row = inputs.row(align=True)
        row.operator("blender_terrain.copy_bbox", icon="COPYDOWN")
        row.operator("blender_terrain.paste_bbox", icon="PASTEDOWN")
    inputs.label(
        text="Area validated" if properties.is_valid else properties.validation_message,
        icon="CHECKMARK" if properties.is_valid else "INFO",
    )
    layout.separator()
    if properties.is_valid:
        summary = layout.row(align=True)
        summary.scale_y = 0.8
        summary.label(text=properties.crs_summary)
        summary.label(text=f"{properties.area_square_metres / 1_000_000:.2f} km²")
        summary.label(text=f"{properties.estimated_memory_mib:.1f} MiB+")


def _draw_data_section(layout: bpy.types.UILayout, context: bpy.types.Context) -> None:
    properties = context.scene.blender_terrain_roi
    settings = layout.column()
    settings.enabled = not properties.job_active
    settings.row().prop(properties, "elevation_source", expand=True)
    settings.separator()
    if properties.elevation_source == "LOCAL":
        _draw_local_settings(settings, properties)
    else:
        area = settings.box()
        area.label(text="Area of Interest", icon="WORLD_DATA")
        _draw_area_settings(area, context)
        settings.separator()
        _draw_online_settings(settings, properties)
    layout.separator()
    _draw_acquisition_controls(layout, properties)
    layout.separator()
    _draw_job_activity(layout, properties)


def _draw_online_settings(layout: bpy.types.UILayout, properties: object) -> None:
    parent = layout
    elevation = parent.box()
    elevation.label(text="Elevation", icon="MESH_GRID")
    layout = elevation
    products_loaded = properties.available_product_ids_json != "[]"
    if products_loaded:
        layout.prop(properties, "product")
    product = load_bundled_catalog().product(properties.product)
    if properties.product_availability_summary:
        availability_box = layout.box()
        availability_box.label(text=properties.product_availability_summary, icon="INFO")
        for product, status, file_count in _availability_entries(
            properties.product_availability_json
        ):
            if status == "AVAILABLE":
                text = f"{product}: available ({file_count} source file(s))"
                icon = "CHECKMARK"
            elif status == "NO_COVERAGE":
                text = f"{product}: no coverage"
                icon = "CANCEL"
            else:
                text = f"{product}: could not be checked"
                icon = "QUESTION"
            availability_box.label(text=text, icon=icon)
    _draw_elevation_output_settings(layout, properties)
    layout = parent.box()
    layout.label(text="Imagery", icon="IMAGE_DATA")
    layout.prop(properties, "imagery_product")
    imagery_product = (
        None
        if properties.imagery_product == "NONE"
        else load_bundled_catalog().product(properties.imagery_product)
    )
    settings = layout
    if imagery_product is not None and settings is not None:
        settings.prop(properties, "imagery_gsd", text="Resolution")
    if imagery_product is not None and settings is not None and supports_imagery_discovery(
        imagery_product.id
    ):
        dates = settings.row(align=True)
        dates.prop(properties, "imagery_start_date")
        dates.prop(properties, "imagery_end_date")
        settings.prop(properties, "imagery_max_cloud")
    unavailable = _unavailable_imagery_entries(properties.unavailable_imagery_json)
    if unavailable:
        alternatives = layout.box()
        alternatives.label(text="Unavailable Local Imagery", icon="INFO")
        for name, coverage, reason in unavailable:
            alternatives.label(
                text=f"{name} ({coverage} coverage): {reason}",
                icon="LOCKED",
            )
    _draw_terrain_layout(parent, properties)
    if properties.is_valid:
        details = parent.box()
        details.label(text="Selected Data", icon="INFO")
        row = details.row(align=True)
        row.scale_y = 0.8
        row.label(text=f"Elevation: {_elevation_product_label(properties.product)}")
        resolution_label = (
            f"{properties.selected_resolution:g} m (Auto)"
            if properties.elevation_resolution == "AUTO"
            else f"{properties.selected_resolution:g} m"
        )
        row.label(text=resolution_label)
        source_resolution = (
            load_bundled_catalog().product(properties.product).capabilities.native_resolution_m
        )
        details.label(
            text=f'Source: {source_resolution:g} m · Output: {properties.selected_resolution:g} m'
        )
        row = details.row(align=True)
        row.scale_y = 0.8
        row.label(text=f"Samples: {properties.sample_count:,}")
        row.label(text=f"Vertices: {properties.estimated_base_vertices:,}")
        row = details.row(align=True)
        row.scale_y = 0.8
        row.label(text=f"Objects: {properties.terrain_tile_count}")
        row.label(text=properties.terrain_tile_summary)
        row = details.row(align=True)
        row.scale_y = 0.8
        row.label(text=f"Imagery: {properties.imagery_summary}")
        if properties.imagery_product != "NONE":
            row.label(text=f"GPU {properties.estimated_texture_gpu_mib:.1f} MiB")
        marine_name = (
            "flat water level"
            if properties.bathymetry_mode == "NONE"
            else load_bundled_catalog().product(properties.bathymetry_mode).name
        )
        details.label(text=f"Marine: {marine_name}")
        for warning in properties.planning_warning.split(" | "):
            if warning:
                details.label(text=warning, icon="INFO")


def _draw_local_settings(layout: bpy.types.UILayout, properties: object) -> None:
    elevation = layout.box()
    elevation.label(text="Elevation Raster (Required)", icon="IMAGE_DATA")
    elevation.prop(properties, "local_elevation_path", text="File or Folder")
    if properties.local_elevation_summary:
        elevation.label(text=properties.local_elevation_summary, icon="CHECKMARK")
    elevation.prop(properties, "product", text="Elevation Model")
    _draw_elevation_output_settings(elevation, properties)
    imagery = layout.box()
    imagery.label(text="Local Imagery (Optional)", icon="IMAGE_RGB")
    imagery.prop(properties, "use_local_imagery")
    if properties.use_local_imagery:
        imagery.prop(properties, "local_imagery_path")
        imagery.label(text="PNG + PGW/WLD + PRJ", icon="INFO")
        if properties.local_imagery_summary:
            imagery.label(text=properties.local_imagery_summary, icon="CHECKMARK")
    else:
        imagery.label(text="Blender's default material will be used", icon="INFO")
    _draw_terrain_layout(layout, properties)


def _draw_elevation_output_settings(layout: bpy.types.UILayout, properties: object) -> None:
    layout.prop(properties, "elevation_resolution")
    if properties.elevation_source == "ONLINE":
        layout.prop(properties, "bathymetry_mode")


def _draw_terrain_layout(layout: bpy.types.UILayout, properties: object) -> None:
    layout = layout.box()
    layout.label(text='Terrain Layout', icon='MESH_GRID')
    layout.prop(properties, "tiling_mode", text='Object Grid')
    if properties.tiling_mode == "MANUAL":
        row = layout.row(align=True)
        row.prop(properties, "manual_tile_rows")
        row.prop(properties, "manual_tile_columns")


def _draw_acquisition_controls(layout: bpy.types.UILayout, properties: object) -> None:
    controls = layout.column()
    controls.enabled = not properties.job_active and has_roi_input(properties)
    discover = controls.row()
    discover.enabled = bpy.app.online_access or properties.elevation_source == "LOCAL"
    discover.operator(
        "blender_terrain.discover_sources",
        text=(
            "Refresh Local Sources"
            if properties.elevation_source == "LOCAL"
            else "Refresh Availability"
        ),
        icon="FILE_REFRESH",
    )
    prepare = controls.row()
    prepare.enabled = properties.discovery_ready and (
        bpy.app.online_access or properties.elevation_source == "LOCAL"
    )
    prepare.operator(
        "blender_terrain.download_data",
        text=(
            "Prepare Local Data"
            if properties.elevation_source == "LOCAL"
            else "Download and Prepare"
        ),
        icon="IMPORT",
    )
    if not bpy.app.online_access and properties.elevation_source == "ONLINE":
        layout.label(text="Online access is disabled in Preferences", icon="ERROR")


def _draw_job_activity(layout: bpy.types.UILayout, properties: object) -> None:
    activity = layout.box()
    activity.label(text="Activity", icon="TIME")
    if properties.job_state:
        activity.progress(
            factor=properties.job_progress,
            type="BAR",
            text=f"{_job_state_label(properties.job_state)}: {properties.job_progress:.0%}",
        )
    else:
        activity.label(text="No task has been started")
    failed = properties.job_state in {
        "NETWORK_ERROR", "INVALID_DATA", "PROVIDER_CHANGED", "NO_COVERAGE"
    }
    if failed and properties.job_message:
        error = activity.box()
        error.alert = True
        error.label(text=_job_state_label(properties.job_state), icon="ERROR")
        for line in textwrap.wrap(properties.job_message, width=65):
            error.label(text=line)
    for message, progress in _job_history(properties.job_event_history)[-5:]:
        row = activity.row()
        row.scale_y = 0.8
        prefix = "" if progress is None else f"{progress:.0%} · "
        row.label(text=f"{prefix}{message}", icon="DOT")
    summary = properties.delivery_summary or properties.discovery_summary
    if summary:
        if properties.delivery_summary and properties.imagery_size_mib:
            summary += f"; imagery {properties.imagery_size_mib:.1f} MiB"
        activity.label(text=summary, icon="FILE_TICK")
    if properties.delivery_metrics_summary:
        activity.label(text=properties.delivery_metrics_summary, icon="TIME")
    if properties.job_active:
        activity.operator("blender_terrain.cancel_discovery", icon="CANCEL")
    elif properties.last_job_path:
        activity.operator("blender_terrain.retry_job", icon="FILE_REFRESH")


def _draw_creation_section(layout: bpy.types.UILayout, context: bpy.types.Context) -> None:
    properties = context.scene.blender_terrain_roi
    if not properties.delivery_ready:
        layout.label(text="Download and process data first", icon="INFO")
        return
    controls = layout.column()
    controls.enabled = not properties.job_active
    controls.prop(properties, "full_resolution_mesh")
    if properties.full_resolution_mesh:
        controls.label(
            text=f"Up to {properties.sample_count:,} base elevation samples",
            icon="ERROR",
        )
        controls.label(text="May use substantial RAM and make Blender unresponsive", icon="ERROR")
    if properties.imagery_available:
        controls.prop(
            properties,
            "pack_imagery",
            text=f"Pack external imagery into .blend ({properties.imagery_size_mib:.1f} MiB)",
        )
    controls.prop(properties, "adjust_viewport_clip_end")
    controls.operator("blender_terrain.create_terrain", icon="MESH_GRID")
    controls.operator("blender_terrain.export_prepared_rasters", icon="EXPORT")


def _draw_cache_section(layout: bpy.types.UILayout, context: bpy.types.Context) -> None:
    properties = context.scene.blender_terrain_roi
    layout.label(text=properties.cache_inventory_summary, icon="DISK_DRIVE")
    layout.operator("blender_terrain.refresh_cache", icon="FILE_REFRESH")
    for name, files, bytes_, partials in _cache_entries(properties.cache_inventory_json):
        suffix = f", {partials} incomplete" if partials else ""
        layout.label(text=f"{name.title()}: {files} file(s), {_format_bytes(bytes_)}{suffix}")
    controls = layout.column()
    controls.enabled = not properties.job_active
    controls.prop(properties, "cache_cleanup_selection")
    controls.operator("blender_terrain.clear_cache", icon="TRASH")


def _draw_imported_section(layout: bpy.types.UILayout, context: bpy.types.Context) -> None:
    properties = context.scene.blender_terrain_roi
    controls = layout
    if not any(
        isinstance(collection.get("blender_terrain_import_id"), str)
        for collection in bpy.data.collections
    ):
        controls.label(text="No terrain has been created yet", icon="INFO")
        return
    controls.prop(properties, "active_import_id")
    controls.operator("blender_terrain.select_import_objects", icon="RESTRICT_SELECT_OFF")
    if properties.active_import_representation == "BAKED":
        controls.label(text="Baked terrain: displacement controls unavailable", icon="INFO")
        return
    editable = controls.column()
    editable.enabled = properties.active_import_representation == "DISPLACEMENT"
    editable.row().prop(properties, "import_settings_tab", expand=True)
    viewport_label = "Viewport Subdivision"
    render_label = "Render Subdivision"
    if properties.import_settings_tab == "WHOLE":
        editable.prop(properties, "terrain_vertical_scale")
        editable.prop(properties, "terrain_strength_multiplier")
        editable.prop(properties, "terrain_displacement_midlevel")
        editable.prop(properties, "terrain_subdivision_viewport", text=viewport_label)
        editable.prop(properties, "terrain_subdivision_render", text=render_label)
        editable.prop(properties, "terrain_smooth_angle")
        editable.operator("blender_terrain.apply_import_settings")
    else:
        has_selection = has_selected_terrain_objects(context, properties.active_import_id)
        request_selected_settings_sync()
        if has_selection:
            editable.label(
                text=f"Values from: {properties.selected_object_name}",
                icon="OBJECT_DATA",
            )
        else:
            editable.label(text="Select an object from this terrain", icon="INFO")
        selected = editable.column()
        selected.enabled = has_selection
        selected.prop(properties, "selected_strength_multiplier")
        selected.prop(properties, "selected_displacement_midlevel")
        selected.prop(properties, "selected_subdivision_viewport", text=viewport_label)
        selected.prop(properties, "selected_subdivision_render", text=render_label)
        selected.prop(properties, "selected_smooth_angle")
        row = selected.row(align=True)
        row.operator("blender_terrain.apply_selected_settings")
        row.operator("blender_terrain.restore_selected_settings")
    editable.separator()
    editable.operator("blender_terrain.bake_and_merge_terrain", icon="MODIFIER")


def _job_state_label(state: str) -> str:
    return {
        "VALIDATING": "Validating",
        "DISCOVERING": "Finding sources",
        "DOWNLOADING_ELEVATION": "Downloading elevation",
        "DOWNLOADING_IMAGERY": "Downloading imagery",
        "PROCESSING_ELEVATION": "Processing elevation",
    }.get(state, state.replace("_", " ").title())


def _elevation_product_label(product_id: str) -> str:
    try:
        product = load_bundled_catalog().product(product_id)
    except KeyError:
        return product_id
    return f"{product.name} {product.capabilities.kind.value.upper()}"


def _job_history(serialized: str) -> tuple[tuple[str, float | None], ...]:
    try:
        values = json.loads(serialized)
    except json.JSONDecodeError:
        return ()
    if not isinstance(values, list):
        return ()
    history: list[tuple[str, float | None]] = []
    for value in values:
        if isinstance(value, str):
            history.append((value, None))
        elif isinstance(value, dict) and isinstance(value.get("message"), str):
            progress = value.get("progress")
            history.append(
                (
                    value["message"],
                    float(progress) if isinstance(progress, (int, float)) else None,
                )
            )
    return tuple(history)


def _availability_entries(serialized: str) -> tuple[tuple[str, str, int], ...]:
    try:
        values = json.loads(serialized)
    except json.JSONDecodeError:
        return ()
    if not isinstance(values, list):
        return ()
    entries: list[tuple[str, str, int]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        product = value.get("product")
        status = value.get("status")
        file_count = value.get("file_count", 0)
        if isinstance(product, str) and isinstance(status, str) and isinstance(file_count, int):
            entries.append((product, status, file_count))
    return tuple(entries)


def _unavailable_imagery_entries(
    serialized: str,
) -> tuple[tuple[str, str, str], ...]:
    try:
        values = json.loads(serialized)
    except json.JSONDecodeError:
        return ()
    if not isinstance(values, list):
        return ()
    entries: list[tuple[str, str, str]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        fields = (value.get("name"), value.get("coverage"), value.get("reason"))
        if all(isinstance(field, str) for field in fields):
            entries.append((fields[0], fields[1], fields[2]))
    return tuple(entries)


def _cache_entries(serialized: str) -> tuple[tuple[str, int, int, int], ...]:
    try:
        values = json.loads(serialized)
    except json.JSONDecodeError:
        return ()
    if not isinstance(values, list):
        return ()
    entries: list[tuple[str, int, int, int]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        fields = (
            value.get("name"),
            value.get("files"),
            value.get("bytes"),
            value.get("partials"),
        )
        if isinstance(fields[0], str) and all(isinstance(field, int) for field in fields[1:]):
            entries.append((fields[0], fields[1], fields[2], fields[3]))
    return tuple(entries)


def _format_bytes(byte_count: int) -> str:
    value = float(byte_count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    raise AssertionError("Unreachable byte unit")
