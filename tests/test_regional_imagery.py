"""Regional Portuguese imagery uses the shared bounded WMS path."""

from pathlib import Path

import pytest

from blender_terrain.errors import ProviderContractChanged
from blender_terrain.io.wms_capabilities import parse_wms_capabilities


def test_optional_wms_limits_use_explicit_client_bound():
    xml = b"""<WMS_Capabilities xmlns="http://www.opengis.net/wms" version="1.3.0">
    <Service/><Capability><Request><GetMap><Format>image/png</Format></GetMap></Request>
    <Layer><CRS>EPSG:5016</CRS><Layer><Name>Ortos</Name></Layer></Layer>
    </Capability></WMS_Capabilities>"""
    with pytest.raises(ProviderContractChanged):
        parse_wms_capabilities(xml, "Ortos")
    caps = parse_wms_capabilities(xml, "Ortos", maximum_dimension_if_unspecified=2048)
    assert caps.max_width == caps.max_height == 2048
    assert caps.crs == ("EPSG:5016",)
    invalid = xml.replace(b"<Service/>", b"<Service><MaxWidth>0</MaxWidth></Service>")
    with pytest.raises(ProviderContractChanged):
        parse_wms_capabilities(invalid, "Ortos", maximum_dimension_if_unspecified=2048)


def test_madeira_catalog_does_not_offer_mainland_or_selvagens():
    from blender_terrain.catalog import DatasetKind, discover_candidates, load_bundled_catalog
    from blender_terrain.core.roi import BBoxWGS84

    catalog = load_bundled_catalog()
    product = catalog.product("PT_MADEIRA_ORTOS_2023_WMS")
    assert product.capabilities.native_resolution_m == 0.1
    assert product.wms.crs_epsg == 5016
    for roi, available in [
        (BBoxWGS84(-16.91, 32.65, -16.90, 32.66), True),
        (BBoxWGS84(-16.34, 33.05, -16.33, 33.06), True),
        (BBoxWGS84(-16.53, 32.55, -16.52, 32.56), True),
        (BBoxWGS84(-9.142, 38.721, -9.141, 38.722), False),
        (BBoxWGS84(-15.87, 30.14, -15.86, 30.15), False),
    ]:
        candidates = discover_candidates(catalog, roi, DatasetKind.IMAGERY)
        assert any(c.product.id == product.id for c in candidates.valid) == available, roi


def test_real_madeira_capabilities_fixture():
    xml = (Path(__file__).parent / "fixtures/madeira_ortho_capabilities.xml").read_bytes()
    caps = parse_wms_capabilities(xml, "Ortos", maximum_dimension_if_unspecified=2048)
    assert "EPSG:5016" in caps.crs and "image/png" in caps.formats


