"""Known Float32 scanline layouts, including a shorter final strip."""

import struct
import zlib

import numpy as np
import pytest

from blender_terrain.errors import RasterFormatError
from blender_terrain.io.bigtiff_tiles import open_float_tile_reader
from blender_terrain.models import ProjectedBounds


def stripped_tiff(*, rows_per_strip=2, compression=1, truncated=False, encoded=False, planar=1):
    values = np.array([[1, 2, -999], [4, 5, 6], [7, 8, 9]], dtype="<f4")
    chunks = [values[row:row + rows_per_strip].tobytes()
              for row in range(0, 3, rows_per_strip)]
    if encoded and compression == 8:
        chunks = [zlib.compress(chunk) for chunk in chunks]
    elif encoded and compression == 5:
        payloads = []
        for chunk in chunks:
            bits = ''.join(f'{code:09b}' for code in (256, *chunk, 257))
            padded = bits.ljust((len(bits)+7)//8*8, '0')
            payloads.append(int(padded, 2).to_bytes(len(padded)//8, 'big'))
        chunks = payloads

    def metadata(offsets):
        tags = [
            (256, 4, (3,)), (257, 4, (3,)), (258, 3, (32,)),
            (259, 3, (compression,)), (262, 3, (1,)), (273, 4, offsets),
            (277, 3, (1,)), (278, 4, (rows_per_strip,)),
            (279, 4, tuple(map(len, chunks))), (339, 3, (3,)),
            (284, 3, (planar,)),
            (33550, 12, (0.5, 0.5, 0)),
            (33922, 12, (0, 0, 0, -88000, -104000, 0)),
            (34735, 3, (1, 1, 0, 3, 1024, 0, 1, 1, 1025, 0, 1, 1, 3072, 0, 1, 3763)),
            (42113, 2, b"-999\0"),
        ]
        entries, extra = [], b""
        base = 8 + 2 + len(tags) * 12 + 4
        for tag, kind, value in tags:
            raw = value if kind == 2 else struct.pack(
                "<" + {3: "H", 4: "I", 12: "d"}[kind] * len(value), *value
            )
            encoded = raw.ljust(4, b"\0") if len(raw) <= 4 else struct.pack("<I", base + len(extra))
            if len(raw) > 4:
                extra += raw
            entries.append(struct.pack("<HHI", tag, kind, len(value)) + encoded)
        return (
            b"II*\0\x08\0\0\0" + struct.pack("<H", len(tags))
            + b"".join(entries) + b"\0" * 4 + extra
        )

    data_offset = len(metadata((0,) * len(chunks)))
    offsets = []
    for chunk in chunks:
        offsets.append(data_offset)
        data_offset += len(chunk)
    payload = metadata(tuple(offsets)) + b"".join(chunks)
    return payload[:-4] if truncated else payload


@pytest.mark.parametrize("rows_per_strip", [1, 2, 3])
@pytest.mark.parametrize("compression", [1, 5, 8])
@pytest.mark.parametrize("planar", [1, 2])
def test_native_scanline_values_georeference_and_nodata(
    tmp_path, rows_per_strip, compression, planar,
):
    path = tmp_path / "source.tif"
    path.write_bytes(stripped_tiff(rows_per_strip=rows_per_strip,
                                   compression=compression, encoded=True, planar=planar))
    reader = open_float_tile_reader(path)
    assert reader.georeference.epsg == 3763
    assert reader.nodata == -999
    expected = np.array([[1, 2, -999], [4, 5, 6], [7, 8, 9]], dtype=np.float32)
    np.testing.assert_array_equal(reader.read_window(0, 0, 3, 3), expected)
    values, bounds = reader.read_bounds(
        ProjectedBounds(-87999.5, -104001.5, -87998.5, -104000.5, 3763)
    )
    np.testing.assert_array_equal(values, [[5, 6], [8, 9]])
    assert bounds == ProjectedBounds(-87999.5, -104001.5, -87998.5, -104000.5, 3763)


@pytest.mark.parametrize("change", ["compressed", "truncated"])
def test_unsupported_or_truncated_strips_fail_explicitly(tmp_path, change):
    path = tmp_path / "bad.tif"
    path.write_bytes(stripped_tiff(compression=8 if change == "compressed" else 1,
                                   truncated=change == "truncated"))
    with pytest.raises(RasterFormatError):
        open_float_tile_reader(path).read_window(0, 0, 3, 3)
