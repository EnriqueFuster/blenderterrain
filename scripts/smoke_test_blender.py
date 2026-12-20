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

    # Equal envelopes do not make results for a different polygon current.
    old_geometry = properties.roi_geometry_json
    square = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}
    triangle = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 1], [0, 0]]]}
    properties.roi_geometry_json = json.dumps(square)
    key = controller._request_key(properties)
    properties.roi_geometry_json = json.dumps(triangle)
    assert key != controller._request_key(properties)
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / "result.json").write_text('{"state":"COMPLETE"}')
        properties.job_active = True
        controller._active_job = controller._ActiveJob(
            SimpleNamespace(poll=lambda: 0), directory, bpy.context.scene.name,
            "provider_discovery", request_key=key,
        )
        with patch.object(controller, "_apply_result") as applied:
            assert controller._poll_active_job() is None
            applied.assert_not_called()
        assert not properties.job_active and controller._active_job is None
    properties.roi_geometry_json = old_geometry


def check_dataset_folder_access(extension, controller):
    operators = extension.blender_terrain.ui.operators
    cls = operators.BLENDERTERRAIN_OT_open_data_folder
    reports = []
    operator = SimpleNamespace(report=lambda level, message: reports.append((level, message)))
    opened = []
    assert "filepath" in bpy.ops.wm.path_open.get_rna_type().properties
    mock_bpy = SimpleNamespace(ops=SimpleNamespace(wm=SimpleNamespace(
        path_open=lambda **kwargs: opened.append(kwargs["filepath"]) or {"FINISHED"}
    )))
    with TemporaryDirectory() as temporary:
        directory = Path(temporary) / "Raw datasets"
        directory.mkdir()
        source = directory / "source.tif"
        source.write_bytes(b"existing source data")
        properties = bpy.context.scene.blender_terrain_roi
        properties.job_active = True
        with patch.object(controller, "configured_cache_directory", return_value=directory), \
             patch.object(operators, "bpy", mock_bpy):
            assert cls.execute(operator, bpy.context) == {"FINISHED"}
        properties.job_active = False
        assert opened == [str(directory)]
        assert source.read_bytes() == b"existing source data"
    with patch.object(controller, "configured_cache_directory", side_effect=(
        extension.blender_terrain.errors.UserInputError("Choose a cache directory in preferences")
    )), patch.object(operators, "bpy", mock_bpy):
        assert cls.execute(operator, bpy.context) == {"CANCELLED"}
    assert len(opened) == 1
    assert reports[-1][0] == {"ERROR"}

    def cannot_open(**kwargs):
        raise RuntimeError("Cannot open folder")

    mock_bpy.ops.wm.path_open = cannot_open
    with patch.object(controller, "configured_cache_directory", return_value=Path("unused")), \
         patch.object(operators, "bpy", mock_bpy):
        assert cls.execute(operator, bpy.context) == {"CANCELLED"}
    assert reports[-1] == ({"ERROR"}, "Cannot open folder")


def check_job_activity_reset(extension):
    from types import SimpleNamespace
    from unittest.mock import Mock

    controller = extension.blender_terrain.ui.job_controller
    context = SimpleNamespace(scene=SimpleNamespace(name="activity-fixture"))
    timers = SimpleNamespace(is_registered=lambda callback: False, register=Mock())
    fake_bpy = SimpleNamespace(app=SimpleNamespace(binary_path="blender", timers=timers))
    job = SimpleNamespace(plan=SimpleNamespace(selections=SimpleNamespace(selections=())))
    for mode in ("acquisition", "local_delivery"):
        properties = SimpleNamespace(
            discovery_summary="Previous French data sources",
            delivery_metrics_summary="Completed in 48.3 s; reused 0 cached files",
        )
        with (
            TemporaryDirectory() as temporary,
            patch.object(controller, "bpy", fake_bpy),
            patch.object(controller.subprocess, "Popen", return_value=Mock()),
            patch.object(controller, "read_acquisition_job", return_value=job),
            patch.object(controller, "_request_key", return_value="fixture"),
        ):
            try:
                controller._launch_worker(context, properties, mode, "Starting", Path(temporary))
                assert properties.delivery_metrics_summary == ""
                assert properties.discovery_summary == ""
            finally:
                controller._active_job = None