@pytest.mark.parametrize(
    "provider_id,product_id,epsg,coordinates,fixture",
    [
        (
            "madeira_drote",
            "PT_MADEIRA_ORTOS_2023_WMS",
            5016,
            (-16.91, 32.65, -16.90, 32.66),
            "madeira_ortho_capabilities.xml",
        ),
        (
            "azores_sraac",
            "PT_AZORES_FLO_ORTHO_2024_WMS",
            5014,
            (-31.146, 39.458, -31.144, 39.460),
            "azores_flores_ortho_capabilities.xml",
        ),
        (
            "azores_sraac",
            "PT_AZORES_SMG_ORTHO_2024_WMS",
            5015,
            (-25.666, 37.743, -25.664, 37.745),
            "azores_smg_ortho_capabilities.xml",
        ),
    ],
)
def test_regional_acquisition_preserves_crs_alpha_and_cache(
    tmp_path,
    monkeypatch,
    provider_id,
    product_id,
    epsg,
    coordinates,
    fixture,
):
    import io

    import numpy as np
    from PIL import Image

    from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
    from blender_terrain.core.roi import BBoxWGS84
    from blender_terrain.io.imagery_window import ImageryWindowReader
    from blender_terrain.models import ProjectedBounds
    from blender_terrain.providers.portugal.imagery import (
        AzoresImageryAcquirer,
        MadeiraImageryAcquirer,
    )
    from tests.test_geopf_wms import Opener, Response

    pixels = np.full((4, 4, 4), (0, 100, 200, 255), dtype=np.uint8)
    pixels[0, 0] = (0, 0, 0, 0)
    stream = io.BytesIO()
    Image.fromarray(pixels).save(stream, "PNG")
    caps = (Path(__file__).parent / "fixtures" / fixture).read_bytes()
    client = Opener([Response(caps, "text/xml"), Response(stream.getvalue(), "image/png")])
    monkeypatch.setattr(
        "blender_terrain.providers.wms_imagery.project_work_area_bounds",
        lambda area: ProjectedBounds(0, 0, 0.4, 0.4, epsg),
    )
    selection = ProductSelection(
        provider_id,
        product_id,
        DatasetKind.IMAGERY,
        SelectionMode.MANUAL,
        True,
    )
    roi = BBoxWGS84(*coordinates)
    cls = MadeiraImageryAcquirer if provider_id == "madeira_drote" else AzoresImageryAcquirer
    service = cls(opener=client)
    first = service.acquire(selection, LayerRequest(DatasetKind.IMAGERY, 0.1), roi, tmp_path)
    reader = ImageryWindowReader(first.paths[0])
    data, _ = reader.read_bounds(ProjectedBounds(0, 0, 0.4, 0.4, epsg))
    assert reader.georeference.epsg == epsg and reader.georeference.pixel_width == 0.1
    assert np.all(data[0, 0] == -9999)
    assert data[1, 1].tolist() == [0, 100, 200]
    repeat = service.acquire(selection, LayerRequest(DatasetKind.IMAGERY, 0.1), roi, tmp_path)
    assert repeat.cached_count == 1 and len(client.requests) == 2
    assert any(path.suffix == ".png" for path in first.auxiliary_paths)


@pytest.mark.parametrize(
    "key,longitude,latitude",
    [
        ("SMG", -25.665, 37.744),
        ("SMA", -25.145, 36.951),
        ("TER", -27.225, 38.657),
        ("GRA", -28.005, 39.085),
        ("SJO", -28.210, 38.676),
        ("PIC", -28.523, 38.534),
        ("FAI", -28.651, 38.556),
        ("FLO", -31.145, 39.459),
        ("COR", -31.113, 39.704),
    ],
)
def test_azores_island_selection_and_native_crs(key, longitude, latitude):
    from blender_terrain.catalog import DatasetKind, discover_candidates, load_bundled_catalog
    from blender_terrain.core.roi import BBoxWGS84

    roi = BBoxWGS84(longitude - 0.0005, latitude - 0.0005, longitude + 0.0005, latitude + 0.0005)
    candidates = discover_candidates(load_bundled_catalog(), roi, DatasetKind.IMAGERY)
    regional = [
        candidate.product
        for candidate in candidates.valid
        if candidate.product.provider_id == "azores_sraac"
    ]
    assert [product.id for product in regional] == [f"PT_AZORES_{key}_ORTHO_2024_WMS"]
    assert regional[0].wms.crs_epsg == (5014 if key in {"FLO", "COR"} else 5015)


def test_sao_jorge_search_scope_excludes_eastern_pico():
    from blender_terrain.catalog import DatasetKind, discover_candidates, load_bundled_catalog
    from blender_terrain.core.roi import BBoxWGS84

    candidates = discover_candidates(
        load_bundled_catalog(), BBoxWGS84(-28.13, 38.52, -28.12, 38.53), DatasetKind.IMAGERY
    )
    assert "PT_AZORES_SJO_ORTHO_2024_WMS" not in {c.product.id for c in candidates.valid}
