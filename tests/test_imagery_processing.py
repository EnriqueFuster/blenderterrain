from pathlib import Path

import numpy as np
import pytest

from blender_terrain.core import BBoxWGS84, create_import_plan, geographic_source_bounds
from blender_terrain.core.imagery_processing import (
    _natural_colour_rgb,
    process_imagery_windows,
)
from blender_terrain.errors import NoCoverageError
from blender_terrain.io.imagery_window import write_imagery_window
from blender_terrain.io.png_validation import validate_png
from blender_terrain.models import ProjectedBounds
from blender_terrain.providers.worldwide.worldcover import process_worldcover_imagery


def test_worldcover_uses_a_fixed_contrast_preserving_colour_stretch() -> None:
    reflectance = np.array(
        [[0.0, 0.02, 0.05], [0.10, 0.20, 0.40], [0.50, 0.50, 0.50]],
        dtype=np.float32,
    )

    rgb = _natural_colour_rgb(reflectance)

    assert rgb.dtype == np.uint8
    assert rgb[0].tolist() == [0, 0, 80]
    assert rgb[1].tolist() == [126, 182, 255]
    assert rgb[2].tolist() == [255, 255, 255]


def test_reprojects_rgbnir_window_to_planned_png(tmp_path: Path) -> None:
    roi = BBoxWGS84(2.34, 48.85, 2.341, 48.851)
    plan = create_import_plan(
        roi,
        "GEDTM30_V11",
        30.0,
        True,
        10.0,
        native_resolution_override=30.0,
        use_global_utm=True,
    )
    source_bounds = geographic_source_bounds(plan)
    padding = 0.001
    bounds = ProjectedBounds(
        source_bounds.west - padding,
        source_bounds.south - padding,
        source_bounds.east + padding,
        source_bounds.north + padding,
        4326,
    )
    data = np.empty((64, 64, 4), dtype=np.float32)
    data[:] = (0.05, 0.10, 0.20, 0.30)
    source = tmp_path / "rgbnir.npy"
    write_imagery_window(source, data, bounds, 0.0, ("B02", "B03", "B04", "B08"))

    outputs = process_worldcover_imagery((source,), plan, tmp_path / "output")

    assert outputs
    for output in outputs:
        validate_png(output.path, output.width, output.height)
        assert output.bounds.epsg == plan.work_areas[0].crs.epsg


def test_preserves_uint8_orthophoto_samples_without_reflectance_stretch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    roi = BBoxWGS84(8.53, 47.36, 8.531, 47.361)
    plan = create_import_plan(
        roi,
        "CH_SWISSALTI3D",
        2.0,
        True,
        2.0,
        native_resolution_override=0.5,
        working_crs_epsg=2056,
    )
    bounds = plan.grids[0].bounds
    source = tmp_path / "swissimage.npy"
    write_imagery_window(
        source,
        np.full((64, 64, 3), (12.0, 96.0, 220.0), np.float32),
        bounds,
        -9999.0,
        ("B04", "B03", "B02"),
    )

    def unexpected_transform(*args, **kwargs):
        pytest.fail('Matching source and destination CRS must not create a transformer')

    monkeypatch.setattr('pyproj.Transformer.from_crs', unexpected_transform)
    outputs = process_imagery_windows(
        (source,),
        plan,
        tmp_path / "output",
        "swissimage",
        sample_encoding="uint8",
    )

    from PIL import Image

    pixels = np.asarray(Image.open(outputs[0].path).convert("RGB"))
    assert np.all(pixels == (12, 96, 220))