def check_map_browser_launch(extension):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    operators = extension.blender_terrain.ui.operators
    properties = SimpleNamespace(roi_input_mode="MAP_POLYGON", west=0, east=0, south=0, north=0)
    manager = SimpleNamespace(event_timer_add=Mock(return_value=object()), modal_handler_add=Mock())
    context = SimpleNamespace(scene=SimpleNamespace(blender_terrain_roi=properties),
                              window_manager=manager, window=None)
    url = "http://127.0.0.1:12345/?token=fixture"
    for failure in (None, OSError("Browser launch failed")):
        session = SimpleNamespace(start=Mock(return_value=url), close=Mock())
        operator = SimpleNamespace(report=Mock(), _timer=None)
        with (
            patch.object(operators, "ROIMapSession", return_value=session) as factory,
            patch.object(operators, "open_browser", side_effect=failure) as launch,
        ):
            try:
                outcome = operators.BLENDERTERRAIN_OT_open_roi_map.execute(operator, context)
                factory.assert_called_once_with("POLYGON", None)
                launch.assert_called_once_with(url)
                if failure is None:
                    assert outcome == {"RUNNING_MODAL"}
                    assert operators._active_map_session is session
                else:
                    assert outcome == {"CANCELLED"}
                    assert operators._active_map_session is None
                    assert "Browser launch failed" in operator.report.call_args.args[1]
            finally:
                operators.shutdown_map_selector()
        session.close.assert_called_once()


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
    # This case exercises initial automatic recommendations, not a manual override.
    properties.products_initialized = True
    properties.product_is_manual = False
    properties.imagery_is_manual = False
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.west, properties.south = -7, 30
    properties.east, properties.north = -6, 31
    properties.elevation_resolution = "NATIVE"
    properties.imagery_product = "SENTINEL2_L2A"
    properties.imagery_gsd = "NATIVE"
    with suppress(RuntimeError):
        bpy.ops.blender_terrain.validate_roi()
    assert properties.is_valid and properties.output_plan_ready
    assert properties.product in {"GEDTM30_V11", "COPERNICUS_GLO30_2021"}
    assert properties.job_state != "INVALID_DATA"
    assert properties.selected_imagery_gsd == 10
    assert not properties.output_budget_message
    assert (
        properties.west, properties.south, properties.east, properties.north
    ) == (-7, 30, -6, 31)
    properties.imagery_gsd = "AUTO"
    assert not properties.job_state
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.is_valid


def check_pyrenees_output_budget(extension):
    properties = bpy.context.scene.blender_terrain_roi
    properties.available_product_ids_json = "[]"
    properties.product = "FR_MNS_CORREL_50CM"
    properties.imagery_product = "NONE"
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.west, properties.south = 0.828553, 42.635811
    properties.east, properties.north = 1.063844, 42.791203
    properties.elevation_resolution = "NATIVE"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.is_valid and properties.output_plan_ready
    assert properties.product == "FR_MNS_CORREL_50CM"
    assert properties.elevation_resolution == "NATIVE"
    assert properties.selected_resolution == 0.5
    assert not properties.output_budget_message
    assert properties.job_state != "INVALID_DATA"
    items = extension.blender_terrain.ui.properties._product_items(properties, bpy.context)
    assert all("search scope" not in item[1] and "to verify" not in item[1] for item in items)
    # Discovery and preparation preserve explicit spacing without a downgrade dialog.
    extension.blender_terrain.ui.job_controller.start_discovery(bpy.context)
    assert properties.discovery_ready
    properties.elevation_resolution = "AUTO"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.output_plan_ready and properties.selected_resolution == 5
    assert not properties.output_budget_message


