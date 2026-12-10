"""Native WT annotation text-pool decoding regressions."""
from io import BytesIO

import geopandas as gpd
import pytest
from shapely.geometry import Point

from pymapgis import Reader, Writer
from pymapgis.reader import MapGISError, _POINT_RECORD_SIZE, _read_point_params


def _record(length: int, offset: int, point_type: int) -> bytes:
    record = bytearray(_POINT_RECORD_SIZE)
    record[1:3] = length.to_bytes(2, "little")
    record[3:5] = offset.to_bytes(2, "little")
    record[31] = point_type
    return bytes(record)


def test_annotation_text_uses_length_and_pool_offset():
    pool = b"\x00" + b"65" + b"80" + b"\x00"
    section = (bytes(_POINT_RECORD_SIZE)
               + _record(1, 0, 1)
               + _record(2, 1, 0)
               + _record(2, 3, 0))
    params = _read_point_params(BytesIO(section), 0, len(section), pool)
    assert params["annotation_text"].tolist() == ["", "65", "80"]
    assert params["point_type"].tolist() == [1, 0, 0]


def test_annotation_text_index_out_of_range_degrades_per_record():
    pool = b"65"
    section = bytes(_POINT_RECORD_SIZE) + _record(3, 1, 0)
    params = _read_point_params(BytesIO(section), 0, len(section), pool)
    assert params["annotation_text"].tolist() == [""]
    assert params.attrs["annotation_text_errors"] == [{
        "record": 0, "offset": 1, "length": 3,
        "pool_bytes": 2, "reason": "invalid_annotation_text_index",
    }]


def test_derived_annotation_attribute_does_not_duplicate_columns(tmp_path):
    frame = gpd.GeoDataFrame({
        "ID": [1], "annotation_text": [""], "point_type": [1], "symbol_no": [1245],
        "height": [2.0], "width": [2.0], "angle": [0.0], "color": [1],
    }, geometry=[Point(500000, 4000000)], crs=32650)
    path = tmp_path / "points.WT"
    Writer(frame, map_scale=1000, preserve_utm=True).to_file(path)
    reader = Reader(path, read_graphic_params=True)
    assert list(reader.geodataframe.columns).count("annotation_text") == 1
    assert reader.geodataframe["annotation_text"].tolist() == [""]
    assert reader.geodataframe["annotation_text_pool"].tolist() == [""]
