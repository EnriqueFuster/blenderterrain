"""CDD discovery contracts, independent of user accounts and raster decoding."""

import copy
import json

import pytest

from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.errors import JobCancelled, ProviderContractChanged, ProviderUnavailableError
from tests.test_geopf_wms import Opener, Response


def feature(identifier="tile-2024", *, version="01"):
    return {
        "type": "Feature",
        "id": identifier,
        "collection": "MDT-50cm",
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [-9.15, 38.71],
                    [-9.13, 38.71],
                    [-9.13, 38.73],
                    [-9.15, 38.73],
                    [-9.15, 38.71],
                ]
            ],
        },
        "properties": {
            "version": version,
            "datetime": "2025-04-01T00:00:00Z",
            "file:size": 16012379,
            "proj:projjson": {"id": {"authority": "EPSG", "code": 3763}},
        },
        "assets": {
            "data": {
                "href": "https://cdd.dgterritorio.gov.pt/dgt-be/v1/download/abc123",
                "type": "image/tiff; application=geotiff",
                "roles": ["data"],
            }
        },
    }


def response(features, **extra):
    return Response(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": features,
                **extra,
            }
        ).encode(),
        "application/geo+json",
    )


ROI = BBoxWGS84(-9.142, 38.721, -9.141, 38.722)


def test_search_preserves_source_metadata_and_filters_actual_footprints():
    from blender_terrain.providers.portugal.cdd import CddClient

    outside = feature("outside")
    outside["geometry"]["coordinates"][0] = [
        [-8, 39],
        [-7.99, 39],
        [-7.99, 39.01],
        [-8, 39.01],
        [-8, 39],
    ]
    opener = Opener([response([outside, feature()])])
    tiles = CddClient(opener=opener).search("MDT-50cm", ROI)
    assert len(tiles) == 1
    tile = tiles[0]
    assert (tile.collection, tile.version, tile.epsg, tile.resolution_m) == (
        "MDT-50cm",
        "01",
        3763,
        0.5,
    )
    assert tile.expected_bytes == 16012379
    assert tile.acquisition_date == "2025-04-01T00:00:00Z"
    assert (
        tile.cache_key
        == CddClient(opener=Opener([response([feature()])]))
        .search(
            "MDT-50cm",
            ROI,
        )[0]
        .cache_key
    )
    request = opener.requests[0]
    assert request.full_url == "https://cdd.dgterritorio.gov.pt/dgt-be/v1/search"
    assert json.loads(request.data)["bbox"] == [-9.142, 38.721, -9.141, 38.722]


def test_truncated_search_is_split_and_deduplicated():
    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener(
        [
            response([feature()], context={"matched": 2, "returned": 1}),
            response([feature()]),
            response([feature(), feature("other")]),
        ]
    )
    tiles = CddClient(opener=opener).search("MDT-50cm", ROI)
    assert [tile.id for tile in tiles] == ["other", "tile-2024"]
    assert len(opener.requests) == 3


@pytest.mark.parametrize(
    "document",
    [
        {"code": "Error", "description": "upstream failure"},
        {"type": "FeatureCollection"},
        {"type": "FeatureCollection", "features": [], "context": {"matched": "bad"}},
    ],
)
def test_http_200_errors_are_not_empty_coverage(document):
    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener([Response(json.dumps(document).encode(), "application/json")])
    with pytest.raises(ProviderContractChanged):
        CddClient(opener=opener).search("MDT-50cm", ROI)


@pytest.mark.parametrize("change", ["host", "crs", "collection", "geometry"])
def test_invalid_source_contract_is_rejected(change):
    from blender_terrain.providers.portugal.cdd import CddClient

    item = feature()
    if change == "host":
        item["assets"]["data"]["href"] = "https://untrusted.example/tile.tif"
    elif change == "crs":
        item["properties"]["proj:projjson"]["id"]["code"] = 4326
    elif change == "collection":
        item["collection"] = "MDS-2m"
    else:
        item["geometry"] = None
    with pytest.raises(ProviderContractChanged):
        CddClient(opener=Opener([response([item])])).search("MDT-50cm", ROI)