def check_layer_type_selectors(extension):
    properties = bpy.context.scene.blender_terrain_roi
    module = extension.blender_terrain.ui.properties
    properties.elevation_kind = "DTM"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.elevation_choice == properties.product
    catalog = extension.blender_terrain.catalog.load_bundled_catalog()
    assert all(
        catalog.product(item[0]).capabilities.kind.value == "dtm"
        for item in module._elevation_choices(properties, bpy.context)
    )
    assert any(item[0] == "GEDTM30_V11"
               for item in module._elevation_choices(properties, bpy.context))
    properties.elevation_choice = "FR_RGE_ALTI_1M"
    assert properties.product == "FR_RGE_ALTI_1M" and properties.product_is_manual
    properties.imagery_kind = "AERIAL"
    assert properties.imagery_product == "FR_BD_ORTHO"
    assert properties.imagery_choice == "FR_BD_ORTHO"
    imagery = module._imagery_choices(properties, bpy.context)
    assert any(item[0] == "SENTINEL2_L2A" and "Global alternative" in item[1]
               for item in imagery)
    properties.imagery_choice = "SENTINEL2_L2A"
    assert properties.imagery_kind == "SATELLITE" and properties.imagery_is_manual
    assert properties.imagery_product == "SENTINEL2_L2A"
    properties.imagery_kind = "NONE"
    assert properties.imagery_product == "NONE" and properties.imagery_is_manual
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.imagery_product == "NONE"
    assert properties.product == "FR_RGE_ALTI_1M"
    # An aerial view without a local product offers a global alternative, but
    # cannot silently prepare a terrain without imagery or switch to satellite.
    properties.west, properties.south = -5.4, 35.1
    properties.east, properties.north = -5.3, 35.2
    properties.product_is_manual = False
    properties.imagery_kind = "AERIAL"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.imagery_kind == "AERIAL" and properties.imagery_product == "NONE"
    properties.discovery_ready = True
    try:
        extension.blender_terrain.ui.job_controller.start_delivery(bpy.context)
    except extension.blender_terrain.errors.UserInputError as exc:
        assert "Choose an imagery source" in str(exc)
    else:
        raise AssertionError("Missing imagery must require an explicit choice")


def check_spanish_selector_scope(extension):
    properties = bpy.context.scene.blender_terrain_roi
    module = extension.blender_terrain.ui.properties
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.available_product_ids_json = "[]"
    properties.product = "FR_RGE_ALTI_1M"
    properties.imagery_product = "NONE"
    properties.west, properties.south = 2.34, 48.85
    properties.east, properties.north = 2.35, 48.86
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    properties.west, properties.south = -0.931090, 42.606438
    properties.east, properties.north = -0.917357, 42.616547
    # The UI must not reuse French options during the debounce before validation.
    assert not any(item[0].startswith("FR_")
                   for item in module._elevation_choices(properties, bpy.context))
    with suppress(RuntimeError):
        bpy.ops.blender_terrain.validate_roi()
    assert properties.product == "FR_RGE_ALTI_1M"  # Preserve manual identity, not its eligibility.
    assert not any(item[0].startswith("FR_")
                   for item in module._elevation_choices(properties, bpy.context))
    properties.product = "MDT02"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    properties.elevation_kind = "DSM"
    assert properties.product == "MDS02"  # Use ranked initial choices, not TOML order.
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert not any(item[0].startswith("FR_")
                   for item in module._imagery_choices(properties, bpy.context))


