# SPDX-License-Identifier: Apache-2.0
"""
pymapgis.writer
Provides writing support for MapGIS *.wt, *.wl, *.wp geospatial vector files.

Encodes a :class:`geopandas.GeoDataFrame` back into the MapGIS 6x binary
layout, mirroring :mod:`pymapgis.reader` so that ``Reader`` can re-read the
output losslessly (round-trip).

Known limitation: auxiliary text-pool annotations are not generated;
CHFCED-based text points are supported.  The .wl auxiliary sections (node
table, 55-byte block, 392-byte metadata block, bounding-box table, per-line
flags) follow the native J43C001002 layout pinned 2026-10-17.  Polygon
field5/6/7 are computed as 24-bit ring-index offsets; fresh native display
still requires acceptance testing.

Compatible with Python 3.9+.
"""

from __future__ import annotations

import datetime
import math
import os
import struct
import time
import warnings
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import geopandas as gpd
import numpy as np
import pandas as pd
import pyproj
import shapely
import shapely.geometry
from shapely.geometry.polygon import orient

from pymapgis.reader import (
    _ATTR_TYPE_BYTE,
    _ATTR_TYPE_DATE,
    _ATTR_TYPE_DOUBLE,
    _ATTR_TYPE_FLOAT,
    _ATTR_TYPE_INT,
    _ATTR_TYPE_SHORT,
    _ATTR_TYPE_STRING,
    _ATTR_TYPE_TIME,
    _CRS_CENTRAL_MERIDIAN_OFFSET,
    _CRS_ELLIPSOID_OFFSET,
    _CRS_PROJECTION_OFFSET,
    _CRS_PROJECTION_SCALE_OFFSET,
    _CRS_SCALE_OFFSET,
    _CRS_STD_LAT_OFFSET,
    _ELLIPSOID_PROJ4,
    _LINE_PARAM_COLUMNS,
    _MAGIC_LINE,
    _MAGIC_POINT,
    _MAGIC_POLYGON,
    _POINT_PARAM_COLUMNS,
    _STRUCT_FORMATS,
    POINT_TYPE_SYMBOL,
    MapGISError,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAGIC_FOR = {"POINT": _MAGIC_POINT, "LINE": _MAGIC_LINE, "POLYGON": _MAGIC_POLYGON}
_FILE_ID_FOR = {"POINT": 1, "LINE": 0, "POLYGON": 2}
_EXT_FOR = {"POINT": ".wt", "LINE": ".wl", "POLYGON": ".wp"}

# 区图形参数列（布局 v2，2026-10-22 对话框锚定；与 reader._read_polygon_params
# 同源——不含 class，class 由 _split_param_columns 单独吸收；
# field5/6/7 为 24 位环索引偏移，由坐标编码器计算，不是样式默认值）
_POLYGON_PARAM_COLUMNS = [
    "fill_color", "pattern", "pattern_height", "pattern_width",
    "pattern_color", "layer", "field5", "field6", "field7",
]

# ``data_start`` is 657 in every native 6x file inspected; the section index
# area holds 16 entries (10 used + 6 zero-filled), so the first section begins
# at 657 + 160 = 817.
_DATA_START = 657
_HEADER_ENTRY_COUNT = 16
_HEADER_ENTRY_SIZE = 10
_HEADER_ENTRY_TAIL = b"\xff\xff"
_SECTION_BASE = _DATA_START + _HEADER_ENTRY_COUNT * _HEADER_ENTRY_SIZE

_POINT_RECORD_SIZE = 93
_LINE_RECORD_SIZE = 57
_TOPO_RECORD_SIZE = 24
_POLYGON_PARAM_RECORD_SIZE = 40

# Attribute-table constants.
_ATTR_PREFIX_SIZE = 322
_ATTR_PREFIX_SIGNATURE = b"`D"
_FIELD_DESCRIPTOR_WRITE_STRUCT = struct.Struct("<20sBihhih4x")
# name(20s) type(B) offset(i) storage(h) declared(h) flags(i) index(h) pad(4x)
assert _FIELD_DESCRIPTOR_WRITE_STRUCT.size == 39
_ATTR_FLAG_STRING = 256

# Fresh SHP-import headers retain only the structural stamp at byte 16.
# The legacy JWD bytes at 91/92/99/100/107/108 are zero in fresh native files.
_HEADER_STAMPS = {16: 16}

# Type stamp stored at offset 12 of the 322-byte attribute-table prefix.
_ATTR_TYPE_STAMP = {"POINT": 621, "LINE": 1011, "POLYGON": 972}

# Per-point auxiliary constants (native SHP-import references).
_POINT_FLAG_INT = 65536  # head5 4-byte record value used by MapGIS SHP import

# Graphic-parameter defaults (validated against native J43C001002 files and
# the second native SHP-conversion batch dated 2026-11-07).
_DEFAULT_POINT_TYPE = POINT_TYPE_SYMBOL
_DEFAULT_SYMBOL_NO = 1
_DEFAULT_POINT_SIZE = 0.1  # mm
_DEFAULT_POINT_COLOR = 6
_DEFAULT_POINT_PEN_WIDTH = 0.1  # mm
_DEFAULT_LINETYPE = 1
_DEFAULT_AUX_LINETYPE = 0
_DEFAULT_AUX_FLAG = 1
_DEFAULT_LINE_COLOR = 1  # int16 @26 (Colorlib 1-based); 1 in all inspected native files
_DEFAULT_LINE_WIDTH = 0.05  # mm
_DEFAULT_LINE_COEF = 1.0  # x/y pattern coefficient


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WriterError(MapGISError):
    """Raised when a GeoDataFrame cannot be encoded as a MapGIS file."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _encode_gbk_field(text: str, max_bytes: int) -> bytes:
    """Encode *text* as GBK truncated to *max_bytes*, then NUL-pad.

    Truncation never splits a multibyte GBK character; unencodable
    characters are replaced with ``?``.
    """
    raw = text.encode("gbk", errors="replace")
    if len(raw) > max_bytes:
        out = raw[:max_bytes]
        while out:
            try:
                out.decode("gbk")
                break
            except UnicodeDecodeError:
                out = out[:-1]
        raw = out
    return raw + b"\x00" * (max_bytes - len(raw))


def _degrees_to_raw_dms(degrees: float) -> float:
    """Convert decimal degrees to the MapGIS ``DDDMMSS.sss`` double encoding.

    Exact arithmetic inverse of :func:`pymapgis.reader._raw_dms_to_degrees`.
    """
    sign = -1.0 if degrees < 0 else 1.0
    a = abs(degrees)
    d = int(a)
    r = (a - d) * 60.0
    m = int(r)
    s = (r - m) * 60.0
    return sign * (d * 10000.0 + m * 100.0 + s)


def _quantize(value: float, tolerance: float) -> float:
    """Snap *value* to a multiple of *tolerance* (0 = exact value)."""
    if tolerance <= 0:
        return value
    return round(value / tolerance) * tolerance


def _iter_shells(geom: Any) -> List[shapely.geometry.Polygon]:
    """Yield the polygonal parts of a Polygon/MultiPolygon/GeometryCollection."""
    if geom.is_empty:
        return []
    if isinstance(geom, shapely.geometry.Polygon):
        return [geom]
    if isinstance(geom, shapely.geometry.MultiPolygon):
        return list(geom.geoms)
    if isinstance(geom, shapely.geometry.GeometryCollection):
        parts = [g for g in geom.geoms if isinstance(g, shapely.geometry.Polygon)]
        if parts:
            warnings.warn("geometry collection reduced to its polygon parts")
        return parts
    return []


# ---------------------------------------------------------------------------
# Attribute table
# ---------------------------------------------------------------------------


@dataclass
class _FieldSpec:
    """Write-side descriptor for one attribute column."""

    name: str  # truncated/deduplicated GBK-safe field name
    type_code: int
    offset: int  # record offset (bytes; records start with a 0x01 flag byte)
    storage: int  # storage bytes (string: capacity + 1)
    declared: int  # declared length (descriptor bytes 27-28)
    decimals: int
    source: str  # original column name
    raw: Optional[bytes] = None  # verbatim 39-byte descriptor from a source file


def _is_missing(value: Any) -> bool:
    """Scalar missing-value check covering None / pd.NA / NaN-like values."""
    if value is None:
        return True
    try:
        missing = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return isinstance(missing, (bool, np.bool_)) and bool(missing)


def _series_max_gbk_bytes(series: pd.Series) -> int:
    longest = 0
    for value in series:
        if _is_missing(value):
            continue
        longest = max(longest, len(str(value).encode("gbk", errors="replace")))
    return longest


def _field_spec_for_column(series: pd.Series) -> Tuple[int, int, int, int]:
    """Map a Series to native storage and SHP-import display declarations.

    Ordinary numeric declarations are 20, automatic ID is 8, and text is at
    least 80 bytes, matching MapGIS's native SHP converter.  ``storage`` is the
    physical field width; ``declared`` is the display width in the descriptor.
    """
    dtype = series.dtype
    if pd.api.types.is_bool_dtype(dtype) or (
        pd.api.types.is_integer_dtype(dtype) and dtype.itemsize == 1
    ):
        return _ATTR_TYPE_BYTE, 1, 3, 0
    if pd.api.types.is_integer_dtype(dtype) and series.name == "ID":
        # MapGIS's automatic ID uses a special declaration; ordinary numeric
        # DBF fields use the native SHP-import width of 20.
        return _ATTR_TYPE_INT, 4, 8, 0
    if pd.api.types.is_integer_dtype(dtype):
        if dtype.itemsize == 2:
            return _ATTR_TYPE_SHORT, 2, 6, 0
        if dtype.itemsize <= 4:
            return _ATTR_TYPE_INT, 4, 20, 0
        # 64-bit integers: keep int32 when values fit, else degrade to double.
        non_null = series.dropna()
        if len(non_null) == 0 or (
            non_null.min() >= np.iinfo(np.int32).min
            and non_null.max() <= np.iinfo(np.int32).max
        ):
            return _ATTR_TYPE_INT, 4, 20, 0
        warnings.warn(
            f"column {series.name!r}: int64 values exceed int32 range; "
            "stored as double"
        )
        return _ATTR_TYPE_DOUBLE, 8, 20, 6
    if pd.api.types.is_float_dtype(dtype) and series.name in {"长度", "面积", "周长"}:
        # Automatically computed metrics have their own native declaration.
        return _ATTR_TYPE_DOUBLE, 8, 15, 6
    if pd.api.types.is_float_dtype(dtype):
        if dtype.itemsize == 4:
            return _ATTR_TYPE_FLOAT, 4, 20, 6
        return _ATTR_TYPE_DOUBLE, 8, 20, 6
    if pd.api.types.is_datetime64_any_dtype(dtype):
        if (series.dt.hour.any() or series.dt.minute.any() or series.dt.second.any()):
            warnings.warn(
                f"column {series.name!r}: time-of-day truncated; stored as date"
            )
        return _ATTR_TYPE_DATE, 4, 8, 0
    if pd.api.types.is_object_dtype(dtype) or pd.api.types.is_string_dtype(dtype):
        non_null = series.dropna()
        if len(non_null) and all(
            isinstance(v, datetime.date) and not isinstance(v, datetime.datetime)
            for v in non_null
        ):
            return _ATTR_TYPE_DATE, 4, 8, 0
        if len(non_null) and all(isinstance(v, datetime.time) for v in non_null):
            return _ATTR_TYPE_TIME, 10, 8, 0
        bad = non_null.map(lambda v: isinstance(v, (list, tuple, dict, set, bytes)))
        if bad.any():
            raise WriterError(
                f"unsupported value type in column {series.name!r}; "
                "convert it to string/number/date first"
            )
        # MapGIS SHP import declares at least 80 bytes for text, expanding
        # further only when the source actually needs it.
        capacity = max(80, _series_max_gbk_bytes(series))
        return _ATTR_TYPE_STRING, capacity + 1, capacity, 0
    raise WriterError(
        f"unsupported dtype {dtype!r} for column {series.name!r}; "
        "convert it to string/number/date first"
    )


def _truncate_field_name(name: str) -> str:
    """Truncate a field name to 19 GBK bytes without splitting characters."""
    raw = name.encode("gbk", errors="replace")
    if len(raw) <= 19:
        return name
    out = raw[:19]
    while out:
        try:
            return out.decode("gbk")
        except UnicodeDecodeError:
            out = out[:-1]
    return ""


def _fields_from_dataframe(
    df: pd.DataFrame, meta: Optional[dict] = None
) -> List[_FieldSpec]:
    """Build field specs for a DataFrame, deduplicating truncated names.

    When *meta* carries the original field metadata stashed by ``Reader``
    (``gdf.attrs["mapgis_field_meta"]``) and the columns match, the original
    declared widths and descriptor bytes are reused so a round-tripped file
    keeps its native record layout (2026-10-18 native-acceptance finding:
    MapGIS rejects attribute tables whose field widths were re-packed).
    Columns not present in the metadata are appended densely after the
    preserved block.
    """
    specs: List[_FieldSpec] = []
    used: Dict[str, int] = {}
    offset = 1  # records start with a 0x01 flag byte
    meta_fields = {f["name"]: f for f in (meta or {}).get("fields", [])}
    meta_raw = (meta or {}).get("raw_descriptors", {})
    for column in df.columns:
        base = _truncate_field_name(str(column))
        name = base
        if name in used:
            used[base] += 1
            while True:
                suffix = f"_{used[base]}"
                candidate = _truncate_field_name(base[: 19 - len(suffix)] + suffix)
                if candidate not in used:
                    name = candidate
                    break
                used[base] += 1
            warnings.warn(f"duplicate field name after truncation: {column!r} -> {name!r}")
        used[name] = used.get(name, 0)
        orig = meta_fields.get(name)
        raw = meta_raw.get(name)
        if orig is not None and raw is not None:
            # Descriptor @25 stores physical bytes per record value, while
            # @27 stores the declared display width. Strings use declared+1;
            # confusing the two leaves no terminator and overlaps new fields.
            storage = struct.unpack_from("<h", raw, 25)[0]
            specs.append(
                _FieldSpec(
                    name=name,
                    type_code=int(orig["type_code"]),
                    offset=int(orig["offset"]),
                    storage=storage,
                    declared=struct.unpack_from("<h", raw, 27)[0],
                    decimals=int(orig.get("decimals", 0)),
                    source=str(column),
                    raw=bytes(raw),
                )
            )
            offset = max(offset, int(orig["offset"]) + storage)
            continue
        type_code, storage, declared, decimals = _field_spec_for_column(df[column])
        specs.append(
            _FieldSpec(name, type_code, offset, storage, declared, decimals, str(column))
        )
        offset += storage
    return specs


def _pack_attribute_field(value: Any, spec: _FieldSpec) -> bytes:
    """Pack a single attribute value (inverse of ``_decode_attribute_field``)."""
    missing = _is_missing(value)
    if spec.type_code == _ATTR_TYPE_STRING:
        return _encode_gbk_field("" if missing else str(value), spec.storage)
    if spec.type_code == _ATTR_TYPE_DATE:
        if missing:
            return b"\x00" * 4
        if isinstance(value, pd.Timestamp):
            value = value.date()
        if isinstance(value, datetime.datetime):
            value = value.date()
        return struct.pack("<hBB", value.year, value.month, value.day)
    if spec.type_code == _ATTR_TYPE_TIME:
        if missing:
            return b"\x00" * 10
        seconds = value.second + value.microsecond / 1_000_000.0
        return struct.pack("<BBd", value.hour, value.minute, seconds)
    fmt = _STRUCT_FORMATS.get(spec.type_code)
    if fmt is None:
        raise WriterError(f"unsupported attribute type code {spec.type_code}")
    try:
        if spec.type_code in (_ATTR_TYPE_FLOAT, _ATTR_TYPE_DOUBLE):
            number = float("nan") if missing else float(value)
        else:
            number = 0 if missing else int(value)
        return struct.pack(f"<{fmt}", number)
    except (OverflowError, TypeError, ValueError, struct.error) as exc:
        raise WriterError(
            f"attribute field {spec.name!r} cannot encode {value!r} "
            f"as type code {spec.type_code}"
        ) from exc


def _pack_field_descriptor(index: int, spec: _FieldSpec) -> bytes:
    """Pack one 39-byte field descriptor (validated against native files).

    Round-tripped specs carry the verbatim source descriptor (``spec.raw``)
    and are reproduced byte-for-byte.
    """
    if spec.raw is not None:
        return spec.raw
    if spec.name in {"长度", "面积", "周长"}:
        flags = 518
    elif spec.type_code in (_ATTR_TYPE_FLOAT, _ATTR_TYPE_DOUBLE):
        flags = 271
    else:
        flags = _ATTR_FLAG_STRING
    return _FIELD_DESCRIPTOR_WRITE_STRUCT.pack(
        _encode_gbk_field(spec.name, 20),
        spec.type_code,
        spec.offset,
        spec.storage,
        spec.declared,
        flags,
        index,
    )


def _required_record_length(specs: List[_FieldSpec]) -> int:
    """Return the physical record size needed by all sparse field offsets."""
    return max((spec.offset + spec.storage for spec in specs), default=1)


def _build_attribute_section(
    df: pd.DataFrame,
    specs: List[_FieldSpec],
    type_stamp: int,
    record_length: Optional[int] = None,
    prefix_count: Optional[int] = None,
) -> bytes:
    """Build the complete attribute section (322-byte prefix + records).

    Records are assembled at each spec's record offset so round-tripped
    files keep the native (possibly sparse) field layout; *record_length*
    defaults to the dense packing length.  The legacy *type_stamp* argument is
    retained for API compatibility; the native @12 value is computed from the
    actual descriptor count rather than from geometry type.
    """
    prefix = bytearray(_ATTR_PREFIX_SIZE)
    prefix[0:2] = _ATTR_PREFIX_SIGNATURE
    today = datetime.date.today()
    struct.pack_into("<hBB", prefix, 2, today.year, today.month, today.day)
    struct.pack_into("<i", prefix, 12, 348 + 39 * len(specs))
    # Native main tables point past the 39-byte field descriptors and store
    # the feature count (excluding the empty first record) at @16.
    struct.pack_into("<i", prefix, 16, len(df) if prefix_count is None else prefix_count)
    prefix[320:322] = _ATTR_PREFIX_SIGNATURE

    if record_length is None:
        record_length = _required_record_length(specs)
    if record_length > 32767:
        raise WriterError("attribute record length exceeds the int16 format limit")
    head = struct.pack("<hih", len(specs), len(df) + 1, record_length) + b"\x00" * 18
    descriptors = b"".join(
        _pack_field_descriptor(i, spec) for i, spec in enumerate(specs)
    )

    records = bytearray(b"\x01" + b"\x00" * (record_length - 1))
    for _, row in df.iterrows():
        rec = bytearray(record_length)
        rec[0] = 0x01
        for spec in specs:
            packed = _pack_attribute_field(row[spec.source], spec)
            end = spec.offset + len(packed)
            if end > record_length:
                raise WriterError(
                    f"attribute field {spec.name!r} exceeds record length "
                    f"after layout calculation"
                )
            rec[spec.offset:end] = packed
        records += bytes(rec)

    return bytes(prefix) + head + descriptors + bytes(records)


# ---------------------------------------------------------------------------
# Coordinate reference system
# ---------------------------------------------------------------------------

_PROJ_CODE_FOR = {"tmerc": 5, "utm": 5, "aea": 2, "lcc": 3}

# Lazily built inverse of ``_ELLIPSOID_PROJ4``:
# (a, 1/f, has_towgs84) -> ellipsoid code.
_ELLIPSOID_LOOKUP: Optional[List[Tuple[float, float, bool, int]]] = None


def _ellipsoid_lookup() -> List[Tuple[float, float, bool, int]]:
    global _ELLIPSOID_LOOKUP
    if _ELLIPSOID_LOOKUP is None:
        lookup = []
        for code, proj4 in _ELLIPSOID_PROJ4.items():
            if not isinstance(code, int):
                continue  # "cgcs2000" has no numeric MapGIS code
            try:
                ellps = pyproj.CRS(f"+proj=longlat {proj4} +no_defs").ellipsoid
            except pyproj.exceptions.CRSError:
                continue
            lookup.append(
                (
                    ellps.semi_major_metre,
                    ellps.inverse_flattening,
                    "+towgs84" in proj4,
                    code,
                )
            )
        _ELLIPSOID_LOOKUP = lookup
    return _ELLIPSOID_LOOKUP


def _ellipsoid_code_for(crs: pyproj.CRS) -> int:
    """Map a pyproj CRS to a MapGIS ellipsoid code (0 = unknown)."""
    ellps = crs.ellipsoid
    if ellps is None:
        return 0
    a = ellps.semi_major_metre
    rf = ellps.inverse_flattening
    has_towgs84 = "+towgs84" in crs.to_proj4()
    candidates = [
        (ref_towgs84, code)
        for ref_a, ref_rf, ref_towgs84, code in _ellipsoid_lookup()
        if abs(ref_a - a) < 0.01 and abs(ref_rf - rf) < 1e-4
    ]
    if candidates:
        # Codes may share one ellipsoid (e.g. 1 and 16 for Krassovsky);
        # prefer the entry whose datum transformation matches the input.
        for ref_towgs84, code in candidates:
            if ref_towgs84 == has_towgs84:
                return code
        return candidates[0][1]
    # GRS80 (CGCS2000) has no MapGIS code; it is within 0.1 mm of WGS84.
    if abs(a - 6378137.0) < 0.01 and abs(rf - 298.257222101) < 1e-3:
        warnings.warn("CGCS2000/GRS80 has no MapGIS ellipsoid code; writing WGS84 (7)")
        return 7
    warnings.warn(f"no MapGIS ellipsoid code matches (a={a}, 1/f={rf}); writing 0")
    return 0


def _proj4_params(crs: pyproj.CRS) -> Dict[str, float]:
    """Extract numeric proj4 parameters of a CRS keyed by parameter name."""
    params: Dict[str, float] = {}
    for part in crs.to_proj4().split():
        if not part.startswith("+"):
            continue
        key, _, value = part[1:].partition("=")
        if not value:
            params[key] = 1.0
            continue
        try:
            params[key] = float(value)
        except ValueError:
            continue
    return params


def _projection_name(crs: Any) -> str:
    """Return the PROJ projection identifier, or an empty string."""
    for part in pyproj.CRS(crs).to_proj4().split():
        if part.startswith("+proj="):
            return part.split("=", 1)[1]
    return ""


def _prepare_crs(gdf: gpd.GeoDataFrame, preserve_utm: bool = False):
    """Prepare UTM input for native storage, optionally preserving coordinates.

    The default path retains the established Gauss-Kruger k=1 conversion.
    With ``preserve_utm=True``, geometry remains unchanged and k=0.9996 is
    written at offset 232 instead.
    """
    if gdf.crs in (None, ""):
        return gdf, gdf.crs
    crs = pyproj.CRS(gdf.crs)
    if _projection_name(crs) != "utm":
        return gdf, crs
    params = _proj4_params(crs)
    zone = params.get("zone")
    if zone is None:
        raise WriterError("UTM input requires an explicit zone")
    lon_0 = int(zone) * 6 - 183
    south = "+south" in crs.to_proj4().split()
    preserved = []
    for part in crs.to_proj4().split():
        if part.startswith(("+proj=", "+zone=", "+k=", "+lat_0=", "+lon_0=", "+x_0=", "+y_0=")):
            continue
        if part == "+south":
            continue
        preserved.append(part)
    k = 0.9996 if preserve_utm else 1.0
    if preserve_utm and south:
        raise WriterError(
            "preserve_utm=True currently supports only northern-hemisphere UTM; "
            "the current native header mapping cannot preserve southern-hemisphere "
            "false northing. Use the default Gauss-Kruger conversion instead"
        )
    target_proj4 = " ".join(
        ["+proj=tmerc", "+lat_0=0", f"+lon_0={lon_0}", f"+k={k}",
         "+x_0=500000", "+y_0=0", *preserved]
    )
    target = pyproj.CRS.from_proj4(target_proj4)
    if preserve_utm:
        return gdf, target
    warnings.warn(
        "UTM coordinates reprojected to Gauss-Kruger (k=1) using the default "
        "Writer path; use preserve_utm=True to keep UTM coordinates and k=0.9996"
    )
    return gdf.to_crs(target), target


# Header CRS-block constants observed in every inspected native J43C001002
# file (2026-10-17, WT/WL/WP alike): small fixed stamps between the scale
# field and the millimetre-to-degree coefficients.  Reproduced verbatim.
_HEADER_CRS_BLOCK_BYTES = {
    132: 0x00,
    133: 0x59,
    134: 0x40,
    140: 0x00,
    141: 0x59,
    142: 0x40,
}
# float32 constants as little-endian byte patterns (~11.0014 / 11.0967 /
# 8.9073 / 9.7929), identical across inspected native files.
_HEADER_CRS_BLOCK_F32_BYTES = {
    163: bytes.fromhex("90053041"),
    171: bytes.fromhex("308c3141"),
    187: bytes.fromhex("80840e41"),
    195: bytes.fromhex("c0af1c41"),
}
_HEADER_CRS_NEG_ZERO_OFFSET = 220  # float32 -0.0 sentinel
# Projection scale factor at offset 232 is imported from reader.py.
_HEADER_CRS_BLOCK_U8 = {240: 0x04, 242: 0x01}
_HEADER_MM_DEG_X_OFFSET = 244  # double: degrees per millimetre, east-west
_HEADER_MM_DEG_Y_OFFSET = 252  # double: degrees per millimetre, north-south


def _mm_to_degree_coefs(crs: Any, map_scale: float, bbox) -> Tuple[float, float]:
    """Degrees per millimetre for a geographic file, native header convention.

    Native files store the map-scale ground distance of one millimetre
    expressed in degrees along the parallel (x) and meridian (y) at the data
    centre latitude.  MapGIS uses these coefficients to convert millimetre
    graphic sizes (symbol heights, line widths) into degree units for
    display; a zero coefficient collapses every millimetre-sized graphic to
    zero size.  Arc lengths are computed on the CRS ellipsoid (Krassovsky
    fallback, matching the native Beijing-54 convention).
    """
    import pyproj as _pyproj

    minx, miny, maxx, maxy = bbox
    lat = (miny + maxy) / 2.0
    try:
        ell = _pyproj.CRS(crs).ellipsoid
        geod = _pyproj.Geod(a=ell.semi_major_metre, b=ell.semi_minor_metre)
    except Exception:
        geod = _pyproj.Geod(ellps="krass")
    _, _, meridian_m = geod.inv(0.0, lat, 0.0, min(lat + 1.0, 89.99))
    _, _, parallel_m = geod.inv(0.0, lat, 1.0, lat)
    meridian_mm = max(meridian_m * 1000.0, 1.0)
    parallel_mm = max(parallel_m * 1000.0, 1.0)
    return map_scale / parallel_mm, map_scale / meridian_mm


def _header_crs_block_fields(
    crs: Any, map_scale: float, bbox
) -> Dict[int, Tuple[str, Any]]:
    """CRS-block stamps plus millimetre-to-degree coefficients.

    The constant block is written when a CRS is present; official no-CRS
    files leave the entire block zeroed.  The coefficients only make sense
    for geographic CRSes and are left at zero otherwise (the native projected
    layout is not yet pinned).
    """
    fields: Dict[int, Tuple[str, Any]] = {}
    if crs in (None, ""):
        # All official no-CRS SHP->MapGIS files leave the complete CRS block
        # zeroed.  Geographic constants are meaningful only with a real CRS.
        return fields
    fields.update({
        off: ("B", val) for off, val in _HEADER_CRS_BLOCK_BYTES.items()
    })
    for off, raw in _HEADER_CRS_BLOCK_F32_BYTES.items():
        # AEA/LCC lat_1 and lat_2 occupy @183-190 and @191-198. Generic
        # f32 stamps at @187/@195 would overwrite their high four bytes.
        if _projection_name(crs) in {"aea", "lcc"} and off in {187, 195}:
            continue
        fields.update({off + i: ("B", byte) for i, byte in enumerate(raw)})
    fields[_HEADER_CRS_NEG_ZERO_OFFSET] = ("f", -0.0)
    projection_name = _projection_name(crs)
    projection_scale = (
        0.9996 if projection_name == "utm"
        else _proj4_params(crs).get("k", 1.0)
        if projection_name == "tmerc"
        else 1.0
    )
    fields[_CRS_PROJECTION_SCALE_OFFSET] = ("d", projection_scale)
    fields.update({off: ("B", val) for off, val in _HEADER_CRS_BLOCK_U8.items()})
    # 2026-11 native-reference finding (NEWLIN*.WL corpus, verified in
    # MapGIS): every CRS-bearing file carries a u16 flag at @91-92 and the
    # constant double 100.0 at @93/@101.  Without them MapGIS cannot
    # display the CRS parameters (standard parallels, projection, …).
    #   geographic files:  bytes 01 04
    #   projected files:   bytes 03 01   (codes 1/2/3 verified; 5 inferred)
    if pyproj.CRS(crs).is_geographic:
        fields[91] = ("B", 0x01)
        fields[92] = ("B", 0x04)
    else:
        fields[91] = ("B", 0x03)
        fields[92] = ("B", 0x01)
    fields[93] = ("d", 100.0)
    fields[101] = ("d", 100.0)
    if crs not in (None, "") and pyproj.CRS(crs).is_geographic:
        x_coef, y_coef = _mm_to_degree_coefs(crs, map_scale, bbox)
        fields[_HEADER_MM_DEG_X_OFFSET] = ("d", x_coef)
        fields[_HEADER_MM_DEG_Y_OFFSET] = ("d", y_coef)
    return fields


def _crs_header_fields(crs: Any, map_scale: float) -> Dict[int, Tuple[str, Any]]:
    """Compute CRS header fields as {byte_offset: (struct_fmt, value)}."""
    if crs is None or crs == "":
        return {
            _CRS_PROJECTION_OFFSET: ("B", 0),
            _CRS_ELLIPSOID_OFFSET: ("B", 0),
            _CRS_SCALE_OFFSET: ("d", 0.0),
        }
    crs = pyproj.CRS(crs)
    fields: Dict[int, Tuple[str, Any]] = {
        _CRS_ELLIPSOID_OFFSET: ("B", _ellipsoid_code_for(crs)),
    }
    if crs.is_geographic:
        fields[_CRS_PROJECTION_OFFSET] = ("B", 0)
        fields[_CRS_SCALE_OFFSET] = ("d", 1.0)
        return fields

    params = _proj4_params(crs)
    proj = _projection_name(crs)
    code = _PROJ_CODE_FOR.get(proj)
    if code is None:
        raise WriterError(
            f"unsupported projection {proj!r}; MapGIS 6x files only carry "
            "longitude/latitude, Transverse Mercator (tmerc), Albers (aea) "
            "and Lambert (lcc)"
        )
    if proj == "tmerc":
        # UTM (k=0.9996, x_0=500000) has its own native code 1
        # (NEWLIN_UTM.WL sample, 2026-11); generic tmerc stays code 5.
        k = params.get("k", 1.0)
        if abs(k - 0.9996) < 1e-9 and params.get("x_0", 500000.0) == 500000.0:
            code = 1
    if proj == "utm":
        # Native UTM files use projection code 1 (NEWLIN_UTM.WL, 2026-11);
        # the default Gauss-Kruger conversion lands in the tmerc branch
        # with code 5.
        code = 1
        zone = params.get("zone")
        if zone is None:
            raise WriterError("UTM input requires an explicit zone")
        central_meridian = int(zone) * 6 - 183
    else:
        central_meridian = params.get("lon_0", 0.0)
    fields[_CRS_PROJECTION_OFFSET] = ("B", code)
    fields[_CRS_SCALE_OFFSET] = ("d", float(map_scale))
    if code == 5:
        if params.get("x_0", 500000.0) != 500000.0 or params.get("lat_0", 0.0) != 0.0:
            warnings.warn("tmerc with non-standard lat_0/x_0; MapGIS assumes "
                          "lat_0=0 and x_0=500000")
    fields[_CRS_CENTRAL_MERIDIAN_OFFSET] = (
        "d",
        _degrees_to_raw_dms(central_meridian),
    )
    if code in (2, 3):
        fields[_CRS_STD_LAT_OFFSET] = ("d", _degrees_to_raw_dms(params.get("lat_0", 0.0)))
        fields[_CRS_STD_LAT_OFFSET + 8] = ("d", _degrees_to_raw_dms(params.get("lat_1", 0.0)))
        fields[_CRS_STD_LAT_OFFSET + 16] = ("d", _degrees_to_raw_dms(params.get("lat_2", 0.0)))
        fields[_CRS_STD_LAT_OFFSET + 24] = ("d", params.get("x_0", 0.0))
        fields[_CRS_STD_LAT_OFFSET + 32] = ("d", params.get("y_0", 0.0))
    return fields


# ---------------------------------------------------------------------------
# File assembly
# ---------------------------------------------------------------------------


def _assemble_file(
    shape_type: str,
    crs_fields: Dict[int, Tuple[str, Any]],
    sections: Dict[int, bytes],
) -> bytes:
    """Assemble the complete binary file from header, index, and sections."""
    header = bytearray(_DATA_START)
    header[0:8] = _MAGIC_FOR[shape_type]
    struct.pack_into("<i", header, 8, _FILE_ID_FOR[shape_type])
    struct.pack_into("<i", header, 12, _DATA_START)
    # Fresh native header stamps; source-specific legacy bytes are preserved
    # only through explicit source-section passthrough.
    for offset, value in _HEADER_STAMPS.items():
        header[offset] = value
    for offset, (fmt, value) in crs_fields.items():
        struct.pack_into(f"<{fmt}", header, offset, value)

    index = bytearray()
    body = bytearray()
    cursor = _SECTION_BASE
    for i in range(_HEADER_ENTRY_COUNT):
        payload = sections.get(i)
        if payload is None:
            index += struct.pack("<2i", 0, 0) + _HEADER_ENTRY_TAIL
            continue
        index += struct.pack("<2i", cursor, len(payload)) + _HEADER_ENTRY_TAIL
        body += payload
        cursor += len(payload)

    return bytes(header) + bytes(index) + bytes(body)


# ---------------------------------------------------------------------------
# Geometry encoders
# ---------------------------------------------------------------------------


def _encode_points(gdf: gpd.GeoDataFrame, params: Optional[pd.DataFrame], factor: float) -> bytes:
    """Encode the .wt point-record section (93 bytes per record, first empty)."""
    buf = bytearray(_POINT_RECORD_SIZE)
    for i, geom in enumerate(gdf.geometry):
        record = bytearray(_POINT_RECORD_SIZE)
        record[0] = 1
        struct.pack_into("<d", record, 7, float(geom.x) * factor)
        struct.pack_into("<d", record, 15, float(geom.y) * factor)

        row = params.iloc[i] if params is not None else None
        point_type = _uint8_parameter(
            row["point_type"] if row is not None else _DEFAULT_POINT_TYPE,
            "point_type",
            _DEFAULT_POINT_TYPE,
        )
        if point_type not in (0, POINT_TYPE_SYMBOL):
            raise WriterError(f"point_type must be 0 or {POINT_TYPE_SYMBOL}; got {point_type}")
        record[31] = point_type
        height = _float32_parameter(
            row["height"] if row is not None else _DEFAULT_POINT_SIZE,
            "height",
            _DEFAULT_POINT_SIZE,
        )
        width = _float32_parameter(
            row["width"] if row is not None else _DEFAULT_POINT_SIZE,
            "width",
            _DEFAULT_POINT_SIZE,
        )
        angle = _float32_parameter(
            row["angle"] if row is not None else 0.0,
            "angle",
            0.0,
        )
        if point_type == POINT_TYPE_SYMBOL:
            symbol_no = _int16_parameter(
                row["symbol_no"] if row is not None else _DEFAULT_SYMBOL_NO,
                "symbol_no",
                _DEFAULT_SYMBOL_NO,
            )
            struct.pack_into("<h", record, 33, symbol_no)
            struct.pack_into("<f", record, 37, height)
            struct.pack_into("<f", record, 41, width)
        else:
            spacing = _float32_parameter(
                row["spacing"] if row is not None else 0.0,
                "spacing",
                0.0,
            )
            struct.pack_into("<f", record, 33, height)
            struct.pack_into("<f", record, 37, width)
            struct.pack_into("<f", record, 41, spacing)
        struct.pack_into("<f", record, 45, angle)
        # 2026-10-15 wat 明码补齐（reader.py 对称）：颜色@75/图层@83 两类点
        # 共用；@49 按 kind 分写——字符串点=中文字体 u8(+西文字体@51/字形@53)，
        # 子图点=笔宽 f32。
        color = _uint8_parameter(
            row["color"] if row is not None else _DEFAULT_POINT_COLOR,
            "color",
            _DEFAULT_POINT_COLOR,
        )
        layer = _uint8_parameter(
            row["layer"] if row is not None else 0,
            "layer",
            0,
        )
        record[75] = color
        record[83] = layer
        if point_type == POINT_TYPE_SYMBOL:
            pen = _float32_parameter(
                row["pen_width"] if row is not None else _DEFAULT_POINT_PEN_WIDTH,
                "pen_width",
                _DEFAULT_POINT_PEN_WIDTH,
            )
            struct.pack_into("<f", record, 49, pen)
        else:
            fzh = _uint8_parameter(
                row["font_zh"] if row is not None else 1, "font_zh", 1
            )
            fen = _uint8_parameter(
                row["font_en"] if row is not None else 0, "font_en", 0
            )
            fst = _uint8_parameter(
                row["font_style"] if row is not None else 0, "font_style", 0
            )
            record[49] = fzh
            record[51] = fen
            record[53] = fst
        buf += record
    return bytes(buf)


def _encode_lines(
    gdf: gpd.GeoDataFrame, params: Optional[pd.DataFrame], factor: float
) -> Tuple[bytes, bytes]:
    """Encode the .wl line index and coordinate sections (first record empty)."""
    index = bytearray(_LINE_RECORD_SIZE)
    coords = bytearray(b"\x00\x00")
    for i, geom in enumerate(gdf.geometry):
        xy = np.asarray(geom.coords, dtype=np.float64) * factor
        offset = len(coords)
        for x, y in xy:
            coords += struct.pack("<2d", x, y)

        record = bytearray(_LINE_RECORD_SIZE)
        # 原生线记录头常量 01 02 00 00 00 00 00（2026-10-17 5 文件逐字节一致）
        record[0] = 1
        record[1] = 2
        struct.pack_into("<i", record, 10, len(xy))
        struct.pack_into("<i", record, 14, offset)

        row = params.iloc[i] if params is not None else None
        linetype = _int16_parameter(
            row["linetype"] if row is not None else _DEFAULT_LINETYPE,
            "linetype",
            _DEFAULT_LINETYPE,
        )
        aux = _uint8_parameter(
            row["aux_linetype"] if row is not None else _DEFAULT_AUX_LINETYPE,
            "aux_linetype",
            _DEFAULT_AUX_LINETYPE,
        )
        color = _int16_parameter(
            row["color"]
            if row is not None and "color" in row.index
            else _DEFAULT_LINE_COLOR,
            "color",
            _DEFAULT_LINE_COLOR,
        )
        width = _float32_parameter(
            row["width"] if row is not None else _DEFAULT_LINE_WIDTH,
            "width",
            _DEFAULT_LINE_WIDTH,
        )
        x_coef = _float32_parameter(
            row["x_coef"] if row is not None else _DEFAULT_LINE_COEF,
            "x_coef",
            _DEFAULT_LINE_COEF,
        )
        y_coef = _float32_parameter(
            row["y_coef"] if row is not None else _DEFAULT_LINE_COEF,
            "y_coef",
            _DEFAULT_LINE_COEF,
        )
        struct.pack_into("<h", record, 22, linetype)
        # 2026-10-15 修复：aux 写 u8@24 + 标志字节 @25（原 int16 写两字节，
        # 会把 0 写进 @25 覆盖标志位；现按 reader 对称拆 u8 对）。
        aux_flag = _uint8_parameter(
            row["aux_flag"] if row is not None else _DEFAULT_AUX_FLAG,
            "aux_flag",
            _DEFAULT_AUX_FLAG,
        )
        record[24] = aux
        record[25] = aux_flag
        struct.pack_into("<h", record, 26, color)
        struct.pack_into("<f", record, 30, width)
        struct.pack_into("<f", record, 35, x_coef)
        struct.pack_into("<f", record, 39, y_coef)
        # 2026-10-15 明码补齐三字段（reader.py 对称，官方 wal 9 参数定位）：
        # @43 u16 辅助色（0=无）、@47 u8 图层、@48 u8 透明输出。
        aux_color = _int16_parameter(
            row["aux_color"]
            if row is not None and "aux_color" in row.index
            else 0,
            "aux_color",
            0,
        )
        layer = _uint8_parameter(
            row["layer"] if row is not None else 0,
            "layer",
            0,
        )
        transparent = _uint8_parameter(
            row["transparent"] if row is not None else 0,
            "transparent",
            0,
        )
        struct.pack_into("<h", record, 43, aux_color)
        record[47] = layer
        record[48] = transparent
        index += record
    return bytes(index), bytes(coords)


def _encode_point_aux(
    gdf: gpd.GeoDataFrame, params: Optional[pd.DataFrame], factor: float = 1.0
) -> Tuple[bytes, bytes, bytes]:
    """Encode the native .wt auxiliary sections.

    head2 (index 1): GBK annotation text pool (written empty; symbol points
    carry no text).  head4 (index 3): per-point label box, 32 bytes = four
    doubles (xmin, ymin, xmax, ymax), with width/height expressed in the
    layer's native coordinate units and left-aligned for text annotations.
    head5 (index 4): 4-byte flags per point (default 65536; optional
    ``annotation_flag`` values such as 65537 for unit labels and 65538 for
    attitude annotations).
    """
    pool = b"\x00" * 2
    boxes = bytearray(32)
    flags = bytearray(4)
    for i, geom in enumerate(gdf.geometry):
        row = params.iloc[i] if params is not None else None
        source = gdf.iloc[i]
        point_type = int(
            row["point_type"] if row is not None
            else source.get("point_type", POINT_TYPE_SYMBOL)
        )
        height = float(row["height"]) if row is not None else _DEFAULT_POINT_SIZE
        width = float(row["width"]) if row is not None else _DEFAULT_POINT_SIZE
        x = geom.x * factor
        y = geom.y * factor
        hy = height * factor
        if point_type == POINT_TYPE_SYMBOL:
            hx = width * factor
            xmin, xmax = x - hx, x + hx
        else:
            # JWD annotation boxes follow the text rather than forming a
            # square around the anchor.  The width is an approximation in
            # native coordinate units, left-aligned at the text anchor.
            text = str(source.get("CHFCED", "") or "").strip()
            text_width = max(width, 0.65 * len(text) * height)
            xmin, xmax = x, x + text_width * factor
        boxes += struct.pack("<4d", xmin, y - hy, xmax, y + hy)
        flag = source.get("annotation_flag", _POINT_FLAG_INT)
        if _is_missing(flag):
            flag = _POINT_FLAG_INT
        flags += struct.pack("<i", int(flag))
    return pool, bytes(boxes), flags


# Native .wl auxiliary-section constants (2026-10-17, J43C001002 line files):
# head_5 (index 4) is a 55-byte block, zero-filled in every inspected file;
# head_6 (index 5) is a 392-byte metadata block (Windows FILETIME, the
# constant 387, the constant 1, and a zero-padded source-path area).
_LINE_AUX5_SIZE = 55
_LINE_META_SIZE = 392
_LINE_META_LENGTH_CONST = 387
_LINE_FLAG_BASE = 0x00010000
_POLY_ARC_ATTR_TYPE_STAMP = 426


def _filetime_now() -> int:
    """Current time as a Windows FILETIME (100 ns units since 1601-01-01)."""
    return int((time.time() + 11644473600.0) * 10_000_000)


def _encode_line_aux(
    gdf: gpd.GeoDataFrame, params: Optional[pd.DataFrame]
) -> Tuple[bytes, bytes, bytes, bytes, bytes]:
    """Encode the native .wl auxiliary sections.

    head4 (index 3): empty node section in six official SHP->MapGIS files
    (native re-saved node tables are retained through passthrough).  head5 (index 4): 55-byte
    zero block (native minimal form).  head6 (index 5): 392-byte metadata
    block (FILETIME + constants + empty path area).  head7 (index 6): n+1
    32-byte records of four-double bounding boxes (record 0 = file extent).
    head8 (index 7): 4-byte lead plus one int32 per line, 0x00010000 ORed
    with the line layer (layer 100 -> 0x64, layer 5 -> 0x05, native-verified).
    """
    # Six official SHP->MapGIS line files carry an empty node section; the
    # re-saved native node table is optional and remains available through
    # source-section passthrough.
    nodes = b""
    boxes = struct.pack("<4d", *_bounds_or_zero(gdf))
    flags = struct.pack("<i", _LINE_FLAG_BASE)
    for i, geom in enumerate(gdf.geometry):
        minx, miny, maxx, maxy = geom.bounds
        boxes += struct.pack("<4d", minx, miny, maxx, maxy)
        row = params.iloc[i] if params is not None else None
        layer = int(row["layer"]) if (row is not None and "layer" in row.index) else 0
        flags += struct.pack("<i", _LINE_FLAG_BASE | (layer & 0xFF))

    meta = bytearray(_LINE_META_SIZE)
    struct.pack_into("<Q", meta, 0, _filetime_now())
    struct.pack_into("<I", meta, 12, _LINE_META_LENGTH_CONST)
    struct.pack_into("<I", meta, 16, 1)
    return (
        bytes(nodes),
        b"\x00" * _LINE_AUX5_SIZE,
        bytes(meta),
        bytes(boxes),
        bytes(flags),
    )


def _filetime_block(total_size: int, len_const: int, path_len: int) -> bytes:
    """Windows-FILETIME metadata block with native constants and zero padding.

    Used for the .wl head6 and the .wp head3/head6 metadata blocks observed in
    native J43C001002 files (2026-10-17): [FILETIME u64][u32 0][u32 len_const]
    [u32 path_len][zero-padded path area].
    """
    blk = bytearray(total_size)
    struct.pack_into("<Q", blk, 0, _filetime_now())
    struct.pack_into("<I", blk, 12, len_const)
    struct.pack_into("<I", blk, 16, path_len)
    return bytes(blk)


class _PolygonArcDecomposer:
    """Split Polygon/MultiPolygon rings into shared arcs with left/right IDs.

    Rings are normalised with ``orient`` before canonical segment registration.
    The registration convention is pinned by Reader-Writer-Reader cases,
    including shared boundaries and coincident hole/island pairs. Each
    canonical (unordered) segment is labelled with the polygon IDs found on
    its two sides; segments whose unordered side-pair matches are greedily
    chained into arcs, breaking at junctions (vertices where more than one
    candidate segment continues).
    A ring with no shared boundary therefore stays ONE closed arc (native
    convention, 2026-10-17: splitting each ring at the canonical-direction
    flip leaves the file undisplayable in MapGIS).  Shared boundaries are
    stored once: the two polygons simply land on opposite sides of the same
    segments.

    Topology follows the reader convention: in the stored arc direction the
    right-id polygon's interior lies on the left of the walk, so each arc
    stores ``(left, right) = (pid_on_right_of_walk, pid_on_left_of_walk)``.
    Single-polygon arcs are normalised to the native ``(pid, 0)`` form (ring
    stored clockwise).
    """

    def __init__(self, polygons: List[Any], snap_tolerance: float = 0.0) -> None:
        self.polygons = polygons
        self.snap_tolerance = snap_tolerance
        # Decomposition is also used to fingerprint source-derived passthrough
        # files.  Record unsafe topology here and let Writer reject it only
        # when it would actually be written instead of reusing native bytes.
        self.errors: List[str] = []
        self.independent_safe = True

    def _rings(self) -> List[Tuple[int, List[Tuple[float, float]]]]:
        rings: List[Tuple[int, List[Tuple[float, float]]]] = []
        tol = self.snap_tolerance
        for pid, geom in enumerate(self.polygons, start=1):
            shells = _iter_shells(geom)
            if not shells:
                self.independent_safe = False
                self.errors.append(
                    f"polygon {pid}: no polygonal geometry remains after validation"
                )
            for shell in shells:
                shell = orient(shell, sign=1.0)
                rings.append((pid, self._points(shell.exterior.coords, tol)))
                for interior in shell.interiors:
                    rings.append((pid, self._points(interior.coords, tol)))
        return rings

    @staticmethod
    def _points(coords: Any, tol: float) -> List[Tuple[float, float]]:
        pts = [(_quantize(float(c[0]), tol), _quantize(float(c[1]), tol)) for c in coords]
        # Drop consecutive duplicates (zero-length segments break chaining).
        out: List[Tuple[float, float]] = []
        for pt in pts:
            if not out or pt != out[-1]:
                out.append(pt)
        return out

    @staticmethod
    def _points_preserving_duplicates(
        coords: Any, tol: float
    ) -> List[Tuple[float, float]]:
        """Quantize coordinates without dropping native consecutive repeats."""
        return [
            (_quantize(float(c[0]), tol), _quantize(float(c[1]), tol))
            for c in coords
        ]

    def build(self) -> Tuple[List[List[Tuple[float, float]]], List[Tuple[int, int]]]:
        sides: Dict[Tuple[Tuple[float, float], Tuple[float, float]], List[int]] = (
            defaultdict(lambda: [0, 0])
        )
        ring_order: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
        seen_seg: set = set()
        for pid, pts in self._rings():
            if (
                len(pts) < 4
                or pts[0] != pts[-1]
                or len(set(pts[:-1])) < 3
            ):
                self.independent_safe = False
                self.errors.append(
                    f"polygon {pid}: ring collapsed to fewer than three "
                    "distinct vertices after snapping"
                )
                continue
            for a, b in zip(pts, pts[1:]):
                if a == b:
                    continue
                seg = (a, b) if a <= b else (b, a)
                if seg not in seen_seg:
                    seen_seg.add(seg)
                    ring_order.append(seg)
                # Shells and interiors use the same registration convention.
                # Reversing only a hole makes a coincident hole and island both
                # reappear as positive area after a Reader-Writer-Reader cycle.
                slot = 0 if a <= b else 1
                previous = sides[seg][slot]
                if previous != 0:
                    self.errors.append(
                        f"polygon topology: segment {seg} side {slot} already "
                        f"claims polygon {previous}; polygon {pid} also claims "
                        "the same side"
                    )
                sides[seg][slot] = pid

        adjacency: Dict[Tuple[float, float], List[Any]] = defaultdict(list)
        for seg in sides:
            adjacency[seg[0]].append(seg)
            adjacency[seg[1]].append(seg)

        visited = set()
        arcs: List[List[Tuple[float, float]]] = []
        topo: List[Tuple[int, int]] = []
        # 环比保序：按环顺序取段起链，保持源文件弧旋转/顶点序（2026-10-18
        # 原生显示实证：坐标环旋转是面显示闸门之一）
        for start_seg in ring_order:
            if start_seg in visited:
                continue
            visited.add(start_seg)
            left, right = sides[start_seg]
            key = frozenset((left, right))
            chain: deque = deque(start_seg)
            for forward in (True, False):
                while True:
                    vertex = chain[-1] if forward else chain[0]
                    candidates = [
                        s
                        for s in adjacency[vertex]
                        if s not in visited and frozenset(sides[s]) == key
                    ]
                    if len(candidates) != 1:
                        break
                    nxt_seg = candidates[0]
                    visited.add(nxt_seg)
                    other = nxt_seg[1] if nxt_seg[0] == vertex else nxt_seg[0]
                    if forward:
                        chain.append(other)
                    else:
                        chain.appendleft(other)
            coords = list(chain)
            if len(coords) < 2:
                warnings.warn("degenerate arc discarded")
                continue
            # 判定存储走向的左右多边形：取链中部一条段，与其规范方向比对
            i = max(0, (len(coords) - 1) // 2)
            p, q = coords[i], coords[i + 1]
            mid = (p, q) if p <= q else (q, p)
            side_l, side_r = sides[mid]
            if (p, q) == mid:
                walk_left, walk_right = side_l, side_r
            else:
                walk_left, walk_right = side_r, side_l
            # 单多边形弧归一化为原生 (pid, 0) 形态（2026-10-17/18 原生实证）。
            # 闭合环一律顺时针存储：旧"pid 在行走右侧"归一化在几何一致的
            # 注册约定下会把孤立洞环存成逆时针（2026-10-26 实证），与文档
            # 约定相悖且原生显示未验证。开放弧（环在结点处被打断）保持
            # "pid 在行走右侧"的源环序——弧旋转/顶点序是原生显示闸门
            # （2026-10-18 实证），main 行为已获原生验收，不改变。
            if (walk_left != 0) != (walk_right != 0):
                pid = walk_left if walk_left != 0 else walk_right
                if coords[0] == coords[-1]:
                    ring_area2 = sum(
                        coords[k][0] * coords[k + 1][1]
                        - coords[k + 1][0] * coords[k][1]
                        for k in range(len(coords) - 1)
                    )
                    if ring_area2 > 0:  # 逆时针存储 -> 反转为顺时针
                        coords = coords[::-1]
                elif walk_left != 0 and walk_right == 0:
                    coords = coords[::-1]
                arcs.append(coords)
                topo.append((pid, 0))
            else:
                arcs.append(coords)
                topo.append((walk_right, walk_left))
        return arcs, topo


def _independent_polygon_arcs(
    polygons: List[Any], snap_tolerance: float
) -> Tuple[List[List[Tuple[float, float]]], List[Tuple[int, int]], List[bool]]:
    """Encode every ring independently, matching official fresh WP files.

    Returns arcs, ``(pid, 0)`` topology and a per-arc hole flag.  The hole
    flags are required by the native polygon/ring/arc index.
    """
    arcs: List[List[Tuple[float, float]]] = []
    topo: List[Tuple[int, int]] = []
    holes: List[bool] = []
    for pid, geom in enumerate(polygons, start=1):
        for shell in _iter_shells(geom):
            shell = orient(shell, sign=1.0)
            rings = [(shell.exterior, False)]
            rings.extend((ring, True) for ring in shell.interiors)
            for ring, is_hole in rings:
                coords = _PolygonArcDecomposer._points_preserving_duplicates(
                    ring.coords, snap_tolerance
                )
                area2 = sum(
                    coords[i][0] * coords[i + 1][1]
                    - coords[i + 1][0] * coords[i][1]
                    for i in range(len(coords) - 1)
                )
                if area2 > 0:
                    coords = coords[::-1]
                arcs.append(coords)
                topo.append((pid, 0))
                holes.append(is_hole)
    return arcs, topo, holes


def _uint8_parameter(value: Any, name: str, default: int) -> int:
    """Return a validated uint8 graphic parameter.

    Missing values use the documented default; silently masking invalid values
    would change class/layer semantics and can make native fills invisible.
    """
    if _is_missing(value):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise WriterError(f"{name} must be an integer in 0..255") from exc
    if not np.isfinite(number) or not number.is_integer() or not 0 <= number <= 255:
        raise WriterError(f"{name} must be an integer in 0..255; got {value!r}")
    return int(number)


def _int16_parameter(value: Any, name: str, default: int = 0) -> int:
    """Return a validated signed 16-bit graphic parameter."""
    if _is_missing(value):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise WriterError(f"{name} must be an integer in -32768..32767") from exc
    if (
        not np.isfinite(number)
        or not number.is_integer()
        or not -32768 <= number <= 32767
    ):
        raise WriterError(
            f"{name} must be an integer in -32768..32767; got {value!r}"
        )
    return int(number)


def _uint16_parameter(value: Any, name: str, default: int = 0) -> int:
    """Return a validated unsigned 16-bit graphic parameter."""
    if _is_missing(value):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise WriterError(f"{name} must be an integer in 0..65535") from exc
    if not np.isfinite(number) or not number.is_integer() or not 0 <= number <= 65535:
        raise WriterError(f"{name} must be an integer in 0..65535; got {value!r}")
    return int(number)


def _float32_parameter(value: Any, name: str, default: float) -> float:
    """Return a finite float that can be stored in a 32-bit field."""
    if _is_missing(value):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise WriterError(f"{name} must be a finite number") from exc
    if not np.isfinite(number):
        raise WriterError(f"{name} must be finite; got {value!r}")
    try:
        struct.pack("<f", number)
    except (OverflowError, struct.error) as exc:
        raise WriterError(f"{name} is outside the float32 range; got {value!r}") from exc
    return number


def _encode_polygon_params(
    params: Optional[pd.DataFrame],
    count: int,
    ring_index_offsets: Optional[Dict[int, int]] = None,
    ring_counts: Optional[List[int]] = None,
) -> bytes:
    """Encode the head_9 polygon-parameter section (40 bytes, first record
    mirrors the native 0x04 marker).

    布局 v2（2026-10-22 对话框锚定，与 reader._read_polygon_params 同源）：
    u8@1 class；u8@5/6/7 field5/6/7 组成 24 位环索引偏移；
    u16@9 填充颜色；u16@13 填充图案号；u16@17/@21 图案高/宽（f32 位型高16位）；
    u8@23 图案颜色；u8@30 图层。缺失列按默认 0；未显式给出 class 时，
    新建文件使用 MapGIS SHP 导入的 2×环数类码。
    field5/6/7 不是样式值：必须指向该面环索引在坐标 section 内的起始
    字节，由 _encode_polygon_coordinates 同步计算，不能默认置零。
    数据丢失教训（2026-03-12 jws 三幅）：旧版只写 @5/@6/@9、@12-39
    清零 → 图案层全部丢失；本轮起全字段回写，往返保真。
    """
    buf = bytearray(_POLYGON_PARAM_RECORD_SIZE)
    buf[0] = 0x04
    for i in range(count):
        record = bytearray(_POLYGON_PARAM_RECORD_SIZE)
        record[0] = 1
        default_class = 2 * (ring_counts[i] if ring_counts is not None else 1)
        record[1] = _uint8_parameter(default_class, "class", 2)
        # MapGIS SHP import cycles fresh fill colours through 2..255,0,1.
        struct.pack_into("<H", record, 9, (i + 2) & 0xFF)
        if params is not None:
            row = params.iloc[i]
            if "class" in row.index:
                record[1] = _uint8_parameter(row["class"], "class", record[1])
            for col, off in (("field5", 5), ("field6", 6), ("field7", 7)):
                if col in row.index:
                    record[off] = int(row[col]) & 0xFF
            if "fill_color" in row.index:
                struct.pack_into(
                    "<H", record, 9,
                    _uint16_parameter(row["fill_color"], "fill_color", (i + 2) & 0xFF),
                )
            if "pattern" in row.index:
                struct.pack_into(
                    "<H", record, 13,
                    _uint16_parameter(row["pattern"], "pattern", 0),
                )
            if "pattern_height" in row.index:
                _hi = struct.unpack(
                    "<I", struct.pack(
                        "<f", _float32_parameter(row["pattern_height"], "pattern_height", 0.0)
                    )
                )[0] >> 16
                struct.pack_into("<H", record, 17, _hi)
            if "pattern_width" in row.index:
                _hi = struct.unpack(
                    "<I", struct.pack(
                        "<f", _float32_parameter(row["pattern_width"], "pattern_width", 0.0)
                    )
                )[0] >> 16
                struct.pack_into("<H", record, 21, _hi)
            if "pattern_color" in row.index:
                record[23] = _uint8_parameter(row["pattern_color"], "pattern_color", 0)
            if "layer" in row.index:
                record[30] = _uint8_parameter(row["layer"], "layer", 0)
        if ring_index_offsets is not None:
            pointer = ring_index_offsets[i + 1]
            if not 0 <= pointer <= 0xFFFFFF:
                raise WriterError(
                    f"polygon ring index offset exceeds 24 bits: {pointer}"
                )
            record[5] = pointer & 0xFF
            record[6] = (pointer >> 8) & 0xFF
            record[7] = (pointer >> 16) & 0xFF
        buf += record
    return bytes(buf)


def _polygon_ring_index_record(
    pid: int,
    arc_ids: List[int],
    arcs: List[List[Tuple[float, float]]],
    feature_count: int,
    hole_flags: List[bool],
) -> bytes:
    """Encode one native polygon-to-ring/arc index record.

    The lead is the sum of raw arc point counts + zero markers + 1.  A zero
    follows each hole except when it is the file's final arc; a multi-feature
    file also carries a zero after its very first arc.  Thus the final hole
    does not inflate either the lead or the record length.
    """
    zero_count = 0
    for arc_id in arc_ids:
        if pid == 1 and arc_id == 1 and feature_count > 1:
            zero_count += 1
        if hole_flags[arc_id - 1] and arc_id != len(arcs):
            zero_count += 1
    values = [sum(len(arcs[arc_id - 1]) for arc_id in arc_ids) + zero_count + 1]
    for arc_id in arc_ids:
        values.append(arc_id)
        if pid == 1 and arc_id == 1 and feature_count > 1:
            values.append(0)
        if hole_flags[arc_id - 1] and arc_id != len(arcs):
            values.append(0)
    return struct.pack(f"<{len(values)}i", *values)


def _encode_polygon_coordinates(
    arcs: List[List[Tuple[float, float]]],
    topo: List[Tuple[int, int]],
    factor: float,
    hole_flags: List[bool],
) -> Tuple[bytes, List[int], Dict[int, int]]:
    """Encode coordinates plus the native polygon/ring/arc index.

    Official fresh files place polygon i-1's index after the first arc of
    polygon i, and the final polygon's index after the final arc.  Arc offsets
    include these variable-length records, so arc index and coordinates must
    always be encoded together.  Also return each polygon's 24-bit ring-index
    offset for field5/6/7 in head_9.
    """
    owners = [left if left != 0 else right for left, right in topo]
    arc_ids: Dict[int, List[int]] = defaultdict(list)
    for i, pid in enumerate(owners, start=1):
        arc_ids[pid].append(i)
    feature_count = len(arc_ids)
    ring_index_offsets: Dict[int, int] = {}

    coords = bytearray(b"\x00\x00")
    offsets: List[int] = []
    for i, arc in enumerate(arcs):
        offsets.append(len(coords))
        for x, y in arc:
            coords += struct.pack("<2d", x * factor, y * factor)
        if i > 0 and owners[i] != owners[i - 1]:
            pid = owners[i - 1]
            ring_index_offsets[pid] = len(coords)
            coords += _polygon_ring_index_record(
                pid, arc_ids[pid], arcs, feature_count, hole_flags
            )
    if arcs:
        pid = owners[-1]
        ring_index_offsets[pid] = len(coords)
        coords += _polygon_ring_index_record(
            pid, arc_ids[pid], arcs, feature_count, hole_flags
        )
    return bytes(coords), offsets, ring_index_offsets


def _encode_polygons(
    gdf: gpd.GeoDataFrame,
    params: Optional[pd.DataFrame],
    factor: float,
    make_valid: bool,
    snap_tolerance: float,
) -> Tuple[
    bytes,
    bytes,
    bytes,
    bytes,
    List[List[Tuple[float, float]]],
    List[int],
    List[Tuple[int, int]],
    List[str],
]:
    """Encode the .wp core sections: arc index, coordinates, topology, head_9.

    Also returns the decomposed arcs (unscaled) and their per-arc layers for
    the auxiliary sections.
    """
    polygons = list(gdf.geometry)
    if make_valid:
        polygons = [
            shapely.make_valid(g) if not g.is_valid else g for g in polygons
        ]
    ring_counts = [
        sum(1 + len(shell.interiors) for shell in _iter_shells(geom))
        for geom in polygons
    ]
    decomposer = _PolygonArcDecomposer(polygons, snap_tolerance)
    decomposer.build()
    if any(count == 0 for count in ring_counts):
        raise WriterError(
            "Polygon validation produced no polygonal geometry for at least one feature; "
            "cannot encode a .wp file"
        )
    # Fresh files use independent rings: this preserves every input feature,
    # keeps native ring indexing unambiguous and avoids same-side overwrites.
    # The shared-arc decomposition above still validates degenerate input and
    # supports source passthrough fingerprints.
    topology_errors = [] if decomposer.independent_safe else decomposer.errors
    arcs, topo, ring_holes = _independent_polygon_arcs(polygons, snap_tolerance)

    # Coordinates include the native polygon/ring/arc index; arc offsets are
    # returned from the same encoder so the two sections cannot diverge.
    coords, arc_offsets, ring_index_offsets = _encode_polygon_coordinates(
        arcs, topo, factor, ring_holes
    )

    # 弧段所在图层 = 其区要素的类码图层（原生实证：区类码 2 → 弧记录
    # 图层@47=2、head_8 标志=0x10002；默认 1）
    # MapGIS 保存时把弧图层规范为 0（重存版逐字节实证 2026-10-18）
    polygon_layers: List[int] = [0] * len(polygons)
    if params is not None:
        layer_col = "class" if "class" in params.columns else (
            "layer" if "layer" in params.columns else None
        )
        if layer_col is not None:
            polygon_layers = [0 for _ in params[layer_col]]

    index = bytearray(_LINE_RECORD_SIZE)
    topo_rows: List[Tuple[int, int, int, int]] = []
    arc_layers: List[int] = []
    for i, (arc, (left, right)) in enumerate(zip(arcs, topo)):
        topo_rows.append((0, 0, left, right))
        offset = arc_offsets[i]
        owner = left if left != 0 else right
        layer = polygon_layers[owner - 1] if 1 <= owner <= len(polygon_layers) else 1
        arc_layers.append(layer)
        record = bytearray(_LINE_RECORD_SIZE)
        # 原生面弧段记录头常量 01 02（与线记录一致，2026-10-17 实证）
        record[0] = 1
        record[1] = 2
        struct.pack_into("<i", record, 10, len(arc))
        struct.pack_into("<i", record, 14, offset)
        struct.pack_into("<h", record, 22, _DEFAULT_LINETYPE)
        record[25] = 1  # aux_flag：新文件原生约定为 1（2026-10-18 POLY.WP 实证）
        struct.pack_into("<h", record, 26, _DEFAULT_LINE_COLOR)
        struct.pack_into("<f", record, 30, 0.05)  # 线宽：新文件原生 0.05mm
        struct.pack_into("<f", record, 35, 1.0)   # X 系数：新文件原生 1.0
        struct.pack_into("<f", record, 39, 1.0)   # Y 系数：新文件原生 1.0
        record[47] = layer
        index += record

    topo_bytes = bytearray(_TOPO_RECORD_SIZE)
    for sid, eid, left, right in topo_rows:
        topo_bytes += struct.pack("<4i", sid, eid, left, right) + b"\x00" * 8

    return (
        bytes(index),
        bytes(coords),
        bytes(topo_bytes),
        _encode_polygon_params(params, len(gdf), ring_index_offsets, ring_counts),
        arcs,
        arc_layers,
        topo,
        topology_errors,
    )


def _encode_polygon_label_boxes(
    gdf: gpd.GeoDataFrame, factor: float
) -> bytes:
    """Encode the 11th-index label-box section (2026-10-18 native finding).

    Native polygon files carry a 16-entry index whose entry 11 points at a
    ``32 + 32 * n_polygons`` byte section: [u32 3086][28 zero bytes] followed
    by one ``(xmin, ymin, xmax, ymax)`` double quad per polygon (its label
    box / display anchor).  MapGIS's renderer requires this section; without
    it the regions parse but never draw.
    """
    out = struct.pack("<I", 3086) + b"\x00" * 28
    for geom in gdf.geometry:
        minx, miny, maxx, maxy = geom.bounds
        out += struct.pack(
            "<4d",
            minx * factor,
            miny * factor,
            maxx * factor,
            maxy * factor,
        )
    return out


def _encode_polygon_footer(gdf: gpd.GeoDataFrame) -> bytes:
    """Encode the 12th-index footer section (2026-10-18 native finding).

    entry[12] = [u32 lead (0 in fresh files)][one (u16 0, u16 1) record per
    polygon].  Sizes across natives: 4 + 4*n_polygons (lee 8B/1 poly,
    LDZOFBB010 20B/4, LDLYAAE002 516B/128, LDZOFBB001 2436B/608).
    """
    out = struct.pack("<I", 0)
    for _ in gdf.geometry:
        out += struct.pack("<2H", 0, 1)
    return out


def _encode_polygon_aux(
    arcs: List[List[Tuple[float, float]]],
    factor: float,
    layers: Optional[List[int]] = None,
) -> Tuple[bytes, bytes, bytes, bytes, bytes]:
    """Encode the .wp auxiliary sections.

    head3 (index 2): per-arc attribute table (ID + length).  Five official
    SHP->MapGIS WP pairs have 439 + 13*n_arcs bytes and prefix count=n_arcs.
    head5 (index 4): 55-byte zero block.  head6 (index 5): 392-byte metadata
    block (FILETIME, constants 387/1).  head7 (index 6): arcs+1 32-byte
    records, record 0 zero-filled and record k the stored-unit bounding box
    of arc k.  head8 (index 7): 4-byte lead plus one int32 per arc,
    0x00010000 ORed with the arc layer (its polygon's class layer).
    """
    lengths = []
    for arc in arcs:
        scaled = [(x * factor, y * factor) for x, y in arc]
        lengths.append(shapely.geometry.LineString(scaled).length)
    arc_data = pd.DataFrame(
        {
            "ID": pd.array(range(1, len(arcs) + 1), dtype="int32"),
            "长度": pd.array(lengths, dtype="float64"),
        }
    )
    arc_specs = _fields_from_dataframe(arc_data)
    meta3 = _build_attribute_section(
        arc_data,
        arc_specs,
        _POLY_ARC_ATTR_TYPE_STAMP,
        prefix_count=len(arcs),
    )
    meta6 = _filetime_block(_LINE_META_SIZE, _LINE_META_LENGTH_CONST, 1)
    boxes = bytearray(32)
    for arc in arcs:
        xs = [p[0] * factor for p in arc]
        ys = [p[1] * factor for p in arc]
        boxes += struct.pack("<4d", min(xs), min(ys), max(xs), max(ys))
    if layers is None:
        layers = [0] * len(arcs)
    flags = struct.pack("<i", _LINE_FLAG_BASE) + struct.pack(
        f"<{len(arcs)}i",
        *[(_LINE_FLAG_BASE | (layer & 0xFF)) for layer in layers],
    )
    return bytes(meta3), b"\x00" * _LINE_AUX5_SIZE, meta6, bytes(boxes), bytes(flags)


# ---------------------------------------------------------------------------
# Geometry normalisation
# ---------------------------------------------------------------------------


def _detect_shape_type(gdf: gpd.GeoDataFrame) -> str:
    # GeoPandas represents missing geometry with NaN in geom_type; leaving it
    # in the set makes sorted(types) compare float with str and leak TypeError.
    types = set(gdf.geom_type.dropna().unique())
    if not types:
        raise WriterError(
            "cannot detect the geometry type of an empty GeoDataFrame; "
            "pass geometry_type='POINT'|'LINE'|'POLYGON'"
        )
    if types <= {"Point", "MultiPoint"}:
        return "POINT"
    if types <= {"LineString", "MultiLineString", "LinearRing"}:
        return "LINE"
    if types <= {"Polygon", "MultiPolygon"}:
        return "POLYGON"
    raise WriterError(
        f"mixed geometry types {sorted(types)} are not supported; "
        "write one geometry type per MapGIS file"
    )


def _normalise_geometries(
    gdf: gpd.GeoDataFrame, shape_type: str, on_empty: str
) -> gpd.GeoDataFrame:
    """Force 2D and handle empty geometries; explode Multi* where required."""
    out = gdf.copy()
    mask = out.geometry.is_empty | out.geometry.isna()
    if mask.any():
        count = int(mask.sum())
        if on_empty == "error":
            positions = np.flatnonzero(mask.to_numpy())[:8].tolist()
            raise WriterError(
                f"found {count} empty/null geometries at row positions "
                f"{positions}; pass on_empty='drop' to discard them explicitly"
            )
        warnings.warn(f"dropped {count} empty/null geometries")
        out = out.loc[~mask].reset_index(drop=True)

    if out.geometry.has_z.any():
        warnings.warn("Z coordinates dropped (MapGIS 6x stores 2D geometry)")
        out = out.set_geometry(
            gpd.GeoSeries(shapely.force_2d(out.geometry.array), index=out.index, crs=out.crs)
        )

    bad_positions = []
    for position, geometry in enumerate(out.geometry):
        coordinates = shapely.get_coordinates(geometry)
        if coordinates.size and not np.isfinite(coordinates).all():
            bad_positions.append(position)
    if bad_positions:
        raise WriterError(
            "found non-finite coordinates at row positions "
            f"{bad_positions[:8]}; MapGIS output requires finite 2D coordinates"
        )

    if shape_type == "POINT" and (out.geom_type == "MultiPoint").any():
        warnings.warn("MultiPoint exploded into individual point records")
        out = out.explode(index_parts=False).reset_index(drop=True)
    elif shape_type == "LINE" and (out.geom_type == "MultiLineString").any():
        warnings.warn("MultiLineString exploded into individual line records")
        out = out.explode(index_parts=False).reset_index(drop=True)
    return out


def _bounds_or_zero(gdf: gpd.GeoDataFrame) -> np.ndarray:
    """Return finite zero extents for an empty frame, otherwise its bounds."""
    if len(gdf) == 0:
        return np.zeros(4, dtype=np.float64)
    return np.asarray(gdf.total_bounds, dtype=np.float64)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class Writer:
    """Encode a GeoDataFrame as a MapGIS .wt/.wl/.wp binary file.

    Parameters
    ----------
    geodataframe : geopandas.GeoDataFrame
        The features to write.  One geometry type per file: Point/MultiPoint
        for .wt, LineString/MultiLineString for .wl, Polygon/MultiPolygon for
        .wp.  MultiPoint and MultiLineString are exploded (with a warning);
        MultiPolygon stays a single polygon feature, matching the reader.
    make_valid : bool, default False
        Repair invalid polygons with ``shapely.make_valid`` before arc
        decomposition (.wp only).  Disabled by default to preserve native
        rings, duplicate vertices and hole topology for interoperability.
    on_empty : {"error", "drop"}, default "error"
        Reject empty/null geometries, or discard them with a warning only
        when ``"drop"`` is explicitly requested.
    map_scale : float, default 1000.0
        Map-scale denominator used for projected CRS: coordinates are stored
        as ``value * 1000 / map_scale`` (the reader's inverse).  Ignored for
        longitude/latitude data.  Set to e.g. 250000 to reproduce a 1:250000
        sheet's native millimetre storage.
    preserve_utm : bool, default False
        Keep UTM coordinates unchanged and store the UTM projection scale
        ``k=0.9996`` at offset 232. The default False retains the established
        Gauss-Kruger k=1 conversion. Set ``map_scale=1000`` when a Reader
        coordinate scale factor of 1.0 is also required. This mode currently
        supports northern-hemisphere UTM only; southern-hemisphere input must
        use the default conversion because false northing is not preserved.
    snap_tolerance : float, default 0.0
        Coordinate quantisation step (map units) applied before topology
        construction so that shared boundaries coincide byte-exactly.  0
        disables snapping (suitable for data already noded, e.g. produced by
        ``Reader``).
    graphic_params : bool, default True
        When the GeoDataFrame carries the reader's graphic-parameter columns
        (``point_type``/``symbol_no``/..., ``linetype``/...,
        ``fill_color``/...), write them back into the graphic-parameter
        areas instead of the attribute table, giving mapgis -> shp -> mapgis
        parameter fidelity.  All columns of the group must be present for the
        group to be consumed.
    geometry_type : {"POINT", "LINE", "POLYGON"}, optional
        Explicit geometry type, required only for empty GeoDataFrames.

    Examples
    --------
    >>> Writer(gdf).to_file("out.wp")
    >>> write(gdf, "out.wl")
    """

    def __init__(
        self,
        geodataframe: gpd.GeoDataFrame,
        *,
        make_valid: bool = False,
        on_empty: str = "error",
        map_scale: float = 1000.0,
        preserve_utm: bool = False,
        snap_tolerance: float = 0.0,
        graphic_params: bool = True,
        geometry_type: Optional[str] = None,
    ) -> None:
        if not isinstance(geodataframe, gpd.GeoDataFrame):
            raise WriterError("Writer expects a geopandas.GeoDataFrame")
        duplicate_columns = geodataframe.columns[
            geodataframe.columns.duplicated()
        ].tolist()
        if duplicate_columns:
            raise WriterError(
                f"duplicate column names are not supported: {duplicate_columns!r}"
            )
        self._make_valid = make_valid
        if on_empty not in {"error", "drop"}:
            raise WriterError("on_empty must be 'error' or 'drop'")
        self._on_empty = on_empty
        try:
            self._map_scale = float(map_scale)
        except (TypeError, ValueError) as exc:
            raise WriterError("map_scale must be positive and finite") from exc
        if not np.isfinite(self._map_scale) or self._map_scale <= 0:
            raise WriterError("map_scale must be positive and finite")
        try:
            self._snap = float(snap_tolerance)
        except (TypeError, ValueError) as exc:
            raise WriterError("snap_tolerance must be finite and non-negative") from exc
        if not np.isfinite(self._snap) or self._snap < 0:
            raise WriterError("snap_tolerance must be finite and non-negative")
        self._graphic_params = graphic_params

        if geometry_type is not None:
            geometry_type = geometry_type.upper()
            if geometry_type not in _MAGIC_FOR:
                raise WriterError(f"unknown geometry_type {geometry_type!r}")
            self.shapeType: str = geometry_type
        else:
            self.shapeType = _detect_shape_type(geodataframe)

        self._gdf = _normalise_geometries(geodataframe, self.shapeType, on_empty)
        self._gdf, self._crs = _prepare_crs(self._gdf, preserve_utm=preserve_utm)
        self._params: Optional[pd.DataFrame] = None
        self._attr = self._split_param_columns(self._gdf)
        if self.shapeType == "POLYGON":
            self._attr = self._add_polygon_standard_fields(self._attr)
        elif self.shapeType in {"POINT", "LINE"}:
            self._attr = self._add_point_line_standard_fields(self._attr)

    def _add_point_line_standard_fields(self, attr: pd.DataFrame) -> pd.DataFrame:
        """Add the native WT ID and WL ID/computed-length fields."""
        if "ID" not in attr.columns:
            attr = attr.copy()
            attr.insert(0, "ID", pd.array(range(1, len(attr) + 1), dtype="int32"))
        if self.shapeType == "LINE" and "长度" not in attr.columns:
            attr = attr.copy()
            attr.insert(
                attr.columns.get_loc("ID") + 1,
                "长度",
                pd.array(self._gdf.geometry.length, dtype="float64"),
            )
        return attr

    def _add_polygon_standard_fields(self, attr: pd.DataFrame) -> pd.DataFrame:
        """Append the native ID/面积/周长 standard fields for .wp tables.

        Native MapGIS polygon tables always start with ID (int32), followed
        by 面积 (area) and 周长 (perimeter) as computed double fields; the
        native display path expects them (2026-10-17 native-acceptance
        finding).  Missing fields are generated from the geometry or a
        sequential ID; user-supplied values are kept.
        """
        geom = self._gdf.geometry
        if "ID" not in attr.columns:
            attr = attr.copy()
            attr.insert(
                0, "ID", pd.array(range(1, len(attr) + 1), dtype="int32")
            )
        if "面积" not in attr.columns:
            attr = attr.copy()
            attr.insert(
                attr.columns.get_loc("ID") + 1,
                "面积",
                pd.array(geom.area, dtype="float64"),
            )
        if "周长" not in attr.columns:
            attr = attr.copy()
            attr.insert(
                attr.columns.get_loc("面积") + 1,
                "周长",
                pd.array(geom.length, dtype="float64"),
            )
        return attr

    # -- internal helpers ---------------------------------------------------

    def _split_param_columns(self, gdf: gpd.GeoDataFrame) -> pd.DataFrame:
        # Reader-decoded text-pool content is a display aid, not a native DBF
        # attribute. Preserve the original annotation_text once, but never serialize
        # the collision-derived annotation_text_pool alias (or its truncated aliases).
        derived = {"annotation_text_pool"}
        attr = gdf.drop(columns=[gdf.geometry.name] + [
            column for column in derived if column in gdf.columns])
        if not self._graphic_params:
            return attr
        if self.shapeType == "LINE" and "linetype" in attr.columns:
            # 宽松吸收（2026-10-15）：以 linetype 为图形参数主键——旧版
            # 全列齐备才吸收，列集扩充（aux_flag/aux_color/layer/
            # transparent）后旧 6 列 gdf 会被整体静默丢弃退回默认。
            # 现 reindex 补缺失列 + 按列默认值填充，部分给出的参数不再丢失。
            present = [c for c in _LINE_PARAM_COLUMNS if c in attr.columns]
            params = attr[present].reindex(columns=_LINE_PARAM_COLUMNS)
            self._params = params.fillna(
                {
                    "linetype": _DEFAULT_LINETYPE,
                    "aux_linetype": _DEFAULT_AUX_LINETYPE,
                    "aux_flag": _DEFAULT_AUX_FLAG,
                    "color": _DEFAULT_LINE_COLOR,
                    "width": _DEFAULT_LINE_WIDTH,
                    "x_coef": _DEFAULT_LINE_COEF,
                    "y_coef": _DEFAULT_LINE_COEF,
                    "aux_color": 0,
                    "layer": 0,
                    "transparent": 0,
                }
            )
            return attr.drop(columns=present)
        if self.shapeType == "POINT" and "point_type" in attr.columns:
            # 同 LINE 宽松吸收（2026-10-15 wat 补齐后列集 6→12）。
            present = [c for c in _POINT_PARAM_COLUMNS if c in attr.columns]
            params = attr[present].reindex(columns=_POINT_PARAM_COLUMNS)
            self._params = params.fillna(
                {
                    "point_type": _DEFAULT_POINT_TYPE,
                    "symbol_no": _DEFAULT_SYMBOL_NO,
                    "height": _DEFAULT_POINT_SIZE,
                    "width": _DEFAULT_POINT_SIZE,
                    "spacing": 0.0,
                    "angle": 0.0,
                    "color": _DEFAULT_POINT_COLOR,
                    "layer": 0,
                    "pen_width": _DEFAULT_POINT_PEN_WIDTH,
                    "font_zh": 1,
                    "font_en": 0,
                    "font_style": 0,
                }
            )
            return attr.drop(columns=present)
        want = {
            "POINT": _POINT_PARAM_COLUMNS,
            "LINE": _LINE_PARAM_COLUMNS,
            "POLYGON": _POLYGON_PARAM_COLUMNS,
        }[self.shapeType]
        if self.shapeType == "POLYGON":
            # 宽松吸收（2026-10-22 布局 v2）：与 LINE 同律——主键列在即
            # 吸收，缺失列按默认填充；field5/6/7 透传保真
            present = [c for c in want if c in attr.columns]
            if present or "class" in attr.columns or "layer" in attr.columns:
                # Capture the explicit class source before graphic columns are
                # removed. A defaulted layer=0 must not become class=0 (which
                # suppresses native fills); fresh files use the native SHP-import
                # 2×ring-count class unless supplied. Display layer is independent.
                class_values = None
                if "class" in attr.columns:
                    class_values = attr["class"].to_numpy()
                # "layer" is the display-layer index, not the polygon class.
                # Never derive class from it; otherwise every layer=1 record
                # incorrectly becomes class=1 and native fills can disappear.
                params = attr[present].reindex(columns=want)
                self._params = params.fillna({
                    "fill_color": 0,
                    "pattern": 0,
                    "pattern_height": 0.0,
                    "pattern_width": 0.0,
                    "pattern_color": 0,
                    "layer": 0,
                    "field5": 0,
                    "field6": 0,
                    "field7": 0,
                })
                if class_values is None:
                    class_values = [
                        2 * sum(1 + len(shell.interiors) for shell in _iter_shells(geom))
                        for geom in self._gdf.geometry
                    ]
                self._params["class"] = class_values
                attr = attr.drop(columns=present)
                if "class" in attr.columns:
                    attr = attr.drop(columns="class")
            return attr
        if all(c in attr.columns for c in want):
            self._params = attr[want].reset_index(drop=True)
            return attr.drop(columns=want)
        return attr

    def _scale_factor(self) -> float:
        """Multiplier from map units to stored coordinate values."""
        crs = pyproj.CRS(self._crs) if self._crs not in (None, "") else None
        if crs is None or crs.is_geographic:
            return 1.0
        return 1000.0 / self._map_scale

    def _sections(self) -> Dict[int, bytes]:
        factor = self._scale_factor()
        meta = getattr(self._gdf, "attrs", {}).get("mapgis_field_meta")
        specs = _fields_from_dataframe(self._attr, meta)
        stamp = _ATTR_TYPE_STAMP[self.shapeType]
        record_length = None
        required_length = _required_record_length(specs)
        if meta and all(
            any(s.source == f["name"] or s.name == f["name"] for s in specs)
            for f in meta.get("fields", [])
        ):
            # Keep native trailing padding only when it still contains every
            # field. Appended columns must never be truncated to the old size.
            record_length = max(
                int(meta.get("record_length") or 0), required_length
            )
        attr_section = _build_attribute_section(
            self._attr, specs, stamp, record_length=record_length
        )

        if self.shapeType == "POINT":
            pool, boxes, flags = _encode_point_aux(self._gdf, self._params, factor)
            secs = {
                0: _encode_points(self._gdf, self._params, factor),
                1: pool,
                2: attr_section,
                3: boxes,
                4: flags,
            }
            secs[0], secs[1] = _restore_point_text_from_source(self._gdf, secs[0], secs[1])
            passthrough = self._simple_passthrough(
                ["0", "1", "3", "4"], factor, kind="point"
            )
            if passthrough:
                merged = {int(k): bytes(v) for k, v in passthrough["sections"].items()}
                merged[2] = attr_section
                merged["_tail"] = passthrough.get("tail", b"")
                return merged
            return secs
        if self.shapeType == "LINE":
            index, coords = _encode_lines(self._gdf, self._params, factor)
            nodes, aux5, meta, boxes, flags = _encode_line_aux(
                self._gdf, self._params
            )
            secs = {
                0: index,
                1: coords,
                2: attr_section,
                3: nodes,
                4: aux5,
                5: meta,
                6: boxes,
                7: flags,
            }
            passthrough = self._simple_passthrough(
                ["0", "1", "3", "4", "5", "6", "7"], factor, kind="line"
            )
            if passthrough:
                merged = {int(k): bytes(v) for k, v in passthrough["sections"].items()}
                merged[2] = attr_section
                merged["_tail"] = passthrough.get("tail", b"")
                return merged
            return secs
        (
            index,
            coords,
            topo_bytes,
            params,
            arcs,
            arc_layers,
            topo_pairs,
            topology_errors,
        ) = _encode_polygons(
            self._gdf,
            self._params,
            factor,
            self._make_valid,
            self._snap,
        )
        meta3, aux5, meta6, boxes, flags = _encode_polygon_aux(
            arcs, factor, arc_layers
        )
        passthrough = self._polygon_passthrough(arcs, topo_pairs, factor)
        if passthrough is not None:
            # 未修改几何的往返：原始弧段/元数据块/尾部逐字节复用
            # （2026-10-18 实证：MapGIS 按内部期望校验元数据块尺寸与弧段
            # 形态，自行重建无法复现；透传保证往返件与原生同构）
            secs = {int(k): bytes(v) for k, v in passthrough["sections"].items()}
            # Preserve the source pointer table as well as source geometry:
            # its field5/6/7 offsets belong to the original arc layout.
            if 8 not in secs:
                secs[8] = params
            secs[9] = attr_section
            if 10 not in secs:
                secs[10] = _encode_polygon_label_boxes(self._gdf, factor)
            if 12 not in secs:
                secs[12] = _encode_polygon_footer(self._gdf)
            result = {i: secs[i] for i in range(13) if i in secs}
            result["_tail"] = passthrough.get("tail", b"")
            return result
        if topology_errors:
            shown = "; ".join(topology_errors[:4])
            if len(topology_errors) > 4:
                shown += f"; ... {len(topology_errors) - 4} more errors"
            raise WriterError(
                "polygon topology cannot be encoded safely: " + shown
            )
        return {
            0: index,
            1: coords,
            2: meta3,
            3: topo_bytes,
            4: aux5,
            5: meta6,
            6: boxes,
            7: flags,
            8: params,
            9: attr_section,
            10: _encode_polygon_label_boxes(self._gdf, factor),
            12: _encode_polygon_footer(self._gdf),
        }

    def _header_extent_fields(
        self, sections: Dict[int, bytes]
    ) -> Dict[int, Tuple[str, Any]]:
        """Header record-count and file-extent fields (native layout).

        Count sequence pinned 2026-10-18 on a MapGIS-6.7-created reference
        file (``lee.wp``): @260 record count (features for point/line, arcs
        for polygon), @264 count + 1, @272 0 for points and 1 for line/polygon,
        @276/@280 the polygon feature count and count + 1 (zero elsewhere),
        @284 polygon arcs + 1, line 1, point 0, and @292 the constant 1.
        MapGIS's renderer consults this sequence,
        so missing entries leave written polygons undisplayable.  @304..328
        holds the four-double file bounding box in stored coordinate units
        (window reset and symbol scaling).  WT extents carry the native
        SHP-import padding of 0.1 stored units on each side.
        """
        factor = self._scale_factor()
        minx, miny, maxx, maxy = _bounds_or_zero(self._gdf) * factor
        if self.shapeType == "POINT" and len(self._gdf) > 0:
            # MapGIS SHP import pads WT header extents by 0.1 stored units.
            minx -= 0.1 * factor
            miny -= 0.1 * factor
            maxx += 0.1 * factor
            maxy += 0.1 * factor
        features = len(self._gdf)
        if self.shapeType == "POLYGON":
            count = len(sections[0]) // _LINE_RECORD_SIZE - 1
            fields: Dict[int, Tuple[str, Any]] = {
                260: ("I", count),
                264: ("I", count + 1),
                268: ("I", 0),
                272: ("I", 1),
                276: ("I", features),
                280: ("I", features + 1),
                284: ("I", count + 1),
            }
        elif self.shapeType == "LINE":
            count = features
            fields = {
                260: ("I", count),
                264: ("I", count + 1),
                268: ("I", 0),
                272: ("I", 1),
                276: ("I", 0),
                280: ("I", 0),
                284: ("I", 1),
            }
        else:
            count = features
            fields = {
                260: ("I", count),
                264: ("I", count + 1),
                268: ("I", 0),
                272: ("I", 0),
                276: ("I", 0),
                280: ("I", 0),
                284: ("I", 0),
            }
        fields[292] = ("I", 1)
        # All 16 official SHP->MapGIS outputs use 0x80 for fresh files.
        # Other values occur in native edited/re-saved files and are retained
        # only when their source sections are passed through.
        fields[336] = ("B", 0x80)
        fields.update(
            {
                304: ("d", float(minx)),
                312: ("d", float(miny)),
                320: ("d", float(maxx)),
                328: ("d", float(maxy)),
            }
        )
        return fields

    def _source_params_match(self, sections, kind):
        """Return True when supplied graphics match the native source bytes."""
        if self._params is None:
            return True
        try:
            import io as _io

            from pymapgis.reader import (
                _read_line_params,
                _read_point_params,
                _read_polygon_params,
            )

            if kind == "polygon":
                raw = bytes(sections["8"])
                source = _read_polygon_params(_io.BytesIO(raw), 0, len(raw))
            elif kind == "point":
                raw = bytes(sections["0"])
                source = _read_point_params(_io.BytesIO(raw), 0, len(raw),
                                            bytes(sections["1"]) if "1" in sections else None)
            else:
                raw = bytes(sections["0"])
                source = _read_line_params(_io.BytesIO(raw), 0, len(raw))
            if len(source) != len(self._params):
                return False
            for column in self._params.columns:
                if column not in source.columns:
                    return False
                left = self._params[column].to_numpy()
                right = source[column].to_numpy()
                if not np.array_equal(left, right, equal_nan=True):
                    return False
            return True
        except Exception:
            return False

    @staticmethod
    def _float_sequences_close(left, right) -> bool:
        """Compare nested coordinate sequences while allowing only floating-point ulp noise."""
        if Writer._is_coordinate_pair(left) and Writer._is_coordinate_pair(right):
            return all(math.isclose(xi, yi, rel_tol=1e-12, abs_tol=1e-12)
                       for xi, yi in zip(left, right))
        if len(left) != len(right):
            return False
        for a, b in zip(left, right):
            if len(a) != len(b):
                return False
            if Writer._is_coordinate_pair(a) and Writer._is_coordinate_pair(b):
                if not all(math.isclose(xi, yi, rel_tol=1e-12, abs_tol=1e-12)
                           for xi, yi in zip(a, b)):
                    return False
            else:
                for x, y in zip(a, b):
                    if not Writer._float_sequences_close(x, y):
                        return False
        return True


    @staticmethod
    def _is_coordinate_pair(value) -> bool:
        """Return True for an (x, y) numeric pair, not a list of pairs."""
        return isinstance(value, (tuple, list, np.ndarray)) and len(value) == 2 \
            and all(isinstance(component, (int, float, np.floating)) for component in value)


    @staticmethod
    def _polygon_geometries_close(left, right) -> bool:
        """Compare normalized polygon ring coordinates without exact-WKB brittleness."""
        if len(left) != len(right):
            return False

        def rings(geometry):
            if geometry.geom_type == "Polygon":
                return [geometry.exterior, *geometry.interiors]
            if geometry.geom_type == "MultiPolygon":
                return [ring for part in geometry.geoms for ring in rings(part)]
            return []

        for a, b in zip(left, right):
            ra, rb = rings(a), rings(b)
            if len(ra) != len(rb):
                return False
            for ring_a, ring_b in zip(ra, rb):
                if len(ring_a.coords) != len(ring_b.coords):
                    return False
                if not np.allclose(ring_a.coords, ring_b.coords, rtol=1e-12, atol=1e-12):
                    return False
        return True


    def _simple_passthrough(
        self, keys: List[str], factor: float, kind: str
    ) -> Optional[dict]:
        """Return reader-stashed raw sections only for identical WT/WL geometry.

        Feature order, line membership, vertex order and every coordinate are
        significant. Approximate or unordered fingerprints can pair rewritten
        attributes with stale geometry, so any difference beyond floating-point
        roundoff forces re-encoding.
        """
        pt = getattr(self._gdf, "attrs", {}).get("mapgis_section_passthrough")
        sections = (pt or {}).get("sections", {})
        # 最小必需 = 几何源段；其余段缺失时由调用方回填重建
        if not pt or "0" not in sections:
            return None
        if kind == "point" and "0" not in sections:
            return None
        if kind == "line" and ("0" not in sections or "1" not in sections):
            return None
        try:
            import io as _io

            from pymapgis.reader import _read_lines, _read_points

            if kind == "point":
                raw_points = bytes(sections["0"])
                stream = _io.BytesIO(b"\x00" * 16 + raw_points)
                src = _read_points(
                    stream, 16, len(raw_points), 1.0
                )
                src_pts = [
                    (float(g.x) / factor, float(g.y) / factor) for g in src
                ]
                our_pts = [
                    (float(g.x), float(g.y)) for g in self._gdf.geometry
                ]
                return (
                    pt
                    if self._float_sequences_close(src_pts, our_pts) and src_pts
                    and self._source_params_match(sections, kind)
                    else None
                )
            raw_index = bytes(sections["0"])
            raw_coords = bytes(sections["1"])
            stream = _io.BytesIO(
                b"\x00" * 16 + raw_index + b"\x00" * 8 + raw_coords
            )
            src = _read_lines(
                stream,
                16,
                len(raw_index),
                16 + len(raw_index) + 8,
                len(raw_coords),
                1.0,
            )
            def _key(lines, *, stored: bool = False):
                # Source helpers decode with scale=1 (stored units), whereas
                # the current frame is in map units.  Compare in map units and
                # retain one ordered vertex tuple per feature.
                divisor = factor if stored else 1.0
                return [
                    tuple(
                        (float(x) / divisor, float(y) / divisor)
                        for x, y in line.coords
                    )
                    for line in lines
                ]

            ours = _key(self._gdf.geometry)
            theirs = _key(src, stored=True)
            return (
                pt
                if self._float_sequences_close(ours, theirs) and ours
                and self._source_params_match(sections, kind)
                else None
            )
        except Exception:
            return None

    def _polygon_passthrough(
        self,
        arcs: List[List[Tuple[float, float]]],
        topo: List[Tuple[int, int]],
        factor: float,
    ) -> Optional[dict]:
        """Return reader-stashed raw sections only for identical geometry.

        Full normalized ring geometry is compared for every polygon. Area/bbox-only
        fingerprints are deliberately avoided because they discard small but
        real boundary edits. If coordinate-level equality within floating-point ulp
        cannot be established, the geometry is re-encoded instead of silently
        restoring the source shape.
        """
        pt = getattr(self._gdf, "attrs", {}).get("mapgis_section_passthrough")
        sections = (pt or {}).get("sections", {})
        if not pt or not all(k in sections for k in ("0", "1", "3")):
            return None
        if not self._source_params_match(sections, "polygon"):
            return None
        try:
            import io as _io

            import shapely as _shp

            from pymapgis.reader import (
                _PolygonTopologyBuilder,
                _read_polygon_arcs,
                _read_topology_table,
            )

            raw_index = bytes(sections["0"])
            raw_coords = bytes(sections["1"])
            raw_topo = bytes(sections["3"])
            stream = _io.BytesIO(
                b"\x00" * 16 + raw_index + b"\x00" * 8 + raw_coords
            )
            src_arcs = _read_polygon_arcs(
                stream,
                16,
                len(raw_index),
                16 + len(raw_index) + 8,
                len(raw_coords),
                1.0,
            )
            src_topo = _read_topology_table(_io.BytesIO(raw_topo), 0, len(raw_topo))
        except Exception:
            return None

        def _fingerprint(arc_list, topo_pairs):
            import numpy as _np

            lines = [_shp.geometry.LineString(a) for a in arc_list]
            table = _np.array(
                [[0, 0, int(lf), int(rt)] for lf, rt in topo_pairs]
            )
            builder = _PolygonTopologyBuilder(lines, table)
            pids = sorted(
                {int(lf) for lf, _ in topo_pairs if lf}
                | {int(r) for _, r in topo_pairs if r}
            )
            out = []
            for pid in pids:
                geometry = builder.build(pid)
                out.append(geometry)
            return out

        ours = _fingerprint(arcs, topo)
        # Source sections are decoded with scale=1.0 and therefore remain in
        # stored units; our decomposed arcs are in map units.  Compare both in
        # map units or projected files can never reuse their native bytes.
        theirs = _fingerprint(
            [
                [(x / factor, y / factor) for x, y in a.coords]
                for a in src_arcs
            ],
            [(int(t[2]), int(t[3])) for t in src_topo],
        )
        if not ours or not self._polygon_geometries_close(ours, theirs):
            return None
        return pt

    # -- public -------------------------------------------------------------

    @property
    def crs(self) -> Any:
        return self._crs

    def to_file(self, filepath: Any) -> None:
        """Write the MapGIS file.  The extension must match the geometry type."""
        path = os.fspath(filepath)
        expected = _EXT_FOR[self.shapeType]
        ext = os.path.splitext(path)[1].lower()
        if ext != expected:
            raise WriterError(
                f"cannot write {self.shapeType} geometry to {path!r}: "
                f"geometry type {self.shapeType} requires a {expected} output file"
            )
        sections = self._sections()
        tail = sections.pop("_tail", b"")
        header_fields = {
            **_crs_header_fields(self._crs, self._map_scale),
            **_header_crs_block_fields(
                self._crs, self._map_scale, _bounds_or_zero(self._gdf)
            ),
            **self._header_extent_fields(sections),
        }
        data = _assemble_file(self.shapeType, header_fields, sections)
        if tail:
            data += bytes(tail)
        with open(path, "wb") as file_obj:
            file_obj.write(data)

    def __len__(self) -> int:
        return len(self._gdf)

    def __repr__(self) -> str:
        return f"Writer({len(self)} features, type {self.shapeType})"


def write(geodataframe: gpd.GeoDataFrame, filepath: Any, **kwargs: Any) -> Writer:
    """Write *geodataframe* to a MapGIS file and return the :class:`Writer`."""
    writer = Writer(geodataframe, **kwargs)
    writer.to_file(filepath)
    return writer



def _restore_point_text_from_source(gdf, points_bytes, pool):
    """Keep the WT annotation text pool when annotation text was not edited.

    Writer rebuilt point records with an empty section-1 text pool, and did not
    fill record text length/offset (+1..4) or vertical arrangement (+54).
    When gdf still carries Reader's raw sections and annotation_text equals
    the decode of those sections, reuse the original pool and copy those
    fields into the rebuilt records.  Geometry may have changed; only text
    identity is required here.
    """
    if len(pool) > 2:
        return points_bytes, pool
    attrs = getattr(gdf, "attrs", {}) or {}
    secs = ((attrs.get("mapgis_section_passthrough") or {}).get("sections") or {})
    src0 = secs.get("0"); src1 = secs.get("1")
    if not src0 or not src1 or len(src1) <= 2 or len(src0) < 93 * (len(gdf) + 1):
        return points_bytes, pool
    try:
        import io
        from .reader import _read_point_params
        src_df = _read_point_params(io.BytesIO(bytes(src0)), 0, len(src0), bytes(src1))
        if len(src_df) != len(gdf) or "annotation_text" not in gdf.columns:
            return points_bytes, pool
        orig = src_df["annotation_text"].fillna("").astype(str).tolist()
        ours = gdf["annotation_text"].fillna("").astype(str).tolist()
        if orig != ours:
            return points_bytes, pool
        out = bytearray(points_bytes)
        for i in range(len(gdf)):
            if int(src_df["point_type"].iloc[i]) == 0 and int(gdf["point_type"].iloc[i]) == 0:
                base = (i + 1) * 93
                out[base + 1:base + 5] = src0[base + 1:base + 5]
                out[base + 54] = src0[base + 54]
        return bytes(out), bytes(src1)
    except Exception:
        return points_bytes, pool