def test_accepts_partial_worldcover_and_rejects_an_entirely_uncovered_grid(
    tmp_path: Path,
) -> None:
    roi = BBoxWGS84(2.34, 48.85, 2.342, 48.852)
    plan = create_import_plan(
        roi,
        "GEDTM30_V11",
        30.0,
        True,
        10.0,
        native_resolution_override=30.0,
        use_global_utm=True,
    )
    source_bounds = geographic_source_bounds(plan)
    partial_bounds = ProjectedBounds(
        source_bounds.west,
        source_bounds.south,
        (source_bounds.west + source_bounds.east) / 2.0,
        source_bounds.north,
        4326,
    )
    partial = tmp_path / "partial.npy"
    write_imagery_window(
        partial,
        np.full((32, 32, 4), 0.15, np.float32),
        partial_bounds,
        0.0,
        ("B02", "B03", "B04", "B08"),
    )

    outputs = process_worldcover_imagery((partial,), plan, tmp_path / "partial-output")
    assert outputs

    outside = tmp_path / "outside.npy"
    write_imagery_window(
        outside,
        np.full((8, 8, 4), 0.15, np.float32),
        ProjectedBounds(-20.0, -20.0, -19.0, -19.0, 4326),
        0.0,
        ("B02", "B03", "B04", "B08"),
    )
    with pytest.raises(NoCoverageError, match="no usable pixels"):
        process_worldcover_imagery((outside,), plan, tmp_path / "outside-output")


def test_sentinel_scene_classification_masks_cloud_pixels(tmp_path: Path) -> None:
    roi = BBoxWGS84(-0.01, 51.0, 0.01, 51.02)
    plan = create_import_plan(
        roi,
        "GEDTM30_V11",
        30.0,
        True,
        10.0,
        native_resolution_override=30.0,
        use_global_utm=True,
    )
    geographic_bounds = geographic_source_bounds(plan)
    bounds = ProjectedBounds(
        geographic_bounds.west,
        geographic_bounds.south,
        geographic_bounds.east,
        geographic_bounds.north,
        4326,
    )
    data = np.full((32, 32, 4), (0.1, 0.2, 0.3, 9.0), np.float32)
    source = tmp_path / "sentinel.npy"
    write_imagery_window(source, data, bounds, 0.0, ("B02", "B03", "B04", "SCL"))

    with pytest.raises(NoCoverageError, match="no usable pixels"):
        process_worldcover_imagery((source,), plan, tmp_path / "cloud-output")

    clear = tmp_path / "sentinel-clear.npy"
    clear_data = np.full((32, 32, 4), (0.1, 0.2, 0.3, 4.0), np.float32)
    write_imagery_window(clear, clear_data, bounds, 0.0, ("B02", "B03", "B04", "SCL"))

    outputs = process_imagery_windows(
        (source, clear), plan, tmp_path / "filled-output", "sentinel2_l2a"
    )

    assert outputs
    assert all(output.path.is_file() for output in outputs)


def test_orthophoto_mosaic_preserves_pixels_priority_and_nodata(tmp_path: Path) -> None:
    from PIL import Image

    from blender_terrain.core.imagery import plan_texture_tiles

    plan = create_import_plan(
        BBoxWGS84(8.53, 47.36, 8.531, 47.361), "CH_SWISSALTI3D",
        2.0, True, 2.0, native_resolution_override=0.5, working_crs_epsg=2056,
    )
    request = plan_texture_tiles(plan, "mosaic")[0]
    first = np.full((request.height, request.width, 3), (12, 96, 220), np.float32)
    first[:, :request.width // 2] = -9999
    fallback = np.full_like(first, (51, 72, 93))
    paths = (tmp_path / "first.npy", tmp_path / "fallback.npy")
    for path, pixels in zip(paths, (first, fallback), strict=True):
        write_imagery_window(path, pixels, request.bounds, -9999, ("B04", "B03", "B02"))

    outputs = process_imagery_windows(
        paths, plan, tmp_path / "output", "mosaic", sample_encoding="uint8",
    )

    with Image.open(outputs[0].path) as image:
        actual = np.asarray(image)
    assert actual.shape == (request.height, request.width, 3)
    assert np.all(actual[:, :request.width // 2] == (51, 72, 93))
    assert np.all(actual[:, request.width // 2:] == (12, 96, 220))