def check_selection_display_lifetime(extension):
    properties = bpy.context.scene.blender_terrain_roi
    module = extension.blender_terrain.ui.properties
    bounds = extension.blender_terrain.core.BBoxWGS84(6.844024, 44.081059, 6.867827, 44.096680)
    properties.roi_input_mode = "MAP_POLYGON"
    properties.roi_geometry_json = json.dumps(
        extension.blender_terrain.core.RegionOfInterest.from_bbox(bounds).to_geojson_geometry()
    )
    properties.available_product_ids_json = "[]"
    properties.available_imagery_product_ids_json = "[]"
    properties.product = "FR_MNS_CORREL_50CM"
    properties.imagery_product = "FR_BD_ORTHO"
    properties.elevation_resolution = "NATIVE"
    properties.imagery_gsd = "NATIVE"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.is_valid and properties.output_plan_ready
    for enum, build_items, selected in (
        ("elevation_choice", module._elevation_choices, "FR_MNS_CORREL_50CM"),
        ("imagery_choice", module._imagery_choices, "FR_BD_ORTHO"),
    ):
        # Blender holds references to item strings while reading the selection.
        # Every text reference must remain stable when RNA re-enumerates items.
        emitted = build_items(properties, bpy.context)
        rows = tuple(emitted)
        assert getattr(properties, enum) == selected
        assert all(
            all(a is b for a, b in zip(before[:3], after[:3], strict=True))
            for before, after in zip(rows, emitted, strict=True)
        ), enum
        setattr(properties, enum, selected)
        assert getattr(properties, enum) == selected
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert getattr(properties, enum) == selected
    for selected in ("COPERNICUS_GLO30_2021", "FR_MNS_CORREL_50CM"):
        properties.elevation_choice = selected
        assert properties.product == selected and properties.product_is_manual
        assert properties.elevation_choice == selected
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.elevation_choice == selected


def check_download_output_adjustment(extension):
    properties = bpy.context.scene.blender_terrain_roi
    controller = extension.blender_terrain.ui.job_controller
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.available_product_ids_json = "[]"
    properties.available_imagery_product_ids_json = "[]"
    properties.west, properties.south = -5.635300, 42.961071
    properties.east, properties.north = -5.516510, 43.027702
    properties.product = "MDS02"
    properties.imagery_product = "PNOA_MA"
    properties.elevation_resolution = "NATIVE"
    properties.imagery_gsd = "NATIVE"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert properties.is_valid and properties.output_plan_ready
    properties.discovery_ready = True
    region = properties.roi_geometry_json
    assert properties.selected_resolution == 2
    assert properties.selected_imagery_gsd == 0.25
    with patch.object(controller, "start_delivery") as launch:
        assert bpy.ops.blender_terrain.download_data() == {"FINISHED"}
        launch.assert_called_once()
    assert properties.elevation_resolution == "NATIVE" and properties.imagery_gsd == "NATIVE"
    assert properties.product == "MDS02" and properties.imagery_product == "PNOA_MA"
    assert properties.roi_geometry_json == region


