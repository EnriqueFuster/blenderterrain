from __future__ import annotations

import pytest

from blender_terrain.catalog import DatasetKind, discover_candidates, load_bundled_catalog
from blender_terrain.core.roi import BBoxWGS84


def test_original_cdd_products_are_distinct_and_require_accounts():
    from blender_terrain.providers.portugal.elevation import PRODUCT_COLLECTIONS
    from blender_terrain.providers.registry import build_raster_acquirers

    catalog = load_bundled_catalog()
    assert len(PRODUCT_COLLECTIONS) == 10
    for pid in PRODUCT_COLLECTIONS:
        product = catalog.product(pid)
        assert product.selectable and product.capabilities.requires_auth
        assert product.provider_id == 'dgt_cdd'
    assert 'dgt_cdd' in build_raster_acquirers(('dgt_cdd',))


def test_portugal_ortho_is_selectable_only_for_mainland() -> None:
    catalog = load_bundled_catalog()
    product = catalog.product("PT_DGT_ORTOS_2025_WMS")
    assert product.capabilities.native_resolution_m == 0.25
    assert product.license.commercial_safe and not product.capabilities.requires_auth
    for roi, available in [
        (BBoxWGS84(-9.142, 38.721, -9.141, 38.722), True),
        (BBoxWGS84(-3.71, 40.41, -3.70, 40.42), False),
        (BBoxWGS84(-16.91, 32.65, -16.90, 32.66), False),
        (BBoxWGS84(-25.67, 37.74, -25.66, 37.75), False),
    ]:
        candidates = discover_candidates(catalog, roi, DatasetKind.IMAGERY)
        assert any(item.product.id == product.id for item in candidates.valid) is available


def test_dgt_ortho_download_masks_alpha_and_reuses_cache(tmp_path, monkeypatch) -> None:
    import io
    from urllib.parse import parse_qs, urlsplit

    import numpy as np
    from PIL import Image

    from blender_terrain.catalog import LayerRequest, ProductSelection, SelectionMode
    from blender_terrain.io.imagery_window import ImageryWindowReader
    from blender_terrain.models import ProjectedBounds
    from blender_terrain.providers.portugal.imagery import DgtImageryAcquirer
    from tests.test_geopf_wms import Opener, Response

    capabilities = b"""<WMS_Capabilities xmlns="http://www.opengis.net/wms" version="1.3.0">
      <Service><MaxWidth>4000</MaxWidth><MaxHeight>4000</MaxHeight></Service>
      <Capability><Request><GetMap><Format>image/png</Format></GetMap></Request>
      <Layer><CRS>EPSG:3763</CRS><Layer><Name>Ortos2025-RGB</Name></Layer>
      <Layer><Name>Ortos2025-IRG</Name></Layer></Layer></Capability></WMS_Capabilities>"""
    pixels = np.full((4, 4, 4), (0, 100, 210, 255), dtype=np.uint8)
    pixels[0, 0] = (0, 0, 0, 0)
    pixels[0, 1] = (0, 0, 0, 255)
    stream = io.BytesIO()
    Image.fromarray(pixels).save(stream, format="PNG")
    opener = Opener([Response(capabilities, "text/xml"), Response(stream.getvalue(), "image/png")])
    bounds = ProjectedBounds(0, 0, 1, 1, 3763)
    monkeypatch.setattr(
        "blender_terrain.providers.wms_imagery.project_work_area_bounds", lambda area: bounds
    )
    product = load_bundled_catalog().product("PT_DGT_ORTOS_2025_WMS")
    selection = ProductSelection(
        product.provider_id, product.id, DatasetKind.IMAGERY, SelectionMode.MANUAL, True
    )
    roi = BBoxWGS84(-9.142, 38.721, -9.141, 38.722)
    service = DgtImageryAcquirer(opener=opener)
    acquired = service.acquire(selection, LayerRequest(DatasetKind.IMAGERY), roi, tmp_path)
    reader = ImageryWindowReader(acquired.paths[0])
    assert reader.georeference.epsg == 3763 and reader.georeference.pixel_width == 0.25
    assert reader.metadata.bands == ("B04", "B03", "B02")
    np.testing.assert_array_equal(reader.data[1, 1], [0, 100, 210])
    np.testing.assert_array_equal(reader.data[0, 1], [0, 0, 0])
    assert np.all(reader.data[0, 0] == reader.metadata.nodata)
    params = parse_qs(urlsplit(opener.requests[1].full_url).query)
    assert params["LAYERS"] == ["Ortos2025-RGB"]
    assert params["CRS"] == ["EPSG:3763"] and params["BBOX"] == ["0.0,0.0,1.0,1.0"]
    repeated = service.acquire(selection, LayerRequest(DatasetKind.IMAGERY), roi, tmp_path)
    assert repeated.cached_count == 1
    assert len(opener.requests) == 2
    from blender_terrain.errors import JobCancelled, UserInputError

    with pytest.raises(UserInputError, match="resolution"):
        service.acquire(selection, LayerRequest(DatasetKind.IMAGERY, 0.1), roi, tmp_path)
    with pytest.raises(JobCancelled):
        service.acquire(
            selection,
            LayerRequest(DatasetKind.IMAGERY),
            roi,
            tmp_path,
            cancellation_requested=lambda: True,
        )


def test_wms_registered_processor_reprojects_before_delivery(tmp_path, monkeypatch):
    import importlib
    from types import SimpleNamespace

    from blender_terrain.catalog import (
        AcquisitionPlan,
        AcquisitionRequest,
        LayerRequest,
        ProductSelection,
        SelectionBundle,
        SelectionMode,
    )
    from blender_terrain.core.acquisition import AcquiredRasterLayer
    from blender_terrain.core.imagery_processing import ProcessedImageryTile
    from blender_terrain.models import ProjectedBounds

    imagery = importlib.import_module("blender_terrain.jobs.imagery")
    catalog = load_bundled_catalog()
    product = catalog.product("PT_DGT_ORTOS_2025_WMS")
    roi = BBoxWGS84(-9.142, 38.721, -9.141, 38.722)
    selection = ProductSelection(
        product.provider_id, product.id, DatasetKind.IMAGERY, SelectionMode.MANUAL, True
    )
    plan = AcquisitionPlan(
        AcquisitionRequest(roi, (LayerRequest(DatasetKind.IMAGERY, 0.25),)),
        SelectionBundle((selection,)),
    )
    acquired = AcquiredRasterLayer(
        product.provider_id, product.id, DatasetKind.IMAGERY, (tmp_path / "source-in-3763.npy",)
    )
    projected = ProcessedImageryTile(
        tmp_path / "texture.png", ProjectedBounds(1, 1, 2, 2, 32629), 4, 4, 0.25
    )
    calls = []

    def processor(paths, import_plan, output_directory, progress_callback, cancellation_requested):
        calls.append(paths)
        return (projected,)

    monkeypatch.setattr(imagery, "imagery_processor", lambda product_id: processor)
    monkeypatch.setattr(imagery, "geographic_source_bounds", lambda import_plan: roi)
    result = imagery.prepare_confirmed_imagery(
        plan,
        catalog,
        SimpleNamespace(),
        tmp_path,
        tmp_path / "textures",
        acquirer_factory=lambda ids: {
            product.provider_id: SimpleNamespace(
                acquire=lambda *args: acquired,
            )
        },
    )
    assert calls == [acquired.paths]
    assert result.tiles == (projected,)
