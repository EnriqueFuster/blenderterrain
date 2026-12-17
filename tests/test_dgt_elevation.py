"""DGT adapter contracts: exact native data, cache integrity and optional account."""

import json

import pytest

from blender_terrain.catalog import DatasetKind, LayerRequest, ProductSelection, SelectionMode
from blender_terrain.core.roi import BBoxWGS84
from blender_terrain.errors import (
    DownloadIntegrityError,
    JobCancelled,
    RasterFormatError,
    UserInputError,
)
from tests.test_dgt_cdd import feature, response
from tests.test_geopf_wms import Opener, Response
from tests.test_stripped_tiff import stripped_tiff

ROI = BBoxWGS84(-9.145076, 38.727094, -9.145072, 38.727100)


def selection():
    return ProductSelection('dgt_cdd', 'PT_DGT_MDT_50CM', DatasetKind.DTM,
                            SelectionMode.MANUAL, True)


def tile_document():
    from pyproj import Transformer

    item = feature()
    item['properties']['file:size'] = len(stripped_tiff())
    item['properties']['proj:geometry'] = {
        'type': 'Polygon', 'coordinates': [[[-88000,-104001.5],[-87998.5,-104001.5],
                                          [-87998.5,-104000],[-88000,-104000],[-88000,-104001.5]]]
    }
    ring = item['properties']['proj:geometry']['coordinates'][0]
    transform = Transformer.from_crs(3763, 4326, always_xy=True)
    geographic = [[round(x, 7), round(y, 7)] for x, y in (transform.transform(*p) for p in ring)]
    item['geometry']['coordinates'] = [geographic]
    item['properties']['proj:geometry']['coordinates'] = [geographic]
    return response([item])


@pytest.mark.parametrize('long_root', [False, True])
def test_native_download_is_validated_and_repeat_uses_cached_original(tmp_path, long_root):
    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    if long_root:
        tmp_path = tmp_path / ('x' * max(1, 150-len(str(tmp_path))))
    opener = Opener([tile_document(), Response(stripped_tiff(), 'image/tiff'), tile_document()])
    service = CddElevationAcquirer(opener=opener)
    request = LayerRequest(DatasetKind.DTM)
    first = service.acquire(selection(), request, ROI, tmp_path)
    assert first.paths[0].read_bytes() == stripped_tiff()
    repeated = service.acquire(selection(), request, ROI, tmp_path)
    assert repeated.paths == first.paths and repeated.cached_count == 1
    assert len(opener.requests) == 3
    manifest = json.loads(first.auxiliary_paths[-1].read_text(encoding='utf-8'))
    assert manifest['sources'][0]['epsg'] == 3763
    assert manifest['sources'][0]['native_resolution_m'] == 0.5
    assert 'href' not in manifest['sources'][0]
    assert not list(tmp_path.rglob('*.part'))


def test_incomplete_tiff_is_not_published(tmp_path):
    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    wrong = stripped_tiff()[:-4]
    opener = Opener([tile_document(), Response(wrong, 'image/tiff')])
    with pytest.raises((DownloadIntegrityError, RasterFormatError)):
        CddElevationAcquirer(opener=opener).acquire(
            selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path
        )
    assert not list(tmp_path.rglob('*.tif'))


def test_account_is_optional_until_an_uncached_raster_is_needed(tmp_path):
    from blender_terrain.providers.portugal import account
    from blender_terrain.providers.portugal.cdd import CddClient
    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    account.use_session(None)
    metadata = CddClient(opener=Opener([tile_document()]))
    with pytest.raises(UserInputError, match='DGT'):
        CddElevationAcquirer(client=metadata).acquire(
            selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path
        )


def test_cancelled_acquisition_does_not_contact_service(tmp_path):
    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    opener = Opener([])
    with pytest.raises(JobCancelled):
        CddElevationAcquirer(opener=opener).acquire(
            selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path,
            cancellation_requested=lambda: True,
        )
    assert not opener.requests


def test_retry_refreshes_official_asset_address_instead_of_replaying_it(tmp_path):
    from urllib.error import HTTPError

    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    renewed = json.loads(tile_document().read())
    renewed['features'][0]['assets']['data']['href'] += '?edition=renewed'
    opener = Opener([
        tile_document(), HTTPError('https://cdd.dgterritorio.gov.pt', 503, 'Unavailable', {}, None),
        response(renewed['features']), Response(stripped_tiff(), 'image/tiff'),
    ])
    acquired = CddElevationAcquirer(opener=opener).acquire(
        selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path,
    )
    assert acquired.paths[0].is_file()
    assert opener.requests[1].full_url != opener.requests[3].full_url
    assert len(opener.requests) == 4


def test_readable_but_displaced_tiff_is_rejected_before_publication(tmp_path):
    import struct

    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    wrong = stripped_tiff().replace(
        struct.pack('<6d', 0, 0, 0, -88000, -104000, 0),
        struct.pack('<6d', 0, 0, 0, -87998, -104000, 0),
    )
    opener = Opener([tile_document(), Response(wrong, 'image/tiff')])
    with pytest.raises(DownloadIntegrityError, match='extent'):
        CddElevationAcquirer(opener=opener).acquire(
            selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path,
        )
    assert not list(tmp_path.rglob('*.tif'))


def test_stale_catalog_size_and_nodata_are_recorded_without_overriding_the_tiff(tmp_path):
    from blender_terrain.providers.portugal.elevation import CddElevationAcquirer

    document = json.loads(tile_document().read())
    properties = document['features'][0]['properties']
    properties['file:size'] += 4
    properties['eo:bands'] = [{'unit':'metre', 'noDataValue':-32767}]
    opener = Opener([response(document['features']), Response(stripped_tiff(), 'image/tiff')])
    acquired = CddElevationAcquirer(opener=opener).acquire(
        selection(), LayerRequest(DatasetKind.DTM), ROI, tmp_path,
    )
    source = json.loads(acquired.auxiliary_paths[0].read_text(encoding='utf-8'))['sources'][0]
    assert source['published_bytes'] == len(stripped_tiff())+4
    assert source['bytes'] == len(stripped_tiff())
    assert source['geotiff_nodata'] == -999
    assert len(source['metadata_discrepancies']) == 2


def test_azores_original_crs_is_authoritative_when_published_footprint_agrees(tmp_path):
    import numpy as np
    from pyproj import Transformer

    from blender_terrain.core.roi import RegionOfInterest
    from blender_terrain.io.geotiff import write_geotiff
    from blender_terrain.models import ProjectedBounds
    from blender_terrain.providers.portugal.cdd import CddTile
    from blender_terrain.providers.portugal.elevation import validate_source

    bounds = ProjectedBounds(480400, 4278000, 480402, 4278002, 5015)
    transform = Transformer.from_crs(5015, 4326, always_xy=True)
    ring = [list(transform.transform(x, y)) for x, y in (
        (480400, 4278000), (480402, 4278000), (480402, 4278002),
        (480400, 4278002), (480400, 4278000),
    )]
    footprint = RegionOfInterest.from_geojson_geometry({'type':'Polygon', 'coordinates':[ring]})
    tile = CddTile('island-source', 'ACORES-MDE-1', '2024',
                   'https://cdd.dgterritorio.gov.pt/dgt-be/v1/download/fixture',
                   footprint, 32626, 1, None, None)
    path = tmp_path / 'regional.tif'
    write_geotiff(path, np.array([[1, 2], [3, 4]], dtype=np.float32), bounds, nodata=-32767)
    validate_source(path, tile)
