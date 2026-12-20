import pytest

from blender_terrain.catalog.territories import load_world_territories, territories_at_point


@pytest.mark.parametrize("longitude,latitude,expected", [
    (7.425, 46.935, "CH"), (-5.35, 35.15, "MA"), (-58.38, -34.60, "AR"),
    (-70.67, -33.45, "CL"), (151.21, -33.87, "AU"), (178.45, -18.14, "FJ"),
    (-171.76, -13.83, "WS"), (-16.25, 28.46, "ES"),
])
def test_worldwide_administrative_points(longitude, latitude, expected):
    assert expected in {item.iso_a2 for item in territories_at_point(longitude, latitude)}


def test_world_map_preserves_separate_components_without_assigning_open_ocean():
    assert territories_at_point(-150, 0) == ()
    world = load_world_territories()
    assert len(world) == 258
    assert sum(len(t.components) for t in world) == 4274
    assert load_world_territories() is world
