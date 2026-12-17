from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from io import BytesIO
from itertools import pairwise
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from blender_terrain.core import inspect_local_elevation, resolve_local_elevation_paths
from blender_terrain.errors import RasterFormatError
from blender_terrain.io.bigtiff_tiles import (
    BigTiffFloatTileReader,
    PixelWindow,
    _decode_jpeg_tile,
    _decompress_lzw,
    open_float_tile_reader,
)
from blender_terrain.io.elevation_mosaic import read_elevation_mosaic
from blender_terrain.io.random_access import HttpRangeReader, RandomAccessReader
from blender_terrain.models import ProjectedBounds


def test_tiff_lzw_decodes_bounded_codes() -> None:
    codes = (256, 65, 66, 257)
    encoded = (int("".join(f"{code:09b}" for code in codes), 2) << 4).to_bytes(5, "big")
    with unittest.TestCase().assertRaisesRegex(RasterFormatError, "expected size"):
        _decompress_lzw(encoded, 3)
    assert _decompress_lzw(encoded, 2) == b"AB"


def test_decodes_jpeg_tile_to_rgb() -> None:
    expected = np.zeros((16, 16, 3), dtype=np.uint8)
    expected[:, :8] = (220, 40, 20)
    expected[:, 8:] = (20, 80, 210)
    stream = BytesIO()
    Image.fromarray(expected, "RGB").save(stream, "JPEG", quality=100, subsampling=0)

    actual = _decode_jpeg_tile(stream.getvalue(), b"\xff\xd8\xff\xd9", 16, 16)

    assert actual.shape == expected.shape
    np.testing.assert_allclose(actual[:, :6].mean((0, 1)), expected[:, :6].mean((0, 1)), atol=3)
    np.testing.assert_allclose(actual[:, 10:].mean((0, 1)), expected[:, 10:].mean((0, 1)), atol=3)


def test_reuses_decoded_tiles_without_sharing_mutable_output(tmp_path: Path) -> None:
    values = np.arange(16, dtype="<f4").reshape(4, 4)
    path = tmp_path / "source.tif"
    _write_minimal_bigtiff(path, values, tile_shape=(2, 2))
    payload = path.read_bytes()
    reads = []

    class CountingSource:
        size = len(payload)

        def read(self, offset, length):
            reads.append((offset, length))
            return payload[offset:offset + length]

    reader = open_float_tile_reader(CountingSource())
    reads.clear()
    first = reader.read_window(0, 0, 3, 3)
    first[:] = -100
    tile = reader.read_tile(0, 0)
    tile[:] = -200
    np.testing.assert_array_equal(reader.read_window(1, 1, 3, 3), values[1:, 1:])
    assert len(reads) == 4, "Each of the four compressed tiles should be read only once"


def test_nodata_uses_the_same_float32_value_as_decoded_pixels(tmp_path: Path) -> None:
    path = tmp_path / 'large-nodata.tif'
    values = np.array([[3.4e38, 1], [2, 3]], dtype='<f4')
    _write_minimal_bigtiff(path, values, nodata='3.4e38')
    reader = open_float_tile_reader(path)
    assert reader.nodata == 3.3999999521443642e38
    assert float(reader.read_tile(0, 0)[0, 0]) == reader.nodata


@pytest.mark.parametrize("cache_budget, expected_reads", [(16, 3), (8, 4)])
def test_decoded_tile_cache_evicts_by_bytes_across_readers(
    tmp_path: Path, monkeypatch, cache_budget: int, expected_reads: int,
) -> None:
    monkeypatch.setattr(
        "blender_terrain.io.bigtiff_tiles._MAX_DECODED_CACHE_BYTES", cache_budget
    )
    path = tmp_path / "source.tif"
    values = np.arange(8, dtype="<f4").reshape(2, 4)
    _write_minimal_bigtiff(path, values, tile_shape=(2, 2))
    payload = path.read_bytes()
    reads = []

    class CountingSource:
        size = len(payload)

        def read(self, offset, length):
            reads.append((offset, length))
            return payload[offset:offset + length]

    first = open_float_tile_reader(CountingSource())
    second = open_float_tile_reader(CountingSource())
    reads.clear()
    first.read_tile(0, 0)
    first.read_tile(0, 0)
    second.read_tile(0, 1)
    np.testing.assert_array_equal(first.read_tile(0, 0), values[:, :2])
    assert len(reads) == expected_reads


