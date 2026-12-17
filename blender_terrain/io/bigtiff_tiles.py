"""Constrained TIFF reading for verified tile and Float32 scanline layouts.

This module intentionally supports the little-endian tiled layouts verified in
the current elevation, quality-mask, and RGBNIR providers.
Unsupported layouts fail explicitly so they cannot yield subtly incorrect data.
"""

from __future__ import annotations

import importlib
import io
import math
import re
import struct
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Any, Final

import numpy as np
from numpy.typing import NDArray

from ..errors import RasterFormatError
from ..models import ProjectedBounds
from .random_access import HttpRangeReader, LocalRandomAccessReader, RandomAccessReader

_TYPE_SIZES: Final = {1: 1, 2: 1, 3: 2, 4: 4, 7: 1, 12: 8, 16: 8}
_NUMERIC_FORMATS: Final = {1: "B", 3: "H", 4: "I", 12: "d", 16: "Q"}

_IMAGE_WIDTH: Final = 256
_IMAGE_LENGTH: Final = 257
_BITS_PER_SAMPLE: Final = 258
_COMPRESSION: Final = 259
_PHOTOMETRIC: Final = 262
_STRIP_OFFSETS: Final = 273
_SAMPLES_PER_PIXEL: Final = 277
_ROWS_PER_STRIP: Final = 278
_STRIP_BYTE_COUNTS: Final = 279
_PLANAR_CONFIGURATION: Final = 284
_PREDICTOR: Final = 317
_TILE_WIDTH: Final = 322
_TILE_LENGTH: Final = 323
_TILE_OFFSETS: Final = 324
_TILE_BYTE_COUNTS: Final = 325
_SAMPLE_FORMAT: Final = 339
_JPEG_TABLES: Final = 347
_YCBCR_SUBSAMPLING: Final = 530
_GDAL_NODATA: Final = 42113
_GDAL_METADATA: Final = 42112
_MODEL_PIXEL_SCALE: Final = 33550
_MODEL_TIEPOINT: Final = 33922
_MODEL_TRANSFORMATION: Final = 34264
_GEO_KEY_DIRECTORY: Final = 34735

_GT_MODEL_TYPE: Final = 1024
_GT_RASTER_TYPE: Final = 1025
_GEOGRAPHIC_CRS_TYPE: Final = 2048
_PROJECTED_CRS_TYPE: Final = 3072
DEFAULT_FLOAT_NODATA: Final = -3.4028234663852886e38

TagValue = tuple[int | float, ...] | str | bytes

# One process-wide budget, rather than a separate allocation for every source.
_MAX_DECODED_CACHE_BYTES = 32 * 1_048_576
_DECODED_TILES: OrderedDict[tuple[object, int, int], NDArray[np.float32]] = OrderedDict()
_DECODED_TILES_LOCK = Lock()


def _cached_tile(key: tuple[object, int, int]) -> NDArray[np.float32] | None:
    with _DECODED_TILES_LOCK:
        tile = _DECODED_TILES.get(key)
        if tile is not None:
            _DECODED_TILES.move_to_end(key)
        return tile


def _cache_tile(key: tuple[object, int, int], tile: NDArray[np.float32]) -> None:
    if tile.nbytes > _MAX_DECODED_CACHE_BYTES:
        return
    tile.flags.writeable = False
    with _DECODED_TILES_LOCK:
        _DECODED_TILES[key] = tile
        _DECODED_TILES.move_to_end(key)
        while (
            sum(value.nbytes for value in _DECODED_TILES.values()) > _MAX_DECODED_CACHE_BYTES
            or len(_DECODED_TILES) > 128
        ):
            _DECODED_TILES.popitem(last=False)


@dataclass(frozen=True, slots=True)
class TileLayout:
    """Validated pixel and tile dimensions of a supported elevation TIFF."""

    width: int
    height: int
    tile_width: int
    tile_height: int
    nodata: float | None

    @property
    def tile_columns(self) -> int:
        """Return the number of tile columns in the image."""

        return (self.width + self.tile_width - 1) // self.tile_width

    @property
    def tile_rows(self) -> int:
        """Return the number of tile rows in the image."""

        return (self.height + self.tile_height - 1) // self.tile_height


