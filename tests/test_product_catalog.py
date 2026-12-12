from __future__ import annotations

from importlib.resources import files as resource_files

import pytest

from blender_terrain.catalog import (
    Coverage,
    CoverageMatch,
    DatasetKind,
    ImplementationStatus,
    SemanticConfidence,
    load_bundled_catalog,
    loader,
)
from blender_terrain.catalog.loader import load_catalog_documents
from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.providers.spain.cnig_models import DatasetProduct


def test_catalog_contains_existing_spanish_products() -> None:
    catalog = load_bundled_catalog()
    spanish_ids = {
        product.id for product in catalog.products if product.jurisdiction == "ES"
    }

    assert spanish_ids == {product.value for product in DatasetProduct}
    assert all(catalog.product(product_id).selectable for product_id in spanish_ids)


def test_bundled_catalog_uses_its_runtime_package_namespace(monkeypatch) -> None:
    requested: list[str] = []

    def capture(anchor: str):
        requested.append(anchor)
        return resource_files(anchor)

    monkeypatch.setattr(loader, "files", capture)

    load_bundled_catalog.cache_clear()
    try:
        first = load_bundled_catalog()
        for _ in range(10):
            assert load_bundled_catalog() == first
    finally:
        load_bundled_catalog.cache_clear()
    assert requested == [f"{loader.__package__}.data"], (
        "Repeated UI reads must not reopen TOML files"
    )


def test_global_product_semantics_cannot_confuse_dtm_and_dsm() -> None:
    catalog = load_bundled_catalog()
    gedtm = catalog.product("GEDTM30_V11")
    glo30 = catalog.product("COPERNICUS_GLO30_2021")
    worldcover = catalog.product("ESA_WORLDCOVER_S2_2021")
    gebco = catalog.product("GEBCO_2026")

    assert gedtm.capabilities.kind is DatasetKind.DTM
    assert gedtm.capabilities.semantics is SemanticConfidence.MODELLED_DTM
    assert gedtm.capabilities.uncertainty_available
    assert glo30.capabilities.kind is DatasetKind.DSM
    assert glo30.capabilities.semantics is SemanticConfidence.DSM
    assert worldcover.capabilities.kind is DatasetKind.IMAGERY
    assert worldcover.version == "2021"
    sentinel = catalog.product("SENTINEL2_L2A")
    assert sentinel.capabilities.kind is DatasetKind.IMAGERY
    assert sentinel.capabilities.temporal is True
    assert sentinel.capabilities.native_resolution_m == 10.0
    assert sentinel.selectable
    assert gebco.capabilities.kind is DatasetKind.BATHYMETRY
    assert gebco.capabilities.semantics is SemanticConfidence.BATHYMETRY
    assert gebco.capabilities.acquisition_mode.value == "opendap"
    assert not gebco.capabilities.uncertainty_available
    assert gebco.selectable


def test_researched_products_are_not_selectable() -> None:
    catalog = load_bundled_catalog()
    researched = tuple(
        product
        for product in catalog.products
        if product.implementation_status is ImplementationStatus.RESEARCHED
    )

    assert {product.jurisdiction for product in researched} == {
        "GB-ENG",
        "GB-SCT",
    }
    assert researched
    assert not any(product.selectable for product in researched)


def test_swiss_products_declare_verified_stac_contracts() -> None:
    catalog = load_bundled_catalog()
    dtm = catalog.product("CH_SWISSALTI3D")
    dsm = catalog.product("CH_SWISSSURFACE3D_RASTER")
    imagery = catalog.product("CH_SWISSIMAGE_DOP10")

    assert {product.provider_id for product in (dtm, dsm, imagery)} == {"swisstopo"}
    assert {product.capabilities.acquisition_mode.value for product in (dtm, dsm, imagery)} == {
        "stac"
    }
    assert all(product.capabilities.supports_roi_window for product in (dtm, dsm, imagery))
    assert all(product.capabilities.supports_http_range for product in (dtm, dsm, imagery))
    assert imagery.endpoint.endswith("/collections/ch.swisstopo.swissimage-dop10")
    assert dtm.selectable
    assert dsm.selectable
    assert imagery.selectable


def test_environment_agency_aerial_stays_disabled_without_ecw_decoder() -> None:
    product = load_bundled_catalog().product("GB_ENG_EA_VERTICAL_AERIAL")

    assert product.capabilities.kind is DatasetKind.IMAGERY
    assert product.capabilities.native_resolution_m == 0.1
    assert not product.capabilities.supports_roi_window
    assert not product.capabilities.supports_http_range
    assert not product.selectable
    assert any("ECW" in limitation for limitation in product.coverage.limitations)


def test_nnrcmp_aerial_records_verified_access_constraints() -> None:
    product = load_bundled_catalog().product("GB_NNRCMP_ORTHO_AERIAL")

    assert product.capabilities.kind is DatasetKind.IMAGERY
    assert product.capabilities.semantics is SemanticConfidence.ORTHOPHOTO
    assert product.capabilities.requires_auth
    assert product.coverage.requires_discovery
    assert not product.selectable
    assert any("session-bound" in item for item in product.coverage.limitations)


