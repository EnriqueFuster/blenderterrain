from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest

from blender_terrain.errors import NoCoverageError, ProviderContractChanged
from blender_terrain.providers.uk.environment_agency_tiles import parse_composite_tiles


def row(product="lidar_composite_last_return_dsm", resolution="1", year="2022"):
    return {"product":{"id":product}, "resolution":{"id":resolution},
            "year":{"id":year}, "tile":{"id":"SZ6095", "label":"SZ69nw"},
            "uri":f"https://environment.data.gov.uk/tiles/collections/survey/{product}/{year}/{resolution}/SZ6095"}


def test_selects_exact_published_composite_without_changing_resolution_or_return():
    payload = json.dumps({"count":5,"results":[row(),row(resolution="2"),
        row(product="lidar_composite_first_return_dsm"),row(year="2021"),
        row(product="lidar_composite_dtm")] }).encode()
    tiles = parse_composite_tiles(payload, "lidar_composite_last_return_dsm")
    assert len(tiles) == 1
    assert tiles[0].tile_id == "SZ6095"
    assert tiles[0].filename == "SZ69nw_LZ_DSM_1m.tif"


def test_missing_composite_is_not_substituted():
    with pytest.raises(NoCoverageError):
        parse_composite_tiles(json.dumps({"count":1,"results":[row(resolution="2")]}).encode(),
                              "lidar_composite_last_return_dsm")


def test_tile_client_rejects_other_products_before_contacting_the_service(monkeypatch):
    from blender_terrain.core.roi import BBoxWGS84
    from blender_terrain.providers.uk.environment_agency_tiles import EnvironmentAgencyTileClient

    monkeypatch.setattr(
        "blender_terrain.providers.uk.environment_agency_tiles.urlopen",
        lambda *args, **kwargs: pytest.fail("Unsupported products must not make HTTP requests"),
    )
    with pytest.raises(ValueError, match="Unsupported EA composite product"):
        EnvironmentAgencyTileClient().search(
            "GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM", BBoxWGS84(-1.11, 50.79, -1.10, 50.80),
        )


def test_rejects_truncated_search_and_foreign_download_links():
    for payload in ({"count":2,"results":[row()]},
                    {"count":1,"results":[dict(row(),uri="https://other.invalid/file")]}):
        with pytest.raises(ProviderContractChanged):
            parse_composite_tiles(json.dumps(payload).encode(),"lidar_composite_last_return_dsm")


def test_zip_transport_retains_atomic_cache_and_rejects_html(tmp_path: Path, monkeypatch):
    from blender_terrain.errors import DownloadIntegrityError
    from blender_terrain.io.http_download import download_public_zip
    from tests.test_http_download import Response, SequenceOpener

    data=BytesIO()
    with ZipFile(data,"w") as archive:
        archive.writestr("tile.tif",b"fixture")
    opener = SequenceOpener([Response(data.getvalue(),"application/zip")])
    monkeypatch.setattr("blender_terrain.io.http_download.build_opener",lambda *args: opener)
    asset=download_public_zip("https://example.test/tile.zip",tmp_path,"tile.zip",maximum_bytes=1024)
    assert asset.path.read_bytes()==data.getvalue()
    assert download_public_zip("https://example.test/tile.zip",tmp_path,"tile.zip",
                               maximum_bytes=1024).cached
    opener.outcomes.append(Response(b"<html>","application/zip"))
    with pytest.raises(DownloadIntegrityError):
        download_public_zip("https://example.test/bad.zip",tmp_path,"bad.zip",maximum_bytes=1024)


@pytest.mark.parametrize("member", ["../escape.tif", "different_product.tif"])
def test_only_expected_tiff_is_extracted(tmp_path, monkeypatch, member):
    from blender_terrain.core.roi import BBoxWGS84
    from blender_terrain.errors import DownloadIntegrityError
    from blender_terrain.io.http_download import DownloadedAsset
    from blender_terrain.providers.uk.environment_agency_tiles import (
        CompositeTile,
        EnvironmentAgencyTileClient,
    )

    archive=tmp_path/"source.zip"
    with ZipFile(archive,"w") as zipped:
        zipped.writestr(member,b"not a GeoTIFF")
    monkeypatch.setattr("blender_terrain.providers.uk.environment_agency_tiles.download_public_zip",
                        lambda *args,**kwargs:DownloadedAsset(archive,archive.stat().st_size,False))
    tile=CompositeTile("SZ6095","SZ69nw_LZ_DSM_1m.tif","https://example.test/tile")
    with pytest.raises(DownloadIntegrityError,match="expected GeoTIFF"):
        EnvironmentAgencyTileClient().download(tile,tmp_path/"cache",
                                               BBoxWGS84(-1.11,50.79,-1.10,50.80))
    assert not list(tmp_path.rglob("*.tif"))
    assert not list(tmp_path.rglob("*.part"))
