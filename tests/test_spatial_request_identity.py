from dataclasses import replace

import pytest

from blender_terrain.catalog import (
    AcquisitionRequest,
    DatasetKind,
    LayerRequest,
    discover_candidates,
    load_bundled_catalog,
)
from blender_terrain.core.roi import BBoxWGS84, RegionOfInterest
from blender_terrain.errors import SelectionError


def test_geometry_changes_request_identity_without_changing_bounds():
    bounds = BBoxWGS84(0, 0, 2, 2)
    rectangle = RegionOfInterest.from_bbox(bounds)
    triangle = RegionOfInterest.from_geojson_geometry({
        "type": "Polygon", "coordinates": [[[0, 0], [2, 0], [0, 2], [0, 0]]]
    })
    first = AcquisitionRequest(bounds, (LayerRequest(DatasetKind.DTM),), region=rectangle)
    second = replace(first, region=triangle)
    assert first.roi == second.roi
    assert first != second
    assert first.region.fingerprint != second.region.fingerprint


def test_legacy_bbox_request_is_normalized_to_a_rectangular_region():
    bounds = BBoxWGS84(0, 0, 2, 2)
    request = AcquisitionRequest(bounds, (LayerRequest(DatasetKind.DTM),))
    assert request.geometry == RegionOfInterest.from_bbox(bounds)
    with pytest.raises(SelectionError, match="bounds"):
        replace(request, region=RegionOfInterest.from_bbox(BBoxWGS84(0, 0, 1, 1)))


def test_candidates_retain_user_polygon_instead_of_only_its_envelope():
    region = RegionOfInterest.from_geojson_geometry({
        "type": "Polygon", "coordinates": [[[7.42, 46.93], [7.43, 46.93],
                                              [7.42, 46.94], [7.42, 46.93]]]
    })
    result = discover_candidates(load_bundled_catalog(), region, DatasetKind.DTM)
    assert result.roi == region.bounds
    assert result.region == region


def test_polygon_candidates_cannot_be_replaced_by_same_bbox_snapshot():
    from blender_terrain.catalog import (
        ProductSelection,
        SelectionBundle,
        SelectionMode,
        create_acquisition_plan,
    )

    region = RegionOfInterest.from_geojson_geometry({
        "type": "Polygon", "coordinates": [[[0, 0], [2, 0], [0, 2], [0, 0]]]
    })
    catalog = load_bundled_catalog()
    candidates = discover_candidates(catalog, region, DatasetKind.DTM)
    product = candidates.valid[0].product
    selections = SelectionBundle((ProductSelection(
        product.provider_id, product.id, DatasetKind.DTM, SelectionMode.MANUAL, True
    ),))
    request = AcquisitionRequest(region.bounds, (LayerRequest(DatasetKind.DTM),), region=region)
    with pytest.raises(SelectionError, match="stale"):
        create_acquisition_plan(request, selections, (
            discover_candidates(catalog, region.bounds, DatasetKind.DTM),
        ))
    assert create_acquisition_plan(request, selections, (candidates,)).request.geometry == region


def test_job_roundtrip_preserves_request_geometry_and_fingerprint():
    from uuid import uuid4

    from blender_terrain.catalog import (
        AcquisitionPlan,
        ProductSelection,
        SelectionBundle,
        SelectionMode,
    )
    from blender_terrain.jobs.acquisition_job import AcquisitionJob

    region = RegionOfInterest.from_geojson_geometry({
        "type": "Polygon", "coordinates": [[[0, 0], [2, 0], [0, 2], [0, 0]]]
    })
    plan = AcquisitionPlan(
        AcquisitionRequest(region.bounds, (LayerRequest(DatasetKind.DTM),), region=region),
        SelectionBundle((ProductSelection(
            "openlandmap", "GEDTM30_V11", DatasetKind.DTM, SelectionMode.MANUAL, True
        ),)),
    )
    job = AcquisitionJob(str(uuid4()), str(uuid4()), plan)
    restored = AcquisitionJob.from_dict(job.to_dict())
    assert restored == job
    assert restored.plan.request.geometry.fingerprint == region.fingerprint
