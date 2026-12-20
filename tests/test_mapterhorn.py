"""Numerical decoding, provenance masks and common elevation integration."""

import io

import numpy as np
import pytest
from PIL import Image

from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.errors import JobCancelled, NoCoverageError


def test_terrarium_decoding_includes_negative_zero_and_fractional_heights():
    from blender_terrain.providers.worldwide.mapterhorn import decode_terrarium

    rgb = np.array([[[127, 255, 0], [128, 0, 0], [128, 1, 128]]], dtype=np.uint8)
    assert decode_terrarium(rgb).tolist() == [[-1.0, 0.0, 1.5]]


def test_projected_raster_reprojects_through_existing_pipeline(tmp_path):
    from blender_terrain.core import create_import_plan, process_elevation_tiles
    from blender_terrain.io.elevation_window import write_elevation_window
    from blender_terrain.models import ProjectedBounds

    roi = BBoxWGS84(-9.142, 38.721, -9.141, 38.722)
    plan = create_import_plan(
        roi, "COPERNICUS_GLO30_2021", 30.0, False, None, native_resolution_override=30.0
    )
    path = tmp_path / "source.npy"
    write_elevation_window(
        path,
        np.full((100, 100), 123.5, np.float32),
        ProjectedBounds(-1019000, 4680000, -1016000, 4684000, 3857),
        -9999,
    )
    result = process_elevation_tiles((path,), plan)
    assert result and all(np.all(tile.data == 123.5) for tile in result)
    assert all(tile.tile.bounds.epsg == 32629 for tile in result)


def test_source_coverage_includes_lisbon_and_madeira_but_not_azores_or_spain():
    from blender_terrain.providers.worldwide.mapterhorn import source_coverage

    mainland = source_coverage("pt", BBoxWGS84(-9.142, 38.721, -9.141, 38.722))
    madeira = source_coverage("ptmadeira", BBoxWGS84(-16.91, 32.65, -16.89, 32.67))
    assert mainland.contains_xy(
        np.array([-9.1415, -3.70]), np.array([38.7215, 40.41])
    ).tolist() == [True, False]
    assert madeira.contains_xy(np.array([-16.90, -25.67]), np.array([32.66, 37.75])).tolist() == [
        True,
        False,
    ]


def test_point_mask_respects_holes_and_boundaries():
    from blender_terrain.core.roi import RegionOfInterest
    from blender_terrain.core.spatial import PolygonMask

    region = RegionOfInterest.from_geojson_geometry(
        {
            "type": "Polygon",
            "coordinates": [
                [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]],
                [[1, 1], [1, 3], [3, 3], [3, 1], [1, 1]],
            ],
        }
    )
    mask = PolygonMask.from_region(region)
    assert mask.contains_xy(np.array([0, 0.5, 2, 5]), np.array([0, 0.5, 2, 2])).tolist() == [
        True,
        True,
        False,
        False,
    ]


def test_acquirer_keeps_originals_reuses_cache_and_cancels(tmp_path):
    from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
    from blender_terrain.io.bigtiff_tiles import PixelWindow
    from blender_terrain.io.elevation_window import ElevationWindowReader
    from blender_terrain.providers.worldwide.mapterhorn import MapterhornAcquirer
    from tests.test_geopf_wms import Response

    class Opener:
        calls = 0

        def open(self, request, timeout):
            self.calls += 1
            pixels = np.full((512, 512, 3), (128, 25, 128), np.uint8)
            data = io.BytesIO()
            Image.fromarray(pixels).save(data, "WEBP", lossless=True)
            return Response(data.getvalue(), "image/webp")

    client = Opener()
    selection = ProductSelection(
        "mapterhorn", "PT_MAPTERHORN_MDT", DatasetKind.DTM, SelectionMode.MANUAL, True
    )
    request = LayerRequest(DatasetKind.DTM, 0.5)
    roi = BBoxWGS84(-9.142, 38.721, -9.141, 38.722)
    acquirer = MapterhornAcquirer(opener=client)
    events = []
    first = acquirer.acquire(selection, request, roi, tmp_path, progress_callback=events.append)
    assert first.paths and first.cached_count == 0
    for path in first.paths:
        reader = ElevationWindowReader(path)
        assert reader.georeference.epsg == 3857
        data, _ = reader.read_bounds(reader.georeference.window_bounds(PixelWindow(0, 0, 512, 512)))
        assert np.any(data == 25.5)
    calls = client.calls
    second = acquirer.acquire(selection, request, roi, tmp_path)
    assert second.cached_count == len(first.paths) and client.calls == calls
    assert any(path.suffix == ".webp" for path in first.auxiliary_paths)
    assert events and all(0 <= event.file_index < event.file_count for event in events)
    shifted = acquirer.acquire(
        selection, request, BBoxWGS84(-9.1419, 38.7211, -9.1411, 38.7219), tmp_path
    )
    assert shifted.cached_count == len(shifted.paths) and client.calls == calls
    for path in first.auxiliary_paths:
        if path.suffix == ".webp":
            path.unlink()
    assert acquirer.acquire(selection, request, roi, tmp_path).cached_count == len(first.paths)
    with pytest.raises(JobCancelled):
        acquirer.acquire(selection, request, roi, tmp_path, cancellation_requested=lambda: True)
    with pytest.raises(NoCoverageError):
        acquirer.acquire(selection, request, BBoxWGS84(-3.71, 40.41, -3.70, 40.42), tmp_path)


def test_catalog_exposes_only_appropriate_portuguese_terrain():
    from blender_terrain.catalog import DatasetKind, discover_candidates, load_bundled_catalog

    catalog = load_bundled_catalog()
    for roi, expected in (
        (BBoxWGS84(-9.142, 38.721, -9.141, 38.722), {"PT_MAPTERHORN_MDT"}),
        (BBoxWGS84(-16.91, 32.65, -16.90, 32.66), {"PT_MAPTERHORN_MADEIRA_MDT"}),
        (BBoxWGS84(-25.67, 37.74, -25.66, 37.75), set()),
        (BBoxWGS84(-3.71, 40.41, -3.70, 40.42), set()),
    ):
        candidates = discover_candidates(catalog, roi, DatasetKind.DTM)
        assert {
            candidate.product.id
            for candidate in candidates.valid
            if candidate.product.provider_id == "mapterhorn"
        } == expected


def test_invalid_webp_is_not_published_to_cache(tmp_path):
    from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
    from blender_terrain.errors import DownloadIntegrityError
    from blender_terrain.providers.worldwide.mapterhorn import MapterhornAcquirer
    from tests.test_geopf_wms import Opener, Response

    client = Opener([Response(b"not a WebP tile", "image/webp")])
    selection = ProductSelection(
        "mapterhorn", "PT_MAPTERHORN_MDT", DatasetKind.DTM, SelectionMode.MANUAL, True
    )
    with pytest.raises(DownloadIntegrityError):
        MapterhornAcquirer(opener=client).acquire(
            selection,
            LayerRequest(DatasetKind.DTM),
            BBoxWGS84(-9.142, 38.721, -9.141, 38.722),
            tmp_path,
        )
    assert not list(tmp_path.rglob("*.npy")) and not list(tmp_path.rglob("*.part"))
