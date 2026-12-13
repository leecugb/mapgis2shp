"""Regression tests for legacy two-point-stroke Fillgrph records."""
from __future__ import annotations

import struct

import pytest
from pymapgis import testing
from pymapgis.fillgrph import FillgrphLib, pattern_geometry


def _library_with_record(tmp_path, record: bytes) -> FillgrphLib:
    data = struct.pack("<I", 1) + b"\x00\x00" + struct.pack("<IH", 12, 1) + record
    path = tmp_path / "Fillgrph.lib"
    path.write_bytes(data)
    return FillgrphLib(str(path))


def test_pattern_8_legacy_record_decodes_four_vertical_strokes():
    lib = FillgrphLib(str(testing.slib_path() / "Fillgrph.lib")
    )
    pattern = lib.decode(8)
    assert pattern is not None
    assert pattern.grid == 1 and pattern.unit == 16
    assert len(pattern.strokes) == 4
    assert [s.kind for s in pattern.strokes] == [2, 2, 2, 2]
    assert [s.width for s in pattern.strokes] == [3, 3, 3, 3]
    assert [len(s.points) for s in pattern.strokes] == [2, 2, 2, 2]
    assert pattern.strokes[0].points[0] == pytest.approx((0.1, 1.0))
    assert pattern.strokes[1].points[0] == pytest.approx((0.35625, 0.0))
    assert pattern.strokes[2].points[0] == pytest.approx((0.6, 1.0))
    assert pattern.strokes[3].points[0] == pytest.approx((0.85, 0.0))
    geometry = pattern_geometry(lib, 8)
    assert geometry is not None
    assert len(geometry["polylines"]) == 4
    assert all(len(line) == 2 for line in geometry["polylines"])


def test_pattern_11_legacy_record_decodes_ten_diagonal_strokes():
    lib = FillgrphLib(str(testing.slib_path() / "Fillgrph.lib")
    )
    pattern = lib.decode(11)
    assert pattern is not None
    assert pattern.grid == 1 and pattern.unit == 40
    assert len(pattern.strokes) == 10
    assert [s.kind for s in pattern.strokes] == [2] * 10
    assert [s.width for s in pattern.strokes] == [2] * 10
    assert [len(s.points) for s in pattern.strokes] == [2] * 10
    first = pattern.strokes[0].points
    assert first[0] == pytest.approx((0.0, 0.5))
    assert first[1] == pytest.approx((0.1, 0.55))
    geometry = pattern_geometry(lib, 11)
    assert geometry is not None
    assert len(geometry["polylines"]) == 10


def test_legacy_layout_rejects_bad_count_and_bad_length(tmp_path):
    # Same legacy shape as pattern 8, but the third count is not two.
    block = struct.pack("<5H", 2, 0, 0, 3, 4)
    counts = struct.pack("<4H", 2, 2, 0, 2)
    coordinates = struct.pack("<16f", *([0.0] * 16)
    )
    lib = _library_with_record(tmp_path, struct.pack("<HH", 1, 16) + block + counts + coordinates)
    assert lib.decode(1) is None
    # A trailing float32 breaks the exact 4 + 10 + 2N + 16N layout.
    lib = _library_with_record(tmp_path, struct.pack("<HH", 1, 16) + block + counts + coordinates + b"\x00" * 4)
    assert lib.decode(1) is None


def test_legacy_rejects_nonfinite_coordinates_and_zero_unit(tmp_path):
    block = struct.pack("<5H", 2, 0, 0, 3, 4)
    for unit, coords in ((16, (float("nan"), 0.0, 0.2, 0.3)),
                         (16, (float("inf"), 0.0, 0.2, 0.3)),
                         (0, (0.1, 0.2, 0.3, 0.4))):
        record = (struct.pack("<HH", 1, unit) + block + struct.pack("<4H", 2, 2, 2, 2)
                  + struct.pack("<16f", *(coords * 4)))
        assert _library_with_record(tmp_path, record).decode(1) is None


def test_legacy_single_stroke_is_supported(tmp_path):
    record = (struct.pack("<HH", 1, 16) + struct.pack("<5H", 2, 0, 0, 3, 4)
              + struct.pack("<H", 2) + struct.pack("<4f", 0.1, 0.2, 0.3, 0.4))
    pattern = _library_with_record(tmp_path, record).decode(1)
    assert pattern is not None and len(pattern.strokes) == 1
    assert pattern.strokes[0].points[0] == pytest.approx((0.1, 0.2))
    assert pattern.strokes[0].points[1] == pytest.approx((0.3, 0.4))


def test_exact_legacy_layout_census():
    expected_new = {1, 2, 3, 4, 7, 8, 11, 12, 13, 14, 25, 28, 29, 31, 33, 34,
                    37, 38, 41, 552, 704, 718, 808, 1328}
    lib = FillgrphLib(str(testing.slib_path() / "Fillgrph.lib"))
    valid = {no for no in range(1, lib.count + 1) if lib.decode(no) is not None}
    assert len(valid) == 1304
    assert expected_new <= valid


def test_modern_record_layout_is_unchanged(tmp_path):
    record = (struct.pack("<HH", 8, 100)
              + struct.pack("<5H", 2, 0, 0, 4, 1)
              + struct.pack("<H", 2)
              + struct.pack("<4f", 0.1, 0.2, 0.3, 0.4))
    pattern = _library_with_record(tmp_path, record).decode(1)
    assert pattern is not None
    assert pattern.grid == 8 and pattern.unit == 100
    assert len(pattern.strokes) == 1
    assert pattern.strokes[0].points[0] == pytest.approx((0.1, 0.2))
    assert pattern.strokes[0].points[1] == pytest.approx((0.3, 0.4))