def test_decoded_tile_cache_does_not_mix_sources(tmp_path: Path) -> None:
    first_values = np.array([[10, 11], [12, -9999]], dtype="<f4")
    second_values = np.array([[20, 21], [22, -9999]], dtype="<f4")
    first_path, second_path = tmp_path / "first.tif", tmp_path / "second.tif"
    _write_minimal_bigtiff(first_path, first_values)
    _write_minimal_bigtiff(second_path, second_values, scale=2.0)
    first = open_float_tile_reader(first_path)
    second = open_float_tile_reader(second_path)
    np.testing.assert_array_equal(first.read_tile(0, 0), first_values)
    np.testing.assert_array_equal(second.read_tile(0, 0), second_values * 2)
    assert second.nodata == -19998.0
    np.testing.assert_array_equal(first.read_tile(0, 0), first_values)


def test_remote_tiff_batches_tiles_and_preserves_samples_and_bounds(tmp_path: Path) -> None:
    from tests.test_random_access import BytesRangeOpener

    path = tmp_path / "source.tif"
    values = np.random.default_rng(42).random((512, 2048), dtype=np.float32)
    _write_minimal_bigtiff(path, values, tile_shape=(512, 512))
    payload = path.read_bytes()
    opener = BytesRangeOpener(payload)
    groups = []

    class RecordingReader(HttpRangeReader):
        def read_ranges(self, ranges):
            if ranges:
                groups.append(ranges)
            return super().read_ranges(ranges)

    raw = RecordingReader(
        "https://data.example.test/source.tif", tmp_path,
        allowed_hosts=frozenset({"data.example.test"}),
        maximum_source_bytes=len(payload), opener=opener,
    )
    reader = open_float_tile_reader(raw)
    groups.clear()
    opener.calls.clear()
    np.testing.assert_array_equal(reader.read_window(0, 0, 512, 2048), values)
    assert len(groups) == 1 and len(groups[0]) == 4
    requests = sorted(opener.calls)
    assert all(end - start + 1 <= 1_048_576 for start, end in requests)
    assert all(left[1] < right[0] for left, right in pairwise(requests))
    assert reader.georeference.bounds(2048, 512) == (99.0, -823.0, 4195.0, 201.0)
    opener.calls.clear()
    np.testing.assert_array_equal(reader.read_window(1, 1, 500, 2000), values[1:501, 1:2001])
    assert opener.calls == []


