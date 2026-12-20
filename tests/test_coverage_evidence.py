from dataclasses import replace

import pytest

from blender_terrain.catalog import Catalog, DatasetKind, discover_candidates, load_bundled_catalog
from blender_terrain.catalog.evidence import CoverageEvidence, EvidenceKind
from blender_terrain.core.roi import BBoxWGS84, RegionOfInterest
from blender_terrain.core.spatial import PolygonMask


def mask(west, south, east, north):
    return PolygonMask.from_region(RegionOfInterest.from_bbox(BBoxWGS84(west, south, east, north)))


def evidence(product, geometry, scope, kind=EvidenceKind.VALID_DATA, exhaustive=True):
    return CoverageEvidence(
        product_id=product,
        geometry=geometry,
        scope=scope,
        kind=kind,
        source="fixed synthetic valid-data fixture",
        version="1",
        date="2026-12-08",
        license="CC0",
        exhaustive=exhaustive,
    )


@pytest.mark.parametrize(
    "bbox,excluded",
    [
        (BBoxWGS84(7.42, 46.93, 7.43, 46.94), {"ign_france"}),
        (BBoxWGS84(-5.4, 35.1, -5.3, 35.2), {"ign_cnig", "ign_pnoa"}),
    ],
)
def test_foreign_envelope_does_not_make_an_ordinary_option(bbox, excluded):
    catalog = load_bundled_catalog()
    for kind in (DatasetKind.DTM, DatasetKind.DSM, DatasetKind.IMAGERY):
        result = discover_candidates(catalog, bbox, kind)
        assert not any(c.product.provider_id in excluded for c in result.valid)
        hidden = [c for c in result.rejected if c.product.provider_id in excluded]
        assert hidden
        assert all(c.coverage.value == "potential" for c in hidden)
        assert all(c.spatial_relation == "unknown" for c in hidden)


def test_verified_footprint_precedes_administrative_hint_and_old_envelope():
    product = load_bundled_catalog().product("FR_RGE_ALTI_1M")
    roi = BBoxWGS84(7.42, 46.93, 7.43, 46.94)
    domain = mask(7.4, 46.9, 7.5, 47)
    # Even an inconsistent old envelope cannot veto a positive valid-data footprint.
    product = replace(product, coverage=replace(product.coverage, bounds=(BBoxWGS84(0, 0, 1, 1),)))
    result = discover_candidates(
        Catalog((product,)), roi, DatasetKind.DTM, evidence=(evidence(product.id, domain, domain),)
    )
    assert result.valid[0].spatial_relation == "complete"
    assert result.valid[0].coverage_fraction == 1


@pytest.mark.parametrize(
    "kind,exhaustive,expected",
    [
        (EvidenceKind.VALID_DATA, True, "partial"),
        (EvidenceKind.VALID_DATA, False, "unknown"),
        (EvidenceKind.FILE_INDEX, True, "unknown"),
    ],
)
def test_partial_is_not_claimed_from_files_or_incomplete_evidence(kind, exhaustive, expected):
    product = load_bundled_catalog().product("GEDTM30_V11")
    roi = BBoxWGS84(0, 0, 2, 2)
    domain = mask(0, 0, 2, 2)
    result = discover_candidates(
        Catalog((product,)),
        roi,
        DatasetKind.DTM,
        evidence=(evidence(product.id, mask(0, 0, 1, 2), domain, kind, exhaustive),),
    )
    assert result.valid[0].spatial_relation == expected


def test_exhaustive_empty_index_proves_absence_only_within_its_scope():
    product = load_bundled_catalog().product("GEDTM30_V11")
    observation = evidence(product.id, PolygonMask(), mask(0, 0, 1, 1), EvidenceKind.FILE_INDEX)
    result = discover_candidates(
        Catalog((product,)), BBoxWGS84(0, 0, 1, 1), DatasetKind.DTM, evidence=(observation,)
    )
    assert result.rejected[0].spatial_relation == "unavailable"
    outside = discover_candidates(
        Catalog((product,)), BBoxWGS84(2, 2, 3, 3), DatasetKind.DTM, evidence=(observation,)
    )
    assert outside.valid[0].spatial_relation == "unknown"


def test_missing_administrative_resource_does_not_mean_empty_coverage():
    product = load_bundled_catalog().product("GEDTM30_V11")
    product = replace(product, coverage=replace(product.coverage, search_territories=("missing",)))
    result = discover_candidates(Catalog((product,)), BBoxWGS84(0, 0, 1, 1), DatasetKind.DTM)
    assert result.valid[0].spatial_relation == "unknown"
    assert "resource unavailable" in " ".join(result.valid[0].explanation)


def test_verified_partial_is_ranked_before_unverified_envelope():
    catalog = load_bundled_catalog()
    product = catalog.product("FR_RGE_ALTI_1M")
    other = catalog.product("CH_SWISSALTI3D")
    roi = BBoxWGS84(7.42, 46.93, 7.43, 46.94)
    observation = evidence(
        product.id, mask(7.42, 46.93, 7.425, 46.94), mask(7.42, 46.93, 7.43, 46.94)
    )
    result = discover_candidates(
        Catalog((product, other)), roi, DatasetKind.DTM, evidence=(observation,)
    )
    assert result.recommended.product.id == product.id
    assert result.recommended.spatial_relation == "partial"
    assert result.recommended.coverage_fraction == pytest.approx(0.5, abs=0.01)


def test_uncertain_footprint_cannot_claim_completeness():
    product = load_bundled_catalog().product("GEDTM30_V11")
    domain = mask(0, 0, 2, 2)
    observation = replace(evidence(product.id, domain, domain), uncertain=True)
    result = discover_candidates(
        Catalog((product,)), BBoxWGS84(0, 0, 2, 2), DatasetKind.DTM, evidence=(observation,)
    )
    assert result.valid[0].spatial_relation == "unknown"
    assert result.valid[0].coverage_fraction is None


def test_product_extension_to_liechtenstein_is_catalog_data_not_country_code_logic():
    catalog = load_bundled_catalog()
    result = discover_candidates(
        catalog, BBoxWGS84(9.519, 47.139, 9.521, 47.141), DatasetKind.IMAGERY
    )
    assert "CH_SWISSIMAGE_DOP10" in {item.product.id for item in result.valid}


def test_unimplemented_foreign_imagery_does_not_leak_into_local_diagnostics():
    result = discover_candidates(
        load_bundled_catalog(), BBoxWGS84(0.828553, 42.635811, 1.063844, 42.791203),
        DatasetKind.IMAGERY,
    )
    assert not result.unavailable
    # Keep the actual reason in the diagnostic snapshot, rather than inventing absence.
    hidden = next(c for c in result.rejected if c.product.id == "GB_ENG_EA_VERTICAL_AERIAL")
    assert hidden.spatial_relation == "unknown"