def check_bake_texture_alignment(extension, directory):
    """Compare rendered pixels across a join of differently sized textured tiles."""
    import numpy as np

    builder = extension.blender_terrain.ui.terrain_builder
    baker = extension.blender_terrain.ui.terrain_bake
    bounds_type = extension.blender_terrain.models.ProjectedBounds
    write_png = extension.blender_terrain.io.png_validation.write_rgb_png
    previous_scene = bpy.context.window.scene
    scene = bpy.data.scenes.new("Bake alignment regression")
    bpy.context.window.scene = scene
    import_id = "alignment-regression"
    collection = bpy.data.collections.new("Bake alignment tiles")
    collection["blender_terrain_import_id"] = import_id
    scene.collection.children.link(collection)
    materials = []
    try:
        for index, (left, width) in enumerate(((0.0, 2.0), (2.0, 3.0))):
            path = directory / f"alignment-source-{index}.png"
            pixels = np.zeros((16, 16, 3), np.uint8)
            pixels[:, :, 0] = np.arange(16, dtype=np.uint8)[None, :] * 16
            pixels[:, :, 1] = np.arange(16, dtype=np.uint8)[:, None] * 16
            pixels[:, :, 2] = 50 + index * 100
            write_png(path, pixels)
            bounds = bounds_type(600000 + left, 4500000, 600000 + left + width, 4500002, 25830)
            marine_mask = np.zeros((16, 16), np.uint8)
            marine_mask[:4, 8:] = 1
            mask_image = builder._create_marine_mask_image(
                f"Alignment marine mask {index}", marine_mask,
            )
            material = builder._create_imagery_material(
                f"Alignment material {index}", bounds,
                (builder._ImageryEntry(path, bounds),), import_id, mask_image,
            )
            materials.append(material)
            # Emission isolates mapping from lighting, normals and render noise.
            tree = material.node_tree
            shader = next(node for node in tree.nodes if node.type == "BSDF_PRINCIPLED")
            colour = shader.inputs["Base Color"].links[0].from_socket
            emission = tree.nodes.new("ShaderNodeEmission")
            tree.links.new(colour, emission.inputs["Color"])
            output = next(node for node in tree.nodes if node.type == "OUTPUT_MATERIAL")
            tree.links.new(emission.outputs[0], output.inputs["Surface"])
            mesh = bpy.data.meshes.new(f"Alignment mesh {index}")
            # Nonzero local origins ensure coordinates cannot assume an origin of zero.
            mesh.from_pydata(
                [(3, 4, 0), (3 + width, 4, 0), (3 + width, 6, 0), (3, 6, 0)],
                [], [(0, 1, 2, 3)],
            )
            heightmap_uv = mesh.uv_layers.new(name="TerrainUV")
            heightmap_uv.uv.foreach_set(
                "vector", np.array((0.25, 0.25, 0.75, 0.25, 0.75, 0.75, 0.25, 0.75)),
            )
            mesh.materials.append(material)
            object_ = bpy.data.objects.new(f"Alignment tile {index}", mesh)
            object_.location = (left - 3, -4, 0)
            object_["blender_terrain_import_id"] = import_id
            object_["blender_terrain_epsg"] = 25830
            collection.objects.link(object_)
        camera_data = bpy.data.cameras.new("Alignment camera")
        camera = bpy.data.objects.new("Alignment camera", camera_data)
        scene.collection.objects.link(camera)
        camera.location = (2.5, 1, 10)
        camera_data.type = "ORTHO"
        camera_data.ortho_scale = 6
        scene.camera = camera
        scene.render.engine = "CYCLES"
        scene.cycles.device = "CPU"
        scene.cycles.samples = 1
        scene.cycles.use_denoising = False
        scene.render.resolution_x = 192
        scene.render.resolution_y = 96
        scene.render.resolution_percentage = 100
        scene.render.image_settings.file_format = "PNG"

        def render_pixels(name):
            scene.render.filepath = str(directory / name)
            bpy.ops.render.render(write_still=True)
            image = bpy.data.images.load(scene.render.filepath, check_existing=False)
            try:
                data = np.empty(len(image.pixels), np.float32)
                image.pixels.foreach_get(data)
                return data
            finally:
                bpy.data.images.remove(image)

        before = render_pixels("alignment-before.png")
        baked = baker.bake_and_merge_terrain(bpy.context, import_id)
        after = render_pixels("alignment-after.png")
        difference = float(np.max(np.abs(before - after)))
        assert difference <= 2 / 255, f"Bake shifted texture pixels: {difference}"
        assert len(baked.data.polygons) == 2
        assert len(baked.data.vertices) == 6
        assert any(
            node.outputs["Generated"].is_linked
            for node in materials[0].node_tree.nodes if node.type == "TEX_COORD"
        )
        print(f"Bake render alignment preserved; maximum pixel difference {difference:.6f}")
    finally:
        bpy.context.window.scene = previous_scene
        objects = tuple(scene.objects)
        collections = tuple(scene.collection.children)
        bpy.data.scenes.remove(scene)
        for object_ in objects:
            data = object_.data
            bpy.data.objects.remove(object_, do_unlink=True)
            if isinstance(data, bpy.types.Mesh) and data.users == 0:
                bpy.data.meshes.remove(data)
            elif isinstance(data, bpy.types.Camera) and data.users == 0:
                bpy.data.cameras.remove(data)
        for collection in collections:
            bpy.data.collections.remove(collection)
        for material in tuple(bpy.data.materials):
            if material.get("blender_terrain_import_id") == import_id and material.users == 0:
                bpy.data.materials.remove(material)
        for image in tuple(bpy.data.images):
            if (
                image.name.startswith(("alignment-source-", "Alignment marine mask"))
                and image.users == 0
            ):
                bpy.data.images.remove(image)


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
            "1. Data Acquisition", "2. Terrain Creation", "3. Imported Terrain",
            "4. Downloaded Data",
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
        properties.available_product_ids_json = "[]"
        properties.available_imagery_product_ids_json = "[]"
        properties.invalid_product_id = ""
        properties.invalid_imagery_product_id = ""
        properties.product = "MDT02"
        properties.imagery_product = "PNOA_MA"
        properties.internal_update = False
        if _cycle == 0:
            with TemporaryDirectory() as temporary:
                check_bake_texture_alignment(extension, Path(temporary))
            check_dataset_folder_access(extension, job_controller)
            check_workflow_regressions(extension, job_controller)
            check_provider_account_lifecycle(extension)
            check_job_activity_reset(extension)
            check_map_browser_launch(extension)
            check_map_validation_failure(extension)
            check_morocco_preflight()
            check_pyrenees_output_budget(extension)
            check_layer_type_selectors(extension)
            check_spanish_selector_scope(extension)
            check_selection_display_lifetime(extension)
            check_download_output_adjustment(extension)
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
            closed = ["DEFAULT_CLOSED" in getattr(panel, "bl_options", set()) for panel in panels]
            assert closed == [False, True, True, True]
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
        properties.imagery_is_manual = False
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
        properties.product_is_manual = False
        properties.imagery_is_manual = False
        properties.imagery_kind = "SATELLITE"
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
        assert not {
            "GB_ENG_EA_VERTICAL_AERIAL", "GB_NNRCMP_ORTHO_AERIAL",
        } & set(json.loads(properties.available_imagery_product_ids_json))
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
        properties.product_is_manual = False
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
        properties.product_is_manual = False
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
            check_manual_spatial_selection(extension)
            check_local_imagery_formats(extension)
        extension.unregister()
        assert not any(class_type.is_registered for class_type in classes)
        assert not hasattr(bpy.types.Scene, "blender_terrain_roi")
        assert not job_controller.timer_is_registered()
    print("BlenderTerrain register/unregister smoke test passed")


