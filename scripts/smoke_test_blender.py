"""Register and unregister the source extension in factory-startup Blender."""

from __future__ import annotations

import importlib
import json
import math
import struct
import sys
import zlib
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import bpy
import numpy as np


def check_workflow_regressions(extension, controller):
    properties = bpy.context.scene.blender_terrain_roi
    properties.imagery_product = "NONE"
    properties.imagery_gsd = "NATIVE"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    job = controller._job_from_properties(str(uuid4()), str(uuid4()), properties)
    assert not job.use_imagery and job.imagery_gsd_metres is None
    assert properties.selected_imagery_gsd == 0
    properties.import_id = str(uuid4())
    confirmed = controller._acquisition_job_from_properties(properties, str(uuid4()))
    assert all(layer.kind.value != "imagery" for layer in confirmed.plan.request.layers)
    assert confirmed.plan.request.layers[0].target_resolution_m == job.elevation_resolution_metres
    for profile in ("CONSERVATIVE", "BALANCED", "LARGE"):
        properties.resource_profile = profile
        job = controller._job_from_properties(str(uuid4()), str(uuid4()), properties)
        assert (job.maximum_elevation_samples, job.maximum_imagery_pixels) == (
            extension.blender_terrain.core.RESOURCE_PROFILES[profile]
        )
    properties.resource_profile = "BALANCED"
    properties.imagery_product = "PNOA_MA"
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        result = directory / "result.json"
        process = SimpleNamespace(poll=lambda: None)
        properties.last_job_path = str(directory / "job.json")
        with patch.object(controller, "_apply_new_events", return_value=False), \
             patch.object(controller, "_redraw_extension_ui"):
            for content in ('{"state":', '[]', '{"state":[]}', None):
                result.unlink(missing_ok=True)
                if content is not None:
                    result.write_text(content)
                properties.job_active = True
                controller._active_job = controller._ActiveJob(
                    process, directory, bpy.context.scene.name, "DISCOVERY"
                )
                assert controller._poll_active_job() == 0.25
                assert properties.job_active
                process.poll = lambda: 0
                assert controller._poll_active_job() is None
                assert controller._active_job is None and not properties.job_active
                assert properties.job_state == "INVALID_DATA"
                assert properties.last_job_path == str(directory / "job.json")
                assert result.exists() == (content is not None)
                process.poll = lambda: None
            result.write_text('{"state":"COMPLETE"}')
            controller._active_job = controller._ActiveJob(
                process, directory, bpy.context.scene.name, "DISCOVERY"
            )
            with patch.object(controller, "_apply_result") as applied:
                assert controller._poll_active_job() == 0.25
                applied.assert_called_once()
                process.poll = lambda: 0
                assert controller._poll_active_job() is None
    properties.last_job_path = ""
    properties.job_state = ""


def check_map_validation_failure(extension):
    operators = extension.blender_terrain.ui.operators
    properties = bpy.context.scene.blender_terrain_roi
    region = extension.blender_terrain.core.RegionOfInterest.from_bbox(
        extension.blender_terrain.core.BBoxWGS84(-5.4, 35.1, -5.3, 35.2)
    )
    message = "Imagery output exceeds the safe texture limit; use Auto or a coarser GSD"

    def invalid_request():
        properties.validation_message = message
        properties.is_valid = False
        raise RuntimeError("Error: " + message)

    session = SimpleNamespace(
        finished=SimpleNamespace(is_set=lambda: True), cancelled=False,
        result=region, close=lambda: None,
    )
    reports = []
    operator = SimpleNamespace(
        _finish=lambda context: None, report=lambda level, text: reports.append((level, text))
    )
    mock_bpy = SimpleNamespace(ops=SimpleNamespace(
        blender_terrain=SimpleNamespace(validate_roi=invalid_request)
    ))
    operators._active_map_session = session
    with patch.object(operators, "bpy", mock_bpy):
        outcome = operators.BLENDERTERRAIN_OT_open_roi_map.modal(
            operator, bpy.context, SimpleNamespace(type="TIMER")
        )
    assert outcome == {"FINISHED"}
    assert json.loads(properties.roi_geometry_json) == region.to_geojson_geometry()
    assert reports[-1] == ({"WARNING"}, message)
    assert operators._active_map_session is None


def check_morocco_preflight():
    properties = bpy.context.scene.blender_terrain_roi
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.west, properties.south = -7, 30
    properties.east, properties.north = -6, 31
    properties.elevation_resolution = "NATIVE"
    properties.imagery_gsd = "NATIVE"
    with suppress(RuntimeError):
        bpy.ops.blender_terrain.validate_roi()
    assert not properties.is_valid
    assert properties.product in {"GEDTM30_V11", "COPERNICUS_GLO30_2021"}
    assert properties.job_state == "INVALID_DATA"
    assert "10 m/pixel" in properties.job_message
    assert "67,108,864" in properties.job_message
    assert (
        properties.west, properties.south, properties.east, properties.north
    ) == (-7, 30, -6, 31)
    properties.imagery_gsd = "AUTO"
    assert not properties.job_state
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.is_valid


