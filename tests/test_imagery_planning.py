from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image

from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
from blender_terrain.core import (
    BBoxWGS84,
    plan_imagery_tiles,
    plan_texture_tiles,
)
from blender_terrain.core import create_import_plan as _create_import_plan
from blender_terrain.io.png_validation import write_rgb_png
from blender_terrain.models import ProjectedBounds
from blender_terrain.providers.spain.cnig_models import DatasetProduct
from blender_terrain.providers.spain.pnoa_imagery import prepare_pnoa_imagery
from blender_terrain.providers.spain.spain_crs import split_spain_bbox_by_utm_zone


def create_import_plan(*args: object, **kwargs: object):
    """Build plans for the 2 m CNIG fixture used in these imagery tests."""

    kwargs.setdefault("native_resolution_override", 2.0)
    kwargs.setdefault("work_areas_override", split_spain_bbox_by_utm_zone(args[0]))
    return _create_import_plan(*args, **kwargs)  # type: ignore[arg-type]


class ImageryTilePlanningTests(unittest.TestCase):
    def test_pnoa_preparation_keeps_pixels_across_bounded_texture_files(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-0.4, 39.4, -0.3999, 39.4001),
            DatasetProduct.MDS02, 2.0, True, 1.0,
            projected_bounds_override=(ProjectedBounds(725000, 4370000, 725008, 4370004, 25830),),
            maximum_imagery_pixels=16,
        )
        pixels = np.repeat(((np.indices((4, 4)).sum(axis=0) % 2) * 255)[..., None], 3, axis=2)
        pixels = pixels.astype(np.uint8)
        calls = []

        class Client:
            def download_png(self, bounds, width, height, output_directory, filename, **kwargs):
                calls.append((bounds, width, height))
                assert width == height == 4
                assert (bounds.east - bounds.west) / width == 1
                path = output_directory / filename
                write_rgb_png(path, pixels)
                return path

        with TemporaryDirectory() as temporary:
            _, tiles = prepare_pnoa_imagery(
                ProductSelection("ign_pnoa", "PNOA_MA", DatasetKind.IMAGERY,
                                 SelectionMode.MANUAL, True),
                LayerRequest(DatasetKind.IMAGERY, 1.0), plan, Path(temporary),
                None, None, lambda: False, client=Client(),
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(sum(tile.width * tile.height for tile in tiles), 32)
            self.assertTrue(all(tile.gsd_metres == 1 for tile in tiles))
            for tile in tiles:
                with Image.open(tile.path) as image:
                    np.testing.assert_array_equal(np.asarray(image), pixels)

    def test_native_textures_exceed_total_budget_by_adding_tiles_not_resampling(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-5.635300, 42.961071, -5.516510, 43.027702),
            DatasetProduct.MDS02, 2.0, True, 0.25,
        )
        requests = plan_texture_tiles(plan, "pnoa")
        self.assertGreater(sum(tile.width * tile.height for tile in requests), 67_108_864)
        self.assertTrue(all(tile.gsd_metres == 0.25 for tile in requests))
        self.assertTrue(all(tile.width <= 4096 and tile.height <= 4096 for tile in requests))
        self.assertTrue(all(
            abs((tile.bounds.east - tile.bounds.west) / tile.width - 0.25) < 1e-10
            for tile in requests
        ))

    def test_creates_bounded_projected_tiles_for_pnoa(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-0.39, 39.46, -0.37, 39.48),
            DatasetProduct.MDT02,
            10.0,
            True,
            0.5,
        )

        requests = plan_imagery_tiles(plan)

        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request.bounds.epsg == 25830 for request in requests))
        self.assertTrue(all(request.width <= 4096 for request in requests))
        self.assertTrue(all(request.height <= 4096 for request in requests))
        self.assertEqual(
            [request.filename for request in requests],
            [
                "imagery_epsg25830_z0_r0_c0_0p5m.png",
                "imagery_epsg25830_z0_r1_c0_0p5m.png",
            ],
        )

    def test_creates_separate_requests_when_roi_crosses_utm_zones(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-0.02, 39.0, 0.02, 39.04),
            DatasetProduct.MDT02,
            10.0,
            True,
            2.0,
        )

        requests = plan_imagery_tiles(plan)

        self.assertEqual({request.bounds.epsg for request in requests}, {25830, 25831})
        self.assertEqual({request.zone_index for request in requests}, {0, 1})

    def test_uses_provider_prefix_without_changing_the_texture_grid(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-0.39, 39.46, -0.37, 39.48),
            DatasetProduct.MDT02,
            10.0,
            True,
            2.0,
        )

        generic = plan_texture_tiles(plan, "worldcover")
        legacy = plan_imagery_tiles(plan)

        self.assertEqual([tile.bounds for tile in generic], [tile.bounds for tile in legacy])
        self.assertTrue(all(tile.filename.startswith("worldcover_") for tile in generic))

    def test_returns_no_requests_when_imagery_is_disabled(self) -> None:
        plan = create_import_plan(
            BBoxWGS84(-0.39, 39.46, -0.37, 39.48),
            DatasetProduct.MDT02,
            10.0,
            False,
            None,
        )

        self.assertEqual(plan_imagery_tiles(plan), ())

    def test_exact_tiles_respect_the_selected_large_profile(self) -> None:
        large_limit = 268_435_456
        plan = create_import_plan(
            BBoxWGS84(0.677894, 42.490376, 0.764869, 42.557514),
            DatasetProduct.MDS02,
            2.0,
            True,
            0.5,
            maximum_elevation_samples=67_108_864,
            maximum_imagery_pixels=large_limit,
        )

        requests = plan_imagery_tiles(plan)
        exact_pixels = sum(request.width * request.height for request in requests)

        self.assertGreater(exact_pixels, 67_108_864)
        self.assertLessEqual(exact_pixels, large_limit)


if __name__ == "__main__":
    unittest.main()
