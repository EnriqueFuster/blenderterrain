"""Official batch contracts and native TIFF acquisition without Java."""

from unittest.mock import patch

import pytest

from blender_terrain.errors import ProviderContractChanged
from blender_terrain.providers.spain.cnig_batch import parse_batch_code, parse_batch_list
from blender_terrain.providers.spain.cnig_models import CnigCatalogItem, CnigProduct
from blender_terrain.providers.spain.cnig_portal import CNIGPortalClient

JNLP = """<jnlp codebase="https://centrodedescargas.cnig.es/CentroDescargas">
<application-desc main-class="descargascdd.CnigCDD">
<argument>ES</argument><argument>LIGW261368968</argument></application-desc></jnlp>"""
ITEM = CnigCatalogItem(CnigProduct.MDS02, "MDS02-ETRS89-H30-PM-2-0722-1.TIF", "COG", "11610978")
URL = (
    "http://ftpcdd.cnig.es/PUBLICACION_CNIG_DATOS_VARIOS/MDS02/H30/MDS02_ETRS89_H30_PM-2_0722-1.tif"
)


def test_extracts_only_the_issued_batch_identifier():
    assert parse_batch_code(JNLP) == "LIGW261368968"


@pytest.mark.parametrize(
    "body",
    [
        JNLP.replace("LIGW261368968", "../bad"),
        JNLP.replace("https://centrodedescargas.cnig.es", "https://other.invalid"),
        "<html>Denied</html>",
    ],
)
def test_rejects_changed_batch_descriptors(body):
    with pytest.raises(ProviderContractChanged):
        parse_batch_code(body)


def test_resolves_exact_sheet_with_observed_filename_alias():
    assert parse_batch_list(f"{URL}|109.53|11610978\n", ITEM) == URL


@pytest.mark.parametrize(
    "body",
    [
        f"{URL}|109.53|999",
        f"{URL.replace('ftpcdd.cnig.es', 'other.invalid')}|109.53|11610978",
        f"{URL.replace('0722-1', '0723-1')}|109.53|11610978",
        f"{URL}|109.53|11610978\n{URL}|109.53|11610978",
        "<html>Denied</html>",
    ],
)
def test_does_not_accept_other_resources(body):
    with pytest.raises(ProviderContractChanged):
        parse_batch_list(body, ITEM)


@pytest.mark.parametrize("product", [p for p in CnigProduct if p != CnigProduct.PNOA_MA])
def test_all_elevation_products_use_python_batch_download(product, tmp_path):
    item = CnigCatalogItem(product, "sheet.tif", "COG", "123")
    with patch(
        "blender_terrain.providers.spain.cnig_batch.download_official_item",
        return_value=tmp_path / "sheet.tif",
    ) as download:
        assert CNIGPortalClient().download_item(item, tmp_path) == tmp_path / "sheet.tif"
    download.assert_called_once()


def test_pnoa_does_not_use_elevation_batch_download(tmp_path):
    from blender_terrain.errors import ProviderUnavailableError

    item = CnigCatalogItem(CnigProduct.PNOA_MA, "sheet.tif", "COG", "123")
    with (
        patch("blender_terrain.providers.spain.cnig_batch.download_official_item") as download,
        patch.object(
            CNIGPortalClient, "_request", side_effect=ProviderUnavailableError("original")
        ),
        pytest.raises(ProviderUnavailableError),
    ):
        CNIGPortalClient().download_item(item, tmp_path)
    download.assert_not_called()


def test_identity_vertical_scale_keeps_pixels_and_xy_georeference(tmp_path):
    import numpy as np

    from blender_terrain.io.bigtiff_tiles import open_float_tile_reader
    from tests.test_bigtiff_tiles import _write_minimal_bigtiff

    path = tmp_path / "identity.tif"
    values = np.array([[10, 20], [30, 40]], dtype="<f4")
    _write_minimal_bigtiff(path, values, vertical_scale=1.0)
    reader = open_float_tile_reader(path)
    np.testing.assert_array_equal(reader.read_tile(0, 0), values)
    assert reader.georeference.pixel_width == 2
    assert reader.georeference.origin_x == 99


def test_nonidentity_vertical_scale_is_still_rejected(tmp_path):
    import numpy as np

    from blender_terrain.errors import RasterFormatError
    from blender_terrain.io.bigtiff_tiles import open_float_tile_reader
    from tests.test_bigtiff_tiles import _write_minimal_bigtiff

    path = tmp_path / "scaled.tif"
    _write_minimal_bigtiff(path, np.ones((2, 2), dtype="<f4"), vertical_scale=2)
    with pytest.raises(RasterFormatError, match="vertical"):
        open_float_tile_reader(path)


@pytest.mark.parametrize("cancelled", [False, True])
def test_download_is_validated_and_published_without_java(tmp_path, cancelled):
    from functools import partial

    import numpy as np

    from blender_terrain.errors import JobCancelled
    from blender_terrain.io.http_download import download_public_tiff
    from tests.test_bigtiff_tiles import _write_minimal_bigtiff
    from tests.test_http_download import Response, SequenceOpener

    source = tmp_path / "fixture.tif"
    _write_minimal_bigtiff(source, np.array([[10, 20], [30, 40]], dtype="<f4"))
    payload = source.read_bytes()
    source.unlink()
    item = CnigCatalogItem(CnigProduct.MDT02, "MDT02-ETRS89-HU30-sheet.tif", "COG", "123")
    opener = SequenceOpener([Response(payload)])

    def progress(written, expected):
        if cancelled and written:
            raise JobCancelled("cancelled")

    with (
        patch.object(
            CNIGPortalClient,
            "resolve_batch_download",
            return_value="http://ftpcdd.cnig.es/" + item.filename,
        ),
        patch(
            "blender_terrain.providers.spain.cnig_batch.download_public_tiff",
            partial(download_public_tiff, opener=opener),
        ),
        patch("subprocess.Popen", side_effect=AssertionError("No Java permitted")),
    ):
        if cancelled:
            with pytest.raises(JobCancelled):
                CNIGPortalClient().download_item(item, tmp_path, progress_callback=progress)
            assert list(tmp_path.iterdir()) == []
        else:
            path = CNIGPortalClient().download_item(item, tmp_path, progress_callback=progress)
            assert path.read_bytes() == payload
            assert list(tmp_path.iterdir()) == [path]


def test_batch_authorization_failure_does_not_invent_a_token():
    from blender_terrain.errors import DownloadAuthorizationRequired

    with (
        patch.object(
            CNIGPortalClient,
            "_request",
            side_effect=["checkFile", '{"msj":"DENIED","totalFiles":0}'],
        ) as request,
        pytest.raises(DownloadAuthorizationRequired),
    ):
        CNIGPortalClient().prepare_batch_download(ITEM)
    assert request.call_count == 2