def main() -> None:
    arguments = sys.argv[sys.argv.index("--") + 1 :]
    if len(arguments) != 1:
        raise RuntimeError("Expected the repository path after --")
    repository = Path(arguments[0]).resolve()
    sys.path.insert(0, str(repository.parent))
    extension = importlib.import_module(repository.name)

    for _cycle in range(2):
        extension.register()
        addon = extension.blender_terrain.addon
        job_controller = extension.blender_terrain.ui.job_controller
        terrain_builder = extension.blender_terrain.ui.terrain_builder
        classes = addon.registered_class_types()
        assert all(class_type.is_registered for class_type in classes)
        assert classes[0].bl_idname == repository.name
        panel_ids = {getattr(class_type, "bl_idname", "") for class_type in classes}
        assert "BLENDERTERRAIN_PT_main" in panel_ids
        panels = [class_type for class_type in classes if issubclass(class_type, bpy.types.Panel)]
        assert [panel.bl_label for panel in panels] == [
            "1. Data Acquisition", "2. Terrain Creation", "3. Imported Terrain", "4. Cache"
        ]
        assert all(not getattr(panel, "bl_parent_id", "") for panel in panels)
        assert "BLENDERTERRAIN_PT_source" not in panel_ids
        assert "BLENDERTERRAIN_PT_data" not in panel_ids
        assert "BLENDERTERRAIN_PT_area" not in panel_ids
        assert "BLENDERTERRAIN_PT_acquisition" not in panel_ids
        assert hasattr(bpy.types.Scene, "blender_terrain_roi")
        properties = bpy.context.scene.blender_terrain_roi
        if _cycle == 0:
            assert properties.elevation_resolution == 'NATIVE'
            assert properties.imagery_gsd == 'NATIVE'
            assert properties.roi_input_mode == "NONE"
            assert (
                properties.west, properties.south, properties.east, properties.north
            ) == (0, 0, 0, 0)
            assert not extension.blender_terrain.ui.properties.has_roi_input(properties)
            properties.elevation_resolution = "AUTO"
            assert not properties.is_valid and not properties.discovery_ready
            assert not bpy.app.timers.is_registered(job_controller._automatic_source_check)
        # Existing planning checks use an explicitly supplied Valencia area.
        properties.internal_update = True
        properties.roi_input_mode = "BOUNDING_BOX"
        properties.west, properties.south = -0.39, 39.46
        properties.east, properties.north = -0.37, 39.48
        properties.internal_update = False
        if _cycle == 0:
            check_workflow_regressions(extension, job_controller)
            check_map_validation_failure(extension)
            check_morocco_preflight()
            properties.roi_input_mode = "BOUNDING_BOX"
            properties.west, properties.south = -0.39, 39.46
            properties.east, properties.north = -0.37, 39.48
            properties.available_product_ids_json = "[]"
            properties.available_imagery_product_ids_json = "[]"
            properties.product = "MDT02"
            properties.imagery_product = "PNOA_MA"
        # Broad regional smoke cases use Auto; Native is exercised on a small Swiss ROI.
        properties.elevation_resolution = 'AUTO'
        properties.imagery_gsd = 'AUTO'
        property_rna = type(properties).bl_rna.properties
        assert properties.bathymetry_mode == "GEBCO_2026"
        if _cycle == 0:
            assert properties.show_acquisition_section
            assert not properties.show_creation_section
            assert not properties.show_imported_section
            assert not properties.show_cache_section
        assert "Output pixel spacing" in property_rna["elevation_resolution"].description
        assert "Safety budget" in property_rna["resource_profile"].description
        assert "divided into Blender objects" in property_rna["tiling_mode"].description
        assert property_rna["terrain_subdivision_viewport"].hard_max == 11
        assert property_rna["terrain_subdivision_render"].hard_max == 11
        if _cycle == 1:
            properties.roi_input_mode = "CENTER_SIZE"
            properties.center_longitude = -0.38
            properties.center_latitude = 39.47
            properties.roi_width_metres = 2_000.0
            properties.roi_height_metres = 2_000.0
            properties.tiling_mode = "MANUAL"
            properties.manual_tile_rows = 2
            properties.manual_tile_columns = 3
            assert bpy.ops.blender_terrain.update_bbox_from_center() == {"FINISHED"}
        result = bpy.ops.blender_terrain.validate_roi()
        assert result == {"FINISHED"}
        assert properties.is_valid
        assert properties.crs_summary == "EPSG:25830"
        assert properties.product == "MDT02"
        assert set(json.loads(properties.available_imagery_product_ids_json)) == {
            "PNOA_MA",
            "ESA_WORLDCOVER_S2_2021",
            "SENTINEL2_L2A",
        }
        properties.imagery_product = "PNOA_MA"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        spanish_region = extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
            json.loads(properties.roi_geometry_json)
        )
        spanish_plan = job_controller._acquisition_plan_from_properties(properties, spanish_region)
        assert {selection.product_id for selection in spanish_plan.selections.selections} == {
            "MDT02",
            "PNOA_MA",
            "GEBCO_2026",
        }
        assert properties.selected_resolution == 2.0
        assert properties.area_square_metres > 0.0
        assert properties.sample_count > 0
        assert properties.terrain_tile_count == 6
        assert properties.terrain_tile_summary.startswith("Largest object:")
        assert properties.estimated_memory_mib > 0.0
        map_geometry = properties.roi_geometry_json
        properties.roi_input_mode = "MAP_POLYGON"
        properties.roi_geometry_json = map_geometry
        properties.product = "MDS05"
        assert properties.roi_geometry_json == map_geometry
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.roi_geometry_json == map_geometry
        properties.product = "MDT02"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.imagery_summary.startswith(
            "Ortofotos PNOA máxima actualidad 0.25 m:"
        )
        original_geometry = properties.roi_geometry_json
        precise_west = float(properties.west) + 1e-10
        properties.roi_geometry_json = json.dumps(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [precise_west, properties.south],
                        [properties.east, properties.south],
                        [properties.east, properties.north],
                        [precise_west, properties.north],
                        [precise_west, properties.south],
                    ]
                ],
            }
        )
        precision_job = job_controller._job_from_properties(str(uuid4()), str(uuid4()), properties)
        assert precision_job.region is not None
        assert precision_job.bounds == precision_job.region.bounds
        properties.roi_geometry_json = original_geometry
        assert bpy.ops.blender_terrain.copy_bbox() == {"FINISHED"}
        assert not properties.job_active
        assert not job_controller.timer_is_registered()
        properties.job_active = True
        properties.active_job_mode = "delivery"
        properties.delivery_ready = True
        assert job_controller.recover_interrupted_jobs() == 1
        assert not properties.job_active
        assert not properties.delivery_ready
        assert properties.job_state == "INVALID_DATA"
        assert "interrupted" in properties.job_message
        _smoke_terrain_operator(
            properties, terrain_builder, use_imagery=_cycle == 0
        )
        properties = bpy.context.scene.blender_terrain_roi
        properties.product = "COPERNICUS_GLO30_2021"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.selected_resolution == 30.0
        assert bpy.ops.blender_terrain.discover_sources() == {"FINISHED"}
        assert properties.discovery_ready
        assert "valid pixels are checked during download" in properties.job_message
        assert "Copernicus DEM GLO-30" in properties.discovery_summary
        assert "GEBCO" in properties.discovery_summary
        region = extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
            json.loads(properties.roi_geometry_json)
        )
        global_plan = job_controller._acquisition_plan_from_properties(properties, region)
        assert (
            global_plan.selections.for_kind(
                extension.blender_terrain.catalog.DatasetKind.BATHYMETRY
            ).product_id
            == "GEBCO_2026"
        )
        assert not properties.job_active
        properties.roi_input_mode = "BOUNDING_BOX"
        properties.west = 2.34
        properties.south = 48.85
        properties.east = 2.36
        properties.north = 48.87
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert json.loads(properties.available_product_ids_json) == [
            "FR_RGE_ALTI_1M",
            "GEDTM30_V11",
            "FR_MNS_CORREL_50CM",
            "COPERNICUS_GLO30_2021",
        ], properties.available_product_ids_json
        assert properties.product == "COPERNICUS_GLO30_2021"
        assert json.loads(properties.available_imagery_product_ids_json) == [
            "ESA_WORLDCOVER_S2_2021",
            "FR_BD_ORTHO",
            "SENTINEL2_L2A",
        ]
        assert properties.imagery_product == "FR_BD_ORTHO"
        properties.product = "FR_RGE_ALTI_1M"
        properties.imagery_product = "FR_BD_ORTHO"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.crs_summary == "EPSG:2154"
        assert bpy.ops.blender_terrain.discover_sources() == {"FINISHED"}
        assert "RGE ALTI" in properties.discovery_summary
        french_plan = job_controller._acquisition_plan_from_properties(
            properties,
            extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
                json.loads(properties.roi_geometry_json)
            ),
        )
        assert {selection.product_id for selection in french_plan.selections.selections} == {
            "FR_RGE_ALTI_1M",
            "FR_BD_ORTHO",
            "GEBCO_2026",
        }
        properties.product = "GEDTM30_V11"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.selected_resolution == 30.0
        assert bpy.ops.blender_terrain.discover_sources() == {"FINISHED"}
        assert "GEDTM30" in properties.discovery_summary
        properties.available_product_ids_json = "[]"
        properties.product = "MDT02"
        properties.west = -0.13
        properties.south = 51.5
        properties.east = -0.129
        properties.north = 51.5005
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert json.loads(properties.available_product_ids_json) == [
            "GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM",
            "GEDTM30_V11",
            "GB_ENG_EA_LIDAR_COMPOSITE_1M_DSM_LAST_RETURN",
            "COPERNICUS_GLO30_2021",
        ]
        assert properties.product == "GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM"
        assert {
            "SENTINEL2_L2A",
            "ESA_WORLDCOVER_S2_2021",
        } <= set(json.loads(properties.available_imagery_product_ids_json))
        unavailable_imagery = json.loads(properties.unavailable_imagery_json)
        assert {entry["name"] for entry in unavailable_imagery} == {
            "Environment Agency Vertical Aerial Photography",
            "NNRCMP Ortho-rectified Aerial Photography",
        }
        assert {entry["reason"] for entry in unavailable_imagery} == {
            "ECW decoder unavailable",
            "Provider account required",
        }
        assert properties.imagery_product == "SENTINEL2_L2A", properties.imagery_product
        assert properties.crs_summary == "EPSG:32630"
        sentinel_plan = job_controller._acquisition_plan_from_properties(
            properties,
            extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
                json.loads(properties.roi_geometry_json)
            ),
        )
        sentinel_selection = sentinel_plan.selections.for_kind(
            extension.blender_terrain.catalog.DatasetKind.IMAGERY
        )
        assert sentinel_selection.product_id == "SENTINEL2_L2A"
        assert sentinel_selection.temporal_policy.endswith(";cloud=20")
        properties.imagery_product = "ESA_WORLDCOVER_S2_2021"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert bpy.ops.blender_terrain.discover_sources() == {"FINISHED"}
        assert "WCS windows required" in properties.discovery_summary
        english_plan = job_controller._acquisition_plan_from_properties(
            properties,
            extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
                json.loads(properties.roi_geometry_json)
            ),
        )
        assert (
            english_plan.selections.for_kind(extension.blender_terrain.catalog.DatasetKind.DTM)
            .product_id
            == "GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM"
        )
        properties.available_product_ids_json = "[]"
        properties.product = "MDT02"
        properties.imagery_product = "ESA_WORLDCOVER_S2_2021"
        properties.west = -3.18
        properties.south = 51.48
        properties.east = -3.1795
        properties.north = 51.4805
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert {
            "GB_WLS_DMW_LIDAR_1M_32F_DTM", "GB_WLS_DMW_LIDAR_1M_32F_DSM",
            "GEDTM30_V11", "COPERNICUS_GLO30_2021",
        } <= set(json.loads(properties.available_product_ids_json))
        properties.product = "GB_WLS_DMW_LIDAR_1M_32F_DTM"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert bpy.ops.blender_terrain.discover_sources() == {"FINISHED"}
        welsh_plan = job_controller._acquisition_plan_from_properties(
            properties,
            extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
                json.loads(properties.roi_geometry_json)
            ),
        )
        assert welsh_plan.selections.for_kind(
            extension.blender_terrain.catalog.DatasetKind.DTM
        ).product_id == "GB_WLS_DMW_LIDAR_1M_32F_DTM"
        properties.available_product_ids_json = "[]"
        properties.product = "MDT02"
        properties.west = -4.872
        properties.south = 57.480
        properties.east = -4.870
        properties.north = 57.482
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert {
            "GB_SCT_SRSP_PHASE1_DTM",
            "GB_SCT_SRSP_PHASE1_DSM",
            "GEDTM30_V11",
            "COPERNICUS_GLO30_2021",
        } <= set(json.loads(properties.available_product_ids_json))
        properties.available_product_ids_json = "[]"
        properties.product = "GEDTM30_V11"
        properties.imagery_product = "SENTINEL2_L2A"
        properties.west = 8.53
        properties.south = 47.36
        properties.east = 8.54
        properties.north = 47.37
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert {
            "CH_SWISSALTI3D",
            "CH_SWISSSURFACE3D_RASTER",
            "GEDTM30_V11",
            "COPERNICUS_GLO30_2021",
        } <= set(json.loads(properties.available_product_ids_json))
        assert {
            "CH_SWISSIMAGE_DOP10",
            "SENTINEL2_L2A",
            "ESA_WORLDCOVER_S2_2021",
        } <= set(json.loads(properties.available_imagery_product_ids_json))
        properties.product = "CH_SWISSALTI3D"
        properties.elevation_resolution = "NATIVE"
        properties.imagery_product = "CH_SWISSIMAGE_DOP10"
        properties.east = 8.531
        properties.north = 47.361
        properties.imagery_gsd = "NATIVE"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert math.isclose(properties.selected_imagery_gsd, 0.1, rel_tol=1e-6)
        assert properties.crs_summary == "EPSG:2056"
        assert properties.selected_resolution == 0.5
        swiss_plan = job_controller._acquisition_plan_from_properties(
            properties,
            extension.blender_terrain.core.RegionOfInterest.from_geojson_geometry(
                json.loads(properties.roi_geometry_json)
            ),
        )
        assert {
            selection.product_id for selection in swiss_plan.selections.selections
        } == {"CH_SWISSALTI3D", "CH_SWISSIMAGE_DOP10", "GEBCO_2026"}
        properties.imagery_gsd = "AUTO"
        properties.elevation_resolution = "AUTO"
        properties.elevation_source = "LOCAL"
        assert properties.elevation_source == "LOCAL"
        properties.elevation_source = "ONLINE"
        if _cycle == 1:
            check_local_imagery_formats(extension)
        extension.unregister()
        assert not any(class_type.is_registered for class_type in classes)
        assert not hasattr(bpy.types.Scene, "blender_terrain_roi")
        assert not job_controller.timer_is_registered()
    print("BlenderTerrain register/unregister smoke test passed")


