from __future__ import annotations

import io
import json
import zipfile

import numpy as np
import pytest

from blender_terrain.errors import DownloadIntegrityError, JobCancelled
from blender_terrain.models import ProjectedBounds
from blender_terrain.providers.worldwide import gebco_download

BOUNDS = ProjectedBounds(-1.0, 50.0, -0.9875, 50.0125, 4326)


def archive(*, west=-1.0, tid=40):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        for name, cells in [
            ("gebco_2026", "-10 -9 -8\n-20 -19 -18\n-30 -29 -28"),
            ("gebco_2026_tid", (f"{tid} {tid} {tid}\n" * 3).strip()),
        ]:
            output.writestr(
                name + "_n50_ascii.asc",
                f"ncols 3\nnrows 3\nxllcorner {west}\nyllcorner 50\n"
                f"cellsize 0.004166666667\nNODATA_value -32767\n{cells}\n",
            )
    return stream.getvalue()


def portal(monkeypatch, payload, status="finished"):
    calls = []

    def open_request(request, timeout):
        calls.append(request)
        route = request.full_url.rsplit("/", 1)[-1]
        responses = {
            "grids": [
                {
                    "id": 71,
                    "name": "gebco_2026_global",
                    "projection": "EPSG:4326",
                    "data_sources": [
                        {"id": 81, "name": "gebco_2026"},
                        {"id": 83, "name": "gebco_2026_tid"},
                    ],
                }
            ],
            "formats": [{"id": 93, "name": "ascii"}],
            "queue": {"basketId": "GEBCO_test"},
        }
        if route == "GEBCO_test":
            body = (
                payload
                if "/download/" in request.full_url
                else json.dumps({"status": status}).encode()
            )
        else:
            body = json.dumps(responses[route]).encode()
        return io.BytesIO(body)

    monkeypatch.setattr(gebco_download, "urlopen", open_request)
    return calls


def test_official_subset_preserves_native_grid_and_quality(monkeypatch):
    calls = portal(monkeypatch, archive())
    elevation, tid = gebco_download.download_subset(BOUNDS, (3, 3))
    np.testing.assert_array_equal(elevation, [[-10, -9, -8], [-20, -19, -18], [-30, -29, -28]])
    np.testing.assert_array_equal(tid, np.full((3, 3), 40))
    submission = json.loads(next(r.data for r in calls if r.get_method() == "POST"))
    item = submission["items"][0]
    assert item["grid_id"] == 71
    assert item["data_source_ids"] == [81, 83]
    assert item["formats"] == [93]
    assert (item["left"], item["bottom"], item["right"], item["top"]) == (-1, 50, -0.9875, 50.0125)
    assert submission["email"] is None


@pytest.mark.parametrize("payload", [archive(west=0), archive(tid=999), b"not a zip"])
def test_official_subset_rejects_wrong_grid_quality_or_content(monkeypatch, payload):
    portal(monkeypatch, payload)
    with pytest.raises(DownloadIntegrityError):
        gebco_download.download_subset(BOUNDS, (3, 3))


def test_cancelled_subset_does_not_submit_request(monkeypatch):
    calls = portal(monkeypatch, archive())
    with pytest.raises(JobCancelled):
        gebco_download.download_subset(BOUNDS, (3, 3), cancellation_requested=lambda: True)
    assert calls == []


def test_cancellation_after_submission_stops_polling(monkeypatch):
    calls = portal(monkeypatch, archive(), status="new")
    with pytest.raises(JobCancelled):
        gebco_download.download_subset(
            BOUNDS,
            (3, 3),
            cancellation_requested=lambda: any(r.get_method() == "POST" for r in calls),
        )
    assert not any("/status/" in r.full_url or "/download/" in r.full_url for r in calls)


def test_subset_wait_has_a_deadline(monkeypatch):
    from blender_terrain.errors import ProviderUnavailableError

    portal(monkeypatch, archive(), status="new")
    times = iter((0, 181))
    monkeypatch.setattr(gebco_download.time, "monotonic", lambda: next(times))
    with pytest.raises(ProviderUnavailableError, match="timed out"):
        gebco_download.download_subset(BOUNDS, (3, 3))


def test_acquirer_recovers_from_ceda_failure_and_caches_both_grids(monkeypatch, tmp_path):
    from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
    from blender_terrain.core.roi import BBoxWGS84
    from blender_terrain.errors import ProviderUnavailableError
    from blender_terrain.providers.worldwide import gebco

    def unavailable(*args):
        raise ProviderUnavailableError("CEDA HTTP 500")

    monkeypatch.setattr(gebco, "_fetch", unavailable)
    calls = portal(monkeypatch, archive())
    selection = ProductSelection(
        "gebco", "GEBCO_2026", DatasetKind.BATHYMETRY, SelectionMode.MANUAL, True
    )
    request = LayerRequest(DatasetKind.BATHYMETRY, 463)
    roi = BBoxWGS84(-1, 50, -0.99, 50.01)
    acquirer = gebco.GebcoAcquirer()
    result = acquirer.acquire(selection, request, roi, tmp_path)
    request_count = len(calls)
    cached = acquirer.acquire(selection, request, roi, tmp_path)
    assert len(calls) == request_count
    assert cached.cached_count == 1
    np.testing.assert_array_equal(
        np.load(result.paths[0]), [[-10, -9, -8], [-20, -19, -18], [-30, -29, -28]]
    )
    np.testing.assert_array_equal(np.load(result.auxiliary_paths[0]), np.full((3, 3), 40))
