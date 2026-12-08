"""Scene properties used to enter and validate a rectangular ROI."""

from __future__ import annotations

import json
from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty

from ..catalog.loader import load_bundled_catalog
from ..catalog.models import DatasetKind, ProductRecord, SemanticConfidence
from ..errors import BlenderTerrainError

_IMPORT_ITEMS_CACHE: list[tuple[str, str, str]] = []
_GPKG_LAYER_ITEMS_CACHE: list[tuple[str, str, str]] = []
_PRODUCT_ITEMS_CACHE: list[tuple[str, str, str, int, int]] = []
_IMAGERY_ITEMS_CACHE: list[tuple[str, str, str, int, int]] = []
_BATHYMETRY_ITEMS_CACHE: list[tuple[str, str, str, int, int]] = []
_ELEVATION_CHOICE_CACHE: list[tuple[str, str, str, int, int]] = []
_IMAGERY_CHOICE_CACHE: list[tuple[str, str, str, int, int]] = []
_CHOOSE_SOURCE = ("__CHOOSE_SOURCE__", "Choose a source", "", 0, 20_000)
_SOURCE_ENUM_TEXT: dict[str, str] = {}


def _retain_enum_text(items: list[tuple[str, str, str, int, int]]) -> list:
    # Blender retains raw string pointers from dynamic enum callbacks, including
    # across nested getter calls. Keep the bounded catalog labels alive even when
    # rebuilding a list for a different selection or scene.
    for index, (identifier, label, description, icon, number) in enumerate(items):
        items[index] = (
            _SOURCE_ENUM_TEXT.setdefault(identifier, identifier),
            _SOURCE_ENUM_TEXT.setdefault(label, label),
            _SOURCE_ENUM_TEXT.setdefault(description, description), icon, number,
        )
    return items


def _source_is_visible(properties: object, product: ProductRecord, invalid_id: str) -> bool:
    if product.jurisdiction == "global":
        return True
    return (
        product.id != invalid_id
        and bool(properties.roi_geometry_json)
        and properties.candidate_roi_geometry_json == properties.roi_geometry_json
    )


def _imagery_kind(product_id: str) -> str:
    if product_id == "NONE":
        return "NONE"
    product = load_bundled_catalog().product(product_id)
    return (
        "AERIAL" if product.capabilities.semantics is SemanticConfidence.ORTHOPHOTO else "SATELLITE"
    )


def _elevation_choices(properties: object, context: bpy.types.Context) -> list:
    catalog = load_bundled_catalog()
    _ELEVATION_CHOICE_CACHE[:] = [
        item for item in _product_items(properties, context)
        if catalog.product(item[0]).capabilities.kind.value.upper() == properties.elevation_kind
        and _source_is_visible(properties, catalog.product(item[0]), properties.invalid_product_id)
    ]
    try:
        order = json.loads(properties.available_product_ids_json)
    except (ValueError, TypeError):
        order = []
    priority = {product_id: index for index, product_id in enumerate(order)}
    _ELEVATION_CHOICE_CACHE.sort(key=lambda item: priority.get(item[0], len(priority)))
    if not any(item[0] == properties.product for item in _ELEVATION_CHOICE_CACHE):
        _ELEVATION_CHOICE_CACHE.append(_CHOOSE_SOURCE)
    return _retain_enum_text(_ELEVATION_CHOICE_CACHE)


def _imagery_choices(properties: object, context: bpy.types.Context) -> list:
    items = _imagery_product_items(properties, context)
    catalog = load_bundled_catalog()
    _IMAGERY_CHOICE_CACHE[:] = []
    for item in items:
        if item[0] == "NONE":
            if properties.imagery_product == "NONE":
                _IMAGERY_CHOICE_CACHE.append(("NONE", "Choose a source", item[2], 0, item[4]))
        elif not _source_is_visible(
            properties, catalog.product(item[0]), properties.invalid_imagery_product_id
        ):
            continue
        elif _imagery_kind(item[0]) == properties.imagery_kind:
            _IMAGERY_CHOICE_CACHE.append(item)
        elif (
            properties.imagery_kind == "AERIAL"
            and catalog.product(item[0]).jurisdiction == "global"
        ):
            _IMAGERY_CHOICE_CACHE.append((
                item[0], f"Global alternative · Satellite: {item[1]}", item[2], 0, item[4]
            ))
    if not any(item[0] == properties.imagery_product for item in _IMAGERY_CHOICE_CACHE):
        _IMAGERY_CHOICE_CACHE.append(_CHOOSE_SOURCE)
    return _retain_enum_text(_IMAGERY_CHOICE_CACHE)


