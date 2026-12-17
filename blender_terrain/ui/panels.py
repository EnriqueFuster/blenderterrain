"""Collapsible workflow panels for the BlenderTerrain extension."""

from __future__ import annotations

import json
import textwrap
from typing import ClassVar

import bpy

from ..catalog.loader import load_bundled_catalog
from ..catalog.models import ProductRecord
from ..core.planning import ELEVATION_WORKING_BYTES_PER_SAMPLE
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
        self.layout.label(icon="VIEW_PERSPECTIVE")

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


class BLENDERTERRAIN_PT_downloaded_data(bpy.types.Panel):
    """Provide access to the downloaded datasets and intermediate files."""

    bl_idname = "BLENDERTERRAIN_PT_downloaded_data"
    bl_label = "4. Downloaded Data"
    bl_category = "Terrain"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_order = 3
    bl_options: ClassVar[set[str]] = {"DEFAULT_CLOSED"}

    def draw_header(self, context: bpy.types.Context) -> None:
        self.layout.label(icon="FILE_FOLDER")

    def draw(self, context: bpy.types.Context) -> None:
        _draw_downloaded_data_section(self.layout)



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
    if properties.is_valid and properties.output_plan_ready:
        summary = layout.row(align=True)
        summary.scale_y = 0.8
        summary.label(text=properties.crs_summary)
        summary.label(text=f"{properties.area_square_metres / 1_000_000:.2f} km²")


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
    elevation.label(text="Elevation", icon="SEQ_HISTOGRAM")
    layout = elevation
    products_loaded = properties.available_product_ids_json != "[]"
    if products_loaded:
        layout.prop(properties, "elevation_kind")
        layout.prop(properties, "elevation_choice")
    product = load_bundled_catalog().product(properties.product)
    if product.capabilities.requires_auth:
        from .provider_accounts import draw_provider_account_status

        draw_provider_account_status(layout, product.provider_id)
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
    layout.prop(properties, "imagery_kind")
    if properties.imagery_kind != "NONE":
        layout.prop(properties, "imagery_choice")
        if properties.imagery_product == "NONE":
            layout.label(text="Choose a source, or select No Imagery", icon="INFO")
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
    _draw_terrain_layout(parent, properties)
    if properties.output_budget_message:
        budget = parent.box()
        budget.label(text="Adjust output size", icon="INFO")
        for line in textwrap.wrap(properties.output_budget_message, width=65):
            budget.label(text=line)
    if properties.is_valid and properties.output_plan_ready:
        _draw_selected_data(parent, properties)


def _summary_value(layout: bpy.types.UILayout, label: str, value: str, width: int) -> None:
    row = layout.split(factor=0.4)
    labels = row.column(align=True)
    for line in textwrap.wrap(label, width=max(12, int(width * 0.4))):
        labels.label(text=line)
    values = row.column(align=True)
    for line in textwrap.wrap(value, width=max(16, int(width * 0.6))) or ["Not specified"]:
        values.label(text=line)


def _source_metadata(
    layout: bpy.types.UILayout, product: ProductRecord, width: int,
) -> None:
    for line in textwrap.wrap(product.name, width=width):
        layout.label(text=line)
    _summary_value(layout, "Provider", product.provider_id.replace("_", " ").upper(), width)
    if product.version:
        _summary_value(layout, "Edition", product.version, width)
    license_id = product.license.identifier
    if license_id.startswith(("https://", "http://")):
        row = layout.split(factor=0.4)
        row.column().label(text="License")
        row.column().operator("wm.url_open", text="View terms", icon="URL").url = license_id
    else:
        _summary_value(layout, "License", license_id, width)


