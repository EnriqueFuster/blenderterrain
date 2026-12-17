"""Opt-in CDD discovery probe; never authenticates or downloads complete rasters."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.errors import BlenderTerrainError
from blender_terrain.io import HTTP_USER_AGENT
from blender_terrain.io.wms_download import build_wms_opener
from blender_terrain.providers.portugal.cdd import COLLECTION_RESOLUTIONS, CddClient


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="JSON report destination")
    parser.add_argument("--bbox", nargs=4, type=float, default=[-9.142, 38.721, -9.141, 38.722])
    parser.add_argument(
        "--check-access",
        action="store_true",
        help="Probe 16 bytes of the first asset per collection",
    )
    args = parser.parse_args()
    roi = BBoxWGS84(*args.bbox)
    client = CddClient()
    report: dict = {
        "checked_at": datetime.now(UTC).isoformat(),
        "bbox": args.bbox,
        "validation": "Published metadata only; no TIFF integrity, grid or CRS validation",
        "collections": {},
    }
    failed = False
    for collection in COLLECTION_RESOLUTIONS:
        try:
            tiles = client.search(collection, roi)
            entry: dict = {
                "tiles": [
                    {
                        "id": tile.id,
                        "collection": tile.collection,
                        "version": tile.version,
                        "cache_key": tile.cache_key,
                        "asset_host": urlsplit(tile.href).hostname,
                        "footprint": tile.footprint.to_geojson_geometry(),
                        "published_epsg": tile.epsg,
                        "collection_resolution_m": tile.resolution_m,
                        "acquisition_date": tile.acquisition_date,
                        "expected_bytes": tile.expected_bytes,
                    }
                    for tile in tiles
                ]
            }
            if tiles and args.check_access:
                request = Request(
                    tiles[0].href,
                    headers={
                        "User-Agent": HTTP_USER_AGENT,
                        "Range": "bytes=0-15",
                    },
                )
                try:
                    with build_wms_opener().open(request, timeout=30) as response:
                        signature = response.read(16)
                    entry["access"] = {"raster_signature": signature[:4].hex()}
                except HTTPError as exc:
                    target = urlsplit(exc.headers.get("Location", ""))
                    entry["access"] = {
                        "http_status": exc.code,
                        "official_login_required": exc.code in (302, 303)
                        and target.netloc == "cdd.dgterritorio.gov.pt"
                        and target.path == "/auth/login",
                    }
            report["collections"][collection] = entry
            access = entry.get("access", "not probed")
            print(
                f"{collection}: {len(tiles)} source tile(s); access={access}",
                flush=True,
            )
        except (BlenderTerrainError, OSError) as exc:
            failed = True
            report["collections"][collection] = {"error": str(exc)}
            print(f"{collection}: {exc}", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
