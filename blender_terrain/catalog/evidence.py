"""Spatial observations and their explicit provenance, independent of access errors."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..core.spatial import PolygonMask
from .models import CoverageMatch


class EvidenceKind(StrEnum):
    SEARCH_SCOPE = "search_scope"
    FILE_INDEX = "file_index"
    VALID_DATA = "valid_data"
    PROVIDER_VERIFIED = "provider_verified"


@dataclass(frozen=True, slots=True)
class CoverageEvidence:
    product_id: str
    geometry: PolygonMask | None
    kind: EvidenceKind
    source: str
    version: str
    date: str
    license: str
    scope: PolygonMask | None = None
    exhaustive: bool = False
    uncertain: bool = False

    def __post_init__(self) -> None:
        if not all((self.product_id, self.source, self.version, self.date, self.license)):
            raise ValueError(
                "Coverage evidence requires product, source, version, date and license"
            )
        if self.exhaustive and (self.scope is None or self.scope.is_empty):
            raise ValueError(
                "Exhaustive evidence requires an explicit nonempty investigation scope"
            )

    @property
    def identifies_valid_data(self) -> bool:
        return self.kind in {EvidenceKind.VALID_DATA, EvidenceKind.PROVIDER_VERIFIED}


def assess_evidence(
    roi: PolygonMask, observation: CoverageEvidence
) -> tuple[CoverageMatch, float | None, bool]:
    """Return relation, confirmed fraction and whether positive evidence exists.

    File footprints do not establish valid pixels. Completeness or partiality
    requires exhaustive, unambiguous valid-data evidence for the entire ROI.
    """
    if observation.geometry is None:
        return CoverageMatch.POTENTIAL, None, False
    intersection = roi.intersection(observation.geometry)
    positive = not intersection.is_empty
    investigated = (
        observation.exhaustive
        and not observation.uncertain
        and observation.scope is not None
        and observation.scope.covers(roi)
    )
    if observation.kind is EvidenceKind.SEARCH_SCOPE:
        return CoverageMatch.POTENTIAL, None, positive
    if not investigated:
        return CoverageMatch.POTENTIAL, None, positive
    if not positive:
        return CoverageMatch.NONE, 0.0, False
    if not observation.identifies_valid_data:
        return CoverageMatch.POTENTIAL, None, True
    if observation.geometry.covers(roi):
        return CoverageMatch.FULL, 1.0, True
    area = roi.area_m2
    fraction = min(1.0, intersection.area_m2 / area) if area > 0 else None
    return CoverageMatch.PARTIAL, fraction, True