def check_local_imagery_formats(extension):
    from PIL import Image
    from pyproj import CRS

    package = extension.blender_terrain
    geotiff = importlib.import_module(f"{package.__name__}.io.geotiff")
    storage = importlib.import_module(f"{package.__name__}.jobs.storage")
    local = importlib.import_module(f"{package.__name__}.jobs.local")
    bounds = package.models.ProjectedBounds(725000, 4370000, 725008, 4370008, 25830)
    properties = bpy.context.scene.blender_terrain_roi
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        elevation = directory / "elevation.tif"
        geotiff.write_geotiff(
            elevation, np.arange(16, dtype=np.float32).reshape(4, 4), bounds, nodata=-9999
        )
        properties.elevation_source = "LOCAL"
        properties.local_elevation_path = str(elevation)
        properties.use_local_imagery = False
        for suffix in (".png", ".jpg", ".tif", ".bmp", ".webp"):
            image = directory / ("imagery" + suffix)
            if suffix == ".tif":
                geotiff.write_geotiff(image, np.full((8, 8, 3), 80, np.uint8), bounds)
            else:
                Image.new("RGB", (8, 8), (30, 80, 120)).save(image)
                image.with_suffix(".wld").write_text("1\n0\n0\n-1\n725000.5\n4370007.5\n")
                image.with_suffix(".prj").write_text(
                    CRS.from_epsg(25830).to_wkt(), encoding="utf-8"
                )
            properties.local_imagery_path = str(image)
            assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
            task = str(uuid4())
            job = package.ui.job_controller._job_from_properties(task, str(uuid4()), properties)
            assert job.use_imagery and job.local_imagery_path == str(image)
            path = directory / "jobs" / task / "job.json"
            storage.write_discovery_job(path, job)
            assert local.run_local_delivery_job(path).value == "COMPLETE"
            result = path.with_name("result.json")
            objects = package.ui.terrain_builder.create_terrain_objects(
                bpy.context, result, 1.0, full_resolution_mesh=True
            )
            assert objects
            assert any(
                node.type == "TEX_IMAGE" and node.image and tuple(node.image.size) == (8, 8)
                for obj in objects for material in obj.data.materials
                for node in material.node_tree.nodes
            ), suffix
            exported = package.core.export_prepared_rasters(result, directory / "exports")
            assert any("imagery" in p.name for p in exported.paths)
            for obj in objects:
                bpy.data.objects.remove(obj, do_unlink=True)
        properties.local_imagery_path = ""
        assert not package.ui.properties.requested_imagery_options(properties)[0]


