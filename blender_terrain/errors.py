"""Project-specific errors for portable BlenderTerrain modules."""


class BlenderTerrainError(Exception):
    """Base class for expected project failures."""


class UserInputError(BlenderTerrainError):
    """Raised when user-provided geometry or options are invalid."""


class NoCoverageError(BlenderTerrainError):
    """Raised when an area does not intersect supported geographic coverage."""


class PlanningLimitExceeded(UserInputError):
    """Requested processing exceeds the budget; source coverage may still be checked."""

    def __init__(self, message: str, *, suggested_resolution: float | None = None) -> None:
        super().__init__(message)
        self.suggested_resolution = suggested_resolution


class SelectionError(UserInputError):
    """Raised when catalog selections cannot form a confirmed acquisition plan."""


class ProviderUnavailableError(BlenderTerrainError):
    """Raised when a provider cannot complete a request."""


class ProviderContractChanged(BlenderTerrainError):
    """Raised when an external service no longer satisfies its observed contract."""


class CatalogContractChanged(ProviderContractChanged):
    """Raised when provider HTML no longer satisfies the observed contract."""


class DownloadIntegrityError(BlenderTerrainError):
    """Raised when a downloaded resource fails safety or format validation."""


class DownloadAuthorizationRequired(BlenderTerrainError):
    """Raised when a provider requires an interactive license confirmation."""


class RasterFormatError(BlenderTerrainError):
    """Raised when a raster uses a TIFF layout unsupported by the local reader."""


class RasterAlignmentError(BlenderTerrainError):
    """Raised when projected bounds cannot form a consistent output grid."""


class JobFormatError(BlenderTerrainError):
    """Raised when a persisted job does not satisfy the supported schema."""


class JobCancelled(BlenderTerrainError):
    """Raised when a background job observes a cooperative cancellation request."""