def _elevation_choice_get(properties: object) -> int:
    return next(
        (item[4] for item in _elevation_choices(properties, None)
         if item[0] == properties.product), _CHOOSE_SOURCE[4]
    )


def _elevation_choice_set(properties: object, value: int) -> None:
    if value == _CHOOSE_SOURCE[4]:
        return
    product_id = next(
        (item[0] for item in _elevation_choices(properties, None) if item[4] == value), None
    )
    if product_id is not None:
        properties.product = product_id


def _imagery_choice_get(properties: object) -> int:
    return next(
        (item[4] for item in _imagery_choices(properties, None)
         if item[0] == properties.imagery_product), _CHOOSE_SOURCE[4]
    )


def _imagery_choice_set(properties: object, value: int) -> None:
    if value == _CHOOSE_SOURCE[4]:
        return
    product_id = next(
        (item[0] for item in _imagery_choices(properties, None) if item[4] == value), None
    )
    if product_id is not None:
        properties.imagery_product = product_id


def _elevation_kind_changed(properties: object, context: bpy.types.Context) -> None:
    if properties.internal_update:
        return
    choices = [item for item in _elevation_choices(properties, context)
               if item[0] != _CHOOSE_SOURCE[0]]
    if choices:
        properties.product = choices[0][0]
        properties.product_is_manual = False
    _invalidate_validation(properties, context)


def _imagery_kind_changed(properties: object, context: bpy.types.Context) -> None:
    if properties.internal_update:
        return
    choices = [item for item in _imagery_choices(properties, context)
               if item[0] not in {"NONE", _CHOOSE_SOURCE[0]}
               and _imagery_kind(item[0]) == properties.imagery_kind]
    properties.internal_update = True
    try:
        properties.imagery_product = choices[0][0] if choices else "NONE"
        properties.imagery_is_manual = properties.imagery_kind == "NONE"
    finally:
        properties.internal_update = False
    _invalidate_validation(properties, context)


def _coverage_label(properties: object, product_id: str, label: str, invalid: str) -> str:
    assessment = None
    try:
        cached = json.loads(properties.candidate_coverage_json)
        assessment = cached.get(product_id) if isinstance(cached, dict) else None
        state = assessment.get("coverage") if isinstance(assessment, dict) else assessment
    except (ValueError, TypeError):
        state = None
    if product_id == invalid and state != "unavailable":
        return f"{label} · not eligible for this ROI"
    suffix = {"complete": "Complete coverage", "partial": "Partial coverage",
              "unavailable": "No coverage"}.get(state)
    if isinstance(assessment, dict):
        fraction = assessment.get("fraction")
        if state == "partial" and isinstance(fraction, (int, float)):
            suffix = f"Partial coverage (~{fraction:.0%})"
    return label if suffix is None else f"{label} · {suffix}"


def _product_items(
    properties: object, context: bpy.types.Context
) -> list[tuple[str, str, str, int, int]]:
    try:
        available = set(json.loads(properties.available_product_ids_json))
    except (json.JSONDecodeError, TypeError):
        available = set()
    products = (
        (index, product)
        for index, product in enumerate(
            item
            for item in load_bundled_catalog().products
            if item.selectable
            and item.capabilities.kind in {DatasetKind.DTM, DatasetKind.DSM}
        )
        if product.selectable
        and (
            not available or product.id in available or product.id == properties.invalid_product_id
            or product.jurisdiction == "global"
        )
    )
    _PRODUCT_ITEMS_CACHE[:] = [
        (
            product.id,
            _coverage_label(properties, product.id,
                            f"{product.capabilities.kind.value.upper()} ({product.name})",
                            properties.invalid_product_id),
            _product_description(product),
            0,
            index,
        )
        for index, product in products
    ]
    return _retain_enum_text(_PRODUCT_ITEMS_CACHE)


def _imagery_product_items(
    properties: object, context: bpy.types.Context
) -> list[tuple[str, str, str, int, int]]:
    try:
        available = set(json.loads(properties.available_imagery_product_ids_json))
    except (json.JSONDecodeError, TypeError):
        available = set()
    items = tuple(
        (product.id, _coverage_label(properties, product.id, product.name,
                                    properties.invalid_imagery_product_id),
         _product_description(product), 0, index)
        for index, product in enumerate(
            product
            for product in load_bundled_catalog().products
            if product.selectable
            and product.capabilities.kind is DatasetKind.IMAGERY
        )
    )
    _IMAGERY_ITEMS_CACHE[:] = [item for item in items if (
        not available or item[0] in available or item[0] == properties.invalid_imagery_product_id
        or load_bundled_catalog().product(item[0]).jurisdiction == "global"
    )]
    _IMAGERY_ITEMS_CACHE.append(
        ("NONE", "No Imagery", "Create terrain without imagery", 0, 10_000)
    )
    return _retain_enum_text(_IMAGERY_ITEMS_CACHE)


