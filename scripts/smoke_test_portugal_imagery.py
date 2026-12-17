"""Opt-in live DGT WMS acquisition and reprojection; no elevation download."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from time import perf_counter

from blender_terrain.catalog import (
    AcquisitionPlan,
    AcquisitionRequest,
    DatasetKind,
    LayerRequest,
    ProductSelection,
    SelectionBundle,
    SelectionMode,
    load_bundled_catalog,
)
from blender_terrain.core import BBoxWGS84, create_import_plan
from blender_terrain.io.imagery_window import ImageryWindowReader
from blender_terrain.io.png_validation import validate_png
from blender_terrain.jobs.imagery import prepare_confirmed_imagery
from blender_terrain.providers.portugal.imagery import PRODUCT_ID, PROVIDER_ID


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--bbox", type=float, nargs=4, default=(-9.142, 38.721, -9.141, 38.722))
    parser.add_argument("--resolution", type=float, default=0.25)
    args = parser.parse_args()
    roi = BBoxWGS84(*args.bbox)
    request = LayerRequest(DatasetKind.IMAGERY, args.resolution)
    plan = AcquisitionPlan(
        AcquisitionRequest(roi, (request,)),
        SelectionBundle(
            (
                ProductSelection(
                    PROVIDER_ID,
                    PRODUCT_ID,
                    DatasetKind.IMAGERY,
                    SelectionMode.MANUAL,
                    True,
                ),
            )
        ),
    )
    # A global-model planning grid exercises reprojection from native PT-TM06
    # to UTM. This script never supplies or claims to validate elevation data.
    grid = create_import_plan(
        roi,
        "COPERNICUS_GLO30_2021",
        30.0,
        True,
        args.resolution,
        native_resolution_override=30.0,
        imagery_native_resolution_metres=0.25,
    )
    key = hashlib.sha256(f"{roi}|{args.resolution}".encode()).hexdigest()[:20]
    output = args.cache / "probes" / key
    reports = []
    for run in ("first", "repeat"):
        started = perf_counter()
        result = prepare_confirmed_imagery(
            plan,
            load_bundled_catalog(),
            grid,
            args.cache,
            output / "textures",
        )
        assert result is not None and result.tiles
        for tile in result.tiles:
            validate_png(tile.path, tile.width, tile.height)
            assert tile.bounds.epsg == grid.work_areas[0].crs.epsg
        source = ImageryWindowReader(result.acquired.paths[0])
        assert source.georeference.epsg == 3763
        reports.append(
            {
                "run": run,
                "seconds": perf_counter() - started,
                "cached_sources": result.acquired.cached_count,
                "sources": len(result.acquired.paths),
                "textures": len(result.tiles),
                "source_epsg": source.georeference.epsg,
                "source_gsd_metres": source.georeference.pixel_width,
                "output_epsg": result.tiles[0].bounds.epsg,
                "output_gsd_metres": result.tiles[0].gsd_metres,
                "texture_sha256": [
                    hashlib.sha256(tile.path.read_bytes()).hexdigest() for tile in result.tiles
                ],
            }
        )
    assert reports[0]["texture_sha256"] == reports[1]["texture_sha256"]
    assert reports[1]["cached_sources"] == reports[1]["sources"]
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
