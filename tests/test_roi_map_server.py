from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import pytest

from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.io.roi_map_server import ROIMapSession


def test_map_javascript_with_simulated_loader() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is an optional development test runner, not an add-on dependency")
    result = subprocess.run(
        [node, str(Path(__file__).with_name("roi_map_harness.cjs"))],
        check=False, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_map_opens_without_a_preselected_area() -> None:
    session = ROIMapSession("RECTANGLE")
    url = session.start()
    parsed = urlparse(url)
    token = parse_qs(parsed.query)["token"][0]
    try:
        with urlopen(f"http://{parsed.netloc}/config?token={token}", timeout=2) as response:
            config = json.load(response)
        assert config["bounds"] is None
        assert session.result is None
        assert not session.finished.is_set()
    finally:
        session.close()


def test_map_assets_preserve_csp_and_only_disclose_origin() -> None:
    session = ROIMapSession("POLYGON")
    url = session.start()
    origin = f"http://{urlparse(url).netloc}"
    try:
        with urlopen(url, timeout=2) as response:
            html = response.read().decode("utf-8")
            assert response.headers["Referrer-Policy"] == "origin"
            assert response.headers["Cache-Control"] == "no-store"
            policy = response.headers["Content-Security-Policy"]
            assert "default-src 'self'" in policy
            assert "https://tile.openstreetmap.org" in policy
            assert "https://server.arcgisonline.com" in policy
            assert "unsafe-eval" not in policy
        assert 'id="selection"' in html
        with urlopen(f"{origin}/app.js", timeout=2) as response:
            script = response.read().decode("utf-8")
        assert 'image.referrerPolicy = "origin"' in script
        assert '"no-referrer"' not in script
        assert session.token not in html and session.token not in script
    finally:
        session.close()


def test_map_server_returns_config_and_accepts_one_polygon() -> None:
    session = ROIMapSession("POLYGON", BBoxWGS84(-4, 40, -3, 41))
    url = session.start()
    parsed = urlparse(url)
    token = parse_qs(parsed.query)["token"][0]
    origin = f"http://{parsed.netloc}"
    try:
        with urlopen(f"{origin}/config?token={token}", timeout=2) as response:
            config = json.load(response)
        assert config["mode"] == "POLYGON"
        assert config["bounds"]["west"] == -4
        assert config["default_layer"] == "WORLD_IMAGERY"
        assert [layer["id"] for layer in config["layers"]] == [
            "WORLD_IMAGERY",
            "OSM",
        ]
        assert config["layers"][0]["max_zoom"] == 19
        assert all(layer["max_zoom"] >= 18 for layer in config["layers"])

        geometry = {
            "type": "Polygon",
            "coordinates": [[[-4, 40], [-3, 40], [-3, 41], [-4, 41], [-4, 40]]],
        }
        request = Request(
            f"{origin}/result?token={token}",
            data=json.dumps(geometry).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            assert json.load(response) == {"ok": True}

        assert session.finished.wait(1)
        assert session.result is not None
        assert session.result.bounds == BBoxWGS84(-4, 40, -3, 41)
    finally:
        session.close()


def test_map_server_rejects_an_invalid_token() -> None:
    session = ROIMapSession("RECTANGLE", BBoxWGS84(-4, 40, -3, 41))
    url = session.start()
    origin = f"http://{urlparse(url).netloc}"
    try:
        with pytest.raises(HTTPError) as error:
            urlopen(f"{origin}/config?token=wrong", timeout=2)
        assert error.value.code == 404
    finally:
        session.close()