def _smoke_terrain_operator(
    properties: object, terrain_builder: object, use_imagery: bool
) -> None:
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        array_path = directory / "terrain.npy"
        marine_mask_path = directory / "marine-mask.npy"
        image_paths = (directory / "pnoa-west.png", directory / "pnoa-east.png")
        elevation = np.array([[1, 2], [3, 4]], dtype=np.float32)
        if use_imagery:
            elevation = np.linspace(1, 4, 17 * 17, dtype=np.float32).reshape(17, 17)
            elevation[0, 0] = 1
            elevation[0, -1] = 2
            elevation[-1, 0] = 3
            elevation[-1, -1] = 4
            elevation[8, 8] = 10
        np.save(array_path, elevation)
        if use_imagery:
            marine_mask = np.zeros(elevation.shape, dtype=np.uint8)
            marine_mask[:, elevation.shape[1] // 2 :] = 1
            np.save(marine_mask_path, marine_mask)
        if use_imagery:
            for image_path in image_paths:
                _write_png(image_path)
        result_path = directory / "result.json"
        result_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "task_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "import_id": "12345678-1234-4234-8234-123456789abc",
                    "state": "COMPLETE",
                    "request": {
                        "bounds_wgs84": {
                            "west": -0.381,
                            "south": 39.469,
                            "east": -0.379,
                            "north": 39.471,
                        },
                        "product": "MDT02",
                        "elevation_resolution_metres": 10.0,
                        "use_imagery": use_imagery,
                        "use_bathymetry": use_imagery,
                        "imagery_gsd_metres": 1.0 if use_imagery else None,
                    },
                    "crs": [
                        {
                            "epsg": 25830,
                            "name": "ETRS89 / UTM zone 30N",
                            "datum": "ETRS89",
                            "utm_zone": 30,
                        }
                    ],
                    "sources": [
                        {
                            "product": "MDT02",
                            "filename": "source.tif",
                            "sequential_id": "1",
                        }
                    ],
                    "provenance": {
                        "source": "Instituto Geográfico Nacional de España (IGN-CNIG)",
                        "data_policy_url": (
                            "https://centrodedescargas.cnig.es/CentroDescargas/politica-datos"
                        ),
                        "license": "CC BY 4.0-compatible IGN-CNIG data terms",
                        "retrieved_at_utc": "2026-08-26T00:00:00+00:00",
                    },
                    "processed_elevation": [
                        {
                            "path": str(array_path),
                            "bounds": {
                                "west": 700000,
                                "south": 4300000,
                                "east": 700010,
                                "north": 4300010,
                                "epsg": 25830,
                            },
                            "rows": elevation.shape[0] - 1,
                            "columns": elevation.shape[1] - 1,
                            "nodata": -9999,
                            **({"marine_mask_path": str(marine_mask_path)} if use_imagery else {}),
                        }
                    ],
                    "imagery": [
                        {
                            "path": str(image_paths[0]),
                            "bounds": {
                                "west": 700000,
                                "south": 4300000,
                                "east": 700005,
                                "north": 4300010,
                                "epsg": 25830,
                            },
                        },
                        {
                            "path": str(image_paths[1]),
                            "bounds": {
                                "west": 700005,
                                "south": 4300000,
                                "east": 700010,
                                "north": 4300010,
                                "epsg": 25830,
                            },
                        },
                    ]
                    if use_imagery
                    else [],
                }
            ),
            encoding="utf-8",
        )
        properties.delivery_result_path = str(result_path)
        properties.import_id = "12345678-1234-4234-8234-123456789abc"
        properties.full_resolution_mesh = not use_imagery
        export_root = directory / "exports"
        assert bpy.ops.blender_terrain.export_prepared_rasters(
            directory=str(export_root)
        ) == {"FINISHED"}
        export_directory = next(export_root.iterdir())
        expected_tiffs = 4 if use_imagery else 1
        assert len(tuple(export_directory.glob("*.tif"))) == expected_tiffs
        assert (export_directory / "provenance.json").is_file()
        view_spaces = tuple(
            space
            for window in bpy.context.window_manager.windows
            for area in window.screen.areas
            if area.type == "VIEW_3D"
            for space in area.spaces
            if space.type == "VIEW_3D"
        )
        for space in view_spaces:
            space.clip_end = 100.0
            space.region_3d.view_distance = 250_000.0
        assert bpy.ops.blender_terrain.create_terrain() == {"FINISHED"}
        assert properties.show_imported_section
        assert all(math.isclose(space.clip_end, 1.0e12, rel_tol=1e-6) for space in view_spaces)
        terrain = bpy.data.objects["BT_12345678_Terrain_000"]
        assert bpy.context.view_layer.objects.active == terrain
        assert terrain.select_get()
        assert len(terrain.data.vertices) == 4
        assert len(terrain.data.polygons) == 1
        assert terrain["blender_terrain_epsg"] == 25830
        assert terrain["blender_terrain_schema_version"] == 2
        assert terrain["blender_terrain_representation"] == "DISPLACEMENT"
        assert terrain["blender_terrain_strength_multiplier"] == 1.0
        assert tuple(modifier.type for modifier in terrain.modifiers) == (
            "NODES",
            "SUBSURF",
            "DISPLACE",
        )
        smooth = terrain.modifiers[0]
        subdivision = terrain.modifiers[1]
        displacement = terrain.modifiers[2]
        assert subdivision.subdivision_type == "SIMPLE"
        assert subdivision.levels == (0 if properties.full_resolution_mesh else 1)
        assert displacement.texture_coords == "UV"
        assert displacement.uv_layer == "TerrainUV"
        assert smooth.name == "Terrain Smooth by Angle"
        assert smooth.node_group.name == "BlenderTerrain Smooth by Angle"
        assert math.isclose(terrain_builder.get_smooth_angle(smooth), 0.0, abs_tol=1e-7)
        assert properties.active_import_id == properties.import_id
        assert properties.active_import_representation == "DISPLACEMENT"
        assert properties.active_import_full_resolution_mesh == properties.full_resolution_mesh
        if not properties.full_resolution_mesh:
            _assert_progressive_peak(terrain)
        properties.terrain_vertical_scale = 1.5
        properties.terrain_strength_multiplier = 1.1
        properties.terrain_displacement_midlevel = 0.2
        properties.terrain_subdivision_viewport = 0
        properties.terrain_subdivision_render = 2
        properties.terrain_displacement_enabled = True
        properties.terrain_smooth_angle = math.radians(45.0)
        assert bpy.ops.blender_terrain.apply_import_settings() == {"FINISHED"}
        assert terrain.scale.z == 1.5
        assert subdivision.levels == 0
        assert subdivision.render_levels == 2
        expected_range = 9.0 if use_imagery else 3.0
        assert math.isclose(displacement.strength, expected_range * 1.1, rel_tol=1e-6)
        assert smooth.show_viewport
        assert math.isclose(
            terrain_builder.get_smooth_angle(smooth), math.radians(45.0), rel_tol=1e-6
        )
        assert math.isclose(properties.selected_strength_multiplier, 1.1, rel_tol=1e-6)
        assert math.isclose(properties.selected_displacement_midlevel, 0.2, rel_tol=1e-6)
        assert properties.selected_subdivision_viewport == 0
        assert properties.selected_subdivision_render == 2
        properties.selected_strength_multiplier = 1.25
        properties.selected_displacement_midlevel = 0.3
        properties.selected_subdivision_viewport = 1
        properties.selected_subdivision_render = 3
        properties.selected_smooth_angle = math.radians(60.0)
        assert bpy.ops.blender_terrain.apply_selected_settings() == {"FINISHED"}
        assert terrain["blender_terrain_strength_multiplier"] == 1.25
        assert math.isclose(displacement.strength, expected_range * 1.25, rel_tol=1e-6)
        assert math.isclose(displacement.mid_level, 0.3, rel_tol=1e-6)
        assert subdivision.levels == 1
        assert smooth.show_viewport
        assert math.isclose(
            terrain_builder.get_smooth_angle(smooth), math.radians(60.0), rel_tol=1e-6
        )
        assert bpy.ops.blender_terrain.restore_selected_settings() == {"FINISHED"}
        assert math.isclose(terrain["blender_terrain_strength_multiplier"], 1.1, rel_tol=1e-6)
        assert math.isclose(displacement.strength, expected_range * 1.1, rel_tol=1e-6)
        assert math.isclose(properties.selected_strength_multiplier, 1.1, rel_tol=1e-6)
        assert math.isclose(properties.selected_displacement_midlevel, 0.2, rel_tol=1e-6)
        assert subdivision.levels == 0
        assert smooth.show_viewport
        assert math.isclose(
            terrain_builder.get_smooth_angle(smooth), math.radians(45.0), rel_tol=1e-6
        )
        assert math.isclose(properties.selected_smooth_angle, math.radians(45.0), rel_tol=1e-6)
        assert bpy.ops.blender_terrain.select_import_objects() == {"FINISHED"}
        _assert_evaluated_elevation(
            terrain,
            strength_multiplier=1.1,
            midlevel=0.2,
            elevation_range=expected_range,
        )
        assert len(terrain.data.materials) == (1 if use_imagery else 0)
        if use_imagery:
            assert terrain.data.materials[0].use_nodes
            image_nodes = tuple(
                node
                for node in terrain.data.materials[0].node_tree.nodes
                if node.bl_idname == "ShaderNodeTexImage"
            )
            assert len(image_nodes) == 3
            marine_node = terrain.data.materials[0].node_tree.nodes["Marine_Mask"]
            assert marine_node.image.colorspace_settings.name == "Non-Color"
            assert marine_node.interpolation == "Closest"
            assert all(
                node.image.colorspace_settings.name == "sRGB"
                for node in image_nodes
                if node != marine_node
            )
            mix_nodes = tuple(
                node
                for node in terrain.data.materials[0].node_tree.nodes
                if node.bl_idname == "ShaderNodeMixRGB"
            )
            assert len(mix_nodes) == 2
            marine_mix = terrain.data.materials[0].node_tree.nodes["Land_Seabed_Mix"]
            assert marine_mix.inputs[0].is_linked
            assert all(
                math.isclose(actual, expected, rel_tol=1e-6)
                for actual, expected in zip(
                    marine_mix.inputs[2].default_value,
                    (0.18, 0.07, 0.025, 1.0),
                    strict=True,
                )
            )
            assert bpy.ops.blender_terrain.pack_imagery() == {"FINISHED"}
            assert all(node.image.packed_file is not None for node in image_nodes)
        collection = bpy.data.collections["BlenderTerrain_12345678"]
        assert collection["blender_terrain_import_id"] == properties.import_id
        assert collection["blender_terrain_product"] == "MDT02"
        assert collection["blender_terrain_schema_version"] == 2
        assert collection["blender_terrain_representation"] == "DISPLACEMENT"
        assert collection["blender_terrain_full_resolution_mesh"] == properties.full_resolution_mesh
        assert collection["blender_terrain_vertical_scale"] == 1.5
        assert math.isclose(collection["blender_terrain_strength_multiplier"], 1.1, rel_tol=1e-6)
        assert math.isclose(collection["blender_terrain_displacement_midlevel"], 0.2, rel_tol=1e-6)
        assert collection["blender_terrain_elevation_minimum"] == 1.0
        assert collection["blender_terrain_elevation_maximum"] == (10.0 if use_imagery else 4.0)
        assert collection["blender_terrain_source"].startswith("Instituto Geográfico Nacional")
        assert any(
            candidate.get("blender_terrain_import_id") == properties.import_id
            for candidate in bpy.data.collections
        )
        if use_imagery:
            blend_path = directory / "displacement-terrain.blend"
            assert bpy.ops.wm.save_as_mainfile(filepath=str(blend_path)) == {"FINISHED"}
            assert bpy.ops.wm.open_mainfile(filepath=str(blend_path)) == {"FINISHED"}
            terrain = bpy.data.objects["BT_12345678_Terrain_000"]
            _assert_evaluated_elevation(
                terrain,
                strength_multiplier=1.1,
                midlevel=0.2,
                elevation_range=expected_range,
            )
            assert terrain.modifiers[2].texture.image.packed_file is not None
            properties = bpy.context.scene.blender_terrain_roi
            assert properties.active_import_id == "12345678-1234-4234-8234-123456789abc"
            collection = bpy.data.collections["BlenderTerrain_12345678"]
            terrain = bpy.data.objects["BT_12345678_Terrain_000"]
        if use_imagery:
            adjacent = terrain.copy()
            adjacent.data = terrain.data.copy()
            adjacent.name = "BT_12345678_Terrain_Adjacent"
            collection.objects.link(adjacent)
        source_objects = tuple(
            object_
            for object_ in collection.objects
            if isinstance(object_.data, bpy.types.Mesh)
        )
        source_materials = {
            material.as_pointer()
            for object_ in source_objects
            for material in object_.data.materials
        }
        materials = tuple({
            material.as_pointer(): material
            for object_ in source_objects
            for material in object_.data.materials
        }.values())
        heightmap_textures = tuple({
            modifier.texture.as_pointer(): modifier.texture
            for object_ in source_objects
            for modifier in object_.modifiers
            if modifier.type == "DISPLACE"
        }.values())
        heightmap_texture_names = {texture.name for texture in heightmap_textures}
        heightmap_image_names = {texture.image.name for texture in heightmap_textures}
        source_collection_name = collection.name
        assert bpy.ops.blender_terrain.bake_and_merge_terrain() == {"FINISHED"}
        baked = bpy.context.view_layer.objects.active
        assert baked is not None
        assert baked.name.startswith("BT_12345678_Baked")
        assert baked.get("blender_terrain_representation") == "BAKED"
        assert baked.get("blender_terrain_source_import_id") == properties.import_id
        assert len(baked.modifiers) == 0
        assert "TerrainUV" in baked.data.uv_layers
        assert source_materials.issubset(
            {material.as_pointer() for material in baked.data.materials}
        )
        assert source_collection_name not in bpy.data.collections
        assert all(name not in bpy.data.textures for name in heightmap_texture_names)
        assert all(name not in bpy.data.images for name in heightmap_image_names)
        baked_collection = baked.users_collection[0]
        assert baked_collection["blender_terrain_import_id"] == properties.import_id
        assert baked_collection["blender_terrain_representation"] == "BAKED"
        assert properties.active_import_representation == "BAKED"
        if use_imagery:
            assert len(baked.data.polygons) == 1
            assert len(baked.data.vertices) == 4
        baked_mesh = baked.data
        bpy.data.objects.remove(baked, do_unlink=True)
        bpy.data.meshes.remove(baked_mesh)
        bpy.data.collections.remove(baked_collection)
        for material in materials:
            bpy.data.materials.remove(material)
        if use_imagery:
            for image_path in image_paths:
                bpy.data.images.remove(bpy.data.images[image_path.name])