def test_versions_have_distinct_cache_identities():
    from blender_terrain.providers.portugal.cdd import CddClient

    first, second = feature(), feature(version="02")
    tiles = CddClient(opener=Opener([response([first, second])])).search("MDT-50cm", ROI)
    assert len(tiles) == 2
    assert tiles[0].cache_key != tiles[1].cache_key
    changed = copy.deepcopy(first)
    changed["assets"]["data"]["href"] = (
        "https://cdd.dgterritorio.gov.pt/dgt-be/v1/download/renewed?signature=temporary"
    )
    other = CddClient(opener=Opener([response([changed])])).search("MDT-50cm", ROI)[0]
    assert tiles[0].cache_key == other.cache_key


def test_empty_is_valid_and_cancellation_does_not_contact_service():
    from blender_terrain.providers.portugal.cdd import CddClient

    assert CddClient(opener=Opener([response([])])).search("MDT-50cm", ROI) == ()
    opener = Opener([])
    with pytest.raises(JobCancelled):
        CddClient(opener=opener).search("MDT-50cm", ROI, cancellation_requested=lambda: True)
    assert opener.requests == []


def test_persistent_truncation_cannot_return_partial_results():
    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener([response([], context={"matched": 10, "returned": 0}) for _ in range(10)])
    with pytest.raises(ProviderUnavailableError, match="incomplete"):
        CddClient(opener=opener).search("MDT-50cm", ROI)
    assert len(opener.requests) <= 10


def test_refreshed_asset_signature_does_not_duplicate_a_tile():
    from blender_terrain.providers.portugal.cdd import CddClient

    first, second = feature(), feature()
    second["assets"]["data"]["href"] += "?signature=new"
    assert len(CddClient(opener=Opener([response([first, second])])).search("MDT-50cm", ROI)) == 1


def test_login_redirect_is_not_reported_as_empty_coverage():
    from urllib.error import HTTPError

    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener([HTTPError("https://cdd.dgterritorio.gov.pt", 302, "Found", {}, None)])
    with pytest.raises(ProviderUnavailableError, match="HTTP 302"):
        CddClient(opener=opener).search("MDT-50cm", ROI)


def test_metadata_requests_are_bounded_by_area():
    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener([response([]) for _ in range(64)])
    assert CddClient(opener=opener).search("MDT-50cm", BBoxWGS84(-9.2, 38.7, -9, 38.9)) == ()
    assert 1 < len(opener.requests) <= 64
    from blender_terrain.core.roi import RegionOfInterest
    from blender_terrain.core.spatial import PolygonMask

    for request in opener.requests:
        bounds = BBoxWGS84(*json.loads(request.data)["bbox"])
        assert PolygonMask.from_region(RegionOfInterest.from_bbox(bounds)).area_m2 <= 100_000_000


def test_next_link_never_redirects_discovery_to_an_internal_host():
    from blender_terrain.providers.portugal.cdd import CddClient

    opener = Opener(
        [
            response([], links=[{"rel": "next", "href": "https://internal.invalid/search"}]),
            response([feature()]),
            response([]),
        ]
    )
    assert len(CddClient(opener=opener).search("MDT-50cm", ROI)) == 1
    assert all(
        request.full_url == "https://cdd.dgterritorio.gov.pt/dgt-be/v1/search"
        for request in opener.requests
    )


@pytest.mark.parametrize('epsg', [32626, 32625, 5014, 5015])
def test_azores_uses_published_bound_crs_and_edition_without_mainland_defaults(epsg):
    from pyproj import CRS

    from blender_terrain.providers.portugal.cdd import CddClient

    item = feature()
    item['collection'] = 'ACORES-MDS-1'
    item['properties'].pop('version')
    item['properties']['published'] = '2026-06-03T17:47:13Z'
    item['properties']['proj:projjson'] = CRS.from_epsg(epsg).to_json_dict()
    tile = CddClient(opener=Opener([response([item])])).search('ACORES-MDS-1', ROI)[0]
    assert (tile.epsg, tile.resolution_m, tile.version) == (epsg, 1, '2026-06-03T17:47:13Z')
    assert tile.source_metadata['proj:projjson']['id']['code'] == epsg


def test_azores_does_not_assume_epsg_from_the_collection():
    from blender_terrain.providers.portugal.cdd import CddClient

    item = feature()
    item['collection'] = 'ACORES-MDS-1'
    with pytest.raises(ProviderContractChanged):
        CddClient(opener=Opener([response([item])])).search('ACORES-MDS-1', ROI)
