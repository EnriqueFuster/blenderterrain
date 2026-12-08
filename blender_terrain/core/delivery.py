"""Provider-neutral transfer progress contract."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class TransferProgress:
    """Byte progress for one file within a multi-file delivery."""

    kind: str
    file_index: int
    file_count: int
    filename: str
    written_bytes: int
    expected_bytes: int | None
    cached: bool = False


def report_imagery_file(
    callback: Callable[[TransferProgress], None] | None,
    completed: int,
    total: int,
    path: Path,
    cached: bool,
) -> None:
    """Report one prepared imagery file using the shared transfer contract."""
    if callback is not None:
        size = path.stat().st_size if path.is_file() else 0
        callback(TransferProgress(
            "imagery", completed - 1, total, path.name, size, size if cached else None, cached
        ))


__all__ = ["TransferProgress", "report_imagery_file"]
