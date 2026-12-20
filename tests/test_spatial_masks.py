import pytest

from blender_terrain.core.roi import BBoxWGS84, RegionOfInterest
from blender_terrain.core.spatial import PolygonMask


def rectangle(west, south, east, north):
    return PolygonMask.from_region(RegionOfInterest.from_bbox(BBoxWGS84(west, south, east, north)))


def test_adjacent_sources_union_covers_the_roi_and_counts_overlap_once():
    # 100 cells: first 60, second 45, overlap 5.
    roi = rectangle(0, 0, 10, 10)
    first = rectangle(0, 0, 6, 10)
    second = rectangle(5.5, 0, 10, 10)
    assert first.intersection(second).planar_area == pytest.approx(5)
    union = first.union(second)
    assert union.planar_area == pytest.approx(100)
    assert roi.difference(union).is_empty
    assert union.covers(roi)


def test_holes_contact_and_disconnected_parts():
    roi = rectangle(0, 0, 10, 10)
    hole = rectangle(4, 4, 5, 5)
    mask = roi.difference(hole)
    assert mask.planar_area == pytest.approx(99)
    assert not mask.covers(roi)
    assert mask.intersection(hole).is_empty
    assert rectangle(10, 0, 11, 10).intersection(roi).is_empty
    assert rectangle(10, 10, 11, 11).intersection(roi).is_empty
    assert mask.union(hole).covers(roi)


def test_equal_bbox_polygons_and_holes_have_distinct_spatial_relations():
    triangle = PolygonMask.from_region(
        RegionOfInterest.from_geojson_geometry(
            {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [0, 10], [0, 0]]]}
        )
    )
    square = rectangle(0, 0, 10, 10)
    source = rectangle(8, 8, 9, 9)
    assert square.intersection(source).planar_area == pytest.approx(1)
    assert triangle.intersection(source).is_empty


def test_ring_orientation_does_not_change_holes_and_islands():
    geometry = {
        "type": "MultiPolygon",
        "coordinates": [
            [
                [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]],
                [[2, 2], [8, 2], [8, 8], [2, 8], [2, 2]],
            ],
            [[[3, 3], [4, 3], [4, 4], [3, 4], [3, 3]]],
        ],
    }
    mask = PolygonMask.from_region(RegionOfInterest.from_geojson_geometry(geometry))
    assert mask.planar_area == pytest.approx(65)
    assert mask.covers(rectangle(3, 3, 4, 4))
    assert mask.intersection(rectangle(5, 5, 6, 6)).is_empty


def test_antimeridian_components_do_not_fill_the_ocean_between_them():
    mask = rectangle(179, -18, 180, -17).union(rectangle(-180, -18, -179, -17))
    assert mask.planar_area == pytest.approx(2)
    assert mask.intersection(rectangle(-170, -18, 170, -17)).is_empty