def _bathymetry_product_items(
    properties: object, context: bpy.types.Context
) -> list[tuple[str, str, str, int, int]]:
    _BATHYMETRY_ITEMS_CACHE[:] = [
        (product.id, product.name, _product_description(product), 0, index)
        for index, product in enumerate(
            product
            for product in load_bundled_catalog().products
            if product.selectable
            and product.capabilities.kind is DatasetKind.BATHYMETRY
        )
    ]
    _BATHYMETRY_ITEMS_CACHE.append(
        ("NONE", "Flat Water Level", "Do not download bathymetry", 0, 10_000)
    )
    return _BATHYMETRY_ITEMS_CACHE


def _product_description(product: ProductRecord) -> str:
    capabilities = product.capabilities
    authority = "authoritative" if capabilities.authoritative else "non-authoritative"
    return (
        f"{capabilities.native_resolution_m:g} m; {authority}; "
        f"{product.jurisdiction}; {product.license.identifier}"
    )


def _terrain_import_items(
    properties: object, context: bpy.types.Context
) -> list[tuple[str, str, str]]:
    from .terrain_controls import import_items

    _IMPORT_ITEMS_CACHE[:] = import_items()
    return _IMPORT_ITEMS_CACHE


def _active_import_changed(properties: object, context: bpy.types.Context) -> None:
    from .terrain_controls import load_import_settings, sync_selected_settings

    load_import_settings(properties)
    sync_selected_settings(context, properties, force=True)


def _import_settings_tab_changed(properties: object, context: bpy.types.Context) -> None:
    if properties.import_settings_tab != "SELECTED":
        return
    from .terrain_controls import sync_selected_settings

    sync_selected_settings(context, properties, force=True)


def has_roi_input(properties: object) -> bool:
    """Avoid background checks until the user supplies an area or local rasters."""
    if properties.elevation_source == "LOCAL":
        return bool(properties.local_elevation_path.strip())
    mode = properties.roi_input_mode
    if mode == "NONE":
        return False
    if mode == "FILE":
        return bool(properties.roi_file_path.strip())
    if mode in {"MAP_RECTANGLE", "MAP_POLYGON"}:
        return bool(properties.roi_geometry_json)
    if mode == "CENTER_SIZE":
        return (
            properties.is_property_set("center_longitude")
            and properties.is_property_set("center_latitude")
        )
    return properties.west < properties.east and properties.south < properties.north


def requested_imagery_options(properties: object) -> tuple[bool, float | None]:
    from ..core.planning import resolve_imagery_options

    return resolve_imagery_options(
        properties.imagery_product, properties.imagery_gsd,
        local=properties.elevation_source == "LOCAL",
        use_local=bool(properties.local_imagery_path.strip()),
    )


def _invalidate_validation(properties: object, context: bpy.types.Context) -> None:
    """Mark estimates stale while preserving the current ROI definition."""

    if properties.internal_update:
        return
    if (
        properties.job_state == "INVALID_DATA"
        and properties.job_message == properties.validation_message
    ):
        properties.job_state = ""
        properties.job_message = ""
        properties.job_progress = 0.0
    properties.is_valid = False
    properties.output_plan_ready = False
    properties.output_budget_message = ""
    properties.suggested_elevation_resolution = 0.0
    properties.validation_message = (
        "Checking area and selected sources…" if has_roi_input(properties)
        else "Define an area of interest to begin"
    )
    from .job_controller import schedule_source_check

    schedule_source_check(context)
    properties.discovery_summary = ""
    properties.discovery_ready = False
    properties.delivery_ready = False
    properties.show_creation_section = False
    properties.delivery_summary = ""
    properties.delivery_result_path = ""
    properties.terrain_created = False
    properties.import_id = ""
    properties.imagery_packed = False
    properties.imagery_available = False
    properties.imagery_size_mib = 0.0
    properties.local_elevation_summary = ""
    properties.local_native_resolution = 0.0
    properties.local_imagery_summary = ""
    properties.selected_imagery_gsd = 0.0
    properties.imagery_pixel_width = 0
    properties.imagery_pixel_height = 0
    properties.imagery_tile_count = 0
    properties.unavailable_imagery_json = "[]"


