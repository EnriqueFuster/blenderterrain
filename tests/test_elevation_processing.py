from __future__ import annotations

import unittest

import numpy as np

from blender_terrain.core.crs import CRSInfo
from blender_terrain.core.elevation_processing import (
    _bilinear_resample,
    _mask_outside_region,
    _sample_sources,
)
from blender_terrain.core.grid import GridTile
from blender_terrain.core.projection import project_wgs84_to_utm
from blender_terrain.core.roi import PolygonWGS84, RegionOfInterest, closed_ring
from blender_terrain.io.elevation_window import ElevationWindowReader, write_elevation_window
from blender_terrain.models import ProjectedBounds


def test_native_and_foreign_crs_sources_both_contribute_to_the_terrain(tmp_path):
    from blender_terrain.core.elevation_processing import process_elevation_tiles
    from blender_terrain.core.planning import create_import_plan
    from blender_terrain.core.roi import BBoxWGS84

    left, right = tmp_path / 'left.npy', tmp_path / 'right.npy'
    write_elevation_window(left, np.full((2, 2), 10, np.float32),
                           ProjectedBounds(0, 0, 2, 2, 3857), -9999)
    # Both Mercator systems have the same x coordinates. Constant heights make
    # the small y reprojection irrelevant to the independently known answer.
    write_elevation_window(right, np.full((4, 2), 20, np.float32),
                           ProjectedBounds(2, -1, 4, 3, 3395), -32767)
    plan = create_import_plan(
        BBoxWGS84(0, 0, 0.000035932611365, 0.000017966305682), 'fixture',
        None, False, None, native_resolution_override=1, working_crs_epsg=3857,
        projected_bounds_override=(ProjectedBounds(0, 0, 4, 2, 3857),),
    )
    tiles = process_elevation_tiles((left, right), plan)
    assert len(tiles) == 1
    np.testing.assert_array_equal(tiles[0].data[:, 1], 10)
    np.testing.assert_array_equal(tiles[0].data[:, 3], 20)


class BilinearElevationTests(unittest.TestCase):
    def test_samples_sources_with_independent_half_pixel_origins(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            left_path = directory / "left.npy"
            right_path = directory / "right.npy"
            write_elevation_window(
                left_path,
                np.ones((2, 2), dtype=np.float32),
                ProjectedBounds(0.0, 0.0, 4.0, 4.0, 25830),
                -9999.0,
            )
            write_elevation_window(
                right_path,
                np.full((2, 2), 2.0, dtype=np.float32),
                ProjectedBounds(3.0, 0.0, 7.0, 4.0, 25830),
                -9999.0,
            )
            x, y = np.meshgrid(np.linspace(0.0, 7.0, 8), np.linspace(4.0, 0.0, 5))

            sampled = _sample_sources(
                (ElevationWindowReader(left_path), ElevationWindowReader(right_path)),
                ProjectedBounds(0.0, 0.0, 7.0, 4.0, 25830),
                x,
                y,
                "bilinear",
            )

            self.assertFalse(np.any(sampled.data == sampled.nodata))
            self.assertGreater(sampled.overlap_valid_pixels, 0)

    def test_uncovered_source_cells_remain_nodata(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "partial.npy"
            write_elevation_window(
                path,
                np.ones((2, 2), dtype=np.float32),
                ProjectedBounds(0.0, 0.0, 4.0, 4.0, 25830),
                -9999.0,
            )
            x, y = np.meshgrid(np.linspace(0.0, 6.0, 7), np.linspace(4.0, 0.0, 5))

            sampled = _sample_sources(
                (ElevationWindowReader(path),),
                ProjectedBounds(0.0, 0.0, 6.0, 4.0, 25830),
                x,
                y,
                "bilinear",
            )

            self.assertTrue(np.all(sampled.data[:, -2:] == sampled.nodata))

    def test_preserves_values_when_source_and_target_centres_match(self) -> None:
        source = np.array([[0.0, 10.0], [20.0, 30.0]], dtype=np.float32)

        result = _bilinear_resample(
            source, 0.0, 2.0, 1.0, ProjectedBounds(0, 0, 2, 2, 25830),
            2, 2, -9999.0,
        )

        np.testing.assert_array_equal(result, source)

    def test_interpolates_at_the_centre_of_four_source_cells(self) -> None:
        source = np.array([[0.0, 10.0], [20.0, 30.0]], dtype=np.float32)

        result = _bilinear_resample(
            source, 0.0, 2.0, 1.0, ProjectedBounds(0, 0, 2, 2, 25830),
            1, 1, -9999.0,
        )

        self.assertEqual(result[0, 0], 15.0)

    def test_renormalizes_weights_around_nodata(self) -> None:
        source = np.array([[-9999.0, 10.0], [20.0, 30.0]], dtype=np.float32)

        result = _bilinear_resample(
            source, 0.0, 2.0, 1.0, ProjectedBounds(0, 0, 2, 2, 25830),
            1, 1, -9999.0,
        )

        self.assertEqual(result[0, 0], 20.0)

    def test_polygon_mask_keeps_inside_nodes_and_removes_bbox_corners(self) -> None:
        crs = CRSInfo(25830, "ETRS89 / UTM zone 30N", "ETRS89", 30)
        region = RegionOfInterest(
            (
                PolygonWGS84(
                    closed_ring(((-3.1, 40.0), (-2.9, 40.0), (-3.0, 40.2)))
                ),
            )
        )
        projected = [
            project_wgs84_to_utm(longitude, latitude, crs)
            for longitude, latitude in region.polygons[0].exterior
        ]
        bounds = ProjectedBounds(
            min(point.easting for point in projected),
            min(point.northing for point in projected),
            max(point.easting for point in projected),
            max(point.northing for point in projected),
            crs.epsg,
        )
        tile = GridTile(0, 0, 0, 0, 20, 20, bounds)
        data = np.ones((21, 21), dtype=np.float32)

        _mask_outside_region(data, tile, -9999.0, region, crs)

        self.assertTrue(np.any(data == 1.0))
        self.assertTrue(np.any(data == -9999.0))
        self.assertEqual(data[0, 0], -9999.0)
        self.assertEqual(data[0, -1], -9999.0)


if __name__ == "__main__":
    unittest.main()
