"""Native WT annotation text-pool decoding regressions."""

from io import BytesIO

import geopandas as gpd
import pytest
from shapely.geometry import Point

from pymapgis import Reader, Writer
from pymapgis.reader import _POINT_RECORD_SIZE, MapGISError, _read_point_params


def _record(length: int, offset: int, point_type: int) -> bytes:
    record = bytearray(_POINT_RECORD_SIZE)
    record[1:3] = length.to_bytes(2, "little")
    record[3:5] = offset.to_bytes(2, "little")
    record[31] = point_type
    return bytes(record)


def test_annotation_text_uses_length_and_pool_offset():
    pool = b"\x00" + b"65" + b"80" + b"\x00"
    section = (
        bytes(_POINT_RECORD_SIZE)
        + _record(1, 0, 1)
        + _record(2, 1, 0)
        + _record(2, 3, 0)
    )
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


def test_derived_annotation_attribute_roundtrips_remain_stable(tmp_path):
    frame = gpd.GeoDataFrame(
        {
            "ID": [1],
            "annotation_text": ["user-value"],
            "point_type": [1],
            "symbol_no": [1245],
            "height": [2.0],
            "width": [2.0],
            "angle": [0.0],
            "color": [1],
        },
        geometry=[Point(500000, 4000000)],
        crs=32650,
    )
    first_path = tmp_path / "first.WT"
    second_path = tmp_path / "second.WT"
    Writer(frame, map_scale=1000, preserve_utm=True).to_file(first_path)

    first = Reader(first_path, read_graphic_params=True)
    assert list(first.geodataframe.columns).count("annotation_text") == 1
    assert first.geodataframe["annotation_text"].tolist() == ["user-value"]
    assert first.geodataframe["annotation_text_pool"].tolist() == [""]
    assert first.geodataframe.attrs["mapgis_transient_columns"] == [
        "annotation_text_pool"
    ]

    Writer(first.geodataframe, map_scale=1000, preserve_utm=True).to_file(second_path)
    second = Reader(second_path, read_graphic_params=True)
    assert second.geodataframe.columns.tolist() == first.geodataframe.columns.tolist()
    assert second.geodataframe["annotation_text"].tolist() == ["user-value"]
    assert second.geodataframe["annotation_text_pool"].tolist() == [""]
    assert "annotation_text_poo" not in second.geodataframe
    assert not second.geodataframe.columns.has_duplicates
