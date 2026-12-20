"""Deterministic product candidate discovery without network access."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..core.roi import BBoxWGS84, RegionOfInterest
from ..core.spatial import PolygonMask
from .evidence import CoverageEvidence, EvidenceKind, assess_evidence
from .models import (
    Catalog,
    CoverageMatch,
    DatasetKind,
    ProductRecord,
    SemanticConfidence,
)
from .territories import territory_mask


class LicenseProfile(StrEnum):
    COMMERCIAL_SAFE = "commercial_safe"


class RejectionReason(StrEnum):
    NO_COVERAGE = "no_coverage"
    PRODUCT_UNAVAILABLE = "product_unavailable"
    LICENSE_INCOMPATIBLE = "license_incompatible"
    OUTSIDE_SEARCH_SCOPE = "outside_search_scope"


@dataclass(frozen=True, slots=True)
class ProductCandidate:
    product: ProductRecord
    coverage: CoverageMatch
    rejection_reasons: tuple[RejectionReason, ...]
    explanation: tuple[str, ...]
    evidence: tuple[CoverageEvidence, ...] = ()
    coverage_fraction: float | None = None
    search_scope_partial: bool = False

    @property
    def spatial_relation(self) -> str:
        return {
            CoverageMatch.FULL: "complete", CoverageMatch.PARTIAL: "partial",
            CoverageMatch.NONE: "unavailable", CoverageMatch.POTENTIAL: "unknown",
        }[self.coverage]

    @property
    def valid(self) -> bool:
        return not self.rejection_reasons


@dataclass(frozen=True, slots=True)
class CandidateSet:
    roi: BBoxWGS84
    kind: DatasetKind
    license_profile: LicenseProfile
    valid: tuple[ProductCandidate, ...]
    rejected: tuple[ProductCandidate, ...]
    recommended: ProductCandidate | None
    region: RegionOfInterest | None = None

    def __post_init__(self) -> None:
        if self.region is None:
            object.__setattr__(self, "region", RegionOfInterest.from_bbox(self.roi))
        if any(not candidate.valid for candidate in self.valid):
            raise ValueError("Valid candidates cannot contain rejection reasons")
        if any(candidate.valid for candidate in self.rejected):
            raise ValueError("Rejected candidates must contain a rejection reason")
        if self.recommended is not None and self.recommended not in self.valid:
            raise ValueError("Recommended candidate must belong to the valid candidates")

    @property
    def unavailable(self) -> tuple[ProductCandidate, ...]:
        """Products near the ROI that exist in the catalog but cannot be selected."""

        return tuple(
            candidate
            for candidate in self.rejected
            if candidate.coverage is not CoverageMatch.NONE
            and RejectionReason.PRODUCT_UNAVAILABLE in candidate.rejection_reasons
            and RejectionReason.OUTSIDE_SEARCH_SCOPE not in candidate.rejection_reasons
        )


def discover_candidates(
    catalog: Catalog,
    roi: BBoxWGS84 | RegionOfInterest,
    kind: DatasetKind,
    *,
    license_profile: LicenseProfile = LicenseProfile.COMMERCIAL_SAFE,
    evidence: tuple[CoverageEvidence, ...] = (),
) -> CandidateSet:
    """Evaluate and rank every catalog product for one independent layer kind."""

    region = roi if isinstance(roi, RegionOfInterest) else RegionOfInterest.from_bbox(roi)
    bounds = region.bounds
    geometry = PolygonMask.from_region(region)
    evaluated = tuple(
        _evaluate(product, region, geometry, license_profile, evidence)
        for product in catalog.products
        if product.capabilities.kind is kind
    )
    valid = tuple(sorted((item for item in evaluated if item.valid), key=_rank_key))
    rejected = tuple(sorted((item for item in evaluated if not item.valid), key=_rank_key))
    return CandidateSet(
        roi=bounds,
        kind=kind,
        license_profile=license_profile,
        valid=valid,
        rejected=rejected,
        recommended=valid[0] if valid else None,
        region=region,
    )


def _evaluate(
    product: ProductRecord,
    region: RegionOfInterest,
    geometry: PolygonMask,
    license_profile: LicenseProfile,
    observations: tuple[CoverageEvidence, ...],
) -> ProductCandidate:
    approximate = product.coverage.match(region.bounds)
    coverage = CoverageMatch.POTENTIAL
    fraction = None
    scope_partial = False
    ordinary = approximate is not CoverageMatch.NONE
    notes = ["Approximate catalog envelope; valid pixels remain unverified"]
    observations = tuple(item for item in observations if item.product_id == product.id)
    hint_evidence = CoverageEvidence(
        product_id=product.id, geometry=None, kind=EvidenceKind.SEARCH_SCOPE,
        source=f"Bundled catalog envelope for {product.id}",
        version=product.version or "unspecified", date=product.last_verified,
        license=product.license.identifier,
    )
    if product.coverage.search_territories and ordinary:
        try:
            hint = territory_mask(product.coverage.search_territories)
        except (ValueError, OSError):
            notes = ["Administrative search resource unavailable; coverage remains unknown"]
        else:
            hint_evidence = CoverageEvidence(
                product_id=product.id, geometry=hint, kind=EvidenceKind.SEARCH_SCOPE,
                source="https://github.com/nvkelso/natural-earth-vector/tree/v5.1.2",
                version="5.1.2", date="undated", license="Public domain",
            )
            ordinary = not geometry.intersection(hint).is_empty
            scope_partial = ordinary and not hint.covers(geometry)
            notes = [
                "Natural Earth 1:10m v5.1.2 administrative search hint; not a data footprint",
                "Search hint intersects ROI" if ordinary else
                "Outside administrative search hint; spatial coverage remains unknown",
            ]
            if scope_partial:
                notes.append("Administrative search scope is partial; valid data remain unverified")
    if product.coverage.envelope_verified and approximate is CoverageMatch.NONE:
        coverage = CoverageMatch.NONE
        notes = ["Outside declared verified outer coverage bound"]
    if observations:
        # A newer, stronger source supersedes coarse administrative/envelope hints.
        ordered = sorted(observations, key=lambda item: (
            item.identifies_valid_data, item.exhaustive and not item.uncertain,
            item.date, item.version, item.source,
        ), reverse=True)
        selected = ordered[0]
        verified_absence = coverage is CoverageMatch.NONE
        coverage, fraction, positive = assess_evidence(geometry, selected)
        if verified_absence and not (positive and selected.identifies_valid_data):
            coverage, fraction = CoverageMatch.NONE, 0.0
        ordinary = positive or ordinary
        notes = [f"{selected.kind.value}: {selected.source}; edition {selected.version}",
                 "Exhaustive within declared scope" if selected.exhaustive else
                 "Investigation incomplete; remaining ROI unverified"]
    reasons: list[RejectionReason] = []
    if coverage is CoverageMatch.NONE:
        reasons.append(RejectionReason.NO_COVERAGE)
    elif not ordinary:
        reasons.append(RejectionReason.OUTSIDE_SEARCH_SCOPE)
    if not product.selectable:
        reasons.append(RejectionReason.PRODUCT_UNAVAILABLE)
    if license_profile is LicenseProfile.COMMERCIAL_SAFE and not product.license.commercial_safe:
        reasons.append(RejectionReason.LICENSE_INCOMPATIBLE)
    explanation = (
        _coverage_explanation(coverage),
        *notes,
        f"{product.capabilities.native_resolution_m:g} m native resolution",
        product.capabilities.semantics.value,
        (
            "authoritative source"
            if product.capabilities.authoritative
            else "non-authoritative source"
        ),
        f"reliability {product.reliability_score}/100",
        f"network cost {product.network_cost_score}/100",
        f"license {product.license.identifier}",
    )
    return ProductCandidate(
        product, coverage, tuple(reasons), explanation, (hint_evidence, *observations),
        fraction, scope_partial,
    )


def _rank_key(candidate: ProductCandidate) -> tuple[int, int, int, int, int, float, int, str]:
    product = candidate.product
    return (
        -_coverage_rank(candidate.coverage),
        -int(product.capabilities.authoritative),
        -_semantic_rank(product.capabilities.semantics),
        -int(product.capabilities.temporal),
        -product.reliability_score,
        product.capabilities.native_resolution_m,
        product.network_cost_score,
        product.id,
    )


def _coverage_rank(coverage: CoverageMatch) -> int:
    return {
        CoverageMatch.NONE: 0,
        CoverageMatch.PARTIAL: 2,
        CoverageMatch.POTENTIAL: 1,
        CoverageMatch.FULL: 3,
    }[coverage]


def _semantic_rank(semantics: SemanticConfidence) -> int:
    return {
        SemanticConfidence.MEASURED_DTM: 4,
        SemanticConfidence.DERIVED_DTM: 3,
        SemanticConfidence.ORTHOPHOTO: 3,
        SemanticConfidence.DSM: 2,
        SemanticConfidence.MODELLED_DTM: 1,
        SemanticConfidence.SATELLITE_SURFACE_REFLECTANCE: 1,
        SemanticConfidence.BATHYMETRY: 1,
    }[semantics]


def _coverage_explanation(coverage: CoverageMatch) -> str:
    return {
        CoverageMatch.FULL: "full catalog coverage",
        CoverageMatch.PARTIAL: "partial catalog coverage",
        CoverageMatch.POTENTIAL: "potential coverage; provider discovery required",
        CoverageMatch.NONE: "outside catalog coverage",
    }[coverage]