def _data_source_changed(properties: object, context: bpy.types.Context) -> None:
    """Reset validation when switching between online and local workflows."""

    _invalidate_validation(properties, context)
    properties.available_product_ids_json = "[]"
    properties.available_imagery_product_ids_json = "[]"


def requested_elevation_resolution(properties: object) -> float | None:
    """Resolve Auto, Native and explicit spacing consistently at UI job boundaries."""
    if properties.elevation_resolution == 'AUTO':
        return None
    if properties.elevation_resolution == 'NATIVE':
        if properties.elevation_source == 'LOCAL':
            return properties.local_native_resolution or None
        return load_bundled_catalog().product(properties.product).capabilities.native_resolution_m
    return float(properties.elevation_resolution)


def _product_changed(properties: object, context: bpy.types.Context) -> None:
    """Reset incompatible output options when the native product changes."""

    if not properties.internal_update:
        properties.product_is_manual = True
        properties.invalid_product_id = ""
        properties.internal_update = True
        try:
            properties.elevation_kind = load_bundled_catalog().product(
                properties.product
            ).capabilities.kind.value.upper()
        finally:
            properties.internal_update = False
    try:
        native_resolution = load_bundled_catalog().product(
            properties.product
        ).capabilities.native_resolution_m
    except KeyError:
        native_resolution = 0.0
    if (
        properties.elevation_resolution not in {"AUTO", "NATIVE"}
        and float(properties.elevation_resolution) < native_resolution
    ):
        properties.elevation_resolution = "AUTO"
    _invalidate_validation(properties, context)


def _imagery_product_changed(properties: object, context: bpy.types.Context) -> None:
    if not properties.internal_update:
        properties.imagery_is_manual = True
        properties.invalid_imagery_product_id = ""
        properties.internal_update = True
        try:
            properties.imagery_kind = _imagery_kind(properties.imagery_product)
        finally:
            properties.internal_update = False
    _invalidate_validation(properties, context)


def _roi_definition_changed(properties: object, context: bpy.types.Context) -> None:
    """Invalidate planning and discard geometry superseded by an ROI input change."""

    _invalidate_validation(properties, context)
    if not properties.internal_update:
        properties.roi_geometry_json = ""
        properties.available_product_ids_json = "[]"
        properties.product_availability_json = "[]"
        properties.product_availability_summary = ""


def _roi_file_changed(properties: object, context: bpy.types.Context) -> None:
    """Refresh lightweight GeoPackage layer metadata after choosing a file."""

    _invalidate_validation(properties, context)
    properties.roi_geometry_json = ""
    properties.product_availability_json = "[]"
    properties.product_availability_summary = ""
    properties.gpkg_layers_json = "[]"
    properties.gpkg_inspection_message = ""
    if Path(properties.roi_file_path).suffix.lower() != ".gpkg":
        return
    from ..io.geopackage import list_geopackage_polygon_layers

    try:
        path = Path(bpy.path.abspath(properties.roi_file_path))
        layers = list_geopackage_polygon_layers(path)
    except (BlenderTerrainError, OSError, ValueError) as error:
        properties.gpkg_inspection_message = str(error)
        return
    properties.gpkg_layers_json = json.dumps(
        [[layer.name, layer.geometry_type, layer.srs_id] for layer in layers]
    )
    properties.gpkg_inspection_message = (
        f"Found {len(layers)} polygon layer(s)"
        if layers
        else "GeoPackage contains no Polygon or MultiPolygon layers"
    )
    if layers:
        properties.gpkg_layer = layers[0].name


def _gpkg_layer_items(properties: object, context: bpy.types.Context) -> list[tuple[str, str, str]]:
    try:
        layers = json.loads(properties.gpkg_layers_json)
    except (json.JSONDecodeError, TypeError):
        layers = []
    _GPKG_LAYER_ITEMS_CACHE[:] = [
        (str(name), str(name), f"{geometry_type}, SRS {srs_id}")
        for name, geometry_type, srs_id in layers
    ]
    if not _GPKG_LAYER_ITEMS_CACHE:
        _GPKG_LAYER_ITEMS_CACHE.append(("__NONE__", "No polygon layers", ""))
    return _GPKG_LAYER_ITEMS_CACHE


