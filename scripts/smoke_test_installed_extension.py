"""Load the packaged extension from a temporary Blender extension repository."""

from __future__ import annotations

import importlib
import json
import sys

import bpy


def main() -> None:
    arguments = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    module_name = arguments[0] if arguments else "bl_ext.user_default.blender_terrain"
    if len(arguments) > 1:
        sys.path[:0] = arguments[1:]
    extension = importlib.import_module(module_name)
    if not hasattr(bpy.types.Scene, "blender_terrain_roi"):
        extension.register()
        registered_here = True
    else:
        registered_here = False
    try:
        properties = bpy.context.scene.blender_terrain_roi
        assert properties.roi_input_mode == "NONE"
        assert not properties.is_valid
        properties.roi_input_mode = "BOUNDING_BOX"
        properties.west, properties.south = -0.380, 39.470
        properties.east, properties.north = -0.379, 39.471
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        assert properties.is_valid
        assert properties.product in json.loads(properties.available_product_ids_json)
        assert hasattr(bpy.types.Scene, "blender_terrain_roi")
        package_name = f"{module_name}.blender_terrain"
        catalog = importlib.import_module(f"{package_name}.catalog")
        assert properties.output_plan_ready
        assert properties.elevation_choice == properties.product
        products = catalog.load_bundled_catalog()
        properties.elevation_kind = "DSM"
        assert products.product(properties.product).capabilities.kind.value == "dsm"
        properties.elevation_kind = "DTM"
        assert products.product(properties.product).capabilities.kind.value == "dtm"
        properties.imagery_kind = "NONE"
        assert properties.imagery_product == "NONE"
        assert bpy.ops.blender_terrain.validate_roi() == {"FINISHED"}
        registry = importlib.import_module(f"{package_name}.providers.registry")
        osni = catalog.load_bundled_catalog().product("GB_NIR_OSNI_10M_DTM")
        assert osni.selectable
        assert "osni" in registry.build_raster_acquirers(("osni",))
        from math import isclose

        from pyproj import __version__ as pyproj_version

        assert pyproj_version == "3.7.2"
        british_grid = importlib.import_module(f"{package_name}.providers.uk.british_grid")
        easting, northing = british_grid.BritishGridTransform(
            british_grid.bundled_ostn15_path()
        ).forward(-3.18, 51.48)
        assert isclose(easting, 318153.2407, abs_tol=0.001)
        assert isclose(northing, 176331.9192, abs_tol=0.001)
        pyclipper = importlib.import_module("pyclipper")
        assert pyclipper.__version__ == "1.4.0"
        clipper = pyclipper.Pyclipper()
        clipper.AddPath([(0, 0), (4, 0), (4, 4), (0, 4)], pyclipper.PT_SUBJECT, True)
        clipper.AddPath([(2, 0), (6, 0), (6, 4), (2, 4)], pyclipper.PT_CLIP, True)
        intersection = clipper.Execute(pyclipper.CT_INTERSECTION)
        assert sum(abs(pyclipper.Area(path)) for path in intersection) == 8
        assert "shapely" not in sys.modules
    finally:
        if registered_here:
            extension.unregister()
    print("Packaged BlenderTerrain extension smoke test passed")


if __name__ == "__main__":
    main()