def _draw_selected_data(layout: bpy.types.UILayout, properties: object) -> None:
    header = layout.row()
    header.alignment = "LEFT"
    header.prop(
        properties, "show_selected_data", text="Selected Data",
        icon="TRIA_DOWN" if properties.show_selected_data else "TRIA_RIGHT",
        emboss=False,
    )
    if not properties.show_selected_data:
        return
    details = layout.box()
    region = bpy.context.region
    ui_scale = bpy.context.preferences.system.ui_scale
    width = max(30, min(90, int((region.width - 55) / (7 * ui_scale)))) if region else 65
    catalog = load_bundled_catalog()
    _summary_value(details, "Output CRS", properties.crs_summary, width)

    product = catalog.product(properties.product)
    elevation = details.box()
    elevation.label(text=f"Elevation · {product.capabilities.kind.value.upper()}",
                    icon="SEQ_HISTOGRAM")
    _source_metadata(elevation, product, width)
    _summary_value(elevation, "Source spacing",
                   f"{product.capabilities.native_resolution_m:g} m", width)
    mode = "Auto" if properties.elevation_resolution == "AUTO" else (
        "Native" if properties.elevation_resolution == "NATIVE" else "Custom"
    )
    _summary_value(elevation, "Output spacing",
                   f"{properties.selected_resolution:g} m ({mode})", width)
    _summary_value(elevation, "Raster cells", f"{properties.sample_count:,}", width)
    _summary_value(elevation, "Terrain objects", f"{properties.terrain_tile_count:,}", width)
    _summary_value(elevation, "Full-grid vertices (est.)",
                   f"{properties.estimated_base_vertices:,}", width)
    for line in textwrap.wrap(properties.terrain_tile_summary, width=width):
        elevation.label(text=line)

    imagery = details.box()
    imagery.label(text="Imagery", icon="IMAGE_DATA")
    if properties.imagery_product == "NONE":
        imagery.label(text="No imagery selected")
    else:
        product = catalog.product(properties.imagery_product)
        _source_metadata(imagery, product, width)
        _summary_value(imagery, "Source pixel size",
                       f"{product.capabilities.native_resolution_m:g} m", width)
        mode = "Auto" if properties.imagery_gsd == "AUTO" else (
            "Native" if properties.imagery_gsd == "NATIVE" else "Custom"
        )
        _summary_value(imagery, "Output pixel size",
                       f"{properties.selected_imagery_gsd:g} m ({mode})", width)
        if properties.imagery_pixel_width and properties.imagery_pixel_height:
            _summary_value(imagery, "Image size (est.)", (
                f"{properties.imagery_pixel_width:,} x {properties.imagery_pixel_height:,} px"
            ), width)
            _summary_value(imagery, "Texture tiles (est.)",
                           f"{properties.imagery_tile_count:,}", width)
        else:
            imagery.label(text="Refresh availability to update image size")
        if properties.delivery_ready and properties.imagery_available:
            _summary_value(imagery, "Prepared files on disk", _format_bytes(
                round(properties.imagery_size_mib * 1024**2)
            ), width)

    marine = details.box()
    marine.label(text="Marine Elevation", icon="WORLD_DATA")
    if properties.bathymetry_mode == "NONE":
        marine.label(text="Flat water level · no bathymetry source")
    else:
        product = catalog.product(properties.bathymetry_mode)
        _source_metadata(marine, product, width)
        _summary_value(marine, "Source spacing (nominal)",
                       f"{product.capabilities.native_resolution_m:g} m", width)
        _summary_value(marine, "Output grid",
                       f"{properties.selected_resolution:g} m (resampled)", width)
        for line in textwrap.wrap("Finer output spacing does not add seabed detail.", width=width):
            marine.label(text=line)

    resources = details.box()
    resources.label(text="Memory Estimates", icon="MEMORY")
    _summary_value(resources, "Elevation raster buffers", _format_bytes(
        properties.sample_count * ELEVATION_WORKING_BYTES_PER_SAMPLE
    ), width)
    if properties.imagery_product != "NONE":
        _summary_value(resources, "Decoded textures (RGBA)", _format_bytes(
            round(properties.estimated_texture_gpu_mib * 1024**2)
        ), width)
    for note in (
        "Raster estimates exclude Blender meshes, modifiers, bathymetry and image copies.",
        "Decoded textures are the total across all tiles, not peak RAM or VRAM.",
    ):
        for line in textwrap.wrap(note, width=width):
            resources.label(text=line)
    for warning in properties.planning_warning.split(" | "):
        # Full-detail volume notices repeat the structured figures above.
        if warning and not warning.startswith(("Full-detail elevation:", "Full-detail imagery:")):
            resources.separator(factor=0.5)
            for line in textwrap.wrap(warning, width=width):
                resources.label(text=line)


def _draw_local_settings(layout: bpy.types.UILayout, properties: object) -> None:
    elevation = layout.box()
    elevation.label(text="Elevation Raster (Required)", icon="SEQ_HISTOGRAM")
    elevation.prop(properties, "local_elevation_path", text="File or Folder")
    if properties.local_elevation_summary:
        elevation.label(text=properties.local_elevation_summary, icon="CHECKMARK")
    imagery = layout.box()
    imagery.label(text="Local Imagery (Optional)", icon="IMAGE_RGB")
    imagery.prop(properties, "local_imagery_path", text="Georeferenced Image")
    if properties.local_imagery_summary:
        imagery.label(text=properties.local_imagery_summary, icon="CHECKMARK")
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
    prepare.operator_context = "INVOKE_DEFAULT"
    prepare.enabled = (
        properties.discovery_ready and properties.is_valid and properties.output_plan_ready
        and (bpy.app.online_access or properties.elevation_source == "LOCAL")
        and (properties.elevation_source == "LOCAL" or properties.imagery_kind == "NONE"
             or properties.imagery_product != "NONE")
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
        state_label = (
            "Sources found" if properties.job_state == "COMPLETE"
            and properties.discovery_ready and not properties.delivery_ready
            else _job_state_label(properties.job_state)
        )
        activity.progress(
            factor=properties.job_progress,
            type="BAR",
            text=f"{state_label}: {properties.job_progress:.0%}",
        )
    else:
        activity.label(text="No task has been started")
    failed = properties.job_state in {"NETWORK_ERROR", "INVALID_DATA", "PROVIDER_CHANGED"}
    if (failed or properties.job_state == "NO_COVERAGE") and properties.job_message:
        error = activity.box()
        error.alert = failed
        error.label(
            text=_job_state_label(properties.job_state), icon="ERROR" if failed else "INFO"
        )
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


def _draw_downloaded_data_section(layout: bpy.types.UILayout) -> None:
    layout.label(text="Downloaded rasters and intermediate files")
    layout.operator("blender_terrain.open_data_folder", icon="FILE_FOLDER")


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
        "NO_COVERAGE": "No data for the selected product",
    }.get(state, state.replace("_", " ").title())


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


def _format_bytes(byte_count: int) -> str:
    value = float(byte_count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    raise AssertionError("Unreachable byte unit")