@dataclass(frozen=True, slots=True)
class GeoReference:
    """North-up projected georeferencing expressed at the outer pixel edge."""

    epsg: int
    origin_x: float
    origin_y: float
    pixel_width: float
    pixel_height: float
    declared_epsg: int

    def bounds(self, width: int, height: int) -> tuple[float, float, float, float]:
        """Return west, south, east, and north bounds for image dimensions."""

        east = self.origin_x + width * self.pixel_width
        south = self.origin_y + height * self.pixel_height
        return self.origin_x, south, east, self.origin_y

    def window_bounds(self, window: PixelWindow) -> ProjectedBounds:
        """Return the outer projected bounds of a pixel window."""

        west = self.origin_x + window.column * self.pixel_width
        north = self.origin_y + window.row * self.pixel_height
        east = west + window.width * self.pixel_width
        south = north + window.height * self.pixel_height
        return ProjectedBounds(west, south, east, north, self.epsg)

    def enclosing_window(self, bounds: ProjectedBounds) -> PixelWindow:
        """Return the smallest grid window that fully contains projected bounds."""

        if bounds.epsg != self.epsg:
            raise ValueError("Projected bounds and raster grid must use the same EPSG code")
        pixel_height = -self.pixel_height
        left = (bounds.west - self.origin_x) / self.pixel_width
        right = (bounds.east - self.origin_x) / self.pixel_width
        top = (self.origin_y - bounds.north) / pixel_height
        bottom = (self.origin_y - bounds.south) / pixel_height
        column = _floor_grid_coordinate(left)
        row = _floor_grid_coordinate(top)
        column_end = _ceil_grid_coordinate(right)
        row_end = _ceil_grid_coordinate(bottom)
        return PixelWindow(row, column, row_end - row, column_end - column)


@dataclass(frozen=True, slots=True)
class PixelWindow:
    """Integer pixel window using a top-left row and column origin."""

    row: int
    column: int
    height: int
    width: int

    def __post_init__(self) -> None:
        if self.row < 0 or self.column < 0:
            raise ValueError("Pixel window origin must be non-negative")
        if self.height <= 0 or self.width <= 0:
            raise ValueError("Pixel window dimensions must be positive")


