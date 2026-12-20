"""Prepare pinned Natural Earth outside Blender; requires Shapely 2.2.0.

Run from the repository root with a downloaded source file. Shapely is a
preparation-only tool, never an add-on dependency. No simplification is applied.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path

SOURCE_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/"
    "geojson/ne_10m_admin_0_countries.geojson"
)
SOURCE_SHA256 = "239eec57ac17f100a11e2536cffc56752c318b50ae765b0918ff7aab4ce8f255"


def prepare(source: Path, destination: Path) -> None:
    import shapely
    from shapely.geometry import mapping, shape

    if shapely.__version__ != "2.2.0":
        raise ValueError("Preparation requires Shapely 2.2.0")
    payload = source.read_bytes()
    if hashlib.sha256(payload).hexdigest() != SOURCE_SHA256:
        raise ValueError("Natural Earth source checksum mismatch")
    features = []
    repaired = []
    vertices = holes = components = 0
    for feature in json.loads(payload)["features"]:
        properties = feature["properties"]
        geometry = shape(feature["geometry"])
        if not geometry.is_valid:
            repaired.append(properties["ADM0_A3"])
            geometry = shapely.make_valid(geometry)
        polygons = [geometry] if geometry.geom_type == "Polygon" else list(geometry.geoms)
        if not all(p.geom_type == "Polygon" and p.is_valid for p in polygons):
            raise ValueError(f"Unsupported topology: {properties['ADM0_A3']}")
        coordinates = []
        boxes = []
        for polygon in polygons:
            rings = mapping(polygon)["coordinates"]
            coordinates.append(rings)
            boxes.append(list(polygon.bounds))
            components += 1
            holes += len(rings) - 1
            vertices += sum(len(ring) for ring in rings)
        features.append({
            "type": "Feature", "properties": {
                "id": properties["ADM0_A3"], "iso_a2": properties["ISO_A2_EH"],
                "name": properties["NAME_EN"], "component_bounds": boxes,
            },
            "geometry": {"type": "MultiPolygon", "coordinates": coordinates},
        })
    result = {
        "type": "FeatureCollection", "features": features,
        "metadata": {
            "source": SOURCE_URL, "source_sha256": SOURCE_SHA256,
            "version": "5.1.2", "scale": "1:10m", "crs": "EPSG:4326",
            "license": "Public domain", "license_url":
                "https://www.naturalearthdata.com/about/terms-of-use/",
            "scope": "Generalized administrative hint; not a product footprint",
            "territorial_policy": "Natural Earth default de facto boundaries",
            "simplification_tolerance_m": 0, "topology_repairs": repaired,
            "preparation": "Shapely 2.2.0 make_valid; preserve polygon components and holes",
            "features": len(features), "components": components, "holes": holes,
            "vertices": vertices,
        },
    }
    raw = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=9, mtime=0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(compressed)
    print(json.dumps({**result["metadata"], "raw_bytes": len(raw),
                      "compressed_bytes": len(compressed)}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.source, args.destination)