def check_manual_spatial_selection(extension):
    package = extension.blender_terrain
    properties = bpy.context.scene.blender_terrain_roi
    properties.available_product_ids_json = "[]"
    properties.available_imagery_product_ids_json = "[]"
    properties.product = "FR_RGE_ALTI_1M"
    properties.imagery_product = "NONE"
    properties.roi_input_mode = "BOUNDING_BOX"
    properties.west, properties.south = 2.34, 48.85
    properties.east, properties.north = 2.35, 48.86
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    properties.west, properties.south = 7.42, 46.93
    properties.east, properties.north = 7.43, 46.94
    with suppress(RuntimeError):
        bpy.ops.blender_terrain.validate_roi()
    assert not properties.is_valid
    assert properties.product == "FR_RGE_ALTI_1M"
    assert properties.invalid_product_id == "FR_RGE_ALTI_1M"
    assert properties.product not in json.loads(properties.available_product_ids_json)
    diagnostics = json.loads(properties.candidate_diagnostics_json)
    assert diagnostics["products"][properties.product]["relation"] == "unknown"
    items = package.ui.properties._product_items(properties, bpy.context)
    assert "not eligible" in next(item[1] for item in items if item[0] == properties.product)
    region = package.core.RegionOfInterest.from_geojson_geometry(
        json.loads(properties.roi_geometry_json)
    )
    assert diagnostics["roi_geometry"] == region.fingerprint
    try:
        package.ui.job_controller._acquisition_plan_from_properties(properties, region)
    except package.errors.SelectionError:
        pass
    else:
        raise AssertionError("An invalid manual product must not enter an acquisition plan")
    with TemporaryDirectory() as temporary:
        path = str(Path(temporary) / "manual-selection.blend")
        assert bpy.ops.wm.save_as_mainfile(filepath=path) == {"FINISHED"}
        assert bpy.ops.wm.open_mainfile(filepath=path) == {"FINISHED"}
        properties = bpy.context.scene.blender_terrain_roi
        assert properties.product == "FR_RGE_ALTI_1M" and properties.product_is_manual
        assert properties.imagery_product == "NONE" and properties.imagery_is_manual
    properties.product = "CH_SWISSALTI3D"
    assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
    assert not properties.invalid_product_id


