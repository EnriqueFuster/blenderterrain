"""Resolve authorized CNIG batches and stream exact catalog TIFFs using Python.

The list resource is also consumed by CNIG's official desktop client. It is an
observed service contract, not a documented third-party API; changes fail closed.
"""

from __future__ import annotations

import math
import os
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ...catalog import load_bundled_catalog
from ...errors import DownloadIntegrityError, ProviderContractChanged
from ...io.atomic import finalize_part, normalized_server_filename
from ...io.http_download import download_public_tiff
from ...io.tiff_validation import validate_tiff_header
from .cnig_models import CnigCatalogItem
from .cnig_portal import BASE_URL, CNIGPortalClient


def parse_batch_code(body: str) -> str:
    """Extract the unchanged server-issued identifier; never execute the JNLP."""
    try:
        root = ET.fromstring(body)
        arguments = [node.text for node in root.findall("application-desc/argument")]
        if (
            root.tag != "jnlp"
            or root.get("codebase") != BASE_URL.rstrip("/")
            or len(arguments) != 2
            or arguments[0] != "ES"
            or not re.fullmatch(r"LIGW\d+", arguments[1] or "")
        ):
            raise ValueError
    except (ET.ParseError, ValueError) as exc:
        raise ProviderContractChanged("CNIG official batch descriptor changed") from exc
    assert arguments[1] is not None
    return arguments[1]


def parse_batch_list(body: str, item: CnigCatalogItem) -> str:
    """Accept only the selected identifier, filename and official archive host."""
    rows = body.splitlines()
    if len(rows) != 1:
        raise ProviderContractChanged("CNIG batch did not return exactly the selected sheet")
    fields = rows[0].split("|")
    if len(fields) != 3 or fields[2] != item.sequential_id:
        raise ProviderContractChanged("CNIG batch returned a different sheet identifier")
    url = fields[0]
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname != "ftpcdd.cnig.es"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.netloc not in {"ftpcdd.cnig.es", "ftpcdd.cnig.es:80", "ftpcdd.cnig.es:443"}
        or normalized_server_filename(parsed.path.rsplit("/", 1)[-1])
        != normalized_server_filename(item.filename)
    ):
        raise ProviderContractChanged("CNIG batch raster URL or filename changed")
    return url


def validate_native_sheet(
    path: Path,
    item: CnigCatalogItem,
    progress: Callable[[], None] = lambda: None,
) -> None:
    """Decode every tile and check the product's native grid and expected datum."""
    from ...io.bigtiff_tiles import open_float_tile_reader

    validate_tiff_header(path)
    reader = open_float_tile_reader(path)
    reference = reader.georeference
    native = load_bundled_catalog().product(item.product.value).capabilities.native_resolution_m
    expected_epsg = (
        4083 if "REGCAN95" in item.filename.upper() else 25800 + (item.native_utm_zone or 0)
    )
    if (
        native is None
        or reference.epsg != expected_epsg
        or not math.isclose(reference.pixel_width, native, rel_tol=1e-9, abs_tol=1e-8)
        or not math.isclose(-reference.pixel_height, native, rel_tol=1e-9, abs_tol=1e-8)
        or min(reader.layout.width, reader.layout.height) < 2
        or not all(
            math.isfinite(value)
            for value in reference.bounds(reader.layout.width, reader.layout.height)
        )
    ):
        raise DownloadIntegrityError(
            f"CNIG sheet {item.filename} declares EPSG:{reference.epsg} at "
            f"{reference.pixel_width:g} x {-reference.pixel_height:g} m; expected "
            f"EPSG:{expected_epsg} at {native} m. The source datum is not changed automatically"
        )
    for row in range(reader.layout.tile_rows):
        for column in range(reader.layout.tile_columns):
            progress()
            reader.read_tile(row, column)


def download_official_item(
    item: CnigCatalogItem,
    cache_directory: Path,
    maximum_bytes: int,
    progress_callback: Callable[[int, int | None], None] | None,
) -> Path:
    """Keep incomplete or invalid downloads out of the shared source cache."""
    from ...io.atomic import safe_destination

    cache_directory.mkdir(parents=True, exist_ok=True)
    destination = safe_destination(cache_directory, item.filename)
    if destination.exists():
        raise DownloadIntegrityError("CNIG download destination already exists")
    if progress_callback is not None:
        progress_callback(0, None)
    # A dedicated anonymous session prevents unrelated sheets entering the basket.
    url = CNIGPortalClient().resolve_batch_download(item)
    with TemporaryDirectory(prefix="cnig-", dir=cache_directory) as temporary:
        directory = Path(temporary)
        downloaded = download_public_tiff(
            url,
            directory,
            item.filename,
            maximum_bytes=maximum_bytes,
            progress_callback=progress_callback,
            trusted_http_hosts=frozenset({"ftpcdd.cnig.es"}),
        )

        def check_cancelled() -> None:
            if progress_callback is not None:
                progress_callback(downloaded.bytes, downloaded.bytes)

        validate_native_sheet(downloaded.path, item, check_cancelled)
        part = destination.with_name(f"{destination.name}.{directory.name}.part")
        try:
            os.replace(downloaded.path, part)
            finalize_part(part, destination)
        finally:
            part.unlink(missing_ok=True)
    return destination
