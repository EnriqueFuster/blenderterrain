"""Opt-in real Mapterhorn elevation and optional DGT imagery through the worker."""

from __future__ import annotations

import argparse
import atexit
import getpass
import hashlib
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import numpy as np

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
from blender_terrain.core import BBoxWGS84
from blender_terrain.jobs import AcquisitionJob, run_confirmed_acquisition_job
from blender_terrain.jobs.storage import read_progress_events, write_acquisition_job


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("--bbox", nargs=4, type=float, default=(-9.142, 38.721, -9.141, 38.722))
    parser.add_argument("--madeira", action="store_true")
    parser.add_argument("--imagery", action="store_true")
    parser.add_argument(
        "--elevation-product", help="Explicit alternative, e.g. a global model for Azores"
    )
    parser.add_argument("--imagery-product", help="Explicit regional orthophoto product")
    args = parser.parse_args()
    roi = BBoxWGS84(*args.bbox)
    catalog = load_bundled_catalog()
    product = args.elevation_product or (
        "PT_MAPTERHORN_MADEIRA_MDT" if args.madeira else "PT_MAPTERHORN_MDT"
    )
    if catalog.product(product).provider_id == "dgt_cdd":
        from blender_terrain.providers.portugal.account import initialize_worker
        from blender_terrain.providers.registry import close_provider_sessions

        initialize_worker({
            "email": getpass.getpass("DGT account email (hidden): "),
            "password": getpass.getpass("DGT password (hidden): "),
        })
        atexit.register(close_provider_sessions)
    kinds = [(product, catalog.product(product).capabilities.kind, None)]
    if args.imagery or args.imagery_product:
        imagery_id = args.imagery_product or (
            "PT_MADEIRA_ORTOS_2023_WMS" if args.madeira else "PT_DGT_ORTOS_2025_WMS"
        )
        kinds.append(
            (
                imagery_id,
                DatasetKind.IMAGERY,
                catalog.product(imagery_id).capabilities.native_resolution_m,
            )
        )
    plan = AcquisitionPlan(
        AcquisitionRequest(
            roi, tuple(LayerRequest(kind, resolution) for _, kind, resolution in kinds)
        ),
        SelectionBundle(
            tuple(
                ProductSelection(
                    catalog.product(pid).provider_id, pid, kind, SelectionMode.MANUAL, True
                )
                for pid, kind, _ in kinds
            )
        ),
    )
    runs = []
    for iteration in ("first", "repeat"):
        task = str(uuid4())
        path = args.cache.resolve() / "jobs" / task / "job.json"
        write_acquisition_job(path, AcquisitionJob(task, str(uuid4()), plan))
        started = perf_counter()
        state = run_confirmed_acquisition_job(path)
        for event in read_progress_events(path.with_name("events.jsonl"))[0]:
            print(f"{iteration}: {event.progress:.0%} {event.message}", flush=True)
        if state.value != "COMPLETE":
            raise RuntimeError(f"Portuguese worker finished with {state.value}: {path}")
        result = json.loads(path.with_name("result.json").read_text())
        heights = [np.load(tile["path"]) for tile in result["processed_elevation"]]
        valid = [
            a[a != tile["nodata"]]
            for a, tile in zip(heights, result["processed_elevation"], strict=True)
        ]
        assert any(a.size for a in valid)
        valid_faces = 0
        for values, tile in zip(heights, result["processed_elevation"], strict=True):
            mask = values != tile["nodata"]
            valid_faces += int(np.count_nonzero(mask[:-1, :-1] & mask[1:, :-1]
                                               & mask[:-1, 1:] & mask[1:, 1:]))
        assert valid_faces, "The ROI must contain at least one full terrain cell at this resolution"
        assert bool(args.imagery or args.imagery_product) == bool(result["imagery"])
        report = {
            "iteration": iteration,
            "seconds": perf_counter() - started,
            "result": str(path.with_name("result.json")),
            "valid_samples": sum(a.size for a in valid),
            "valid_faces": valid_faces,
            "range": [
                min(float(a.min()) for a in valid if a.size),
                max(float(a.max()) for a in valid if a.size),
            ],
            "heightmap_hashes": [hashlib.sha256(a.tobytes()).hexdigest() for a in heights],
            "texture_hashes": [
                hashlib.sha256(Path(t["path"]).read_bytes()).hexdigest() for t in result["imagery"]
            ],
            "cache_reuse": result["cache_reuse"],
        }
        runs.append(report)
    assert runs[0]["heightmap_hashes"] == runs[1]["heightmap_hashes"]
    assert runs[0]["texture_hashes"] == runs[1]["texture_hashes"]
    report_name = (
        args.imagery_product.lower() + "-report.json"
        if args.imagery_product
        else "madeira-report.json"
        if args.madeira
        else "mainland-report.json"
    )
    output = args.cache / report_name
    output.write_text(json.dumps(runs, indent=2))
    print(json.dumps(runs, indent=2))


if __name__ == "__main__":
    main()