class BLENDERTERRAIN_ROIProperties(bpy.types.PropertyGroup):
    """Store manual WGS84 bounds and their latest validation result."""

    # Presentation enums delegate to the existing persisted product IDs. Old scenes,
    # scripts and jobs keep using their original product properties unchanged.
    elevation_kind: EnumProperty(
        name="Type", items=(("DTM", "Bare Earth · DTM", ""),
                            ("DSM", "Surface · DSM", "")),
        default="DTM", update=_elevation_kind_changed,
    )
    elevation_choice: EnumProperty(
        name="Source / Product", items=_elevation_choices,
        get=_elevation_choice_get, set=_elevation_choice_set,
    )
    imagery_kind: EnumProperty(
        name="Type", items=(("AERIAL", "Aerial Orthophoto", ""),
                            ("SATELLITE", "Satellite", ""), ("NONE", "No Imagery", "")),
        default="AERIAL", update=_imagery_kind_changed,
    )
    imagery_choice: EnumProperty(
        name="Source / Product", items=_imagery_choices,
        get=_imagery_choice_get, set=_imagery_choice_set,
    )

    elevation_source: EnumProperty(
        name="Data Source",
        items=(
            (
                "ONLINE",
                "Download Official Data",
                "Define an area and download compatible products available for the ROI",
            ),
            (
                "LOCAL",
                "Use Local Rasters",
                "Prepare compatible raster files already stored on this computer",
            ),
        ),
        default="ONLINE",
        update=_data_source_changed,
    )
    local_elevation_path: StringProperty(
        name="Raster or Folder",
        description="Compatible elevation .tif/.tiff file or folder containing source tiles",
        subtype="FILE_PATH",
        update=_invalidate_validation,
    )
    use_local_imagery: BoolProperty(
        name="Use Local Imagery",
        description="Legacy saved setting; the image path now controls local imagery",
        default=False,
        options={"HIDDEN"},
    )
    local_imagery_path: StringProperty(
        name="Image",
        description=(
            "GeoTIFF, or PNG/JPEG/TIFF/BMP/WebP with world and PRJ sidecars; "
            "clear the path to create terrain without imagery"
        ),
        subtype="FILE_PATH",
        update=_invalidate_validation,
    )

    data_settings_tab: EnumProperty(
        name="Data Settings",
        items=(
            ("ELEVATION", "Elevation", "Configure terrain elevation data"),
            ("IMAGERY", "Imagery", "Configure optional imagery"),
        ),
        default="ELEVATION",
    )

    roi_input_mode: EnumProperty(
        name="ROI Input",
        items=(
            ("BOUNDING_BOX", "Bounding Box", "Enter WGS84 rectangle coordinates"),
            ("CENTER_SIZE", "Center + Size", "Enter a WGS84 centre and metric dimensions"),
            ("FILE", "Polygon File", "Load Polygon or MultiPolygon geometry from a GIS file"),
            ("MAP_RECTANGLE", "Draw Rectangle on Map", "Draw a rectangle in the browser map"),
            ("MAP_POLYGON", "Draw Polygon on Map", "Draw a polygon in the browser map"),
            ("NONE", "Select an Area…", "Choose how to define your area of interest"),
        ),
        default="NONE",
        update=_roi_definition_changed,
    )
    west: FloatProperty(
        name="West",
        default=0.0,
        min=-180.0,
        max=180.0,
        precision=6,
        update=_roi_definition_changed,
    )
    south: FloatProperty(
        name="South",
        default=0.0,
        min=-90.0,
        max=90.0,
        precision=6,
        update=_roi_definition_changed,
    )
    east: FloatProperty(
        name="East",
        default=0.0,
        min=-180.0,
        max=180.0,
        precision=6,
        update=_roi_definition_changed,
    )
    north: FloatProperty(
        name="North",
        default=0.0,
        min=-90.0,
        max=90.0,
        precision=6,
        update=_roi_definition_changed,
    )
    center_longitude: FloatProperty(
        name="Longitude",
        default=0.0,
        min=-180.0,
        max=180.0,
        precision=6,
        update=_roi_definition_changed,
    )
    center_latitude: FloatProperty(
        name="Latitude",
        default=0.0,
        min=-90.0,
        max=90.0,
        precision=6,
        update=_roi_definition_changed,
    )
    roi_width_metres: FloatProperty(
        name="Width (m)",
        default=2_000.0,
        min=1.0,
        max=1_000_000.0,
        update=_roi_definition_changed,
    )
    roi_height_metres: FloatProperty(
        name="Height (m)",
        default=2_000.0,
        min=1.0,
        max=1_000_000.0,
        update=_roi_definition_changed,
    )
    roi_file_path: StringProperty(
        name="ROI File",
        description="GeoJSON, KML, Shapefile (.shp with .prj), or GeoPackage polygon file",
        subtype="FILE_PATH",
        update=_roi_file_changed,
    )
    gpkg_layers_json: StringProperty(default="[]", options={"HIDDEN"})
    gpkg_inspection_message: StringProperty(default="", options={"HIDDEN"})
    gpkg_layer: EnumProperty(
        name="Polygon Layer",
        items=_gpkg_layer_items,
        update=_roi_definition_changed,
    )
    roi_geometry_json: StringProperty(default="", options={"HIDDEN"})
    internal_update: BoolProperty(default=False, options={"HIDDEN"})
    available_product_ids_json: StringProperty(default="[]", options={"HIDDEN"})
    products_initialized: BoolProperty(default=False, options={"HIDDEN"})
    product_is_manual: BoolProperty(default=False, options={"HIDDEN"})
    imagery_is_manual: BoolProperty(default=False, options={"HIDDEN"})
    invalid_product_id: StringProperty(default="", options={"HIDDEN"})
    invalid_imagery_product_id: StringProperty(default="", options={"HIDDEN"})
    candidate_coverage_json: StringProperty(default="{}", options={"HIDDEN"})
    candidate_diagnostics_json: StringProperty(default="{}", options={"HIDDEN"})
    candidate_roi_geometry_json: StringProperty(default="", options={"HIDDEN"})
    available_imagery_product_ids_json: StringProperty(default="[]", options={"HIDDEN"})
    unavailable_imagery_json: StringProperty(default="[]", options={"HIDDEN"})
    product: EnumProperty(
        name="Elevation Product",
        items=_product_items,
        update=_product_changed,
    )
    elevation_resolution: EnumProperty(
        name="Elevation Resolution",
        description=(
            "Output pixel spacing in metres; smaller values preserve more detail but "
            "increase download, processing, memory and mesh cost"
        ),
        items=(
            (
                "AUTO",
                "Auto — Fit Area Size",
                "Choose the finest source-compatible resolution within the processing budget",
            ),
            (
                "NATIVE", "Native — Source Resolution",
                "Preserve source spacing; reject oversized jobs",
            ),
            *tuple(
                (
                    str(value),
                    f"{value} m",
                    f"Resample elevation to one value every {value} metres",
                )
                for value in (0.5, 1, 2, 5, 10, 20, 25, 50, 100, 200)
            ),
        ),
        default="NATIVE",
        update=_invalidate_validation,
    )
    resource_profile: EnumProperty(
        name="Resource Profile",
        description=(
            "Safety budget used to limit raster pixels, decoded textures and terrain "
            "geometry before work starts"
        ),
        items=(
            ("CONSERVATIVE", "Conservative", "Lower memory and geometry limits"),
            ("BALANCED", "Balanced", "Recommended safety limits for most workstations"),
            ("LARGE", "Large (may freeze Blender)", "Higher limits may exhaust RAM or GPU memory"),
        ),
        default="BALANCED",
        options={"HIDDEN"},
        update=_invalidate_validation,
    )
    tiling_mode: EnumProperty(
        name="Terrain Object Grid",
        description=(
            "Choose how the ROI is divided into Blender objects; elevation and imagery "
            "remain aligned on the same tile boundaries"
        ),
        items=(
            (
                "AUTOMATIC",
                "Automatic",
                "Choose object dimensions that keep individual meshes manageable",
            ),
            (
                "MANUAL",
                "Manual Grid",
                "Set the number of terrain object rows and columns per projected CRS",
            ),
        ),
        default="AUTOMATIC",
        update=_invalidate_validation,
    )
    manual_tile_rows: IntProperty(
        name="Rows", default=1, min=1, max=64, update=_invalidate_validation
    )
    manual_tile_columns: IntProperty(
        name="Columns", default=1, min=1, max=64, update=_invalidate_validation
    )
    imagery_product: EnumProperty(
        name="Imagery Product",
        description="Choose an imagery product covering the ROI or disable imagery",
        items=_imagery_product_items,
        default=0,
        update=_imagery_product_changed,
    )
    imagery_start_date: StringProperty(
        name="Start Date",
        description="First acquisition date (YYYY-MM-DD); leave both dates empty for the last year",
        default="",
        update=_invalidate_validation,
    )
    imagery_end_date: StringProperty(
        name="End Date",
        description="Last acquisition date (YYYY-MM-DD); leave both dates empty for the last year",
        default="",
        update=_invalidate_validation,
    )
    imagery_max_cloud: IntProperty(
        name="Maximum Cloud Cover",
        description="Maximum scene cloud cover reported by the imagery provider",
        default=20,
        min=0,
        max=100,
        subtype="PERCENTAGE",
        update=_invalidate_validation,
    )
    bathymetry_mode: EnumProperty(
        name="Marine Elevation",
        description="Choose how submerged terrain is represented",
        items=_bathymetry_product_items,
        update=_invalidate_validation,
    )
    show_acquisition_section: BoolProperty(default=True, options={"HIDDEN"})
    show_creation_section: BoolProperty(default=False, options={"HIDDEN"})
    show_imported_section: BoolProperty(default=False, options={"HIDDEN"})
    show_cache_section: BoolProperty(default=False, options={"HIDDEN"})
    imagery_gsd: EnumProperty(
        name="Imagery GSD",
        items=(
            ("AUTO", "Auto — Fit Area Size", "Choose the finest safe GSD"),
            (
                "NATIVE", "Native — Source Resolution",
                "Preserve the selected product's native pixel spacing",
            ),
            *tuple(
                (str(value), f"{value} m", "Texture ground sample distance")
                for value in (0.1, 0.25, 0.5, 1, 2, 5, 10)
            ),
        ),
        default="NATIVE",
        update=_invalidate_validation,
    )

    is_valid: BoolProperty(default=False, options={"HIDDEN"})
    output_plan_ready: BoolProperty(default=False, options={"HIDDEN"})
    output_budget_message: StringProperty(default="", options={"HIDDEN"})
    suggested_elevation_resolution: FloatProperty(default=0.0, options={"HIDDEN"})
    show_elevation_settings: BoolProperty(default=False, options={"HIDDEN"})
    show_imagery_settings: BoolProperty(default=False, options={"HIDDEN"})
    show_selected_data: BoolProperty(name="Selected Data", default=False)
    validation_message: StringProperty(
        default="Define an area of interest to begin", options={"HIDDEN"}
    )
    crs_summary: StringProperty(default="", options={"HIDDEN"})
    area_square_metres: FloatProperty(default=0.0, options={"HIDDEN"})
    sample_count: IntProperty(default=0, min=0, options={"HIDDEN"})
    selected_resolution: FloatProperty(default=0.0, options={"HIDDEN"})
    selected_imagery_gsd: FloatProperty(default=0.0, options={"HIDDEN"})
    imagery_summary: StringProperty(default="", options={"HIDDEN"})
    imagery_pixel_width: IntProperty(default=0, min=0, options={"HIDDEN"})
    imagery_pixel_height: IntProperty(default=0, min=0, options={"HIDDEN"})
    imagery_tile_count: IntProperty(default=0, min=0, options={"HIDDEN"})
    local_elevation_summary: StringProperty(default="", options={"HIDDEN"})
    local_native_resolution: FloatProperty(default=0.0, min=0.0, options={"HIDDEN"})
    local_imagery_summary: StringProperty(default="", options={"HIDDEN"})
    product_availability_json: StringProperty(default="[]", options={"HIDDEN"})
    product_availability_summary: StringProperty(default="", options={"HIDDEN"})
    terrain_tile_count: IntProperty(default=0, min=0, options={"HIDDEN"})
    terrain_tile_summary: StringProperty(default="", options={"HIDDEN"})
    estimated_memory_mib: FloatProperty(default=0.0, min=0.0, options={"HIDDEN"})
    estimated_base_vertices: IntProperty(default=0, min=0, options={"HIDDEN"})
    estimated_texture_gpu_mib: FloatProperty(default=0.0, min=0.0, options={"HIDDEN"})
    planning_warning: StringProperty(default="", options={"HIDDEN"})
    job_active: BoolProperty(default=False, options={"HIDDEN"})
    active_job_mode: StringProperty(default="", options={"HIDDEN"})
    job_state: StringProperty(default="", options={"HIDDEN"})
    job_progress: FloatProperty(default=0.0, min=0.0, max=1.0, subtype="FACTOR", options={"HIDDEN"})
    job_message: StringProperty(default="", options={"HIDDEN"})
    job_event_history: StringProperty(default="[]", options={"HIDDEN"})
    last_job_path: StringProperty(default="", options={"HIDDEN"})
    last_job_mode: StringProperty(default="", options={"HIDDEN"})
    discovered_file_count: IntProperty(default=0, min=0, options={"HIDDEN"})
    estimated_download_mb: FloatProperty(default=0.0, min=0.0, options={"HIDDEN"})
    discovery_summary: StringProperty(default="", options={"HIDDEN"})
    discovery_ready: BoolProperty(default=False, options={"HIDDEN"})
    delivery_ready: BoolProperty(default=False, options={"HIDDEN"})
    delivery_summary: StringProperty(default="", options={"HIDDEN"})
    delivery_metrics_summary: StringProperty(default="", options={"HIDDEN"})
    delivery_result_path: StringProperty(default="", options={"HIDDEN"})
    terrain_created: BoolProperty(default=False, options={"HIDDEN"})
    import_id: StringProperty(default="", options={"HIDDEN"})
    pack_imagery: BoolProperty(
        name="Pack Imagery into .blend",
        description="Embed terrain images in the blend file when creating the terrain",
        default=False,
    )
    full_resolution_mesh: BoolProperty(
        name="Full-Resolution Base Mesh",
        description=(
            "Create one base vertex per elevation sample; this can use substantially more "
            "memory than the progressive mesh"
        ),
        default=False,
    )
    adjust_viewport_clip_end: BoolProperty(
        name="Adjust Viewport Clip End",
        description=("Set each 3D viewport Clip End to 10^12 metres after terrain creation"),
        default=True,
    )
    imagery_packed: BoolProperty(default=False, options={"HIDDEN"})
    imagery_available: BoolProperty(default=False, options={"HIDDEN"})
    imagery_size_mib: FloatProperty(default=0.0, min=0.0, options={"HIDDEN"})
    active_import_id: EnumProperty(
        name="Terrain Import",
        items=_terrain_import_items,
        update=_active_import_changed,
    )
    active_import_representation: StringProperty(default="", options={"HIDDEN"})
    active_import_full_resolution_mesh: BoolProperty(default=False, options={"HIDDEN"})
    import_settings_tab: EnumProperty(
        name="Terrain Settings",
        items=(
            ("WHOLE", "Whole Import", "Edit every object in the terrain import"),
            ("SELECTED", "Selected Objects", "Edit only selected terrain objects"),
        ),
        default="WHOLE",
        update=_import_settings_tab_changed,
    )
    terrain_vertical_scale: FloatProperty(name="Vertical Scale", default=1.0, min=0.001, max=100.0)
    terrain_strength_multiplier: FloatProperty(
        name="Strength Multiplier", default=1.0, min=0.0, max=10.0
    )
    terrain_displacement_midlevel: FloatProperty(
        name="Midlevel",
        description="Texture value treated as zero displacement; 0 preserves source elevations",
        default=0.0,
        min=0.0,
        max=1.0,
    )
    terrain_subdivision_viewport: IntProperty(
        name="Viewport Subdivision",
        description="Subdivision shown in the viewport; cost grows fourfold per level",
        default=0,
        min=0,
        max=11,
    )
    terrain_subdivision_render: IntProperty(
        name="Render Subdivision",
        description="Subdivision used for rendering; high levels may exhaust memory",
        default=0,
        min=0,
        max=11,
    )
    terrain_displacement_enabled: BoolProperty(name="Enable Displacement", default=True)
    terrain_smooth_angle: FloatProperty(
        name="Smooth Angle",
        description="Edges sharper than this angle remain sharp",
        default=0.0,
        min=0.0,
        max=3.1415926536,
        subtype="ANGLE",
    )
    selected_strength_multiplier: FloatProperty(
        name="Strength Multiplier", default=1.0, min=0.0, max=10.0
    )
    selected_displacement_midlevel: FloatProperty(
        name="Midlevel",
        description="Midlevel for the selected terrain objects",
        default=0.0,
        min=0.0,
        max=1.0,
    )
    selected_object_name: StringProperty(default="", options={"HIDDEN"})
    selected_objects_signature: StringProperty(default="", options={"HIDDEN"})
    selected_subdivision_viewport: IntProperty(
        name="Selected Viewport",
        description="Viewport subdivision for selected terrain objects",
        default=0,
        min=0,
        max=11,
    )
    selected_subdivision_render: IntProperty(
        name="Selected Render",
        description="Render subdivision for selected terrain objects",
        default=0,
        min=0,
        max=11,
    )
    selected_smooth_angle: FloatProperty(
        name="Smooth Angle",
        description="Edges sharper than this angle remain sharp",
        default=0.0,
        min=0.0,
        max=3.1415926536,
        subtype="ANGLE",
    )
