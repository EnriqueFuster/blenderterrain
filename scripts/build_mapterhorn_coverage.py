"""Build compact coverage assets from licensed Mapterhorn source GeoPackages.

Run from the repository root with a local coverage.gpkg, source id and published
TAR MD5. This reads provider geometry, not user ROI input. Elevations are untouched.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import struct
from pathlib import Path

import numpy as np


def build(source: Path, identifier: str, checksum: str, destination: Path) -> None:
    with sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True) as connection:
        table, column, _, epsg = connection.execute(
            "SELECT table_name,column_name,geometry_type_name,srs_id FROM gpkg_geometry_columns"
        ).fetchone()
        if table != "union" or column != "geom":
            raise ValueError("Unexpected Mapterhorn source coverage layout")
        (blob,) = connection.execute('SELECT geom FROM "union"').fetchone()
    if blob[:2] != b"GP":
        raise ValueError("Invalid GeoPackage header")
    envelope = (blob[3] >> 1) & 7
    offset = 8 + {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[envelope]

    def geometry(position: int) -> tuple[list, int]:
        endian = "<" if blob[position] == 1 else ">"
        (kind,) = struct.unpack_from(endian + "I", blob, position + 1)
        position += 5
        (count,) = struct.unpack_from(endian + "I", blob, position)
        position += 4
        if kind == 6:
            polygons = []
            for _ in range(count):
                child, position = geometry(position)
                polygons.extend(child)
            return polygons, position
        if kind != 3:
            raise ValueError("Expected two-dimensional Polygon or MultiPolygon")
        rings = []
        for _ in range(count):
            (size,) = struct.unpack_from(endian + "I", blob, position)
            position += 4
            xy = np.frombuffer(blob, dtype=endian + "f8", count=size * 2, offset=position)
            xy = np.rint(xy.reshape(-1, 2) * 1000).astype(np.int64)
            deltas = np.diff(xy, axis=0, prepend=np.zeros((1, 2), dtype=np.int64))
            rings.append(deltas.tolist())
            position += size * 16
        return [rings], position

    polygons, end = geometry(offset)
    if end != len(blob):
        raise ValueError("Trailing geometry bytes")
    document = {
        "source": identifier,
        "source_tar_md5": checksum,
        "epsg": epsg,
        "coordinate_scale": 1000,
        "encoding": "delta_xy",
        "license": "CC-BY-4.0",
        "url": f"https://download.mapterhorn.com/sources/{identifier}.tar",
        "polygons": polygons,
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(
        gzip.compress(json.dumps(document, separators=(",", ":")).encode(), mtime=0)
    )
    print(f"{destination}: {destination.stat().st_size:,} bytes; {len(polygons)} components")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("identifier", choices=("pt", "ptmadeira"))
    parser.add_argument("checksum")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    build(args.source, args.identifier, args.checksum, args.destination)