def split_pixel_window(
    window: PixelWindow, maximum_pixels: int, alignment: int = 1
) -> tuple[PixelWindow, ...]:
    """Split a raster window into square parts bounded by a pixel budget."""

    if maximum_pixels <= 0:
        raise ValueError("Maximum window pixels must be positive")
    if alignment <= 0:
        raise ValueError("Window alignment must be positive")
    side = (math.isqrt(maximum_pixels) // alignment) * alignment
    if side == 0:
        raise ValueError("Pixel budget is smaller than the required alignment")
    return tuple(
        PixelWindow(
            row,
            column,
            min(side, window.row + window.height - row),
            min(side, window.column + window.width - column),
        )
        for row in range(window.row, window.row + window.height, side)
        for column in range(window.column, window.column + window.width, side)
    )


class BigTiffFloatTileReader:
    """Read supported compressed numeric samples as Float32 values."""

    def __init__(self, path: Path | RandomAccessReader) -> None:
        # A token isolates reader lifetimes without retaining the reader or file.
        self._cache_token = object()
        self._source = LocalRandomAccessReader.open(path) if isinstance(path, Path) else path
        self._file_size = self._source.size
        self._byte_order, first_ifd_offset = self._read_header()
        tags = self._read_first_directory(first_ifd_offset)
        self._predictor = _single_value_or_default(tags, _PREDICTOR, 1)
        self._compression = _single_value(tags, _COMPRESSION)
        self._samples_per_pixel = _single_value(tags, _SAMPLES_PER_PIXEL)
        self._bits_per_sample = _uniform_value(tags, _BITS_PER_SAMPLE, self._samples_per_pixel)
        self._sample_format = _uniform_value(tags, _SAMPLE_FORMAT, self._samples_per_pixel)
        self._photometric = _single_value_or_default(tags, _PHOTOMETRIC, 1)
        jpeg_tables = tags.get(_JPEG_TABLES)
        self._jpeg_tables = jpeg_tables if isinstance(jpeg_tables, bytes) else None
        self._scale, self._offset = _parse_gdal_scale_offset(tags)
        self._stripped = not any(
            tag in tags for tag in (_TILE_WIDTH, _TILE_LENGTH, _TILE_OFFSETS, _TILE_BYTE_COUNTS)
        )
        if self._stripped:
            # Native elevation rasters use Float32 strips. Treat each strip
            # as a full-width block, preserving the existing bounded window reader.
            if (
                self._samples_per_pixel != 1 or self._sample_format != 3
                or self._bits_per_sample != 32 or self._compression not in {1, 5, 8}
            ):
                raise RasterFormatError("Unsupported one-band Float32 strip layout")
            tags[_TILE_WIDTH] = tags.get(_IMAGE_WIDTH, ())
            tags[_TILE_LENGTH] = (
                min(_single_value(tags, _ROWS_PER_STRIP), _single_value(tags, _IMAGE_LENGTH)),
            )
            tags[_TILE_OFFSETS] = tags.get(_STRIP_OFFSETS, ())
            tags[_TILE_BYTE_COUNTS] = tags.get(_STRIP_BYTE_COUNTS, ())
        self.layout = self._validate_layout(tags)
        self.georeference = _parse_georeference(tags)
        self._tile_offsets = self._required_values(tags, _TILE_OFFSETS)
        self._tile_byte_counts = self._required_values(tags, _TILE_BYTE_COUNTS)
        expected_tiles = self.layout.tile_columns * self.layout.tile_rows
        if (
            len(self._tile_offsets) != expected_tiles
            or len(self._tile_byte_counts) != expected_tiles
        ):
            raise RasterFormatError("TIFF tile index does not match its image dimensions")
        decoded_tile_bytes = (
            self.layout.tile_width * self.layout.tile_height * self._samples_per_pixel * 4
        )
        self._tile_batch_size = 1
        if isinstance(self._source, HttpRangeReader):
            self._tile_batch_size = max(1, min(
                4,
                16 * 1_048_576 // decoded_tile_bytes,
                4 * 1_048_576 // max(1, max(self._tile_byte_counts)),
            ))

    @property
    def nodata(self) -> float:
        """Return declared NoData or an internal sentinel for all-valid rasters."""

        if self.layout.nodata is None:
            return DEFAULT_FLOAT_NODATA
        # Match the Float32 conversion and arithmetic used for decoded samples.
        # ASCII sentinels such as 3.4e38 otherwise compare differently across
        # NumPy versions and can become false terrain peaks.
        value = np.float32(self.layout.nodata)
        value *= np.float32(self._scale)
        value += np.float32(self._offset)
        return float(value)

    def read_tile(self, row: int, column: int) -> NDArray[np.float32]:
        """Return one image tile cropped to valid pixels at its outer edges."""

        # Public arrays stay writable without allowing mutations of cached data.
        return self._read_tile_batch(((row, column),))[0].copy()

    def _tile_range(self, row: int, column: int) -> tuple[int, int]:
        if not (0 <= row < self.layout.tile_rows and 0 <= column < self.layout.tile_columns):
            raise IndexError("Tile coordinates are outside the image")
        index = row * self.layout.tile_columns + column
        offset = self._tile_offsets[index]
        byte_count = self._tile_byte_counts[index]
        if offset < 0 or byte_count <= 0 or offset + byte_count > self._file_size:
            raise RasterFormatError("TIFF tile points outside the source file")
        return offset, byte_count

    def _read_tile_batch(
        self, coordinates: tuple[tuple[int, int], ...]
    ) -> tuple[NDArray[np.float32], ...]:
        tiles = [_cached_tile((self._cache_token, row, column)) for row, column in coordinates]
        missing = [index for index, tile in enumerate(tiles) if tile is None]
        ranges = tuple(self._tile_range(*coordinates[index]) for index in missing)
        payloads = (
            self._source.read_ranges(ranges)
            if isinstance(self._source, HttpRangeReader)
            else tuple(self._source.read(offset, length) for offset, length in ranges)
        )
        for index, payload in zip(missing, payloads, strict=True):
            row, column = coordinates[index]
            tile = self._decode_tile(row, column, payload)
            _cache_tile((self._cache_token, row, column), tile)
            tiles[index] = tile
        return tuple(tile for tile in tiles if tile is not None)

    def _decode_tile(self, row: int, column: int, compressed: bytes) -> NDArray[np.float32]:
        if len(compressed) != self._tile_range(row, column)[1]:
            raise RasterFormatError("TIFF tile is truncated")

        block_height = (
            min(self.layout.tile_height, self.layout.height - row * self.layout.tile_height)
            if self._stripped else self.layout.tile_height
        )
        expected_bytes = (
            self.layout.tile_width
            * block_height
            * self._samples_per_pixel
            * self._bits_per_sample
            // 8
        )
        tile: NDArray[Any]
        if self._compression == 7:
            tile = _decode_jpeg_tile(
                compressed,
                self._jpeg_tables,
                self.layout.tile_height,
                self.layout.tile_width,
            )
        else:
            if self._compression == 1:
                raw = compressed
                if len(raw) != expected_bytes:
                    raise RasterFormatError("TIFF tile does not match its expected size")
            elif self._compression == 8:
                raw = _inflate_exact(compressed, expected_bytes)
            elif self._compression == 5:
                raw = _decompress_lzw(compressed, expected_bytes)
            else:
                raw = _decompress_zstd(compressed, expected_bytes)
            tile = self._decode_samples(raw, block_height)
        if self._samples_per_pixel == 1 and tile.ndim == 3:
            tile = tile[:, :, 0]
        valid_height = min(
            self.layout.tile_height, self.layout.height - row * self.layout.tile_height
        )
        valid_width = min(
            self.layout.tile_width, self.layout.width - column * self.layout.tile_width
        )
        result = tile[:valid_height, :valid_width].astype(np.float32, copy=True)
        if self._scale != 1.0 or self._offset != 0.0:
            result *= self._scale
            result += self._offset
        return result

    def _decode_samples(self, raw: bytes, height: int) -> NDArray[Any]:
        if self._predictor == 2:
            unsigned_type = {8: "u1", 16: "u2", 32: "u4"}[self._bits_per_sample]
            differences = np.frombuffer(
                raw, dtype=np.dtype(f"{self._byte_order}{unsigned_type}")
            ).reshape(
                height,
                self.layout.tile_width,
                self._samples_per_pixel,
            )
            cumulative_type = {8: np.uint8, 16: np.uint16, 32: np.uint32}[self._bits_per_sample]
            reconstructed = np.cumsum(differences, axis=1, dtype=cumulative_type)
            if self._sample_format == 3:
                tile = reconstructed.view(np.dtype(f"{self._byte_order}f4"))
            elif self._sample_format == 2:
                tile = reconstructed.view(np.dtype(f"{self._byte_order}i4"))
            else:
                tile = reconstructed
        elif self._predictor == 3:
            if self._samples_per_pixel != 1:
                raise RasterFormatError("Multiband floating-point prediction is unsupported")
            tile = _decode_floating_point_predictor(
                raw, height, self.layout.tile_width
            )
        else:
            sample_type = {
                (1, 8): "u1",
                (1, 16): "u2",
                (2, 32): "i4",
                (3, 32): "f4",
            }[(self._sample_format, self._bits_per_sample)]
            tile = np.frombuffer(raw, dtype=np.dtype(f"{self._byte_order}{sample_type}")).reshape(
                height,
                self.layout.tile_width,
                self._samples_per_pixel,
            )
        return tile

    def read_window(self, row: int, column: int, height: int, width: int) -> NDArray[np.float32]:
        """Return a pixel window by decoding only the tiles that intersect it."""

        if row < 0 or column < 0 or height <= 0 or width <= 0:
            raise ValueError("Window origin must be non-negative and dimensions must be positive")
        if row + height > self.layout.height or column + width > self.layout.width:
            raise ValueError("Window extends outside the image")

        result = np.empty(
            (height, width)
            if self._samples_per_pixel == 1
            else (height, width, self._samples_per_pixel),
            dtype=np.float32,
        )
        first_tile_row = row // self.layout.tile_height
        last_tile_row = (row + height - 1) // self.layout.tile_height
        first_tile_column = column // self.layout.tile_width
        last_tile_column = (column + width - 1) // self.layout.tile_width
        coordinates = (
            (tile_row, tile_column)
            for tile_row in range(first_tile_row, last_tile_row + 1)
            for tile_column in range(first_tile_column, last_tile_column + 1)
        )
        while batch := tuple(islice(coordinates, self._tile_batch_size)):
            for (tile_row, tile_column), tile in zip(
                batch, self._read_tile_batch(batch), strict=True
            ):
                tile_top = tile_row * self.layout.tile_height
                tile_left = tile_column * self.layout.tile_width
                intersection_top = max(row, tile_top)
                intersection_left = max(column, tile_left)
                intersection_bottom = min(row + height, tile_top + tile.shape[0])
                intersection_right = min(column + width, tile_left + tile.shape[1])
                result[
                    intersection_top - row : intersection_bottom - row,
                    intersection_left - column : intersection_right - column,
                ] = tile[
                    intersection_top - tile_top : intersection_bottom - tile_top,
                    intersection_left - tile_left : intersection_right - tile_left,
                ]
        return result

    def window_for_bounds(self, bounds: ProjectedBounds) -> PixelWindow:
        """Return the smallest source window that fully contains projected bounds."""

        if bounds.epsg != self.georeference.epsg:
            raise ValueError("Projected bounds and raster must use the same EPSG code")
        raster_west, raster_south, raster_east, raster_north = self.georeference.bounds(
            self.layout.width, self.layout.height
        )
        if (
            bounds.west < raster_west
            or bounds.south < raster_south
            or bounds.east > raster_east
            or bounds.north > raster_north
        ):
            raise ValueError("Projected bounds extend outside the raster")

        return self.georeference.enclosing_window(bounds)

    def read_bounds(self, bounds: ProjectedBounds) -> tuple[NDArray[np.float32], ProjectedBounds]:
        """Read enclosing pixels and return their exact projected outer bounds."""

        window = self.window_for_bounds(bounds)
        data = self.read_window(window.row, window.column, window.height, window.width)
        return data, self.georeference.window_bounds(window)

    def _read_header(self) -> tuple[str, int]:
        header = self._source.read(0, 16)
        if len(header) != 16 or header[:2] != b"II":
            raise RasterFormatError("Only little-endian BigTIFF files are supported")
        version, offset_size, reserved, first_ifd_offset = struct.unpack("<HHHQ", header[2:])
        if version != 43 or offset_size != 8 or reserved != 0:
            raise RasterFormatError("Only the standard BigTIFF header layout is supported")
        if not 16 <= first_ifd_offset < self._file_size:
            raise RasterFormatError("BigTIFF first directory offset is invalid")
        return "<", first_ifd_offset

    def _read_first_directory(self, offset: int) -> dict[int, TagValue]:
        count_bytes = self._source.read(offset, 8)
        entry_count = struct.unpack("<Q", count_bytes)[0]
        directory_size = 8 + entry_count * 20 + 8
        if offset + directory_size > self._file_size:
            raise RasterFormatError("BigTIFF directory points outside the source file")
        entries = self._source.read(offset + 8, entry_count * 20)

        tags: dict[int, TagValue] = {}
        for index in range(entry_count):
            entry = entries[index * 20 : (index + 1) * 20]
            tag, value_type, value_count, value_or_offset = struct.unpack("<HHQQ", entry)
            if value_type not in _TYPE_SIZES:
                continue
            value_size = _TYPE_SIZES[value_type] * value_count
            if value_size > self._file_size:
                raise RasterFormatError("BigTIFF tag has an unreasonable value size")
            if value_size <= 8:
                encoded = entry[12 : 12 + value_size]
            else:
                if value_or_offset + value_size > self._file_size:
                    raise RasterFormatError("BigTIFF tag points outside the source file")
                encoded = self._source.read(value_or_offset, value_size)
            tags[tag] = _decode_value(value_type, value_count, encoded)
        return tags

    def _validate_layout(self, tags: dict[int, TagValue]) -> TileLayout:
        width = _single_value(tags, _IMAGE_WIDTH)
        height = _single_value(tags, _IMAGE_LENGTH)
        tile_width = _single_value(tags, _TILE_WIDTH)
        tile_height = _single_value(tags, _TILE_LENGTH)
        if any(value <= 0 for value in (width, height, tile_width, tile_height)):
            raise RasterFormatError("TIFF image and tile dimensions must be positive")
        if (self._sample_format, self._bits_per_sample) not in {
            (1, 8),
            (1, 16),
            (2, 32),
            (3, 32),
        }:
            raise RasterFormatError("TIFF sample type is unsupported")
        if self._compression not in {1, 5, 7, 8, 50000}:
            raise RasterFormatError("TIFF compression is unsupported")
        if self._samples_per_pixel not in {1, 3, 4}:
            raise RasterFormatError("Only one-band, RGB, and four-band TIFF images are supported")
        planar = _single_value_or_default(tags, _PLANAR_CONFIGURATION, 1)
        if planar not in {1, 2} or (planar == 2 and self._samples_per_pixel != 1):
            raise RasterFormatError("Only interleaved TIFF samples are supported")
        if self._predictor not in {1, 2, 3}:
            raise RasterFormatError("TIFF predictor is unsupported")
        if self._sample_format == 2 and self._predictor == 3:
            raise RasterFormatError("Floating-point prediction cannot encode signed integers")
        if self._sample_format == 1 and self._predictor == 3:
            raise RasterFormatError("Floating-point prediction cannot encode unsigned integers")
        if self._compression == 7 and (
            self._samples_per_pixel != 3
            or self._sample_format != 1
            or self._bits_per_sample != 8
            or self._predictor != 1
            or self._photometric != 6
            or self._jpeg_tables is None
            or tags.get(_YCBCR_SUBSAMPLING) != (2, 2)
        ):
            raise RasterFormatError("Only tiled 8-bit YCbCr JPEG imagery is supported")
        raw_nodata = tags.get(_GDAL_NODATA)
        nodata = float(raw_nodata.rstrip("\x00")) if isinstance(raw_nodata, str) else None
        return TileLayout(width, height, tile_width, tile_height, nodata)

    @staticmethod
    def _required_values(tags: dict[int, TagValue], tag: int) -> tuple[int, ...]:
        value = tags.get(tag)
        if not isinstance(value, tuple) or not all(isinstance(item, int) for item in value):
            raise RasterFormatError(f"BigTIFF required tag {tag} is missing or invalid")
        return tuple(item for item in value if isinstance(item, int))


class ClassicTiffFloatTileReader(BigTiffFloatTileReader):
    """Read a supported classic tiled Float32 TIFF."""

    def _read_header(self) -> tuple[str, int]:
        header = self._source.read(0, 8)
        if len(header) != 8 or header[:2] not in {b"II", b"MM"}:
            raise RasterFormatError("Classic TIFF byte order is invalid")
        byte_order = "<" if header[:2] == b"II" else ">"
        version, first_ifd_offset = struct.unpack(f"{byte_order}HI", header[2:])
        if version != 42:
            raise RasterFormatError("Classic TIFF header version is invalid")
        if not 8 <= first_ifd_offset < self._file_size:
            raise RasterFormatError("Classic TIFF first directory offset is invalid")
        return byte_order, first_ifd_offset

    def _read_first_directory(self, offset: int) -> dict[int, TagValue]:
        count_bytes = self._source.read(offset, 2)
        entry_count = struct.unpack(f"{self._byte_order}H", count_bytes)[0]
        directory_size = 2 + entry_count * 12 + 4
        if offset + directory_size > self._file_size:
            raise RasterFormatError("Classic TIFF directory points outside the source file")
        entries = self._source.read(offset + 2, entry_count * 12)

        tags: dict[int, TagValue] = {}
        for index in range(entry_count):
            entry = entries[index * 12 : (index + 1) * 12]
            tag, value_type, value_count, value_or_offset = struct.unpack(
                f"{self._byte_order}HHII", entry
            )
            if value_type not in _TYPE_SIZES:
                continue
            value_size = _TYPE_SIZES[value_type] * value_count
            if value_size > self._file_size:
                raise RasterFormatError("Classic TIFF tag has an unreasonable value size")
            if value_size <= 4:
                encoded = entry[8 : 8 + value_size]
            else:
                if value_or_offset + value_size > self._file_size:
                    raise RasterFormatError("Classic TIFF tag points outside the source file")
                encoded = self._source.read(value_or_offset, value_size)
            tags[tag] = _decode_value(value_type, value_count, encoded, self._byte_order)
        return tags


def open_float_tile_reader(
    path: Path | RandomAccessReader,
) -> BigTiffFloatTileReader:
    """Open a supported classic TIFF or BigTIFF from its version field."""

    source = LocalRandomAccessReader.open(path) if isinstance(path, Path) else path
    header = source.read(0, 4)
    if len(header) != 4 or header[:2] not in {b"II", b"MM"}:
        raise RasterFormatError("TIFF byte order is invalid")
    byte_order = "<" if header[:2] == b"II" else ">"
    version = struct.unpack(f"{byte_order}H", header[2:])[0]
    if version == 42:
        return ClassicTiffFloatTileReader(source)
    if version == 43:
        return BigTiffFloatTileReader(source)
    raise RasterFormatError("TIFF header version is unsupported")


def _decode_value(value_type: int, count: int, encoded: bytes, byte_order: str = "<") -> TagValue:
    if value_type == 2:
        return encoded.decode("ascii", errors="strict")
    if value_type == 7:
        return encoded
    return struct.unpack(f"{byte_order}{count}{_NUMERIC_FORMATS[value_type]}", encoded)


def _decode_jpeg_tile(
    payload: bytes,
    tables: bytes | None,
    height: int,
    width: int,
) -> NDArray[np.uint8]:
    """Decode one TIFF JPEG tile after restoring its shared JPEG tables."""

    if (
        tables is None
        or not tables.startswith(b"\xff\xd8")
        or not tables.endswith(b"\xff\xd9")
        or not payload.startswith(b"\xff\xd8")
    ):
        raise RasterFormatError("TIFF JPEG tables or tile stream are invalid")
    encoded = tables[:-2] + payload[2:]
    try:
        from PIL import Image, UnidentifiedImageError

        with Image.open(io.BytesIO(encoded)) as image:
            image.load()
            rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise RasterFormatError("TIFF JPEG tile cannot be decoded") from exc
    if rgb.shape != (height, width, 3):
        raise RasterFormatError("TIFF JPEG tile dimensions changed")
    return rgb


def _single_value(tags: dict[int, TagValue], tag: int) -> int:
    values = tags.get(tag)
    if not isinstance(values, tuple) or len(values) != 1 or not isinstance(values[0], int):
        raise RasterFormatError(f"BigTIFF required tag {tag} is missing or invalid")
    return values[0]


def _uniform_value(tags: dict[int, TagValue], tag: int, count: int) -> int:
    values = tags.get(tag)
    if (
        not isinstance(values, tuple)
        or len(values) != count
        or not all(isinstance(value, int) for value in values)
        or len(set(values)) != 1
    ):
        raise RasterFormatError(f"TIFF required tag {tag} is missing or inconsistent")
    return int(values[0])


def _single_value_or_default(tags: dict[int, TagValue], tag: int, default: int) -> int:
    return default if tag not in tags else _single_value(tags, tag)


def _parse_gdal_scale_offset(tags: dict[int, TagValue]) -> tuple[float, float]:
    metadata = tags.get(_GDAL_METADATA)
    if not isinstance(metadata, str):
        return 1.0, 0.0

    def value(name: str, default: float) -> float:
        match = re.search(rf'<Item\s+name="{name}"[^>]*>([^<]+)</Item>', metadata, re.IGNORECASE)
        if match is None:
            return default
        parsed = float(match.group(1))
        if not math.isfinite(parsed):
            raise RasterFormatError("GDAL raster scale or offset is not finite")
        return parsed

    scale = value("SCALE", 1.0)
    offset = value("OFFSET", 0.0)
    if scale <= 0.0:
        raise RasterFormatError("GDAL raster scale must be positive")
    return scale, offset


def georeference_from_tags(tags: dict[int, TagValue]) -> GeoReference:
    """Decode GeoTIFF positioning independently from strip or tile storage."""
    return _parse_georeference(tags)


def _parse_georeference(tags: dict[int, TagValue]) -> GeoReference:
    keys = _parse_geo_keys(tags)
    model_type = keys.get(_GT_MODEL_TYPE)
    if model_type not in {1, 2}:
        raise RasterFormatError("GeoTIFF coordinate system type is unsupported")
    raster_type = keys.get(_GT_RASTER_TYPE)
    if raster_type not in {1, 2}:
        raise RasterFormatError("GeoTIFF raster type is missing or unsupported")
    crs_key = _PROJECTED_CRS_TYPE if model_type == 1 else _GEOGRAPHIC_CRS_TYPE
    declared_epsg = keys.get(crs_key)
    if declared_epsg is None or declared_epsg == 32767:
        raise RasterFormatError("GeoTIFF has no directly encoded projected EPSG code")
    # Delay the domain import so standalone I/O imports do not cycle through core.
    from ..core.crs import canonical_xy_epsg

    epsg = canonical_xy_epsg(declared_epsg)

    origin_x, origin_y, pixel_width, pixel_height = _parse_affine_transform(tags)
    if raster_type == 2:
        origin_x -= pixel_width / 2
        origin_y -= pixel_height / 2
    return GeoReference(
        epsg=epsg,
        origin_x=origin_x,
        origin_y=origin_y,
        pixel_width=pixel_width,
        pixel_height=pixel_height,
        declared_epsg=declared_epsg,
    )


def _parse_affine_transform(
    tags: dict[int, TagValue],
) -> tuple[float, float, float, float]:
    transformation = tags.get(_MODEL_TRANSFORMATION)
    if transformation is not None:
        if not isinstance(transformation, tuple) or len(transformation) != 16:
            raise RasterFormatError("GeoTIFF model transformation is invalid")
        if (
            transformation[1] != 0
            or transformation[2] != 0
            or transformation[4] != 0
            or transformation[6] != 0
            or transformation[8:12] != (0.0, 0.0, 0.0, 0.0)
            or transformation[12:16] != (0.0, 0.0, 0.0, 1.0)
            or transformation[0] <= 0
            or transformation[5] >= 0
        ):
            raise RasterFormatError("Only north-up GeoTIFF transformations are supported")
        return (
            float(transformation[3]),
            float(transformation[7]),
            float(transformation[0]),
            float(transformation[5]),
        )

    scale = _numeric_values(tags, _MODEL_PIXEL_SCALE, 3)
    tiepoint = _numeric_values(tags, _MODEL_TIEPOINT, 6)
    if scale[0] <= 0 or scale[1] <= 0:
        raise RasterFormatError("GeoTIFF pixel scale must be positive")
    # Some elevation TIFFs declare an identity Z scale. This does not change
    # their samples or XY grid; actual vertical transforms remain unsupported.
    if scale[2] not in {0, 1} or tiepoint[2] != 0 or tiepoint[5] != 0:
        raise RasterFormatError("GeoTIFF vertical model coordinates are not supported")
    return (
        float(tiepoint[3] - tiepoint[0] * scale[0]),
        float(tiepoint[4] + tiepoint[1] * scale[1]),
        float(scale[0]),
        -float(scale[1]),
    )


def _numeric_values(tags: dict[int, TagValue], tag: int, count: int) -> tuple[int | float, ...]:
    values = tags.get(tag)
    if not isinstance(values, tuple) or len(values) != count:
        raise RasterFormatError(f"GeoTIFF required tag {tag} is missing or invalid")
    return values


def _parse_geo_keys(tags: dict[int, TagValue]) -> dict[int, int]:
    raw_directory = tags.get(_GEO_KEY_DIRECTORY)
    if not isinstance(raw_directory, tuple) or not all(
        isinstance(value, int) for value in raw_directory
    ):
        raise RasterFormatError("GeoTIFF key directory is missing or invalid")
    directory = tuple(raw_directory)
    if (
        len(directory) < 4
        or directory[0] != 1
        or directory[1] != 1
        or directory[2] not in {0, 1, 2}
    ):
        raise RasterFormatError("GeoTIFF key directory header is unsupported")
    key_count = int(directory[3])
    if len(directory) != 4 + key_count * 4:
        raise RasterFormatError("GeoTIFF key directory length is invalid")
    keys: dict[int, int] = {}
    for index in range(key_count):
        key, location, count, value = directory[4 + index * 4 : 8 + index * 4]
        if location == 0 and count == 1:
            keys[int(key)] = int(value)
    return keys


def _inflate_exact(compressed: bytes, expected_size: int) -> bytes:
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(compressed, expected_size + 1)
        if len(raw) > expected_size:
            raise RasterFormatError("TIFF block exceeds its expected decoded size")
        raw += decompressor.flush(expected_size + 1 - len(raw))
    except zlib.error as exc:
        raise RasterFormatError("TIFF block has invalid Deflate data") from exc
    if (len(raw) != expected_size or not decompressor.eof
            or decompressor.unconsumed_tail or decompressor.unused_data):
        raise RasterFormatError("TIFF tile does not decompress to its expected size")
    return raw


def _decompress_lzw(compressed: bytes, expected_size: int) -> bytes:
    """Decode TIFF LZW (MSB-first, early code-width change) with bounded output."""

    dictionary = [bytes([value]) for value in range(256)] + [b"", b""]
    width, bit_offset, previous = 9, 0, b""
    output = bytearray()
    while bit_offset + width <= len(compressed) * 8:
        byte_offset, shift = divmod(bit_offset, 8)
        encoded = int.from_bytes(compressed[byte_offset : byte_offset + 3].ljust(3, b"\0"), "big")
        code = (encoded >> (24 - shift - width)) & ((1 << width) - 1)
        bit_offset += width
        if code == 256:
            dictionary = [bytes([value]) for value in range(256)] + [b"", b""]
            width, previous = 9, b""
            continue
        if code == 257:
            if len(output) != expected_size:
                raise RasterFormatError("TIFF LZW tile does not match its expected size")
            return bytes(output)
        if code < len(dictionary):
            entry = dictionary[code]
        elif code == len(dictionary) and previous:
            entry = previous + previous[:1]
        else:
            raise RasterFormatError("TIFF LZW tile contains an invalid code")
        output.extend(entry)
        if len(output) > expected_size:
            raise RasterFormatError("TIFF LZW tile exceeds its expected size")
        if previous and len(dictionary) < 4096:
            dictionary.append(previous + entry[:1])
            if len(dictionary) == (1 << width) - 1 and width < 12:
                width += 1
        previous = entry
        if len(output) == expected_size:
            return bytes(output)
    raise RasterFormatError("TIFF LZW tile is truncated")


def _decompress_zstd(compressed: bytes, expected_size: int) -> bytes:
    try:
        module = importlib.import_module("zstandard")
        raw = module.ZstdDecompressor().decompress(compressed, max_output_size=expected_size)
    except (ImportError, ModuleNotFoundError) as exc:
        raise RasterFormatError("Zstandard support is unavailable in this Python runtime") from exc
    if not isinstance(raw, bytes) or len(raw) != expected_size:
        raise RasterFormatError("TIFF Zstandard tile does not decompress to its expected size")
    return raw


def _decode_floating_point_predictor(
    encoded: bytes, height: int, width: int
) -> NDArray[np.float32]:
    """Undo TIFF Predictor 3 for one little-endian single-band Float32 tile."""

    rows = np.frombuffer(encoded, dtype=np.uint8).copy().reshape(height, width * 4)
    np.cumsum(rows, axis=1, dtype=np.uint8, out=rows)
    bytes_by_significance = rows.reshape(height, 4, width)
    native_bytes = bytes_by_significance[:, ::-1, :].transpose(0, 2, 1).copy()
    return native_bytes.view("<f4").reshape(height, width)


def _floor_grid_coordinate(value: float) -> int:
    nearest = round(value)
    return nearest if abs(value - nearest) <= 1e-9 else math.floor(value)


def _ceil_grid_coordinate(value: float) -> int:
    nearest = round(value)
    return nearest if abs(value - nearest) <= 1e-9 else math.ceil(value)