class BigTiffTilesTests(unittest.TestCase):
    def test_reads_the_same_tiff_through_random_access(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            expected = np.array([[10.5, 11.5], [12.5, 13.5]], dtype="<f4")
            _write_minimal_bigtiff(path, expected)
            payload = path.read_bytes()

            class MemoryReader(RandomAccessReader):
                size = len(payload)

                def read(self, offset: int, length: int) -> bytes:
                    return payload[offset : offset + length]

            reader = open_float_tile_reader(MemoryReader())

            np.testing.assert_array_equal(reader.read_tile(0, 0), expected)

    def test_inspects_local_elevation_and_derives_wgs84_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            _write_minimal_bigtiff(path, np.zeros((2, 2), dtype="<f4"))

            inspection = inspect_local_elevation(resolve_local_elevation_paths(path))

            self.assertEqual(inspection.paths, (path.resolve(),))
            self.assertEqual(inspection.epsg_codes, (25830,))
            self.assertEqual(inspection.projected_bounds[0].epsg, 25830)
            self.assertEqual(inspection.native_resolution_metres, 2.0)
            self.assertEqual(inspection.total_source_pixels, 4)
            self.assertLess(inspection.bounds_wgs84.west, inspection.bounds_wgs84.east)

    def test_resolves_a_local_folder_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            _write_minimal_bigtiff(folder / "b.tif", np.zeros((2, 2), dtype="<f4"))
            _write_minimal_bigtiff(folder / "a.tiff", np.zeros((2, 2), dtype="<f4"))
            (folder / "ignore.txt").write_text("not a raster", encoding="utf-8")

            paths = resolve_local_elevation_paths(folder)

            self.assertEqual([path.name for path in paths], ["a.tiff", "b.tif"])

    def test_rejects_a_gap_between_local_tiles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            _write_minimal_bigtiff(folder / "west.tif", np.zeros((2, 2), dtype="<f4"))
            _write_minimal_bigtiff(
                folder / "east.tif", np.zeros((2, 2), dtype="<f4"), model_x=108.0
            )

            with self.assertRaisesRegex(RasterFormatError, "contain gaps"):
                inspect_local_elevation(resolve_local_elevation_paths(folder))

    def test_reads_a_single_compressed_tile_and_nodata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            expected = np.array([[10.5, 11.5], [12.5, -9999.0]], dtype="<f4")
            _write_minimal_bigtiff(path, expected)

            reader = BigTiffFloatTileReader(path)

            np.testing.assert_array_equal(reader.read_tile(0, 0), expected)
            self.assertEqual(reader.layout.nodata, -9999.0)
            self.assertEqual(reader.layout.tile_rows, 1)
            self.assertEqual(reader.layout.tile_columns, 1)
            self.assertEqual(reader.georeference.epsg, 25830)
            self.assertEqual(reader.georeference.origin_x, 99.0)
            self.assertEqual(reader.georeference.origin_y, 201.0)
            self.assertEqual(reader.georeference.pixel_width, 2.0)
            self.assertEqual(reader.georeference.pixel_height, -2.0)
            self.assertEqual(reader.georeference.declared_epsg, 25830)
            self.assertEqual(reader.georeference.bounds(2, 2), (99.0, 197.0, 103.0, 201.0))

    def test_rejects_tiles_outside_the_image(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            _write_minimal_bigtiff(path, np.zeros((2, 2), dtype="<f4"))
            reader = BigTiffFloatTileReader(path)

            with self.assertRaises(IndexError):
                reader.read_tile(1, 0)

    def test_reads_a_window_across_tile_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            values = np.arange(16, dtype="<f4").reshape(4, 4)
            _write_minimal_bigtiff(path, values, tile_shape=(2, 2))
            reader = BigTiffFloatTileReader(path)

            np.testing.assert_array_equal(reader.read_window(1, 1, 3, 3), values[1:4, 1:4])

            with self.assertRaisesRegex(ValueError, "outside"):
                reader.read_window(3, 3, 2, 2)

    def test_converts_aligned_bounds_to_an_exact_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            values = np.arange(16, dtype="<f4").reshape(4, 4)
            _write_minimal_bigtiff(path, values, tile_shape=(2, 2))
            reader = BigTiffFloatTileReader(path)
            bounds = ProjectedBounds(101.0, 195.0, 105.0, 199.0, 25830)

            window = reader.window_for_bounds(bounds)
            data, actual_bounds = reader.read_bounds(bounds)

            self.assertEqual(window, PixelWindow(row=1, column=1, height=2, width=2))
            np.testing.assert_array_equal(data, values[1:3, 1:3])
            self.assertEqual(actual_bounds, bounds)

    def test_expands_unaligned_bounds_to_outer_pixel_edges(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            values = np.arange(16, dtype="<f4").reshape(4, 4)
            _write_minimal_bigtiff(path, values, tile_shape=(2, 2))
            reader = BigTiffFloatTileReader(path)
            bounds = ProjectedBounds(101.1, 195.1, 104.9, 198.9, 25830)

            window = reader.window_for_bounds(bounds)
            data, actual_bounds = reader.read_bounds(bounds)

            self.assertEqual(window, PixelWindow(row=1, column=1, height=2, width=2))
            np.testing.assert_array_equal(data, values[1:3, 1:3])
            self.assertEqual(
                actual_bounds, ProjectedBounds(101.0, 195.0, 105.0, 199.0, 25830)
            )

    def test_rejects_bounds_in_another_crs_or_outside_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            _write_minimal_bigtiff(path, np.zeros((2, 2), dtype="<f4"))
            reader = BigTiffFloatTileReader(path)

            with self.assertRaisesRegex(ValueError, "same EPSG"):
                reader.window_for_bounds(ProjectedBounds(99, 197, 101, 199, 25829))
            with self.assertRaisesRegex(ValueError, "outside"):
                reader.window_for_bounds(ProjectedBounds(98, 197, 101, 199, 25830))

    def test_preserves_observed_northing_easting_crs_and_uses_canonical_xy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            _write_minimal_bigtiff(
                path, np.zeros((2, 2), dtype="<f4"), projected_epsg=3042
            )

            georeference = BigTiffFloatTileReader(path).georeference

            self.assertEqual(georeference.declared_epsg, 3042)
            self.assertEqual(georeference.epsg, 25830)

    def test_mosaics_aligned_sources_and_reports_conflicting_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            west_path = Path(directory) / "west.tif"
            east_path = Path(directory) / "east.tif"
            west = np.arange(16, dtype="<f4").reshape(4, 4)
            east = np.arange(100, 116, dtype="<f4").reshape(4, 4)
            _write_minimal_bigtiff(west_path, west, tile_shape=(2, 2))
            _write_minimal_bigtiff(
                east_path,
                east,
                tile_shape=(2, 2),
                projected_epsg=3042,
                model_x=104.0,
            )
            bounds = ProjectedBounds(99.0, 193.0, 111.0, 201.0, 25830)

            mosaic = read_elevation_mosaic(
                (BigTiffFloatTileReader(west_path), BigTiffFloatTileReader(east_path)),
                bounds,
            )

            np.testing.assert_array_equal(mosaic.data[:, :4], west)
            np.testing.assert_array_equal(mosaic.data[:, 4:], east[:, 2:])
            np.testing.assert_array_equal(
                mosaic.source_index,
                np.array([[0, 0, 0, 0, 1, 1]] * 4, dtype=np.int16),
            )
            self.assertEqual(mosaic.overlap_valid_pixels, 8)
            self.assertEqual(mosaic.conflicting_valid_pixels, 8)
            self.assertEqual(mosaic.maximum_overlap_difference, 98.0)

    def test_mosaic_rejects_a_coverage_gap_and_excessive_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            west_path = Path(directory) / "west.tif"
            east_path = Path(directory) / "east.tif"
            values = np.zeros((2, 2), dtype="<f4")
            _write_minimal_bigtiff(west_path, values)
            _write_minimal_bigtiff(east_path, values, model_x=108.0)
            readers = (
                BigTiffFloatTileReader(west_path),
                BigTiffFloatTileReader(east_path),
            )
            bounds = ProjectedBounds(99.0, 197.0, 109.0, 201.0, 25830)

            with self.assertRaisesRegex(RasterFormatError, "do not cover"):
                read_elevation_mosaic(readers, bounds)
            with self.assertRaisesRegex(ValueError, "pixel limit"):
                read_elevation_mosaic(readers, bounds, maximum_pixels=5)

    def test_mosaic_fills_first_source_nodata_from_later_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.tif"
            second_path = Path(directory) / "second.tif"
            first = np.array([[1.0, -9999.0], [3.0, 4.0]], dtype="<f4")
            second = np.array([[10.0, 20.0], [30.0, 40.0]], dtype="<f4")
            _write_minimal_bigtiff(first_path, first)
            _write_minimal_bigtiff(second_path, second)

            mosaic = read_elevation_mosaic(
                (
                    BigTiffFloatTileReader(first_path),
                    BigTiffFloatTileReader(second_path),
                ),
                ProjectedBounds(99.0, 197.0, 103.0, 201.0, 25830),
            )

            np.testing.assert_array_equal(
                mosaic.data, np.array([[1.0, 20.0], [3.0, 4.0]], dtype=np.float32)
            )
            self.assertEqual(mosaic.source_index[0, 1], 1)
            self.assertEqual(mosaic.overlap_valid_pixels, 3)

    def test_mosaic_rejects_sources_on_different_pixel_grids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first_path = Path(directory) / "first.tif"
            shifted_path = Path(directory) / "shifted.tif"
            values = np.zeros((2, 2), dtype="<f4")
            _write_minimal_bigtiff(first_path, values)
            _write_minimal_bigtiff(shifted_path, values, model_x=100.5)
            readers = (
                BigTiffFloatTileReader(first_path),
                BigTiffFloatTileReader(shifted_path),
            )

            with self.assertRaisesRegex(RasterFormatError, "not aligned"):
                read_elevation_mosaic(
                    readers, ProjectedBounds(99.0, 197.0, 103.0, 201.0, 25830)
                )

    def test_decodes_horizontal_differencing_predictor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "elevation.tif"
            expected = np.array([[1.25, 3.5], [-7.0, 2.0]], dtype="<f4")
            _write_minimal_bigtiff(path, expected, predictor=2)

            actual = BigTiffFloatTileReader(path).read_tile(0, 0)

            np.testing.assert_array_equal(actual, expected)

    def test_converts_signed_int32_samples_to_float32(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "integer-elevation.tif"
            expected = np.array([[238, 599], [-9999, -12]], dtype="<i4")
            _write_minimal_bigtiff(path, expected)

            actual = BigTiffFloatTileReader(path).read_tile(0, 0)

            self.assertEqual(actual.dtype, np.float32)
            np.testing.assert_array_equal(actual, expected.astype(np.float32))

    def test_decodes_signed_int32_horizontal_differencing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "integer-predictor.tif"
            expected = np.array([[238, 599], [-20, 12]], dtype="<i4")
            _write_minimal_bigtiff(path, expected, predictor=2)

            actual = BigTiffFloatTileReader(path).read_tile(0, 0)

            np.testing.assert_array_equal(actual, expected.astype(np.float32))

    def test_converts_scaled_uint16_uncertainty_to_float32(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "uncertainty.tif"
            encoded = np.array([[0, 125], [350, 999]], dtype="<u2")
            _write_minimal_bigtiff(path, encoded, predictor=2, scale=0.01, nodata="0")

            reader = BigTiffFloatTileReader(path)
            actual = reader.read_tile(0, 0)

            self.assertEqual(reader.nodata, 0.0)
            np.testing.assert_allclose(actual, encoded.astype(np.float32) * 0.01)

    def test_reads_uint8_quality_mask_as_float32(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quality-mask.tif"
            expected = np.array([[0, 90], [100, 255]], dtype="u1")
            _write_minimal_bigtiff(path, expected, nodata="255")

            reader = BigTiffFloatTileReader(path)

            self.assertEqual(reader.nodata, 255.0)
            np.testing.assert_array_equal(
                reader.read_tile(0, 0), expected.astype(np.float32)
            )


def _write_minimal_bigtiff(
    path: Path,
    values: np.ndarray,
    predictor: int = 1,
    tile_shape: tuple[int, int] | None = None,
    projected_epsg: int = 25830,
    model_x: float = 100.0,
    model_y: float = 200.0,
    scale: float = 1.0,
    nodata: str = "-9999",
    vertical_scale: float = 0.0,
) -> None:
    if values.dtype not in {
        np.dtype("<f4"),
        np.dtype("<i4"),
        np.dtype("<u2"),
        np.dtype("u1"),
    }:
        raise ValueError("Test fixture has an unsupported dtype")
    tile_height, tile_width = tile_shape or values.shape
    if values.shape[0] % tile_height or values.shape[1] % tile_width:
        raise ValueError("Test fixture dimensions must be divisible by tile dimensions")
    compressed_tiles = []
    for row in range(0, values.shape[0], tile_height):
        for column in range(0, values.shape[1], tile_width):
            tile = values[row : row + tile_height, column : column + tile_width]
            encoded = tile
            if predictor == 2:
                bits = tile.view({1: "u1", 2: "<u2", 4: "<u4"}[tile.dtype.itemsize])
                encoded = np.empty_like(bits)
                encoded[:, 0] = bits[:, 0]
                encoded[:, 1:] = bits[:, 1:] - bits[:, :-1]
            compressed_tiles.append(zlib.compress(encoded.tobytes()))
    metadata = (
        b'<GDALMetadata><Item name="SCALE" sample="0">'
        + str(scale).encode("ascii")
        + b"</Item></GDALMetadata>\0"
        if scale != 1.0
        else b""
    )
    entry_count = 15 + bool(metadata)
    external_values_offset = 16 + 8 + entry_count * 20 + 8
    pixel_scale = struct.pack("<3d", 2.0, 2.0, vertical_scale)
    tiepoint = struct.pack("<6d", 0.0, 0.0, 0.0, model_x, model_y, 0.0)
    geo_keys = struct.pack(
        "<16H",
        1,
        1,
        0,
        3,
        1024,
        0,
        1,
        1,
        1025,
        0,
        1,
        2,
        3072,
        0,
        1,
        projected_epsg,
    )
    external_values = pixel_scale + tiepoint + geo_keys + metadata
    pixel_scale_offset = external_values_offset
    tiepoint_offset = pixel_scale_offset + len(pixel_scale)
    geo_keys_offset = tiepoint_offset + len(tiepoint)
    metadata_offset = geo_keys_offset + len(geo_keys)
    index_offset = external_values_offset + len(external_values)
    tile_offsets_offset = index_offset
    tile_byte_counts_offset = tile_offsets_offset + len(compressed_tiles) * 8
    data_offset = tile_byte_counts_offset + len(compressed_tiles) * 8
    tile_offsets: list[int] = []
    next_offset = data_offset
    for compressed in compressed_tiles:
        tile_offsets.append(next_offset)
        next_offset += len(compressed)
    tile_offsets_value = tile_offsets[0] if len(tile_offsets) == 1 else tile_offsets_offset
    tile_byte_counts_value = (
        len(compressed_tiles[0]) if len(compressed_tiles) == 1 else tile_byte_counts_offset
    )
    entries = [
        (256, 16, 1, values.shape[1]),
        (257, 16, 1, values.shape[0]),
        (258, 3, 1, values.dtype.itemsize * 8),
        (259, 3, 1, 8),
        (277, 3, 1, 1),
        (317, 3, 1, predictor),
        (322, 16, 1, tile_width),
        (323, 16, 1, tile_height),
        (324, 16, len(compressed_tiles), tile_offsets_value),
        (325, 16, len(compressed_tiles), tile_byte_counts_value),
        (339, 3, 1, {"f": 3, "i": 2, "u": 1}[values.dtype.kind]),
        (33550, 12, 3, pixel_scale_offset),
        (33922, 12, 6, tiepoint_offset),
        (34735, 3, 16, geo_keys_offset),
        (
            42113,
            2,
            len(nodata) + 1,
            int.from_bytes((nodata + "\0").encode("ascii").ljust(8, b"\0"), "little"),
        ),
    ]
    if metadata:
        entries.append((42112, 2, len(metadata), metadata_offset))
    entries.sort(key=lambda entry: entry[0])
    header = b"II" + struct.pack("<HHHQ", 43, 8, 0, 16)
    directory = struct.pack("<Q", entry_count)
    directory += b"".join(struct.pack("<HHQQ", *entry) for entry in entries)
    directory += struct.pack("<Q", 0)
    index = struct.pack(f"<{len(tile_offsets)}Q", *tile_offsets)
    index += struct.pack(f"<{len(compressed_tiles)}Q", *(len(tile) for tile in compressed_tiles))
    path.write_bytes(
        header + directory + external_values + index + b"".join(compressed_tiles)
    )