def check_provider_account_lifecycle(extension):
    import time
    from threading import Event
    from unittest.mock import Mock

    accounts = extension.blender_terrain.ui.provider_accounts
    account = importlib.import_module(
        f"{extension.blender_terrain.__name__}.providers.portugal.account"
    )

    def assert_status(text, icon, *, alert=False):
        layout = Mock()
        accounts.draw_provider_account_status(layout, "dgt_cdd")
        layout.row.return_value.label.assert_called_once_with(text=text, icon=icon)
        assert layout.row.return_value.alert is alert
        layout.box.assert_not_called()
        layout.row.return_value.operator.assert_not_called()

    rna = bpy.ops.blender_terrain.connect_dgt.get_rna_type()
    assert rna.properties['password'].is_skip_save
    assert rna.properties['email'].is_skip_save
    if not bpy.app.online_access:
        return
    secret = "blenderterrain-session-only-fixture-token"

    def wait_for_account():
        deadline = time.monotonic() + 5
        while accounts._busy and time.monotonic() < deadline:
            time.sleep(0.01)
            accounts._poll_connection()
        assert not accounts._busy

    stored = {}
    with patch.multiple(
        account.credential_store, set_secret=stored.__setitem__, get_secret=stored.get,
        delete_secret=lambda key: stored.pop(key, None),
    ), patch.object(accounts.CddSession, 'login', autospec=True,
                    side_effect=lambda session: setattr(session, 'connected', True)) as login:
        assert_status("DGT CDD: Sign in via add-on preferences", "LOCKED")
        assert bpy.ops.blender_terrain.connect_dgt(
            email="fixture@example.invalid", password=secret, remember_account=True,
        ) == {'FINISHED'}
        wait_for_account()
        assert account.current_session() is not None and stored
        assert_status("DGT CDD: Authenticated", "CHECKMARK")
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "account-persistence.blend"
            assert bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=False) == {'FINISHED'}
            assert secret.encode() not in path.read_bytes()
        session = account.current_session()
        assert bpy.ops.blender_terrain.disconnect_dgt() == {'FINISHED'}
        assert account.current_session() is None and stored
        assert_status("DGT CDD: Sign in via add-on preferences", "LOCKED")
        assert session.worker_credentials() == {'email': '', 'password': ''}
        accounts._restore_on_timer()
        wait_for_account()
        restored = account.current_session()
        assert restored is not None and not restored.connected
        assert_status("DGT CDD: Account configured", "USER")
        with patch.object(accounts, "_error", True):
            assert_status("DGT CDD: Review account in preferences", "ERROR", alert=True)
        assert restored.worker_credentials()['password'] == secret
        assert login.call_count == 1, 'Restoring saved credentials must not use HTTP'
        assert bpy.ops.blender_terrain.forget_dgt() == {'FINISHED'}
        wait_for_account()
        assert not stored and account.current_session() is None
        layout = Mock()
        accounts.draw_provider_account_status(layout, "mapterhorn")
        assert not layout.mock_calls

        # Forgetting during a save must win even if the OS write is already running.
        entered, release = Event(), Event()

        def delayed_save(key, value):
            entered.set()
            assert release.wait(5)
            stored[key] = value

        with patch.object(account.credential_store, 'set_secret', side_effect=delayed_save):
            assert bpy.ops.blender_terrain.connect_dgt(
                email="fixture@example.invalid", password=secret, remember_account=True,
            ) == {'FINISHED'}
            assert entered.wait(5)
            assert bpy.ops.blender_terrain.forget_dgt() == {'FINISHED'}
            release.set()
            wait_for_account()
        assert not stored and account.current_session() is None
    accounts.shutdown()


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
        source_images = {
            node.image.as_pointer()
            for object_ in source_objects
            for material in object_.data.materials
            for node in material.node_tree.nodes
            if node.type == "TEX_IMAGE" and node.image is not None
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
        assert source_images == {
            node.image.as_pointer() for material in baked.data.materials
            for node in material.node_tree.nodes
            if node.type == "TEX_IMAGE" and node.image is not None
        }
        baked_materials = tuple(baked.data.materials)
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
        for material in set(materials + baked_materials):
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