def _assert_evaluated_elevation(
    terrain: bpy.types.Object,
    *,
    strength_multiplier: float = 1.0,
    midlevel: float = 0.0,
    elevation_range: float = 1.0,
) -> None:
    evaluated = terrain.evaluated_get(bpy.context.evaluated_depsgraph_get())
    evaluated_mesh = evaluated.to_mesh()
    try:
        np.testing.assert_allclose(
            [vertex.co.z for vertex in evaluated_mesh.vertices],
            [
                1.0 - midlevel * elevation_range * strength_multiplier + value * strength_multiplier
                for value in (0.0, 1.0, 2.0, 3.0)
            ],
            atol=1e-5,
        )
    finally:
        evaluated.to_mesh_clear()


def _assert_progressive_peak(terrain: bpy.types.Object) -> None:
    evaluated = terrain.evaluated_get(bpy.context.evaluated_depsgraph_get())
    evaluated_mesh = evaluated.to_mesh()
    try:
        assert len(terrain.data.vertices) == 4
        assert len(evaluated_mesh.vertices) == 9
        assert max(vertex.co.z for vertex in evaluated_mesh.vertices) > 9.9
    finally:
        evaluated.to_mesh_clear()


def _write_png(path: Path) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(data, zlib.crc32(kind))
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b"")
    )


if __name__ == "__main__":
    main()