def test_french_products_declare_executable_wms_contracts() -> None:
    catalog = load_bundled_catalog()
    rge_alti = catalog.product("FR_RGE_ALTI_1M")
    mns = catalog.product("FR_MNS_CORREL_50CM")
    ortho = catalog.product("FR_BD_ORTHO")

    assert rge_alti.wms is not None
    assert rge_alti.wms.layer == "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"
    assert rge_alti.wms.sample_dtype == "<f4"
    assert rge_alti.wms.nodata == -99999.0
    assert mns.wms is not None
    assert mns.wms.layer == "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES.MNS"
    assert ortho.wms is not None
    assert ortho.wms.layer == "HR.ORTHOIMAGERY.ORTHOPHOTOS"
    assert ortho.wms.format == "image/png"
    assert ortho.wms.sample_dtype is None
    assert {product.wms.crs_epsg for product in (rge_alti, mns, ortho) if product.wms} == {
        2154
    }
    assert all(
        product.wms is not None and product.wms.maximum_dimension == 4096
        for product in (rge_alti, mns, ortho)
    )
    assert all(product.selectable for product in (rge_alti, mns, ortho))


def test_english_products_declare_experimental_wcs_contracts() -> None:
    catalog = load_bundled_catalog()
    dtm = catalog.product("GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM")
    dsm = catalog.product("GB_ENG_EA_LIDAR_COMPOSITE_1M_DSM_LAST_RETURN")

    assert dtm.wcs is not None
    assert dsm.wcs is not None
    assert dtm.wcs.version == "2.0.1"
    assert dtm.wcs.crs_epsg == 27700
    assert dtm.wcs.maximum_dimension == 2048
    assert dtm.wcs.subsetting_crs_epsg == 4326
    assert dtm.wcs.output_crs_epsg == 4326
    assert dtm.wcs.nodata is not None
    assert dtm.wcs.coverage_id.endswith("Lidar_Composite_Elevation_DTM_1m")
    assert dsm.wcs.coverage_id.endswith("Lidar_Composite_Elevation_LZ_DSM_1m")
    assert dtm.selectable
    assert dsm.selectable


def test_uk_catalog_models_four_independent_authorities() -> None:
    catalog = load_bundled_catalog()
    uk = tuple(product for product in catalog.products if product.jurisdiction.startswith("GB-"))

    assert {product.jurisdiction for product in uk} == {
        "GB-ENG",
        "GB-NIR",
        "GB-SCT",
        "GB-WLS",
    }
    assert {product.provider_id for product in uk} == {
        "datamap_wales",
        "environment_agency",
        "nnrcmp",
        "osni",
        "scottish_remote_sensing",
    }
    assert {product.id for product in uk if product.selectable} == {
        "GB_ENG_EA_LIDAR_COMPOSITE_1M_DSM_LAST_RETURN",
        "GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM",
        "GB_SCT_SRSP_PHASE1_DSM",
        "GB_SCT_SRSP_PHASE1_DTM",
        "GB_NIR_OSNI_10M_DTM",
        "GB_WLS_DMW_LIDAR_1M_32F_DTM",
        "GB_WLS_DMW_LIDAR_1M_32F_DSM",
    }


def test_selectable_products_have_commercial_safe_license_metadata() -> None:
    selectable = tuple(
        product for product in load_bundled_catalog().products if product.selectable
    )

    assert selectable
    assert all(product.license.commercial_safe for product in selectable)


def test_coarse_coverage_does_not_claim_full_product_coverage() -> None:
    catalog = load_bundled_catalog()
    valencia = BBoxWGS84(-0.39, 39.46, -0.37, 39.48)
    paris = BBoxWGS84(2.34, 48.85, 2.36, 48.87)

    assert catalog.product("MDT02").coverage.match(valencia) is CoverageMatch.POTENTIAL
    assert catalog.product("GEDTM30_V11").coverage.match(paris) is CoverageMatch.POTENTIAL
    assert catalog.product("MDT02").coverage.match(paris) is CoverageMatch.NONE


def test_exact_coverage_distinguishes_full_partial_and_none() -> None:
    coverage = Coverage((BBoxWGS84(0.0, 0.0, 10.0, 10.0),), False)

    assert coverage.match(BBoxWGS84(1.0, 1.0, 2.0, 2.0)) is CoverageMatch.FULL
    assert coverage.match(BBoxWGS84(9.0, 9.0, 11.0, 11.0)) is CoverageMatch.PARTIAL
    assert coverage.match(BBoxWGS84(10.0, 1.0, 11.0, 2.0)) is CoverageMatch.NONE


def test_catalog_rejects_unknown_fields() -> None:
    malformed = b"products = []\nunexpected = true\n"

    with pytest.raises(ValueError, match="unknown unexpected"):
        load_catalog_documents((("malformed.toml", malformed),))


def test_catalog_rejects_duplicate_product_ids() -> None:
    catalog = load_bundled_catalog()
    first = catalog.products[0]

    with pytest.raises(ValueError, match="identifiers must be unique"):
        type(catalog)((first, first))
