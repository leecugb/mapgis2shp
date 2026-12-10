# SPDX-License-Identifier: Apache-2.0
"""AOI-oriented atlas retrieval and quick geological map rendering.

This module is an application helper for the national 1:250,000 MapGIS
geological-map database. It does not attempt nationwide seamless topology
reconstruction. It finds sheet directories that intersect an area of
interest, reads the requested vector layers, clips/merges them for rendering,
and writes preview and strict-scale outputs.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import geopandas as gpd
import pandas as pd
import pyproj
import shapely.geometry

from pymapgis import GraphicLibraries, GraphicRenderer, Reader
from pymapgis.map_decorations import add_map_frame, add_map_legend
from pymapgis.render_projection import _datum_clause, prepare_render_layers
from pymapgis.testing import slib_path

ATLAS_CATALOG_VERSION = 1
SHEET_CODE_RE = re.compile(r"^([A-Z])(\d{2})C(\d{3})(\d{3})$")
STANDARD_LAYERS = (
    "LDLYAAE002.WP",
    "LDZOFBB001.WP",
    "LDZOFBB002.WP",
    "LDZOFBB003.WP",
    "LDZOFBB004.WP",
    "LDLYAAE001.WL",
    "LDZOFBA002.WL",
    "LDZOFBA003.WL",
    "LDZOFBA005.WL",
    "LDZOFBB098.WL",
    "LDZOFBA016.WT",
    "LDZOFBB099.WT",
)
LAYER_ALIASES = {
    "LDZOFBB002.WP": ("火山岩性岩相.WP", "火山岩相.WP"),
}
_KIND_BY_SUFFIX = {".wp": "wp", ".wl": "wl", ".wt": "wt"}


@dataclass(frozen=True)
class SheetRecord:
    """One 1:250,000 sheet directory and its computed footprint."""

    code: str
    name: str
    province: str
    path: str
    vector_root: Optional[str]
    shp_root: Optional[str]
    footprint: Tuple[float, float, float, float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "province": self.province,
            "path": self.path,
            "vector_root": self.vector_root,
            "shp_root": self.shp_root,
            "footprint": list(self.footprint),
        }

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "SheetRecord":
        return cls(
            code=str(value["code"]),
            name=str(value.get("name") or value["code"]),
            province=str(value.get("province") or ""),
            path=str(value["path"]),
            vector_root=value.get("vector_root"),
            shp_root=value.get("shp_root"),
            footprint=tuple(float(v) for v in value["footprint"]),
        )


def sheet_code_footprint(code: str) -> Tuple[float, float, float, float]:
    """Return (minx, miny, maxx, maxy) in EPSG:4326 for a 1:250k sheet code."""
    match = SHEET_CODE_RE.match(code.upper())
    if match is None:
        raise ValueError(f"not a 1:250,000 sheet code: {code!r}")
    letter, million_no, row_text, col_text = match.groups()
    row_1m = ord(letter) - ord("A")
    if not 0 <= row_1m <= 21:
        raise ValueError(f"1:1,000,000 row out of range: {code!r}")
    col_1m = int(million_no)
    if not 1 <= col_1m <= 60:
        raise ValueError(f"1:1,000,000 column out of range: {code!r}")
    row_250k = int(row_text)
    col_250k = int(col_text)
    if not 1 <= row_250k <= 4 or not 1 <= col_250k <= 4:
        raise ValueError(f"1:250,000 row/column out of range: {code!r}")

    lon_1m_min = (col_1m - 31) * 6.0
    lat_1m_min = row_1m * 4.0
    minx = lon_1m_min + (col_250k - 1) * 1.5
    maxx = minx + 1.5
    maxy = lat_1m_min + 4.0 - (row_250k - 1) * 1.0
    miny = maxy - 1.0
    return minx, miny, maxx, maxy


def _has_vectors(path: Path) -> bool:
    if not path.is_dir():
        return False
    return any(
        child.is_file() and child.suffix.lower() in {".wt", ".wl", ".wp"}
        for child in path.iterdir()
    )


def _vector_root(sheet_dir: Path, code: str) -> Optional[Path]:
    candidates = [sheet_dir / code / "MAPGIS" / "JWD"]
    candidates.extend([sheet_dir / code / "MAPGIS", sheet_dir / code / "MAP"])
    candidates.extend([sheet_dir / "MAPGIS" / "JWD", sheet_dir / "MAPGIS", sheet_dir / "MAP"])
    candidates.append(sheet_dir / code)
    candidates.append(sheet_dir)
    for candidate in candidates:
        if _has_vectors(candidate):
            return candidate
    return None


def _shp_root(sheet_dir: Path, code: str) -> Optional[Path]:
    for candidate in (sheet_dir / code / "SHP", sheet_dir / "SHP"):
        if candidate.is_dir():
            return candidate
    return None


class AtlasCatalog:
    """Searchable catalog of national 1:250,000 MapGIS sheet directories."""

    def __init__(self, root: Any, sheets: Iterable[SheetRecord]):
        self.root = str(root)
        self.sheets = sorted(sheets, key=lambda sheet: sheet.code)

    @classmethod
    def build(cls, root: Any) -> "AtlasCatalog":
        """Scan *root* and build a catalog from directory names only."""
        root_path = Path(root).resolve()
        if not root_path.is_dir():
            raise FileNotFoundError(f"atlas root is not a directory: {root_path}")
        sheets: List[SheetRecord] = []
        for province in sorted(
            (p for p in root_path.iterdir() if p.is_dir()), key=lambda p: p.name
        ):
            if province.name.upper() in {"SLIB", "CLIB"}:
                continue
            for sheet_dir in sorted(
                (p for p in province.iterdir() if p.is_dir()), key=lambda p: p.name
            ):
                code = sheet_dir.name[:10].upper()
                if SHEET_CODE_RE.match(code) is None:
                    continue
                vector_root = _vector_root(sheet_dir, code)
                shp_root = _shp_root(sheet_dir, code)
                sheets.append(
                    SheetRecord(
                        code=code,
                        name=sheet_dir.name,
                        province=province.name,
                        path=str(sheet_dir),
                        vector_root=str(vector_root) if vector_root else None,
                        shp_root=str(shp_root) if shp_root else None,
                        footprint=sheet_code_footprint(code),
                    )
                )
        return cls(root_path, sheets)

    @classmethod
    def load(cls, path: Any) -> "AtlasCatalog":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if int(data.get("version", 0)) != ATLAS_CATALOG_VERSION:
            raise ValueError(f"unsupported atlas catalog version: {data.get('version')!r}")
        return cls(
            data["root"],
            [SheetRecord.from_dict(item) for item in data.get("sheets", [])],
        )

    def save(self, path: Any) -> None:
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": ATLAS_CATALOG_VERSION,
            "root": self.root,
            "sheet_count": len(self.sheets),
            "sheets": [sheet.to_dict() for sheet in self.sheets],
        }
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def search_bbox(
        self,
        bbox: Sequence[float],
        *,
        buffer: float = 0.0,
        require_vectors: bool = True,
    ) -> List[SheetRecord]:
        """Return sheets whose computed footprints intersect *bbox* (EPSG:4326)."""
        if len(bbox) != 4:
            raise ValueError("bbox must contain minx, miny, maxx, maxy")
        minx, miny, maxx, maxy = (float(value) for value in bbox)
        if not all(math.isfinite(value) for value in (minx, miny, maxx, maxy)):
            raise ValueError("bbox must contain finite values")
        if minx > maxx or miny > maxy:
            raise ValueError("bbox minimums must not exceed maximums")
        query = shapely.geometry.box(minx - buffer, miny - buffer, maxx + buffer, maxy + buffer)
        matches = []
        for sheet in self.sheets:
            if require_vectors and not sheet.vector_root:
                continue
            if shapely.geometry.box(*sheet.footprint).intersects(query):
                matches.append(sheet)
        return matches

    def summary(self) -> Dict[str, Any]:
        return {
            "root": self.root,
            "sheets": len(self.sheets),
            "with_vectors": sum(sheet.vector_root is not None for sheet in self.sheets),
            "with_shp": sum(sheet.shp_root is not None for sheet in self.sheets),
        }


def extent_from_boundary(
    boundary: Any, *, buffer: float = 0.0
) -> Tuple[Tuple[float, float, float, float], Any]:
    """Read a boundary vector and return its EPSG:4326 bbox and union geometry."""
    frame = gpd.read_file(boundary) if isinstance(boundary, (str, Path)) else boundary
    if not isinstance(frame, gpd.GeoDataFrame):
        raise TypeError("boundary must be a GeoDataFrame or an OGR-readable path")
    if frame.empty:
        raise ValueError("boundary contains no features")
    if frame.crs is None:
        raise ValueError("boundary has no CRS; assign one before atlas extraction")
    union = (
        frame.geometry.union_all()
        if hasattr(frame.geometry, "union_all")
        else frame.geometry.unary_union
    )
    geographic = gpd.GeoSeries([union], crs=frame.crs).to_crs("EPSG:4326").iloc[0]
    if buffer:
        geographic = geographic.buffer(float(buffer))
    minx, miny, maxx, maxy = geographic.bounds
    return (float(minx), float(miny), float(maxx), float(maxy)), geographic


def _as_geographic_mask(
    bbox: Optional[Sequence[float]],
    boundary: Any,
    *,
    boundary_buffer: float = 0.0,
) -> Tuple[Tuple[float, float, float, float], Any]:
    if boundary is not None:
        return extent_from_boundary(boundary, buffer=boundary_buffer)
    if bbox is None:
        raise ValueError("provide bbox or boundary")
    minx, miny, maxx, maxy = (float(value) for value in bbox)
    if not all(math.isfinite(value) for value in (minx, miny, maxx, maxy)):
        raise ValueError("bbox must contain finite values")
    if minx > maxx or miny > maxy:
        raise ValueError("bbox minimums must not exceed maximums")
    return (minx, miny, maxx, maxy), shapely.geometry.box(minx, miny, maxx, maxy)


def _polygonal_parts(geometry: Any) -> Any:
    if geometry is None or geometry.is_empty:
        return None
    if isinstance(geometry, shapely.geometry.Polygon):
        return geometry
    if isinstance(geometry, shapely.geometry.MultiPolygon):
        return geometry
    if isinstance(geometry, shapely.geometry.GeometryCollection):
        parts = []
        for part in geometry.geoms:
            if isinstance(part, shapely.geometry.Polygon):
                parts.append(part)
            elif isinstance(part, shapely.geometry.MultiPolygon):
                parts.extend(part.geoms)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else shapely.geometry.MultiPolygon(parts)
    return None


def _linear_parts(geometry: Any) -> Any:
    if geometry is None or geometry.is_empty:
        return None
    if isinstance(geometry, shapely.geometry.LineString):
        return geometry
    if isinstance(geometry, shapely.geometry.MultiLineString):
        return geometry
    if isinstance(geometry, shapely.geometry.GeometryCollection):
        parts = []
        for part in geometry.geoms:
            if isinstance(part, shapely.geometry.LineString):
                parts.append(part)
            elif isinstance(part, shapely.geometry.MultiLineString):
                parts.extend(part.geoms)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else shapely.geometry.MultiLineString(parts)
    return None


def _point_parts(geometry: Any) -> Any:
    if geometry is None or geometry.is_empty:
        return None
    if isinstance(geometry, shapely.geometry.Point):
        return geometry
    if isinstance(geometry, shapely.geometry.MultiPoint):
        return geometry
    if isinstance(geometry, shapely.geometry.GeometryCollection):
        parts = []
        for part in geometry.geoms:
            if isinstance(part, shapely.geometry.Point):
                parts.append(part)
            elif isinstance(part, shapely.geometry.MultiPoint):
                parts.extend(part.geoms)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else shapely.geometry.MultiPoint(parts)
    return None


def _filter_kind(frame: gpd.GeoDataFrame, kind: str) -> gpd.GeoDataFrame:
    converter = {"wp": _polygonal_parts, "wl": _linear_parts, "wt": _point_parts}[kind]
    geometries = [converter(geometry) for geometry in frame.geometry]
    mask = [geometry is not None and not geometry.is_empty for geometry in geometries]
    out = frame.loc[mask].copy()
    out.geometry = [geometry for geometry, keep in zip(geometries, mask) if keep]
    return out


def _merge_frames(frames: List[gpd.GeoDataFrame], *, deduplicate: bool) -> gpd.GeoDataFrame:
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs="EPSG:4214")
    common_crs = frames[0].crs
    if any(frame.crs != common_crs for frame in frames[1:]):
        raise ValueError("internal merge requires harmonized frame CRSs")
    merged = gpd.GeoDataFrame(
        pd.concat(frames, ignore_index=True, sort=False),
        geometry="geometry",
        crs=frames[0].crs,
    )
    if deduplicate and len(merged):
        keys = merged.geometry.apply(lambda geometry: geometry.wkb_hex)
        merged = merged.loc[~keys.duplicated()].reset_index(drop=True)
    return merged


def _harmonize_frame_crs(
    frames: List[gpd.GeoDataFrame], target_crs: Any, layer_name: str
) -> Tuple[List[gpd.GeoDataFrame], List[Dict[str, Any]]]:
    """Reproject mixed-datum sheet frames before GeoPandas concatenation."""
    if not frames:
        return frames, []
    try:
        common = (
            pyproj.CRS.from_user_input(target_crs)
            if target_crs is not None
            else pyproj.CRS.from_user_input(frames[0].crs)
        )
    except Exception as exc:
        raise ValueError(f"invalid extraction target CRS for {layer_name}: {target_crs!r}") from exc
    harmonized = []
    audit = []
    for frame in frames:
        source = pyproj.CRS.from_user_input(frame.crs)
        sheet = str(frame["source_sheet"].iloc[0])
        if source == common:
            harmonized.append(frame)
            continue
        try:
            converted = frame.to_crs(common)
        except Exception as exc:
            raise ValueError(
                f"cannot harmonize {sheet}/{layer_name} from {source.to_string()} "
                f"to {common.to_string()}; provide an explicit target_crs"
            ) from exc
        harmonized.append(converted)
        audit.append(
            {
                "sheet": sheet,
                "source_crs": source.to_string(),
                "target_crs": common.to_string(),
                "method": "geopandas.to_crs",
                "feature_count": int(len(frame)),
            }
        )
    return harmonized, audit


def _geological_code(row: Any) -> str:
    """Return the cleaned display code without changing its letter case."""
    for field in ("QDUECC_eff", "QDUECC", "QDUECD"):
        value = row.get(field)
        try:
            if bool(pd.isna(value)):
                continue
        except (TypeError, ValueError):
            pass
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        text = text.replace("#-", "").replace("#+", "").replace("#=", "")
        return re.sub(r"[\x00-\x03\s→↓↑]", "", text)
    return ""


def _geological_match_key(row: Any) -> str:
    """Return the case-folded key used only for cross-sheet matching."""
    return _geological_code(row).rstrip(".").casefold()


def _feature_match_key(row: Any) -> str:
    """Match geological units, with a layer-scoped GB fallback for landforms."""
    geological = _geological_match_key(row)
    if geological:
        return geological
    value = row.get("GB")
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    gb = re.sub(r"\s+", "", str(value)).casefold()
    if not gb:
        return ""
    layer = str(row.get("source_layer") or "").strip().casefold()
    return f"{layer}:gb:{gb}"


def _feature_display_code(row: Any) -> str:
    code = _geological_code(row)
    if code:
        return code
    value = row.get("GB")
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return f"GB {text}" if text else ""


def _shared_seams(sheets: Sequence[SheetRecord]):
    """Yield shared vertical/horizontal footprint edges and their two sheets."""
    for left in sheets:
        for right in sheets:
            if left.code >= right.code:
                continue
            ax0, ay0, ax1, ay1 = left.footprint
            bx0, by0, bx1, by1 = right.footprint
            if math.isclose(ax1, bx0) and min(ay1, by1) > max(ay0, by0):
                yield (
                    shapely.geometry.LineString([(ax1, max(ay0, by0)), (ax1, min(ay1, by1))]),
                    left.code,
                    right.code,
                    "vertical",
                )
            if math.isclose(ay0, by1) and min(ax1, bx1) > max(ax0, bx0):
                yield (
                    shapely.geometry.LineString([(max(ax0, bx0), ay0), (min(ax1, bx1), ay0)]),
                    right.code,
                    left.code,
                    "horizontal",
                )
            # Across a 1:1M row-letter boundary the alphabetically first sheet
            # is the southern one. Handle the symmetric north/south ordering.
            if math.isclose(ay1, by0) and min(ax1, bx1) > max(ax0, bx0):
                yield (
                    shapely.geometry.LineString([(max(ax0, bx0), ay1), (min(ax1, bx1), ay1)]),
                    left.code,
                    right.code,
                    "horizontal",
                )


def _seam_distances_degrees(frame: gpd.GeoDataFrame, seam: Any) -> Any:
    """Measure audit distances against the EPSG:4326 footprint seam."""
    geometries = frame.geometry
    if frame.crs is not None and not frame.crs.is_geographic:
        geometries = geometries.to_crs("EPSG:4326")
    return geometries.apply(lambda geometry: geometry.distance(seam))


def _edge_preference_axes(preference: Optional[str]) -> Tuple[str, ...]:
    """Expand one-axis or diagonal sheet-join preferences."""
    if preference in (None, "none"):
        return ()
    if preference in {"west", "east", "north", "south"}:
        return (preference,)
    composites = {
        "northwest": ("west", "north"),
        "northeast": ("east", "north"),
        "southwest": ("west", "south"),
        "southeast": ("east", "south"),
    }
    if preference in composites:
        return composites[preference]
    raise ValueError(
        "edge preference must be west/east/north/south/northwest/northeast/"
        "southwest/southeast/none"
    )


def _apply_edge_style_preferences(
    frame: gpd.GeoDataFrame,
    sheets: Sequence[SheetRecord],
    *,
    preference: Optional[str],
    tolerance: float,
    seam_audit: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Copy graphic styles from one preferred side for shared unit codes.

    Sheet adjacency determines the donor/target sides, but candidacy is not
    restricted to polygons that physically touch the seam. A mapped unit can
    be split into several polygons, including islands set back from the join.
    For each target, the nearest same-code polygon on the donor sheet supplies
    the style. ``tolerance`` only distinguishes direct seam matches from
    same-unit propagation in the audit report.
    """
    if preference in (None, "none") or frame.empty or "source_sheet" not in frame:
        return []
    axes = _edge_preference_axes(preference)
    vertical_preference = next((item for item in ("west", "east") if item in axes), None)
    horizontal_preference = next((item for item in ("north", "south") if item in axes), None)
    style_fields = [
        # ``class==0`` controls visibility, not just appearance. Do not let a
        # hidden donor silently remove a visible target from the map/legend.
        "fill_color",
        "pattern",
        "pattern_height",
        "pattern_width",
        "pattern_color",
        "layer",
    ]
    style_fields = [field for field in style_fields if field in frame.columns]
    if not style_fields:
        return []
    changes: List[Dict[str, Any]] = []
    match_keys = frame.apply(_feature_match_key, axis=1)
    for seam, first_code, second_code, orientation in _shared_seams(sheets):
        if orientation == "vertical":
            if vertical_preference is None:
                continue
            donor_code = first_code if vertical_preference == "west" else second_code
            target_code = second_code if vertical_preference == "west" else first_code
        else:
            if horizontal_preference is None:
                continue
            donor_code = second_code if horizontal_preference == "north" else first_code
            target_code = first_code if horizontal_preference == "north" else second_code
        donors = frame[frame["source_sheet"] == donor_code]
        targets = frame[frame["source_sheet"] == target_code]
        audit_record = None
        if seam_audit is not None:
            layer_name = str(frame["source_layer"].iloc[0])
            donor_keys = set(match_keys.loc[donors.index]) - {""}
            target_keys = set(match_keys.loc[targets.index]) - {""}
            audit_key = (layer_name, donor_code, target_code, orientation)
            audit_record = next(
                (
                    item
                    for item in seam_audit
                    if (
                        item["layer"],
                        item["donor_sheet"],
                        item["target_sheet"],
                        item["orientation"],
                    )
                    == audit_key
                ),
                None,
            )
            if audit_record is None:
                audit_record = {
                    "layer": layer_name,
                    "orientation": orientation,
                    "donor_sheet": donor_code,
                    "target_sheet": target_code,
                    "preference": preference,
                    "seam_bounds": [float(value) for value in seam.bounds],
                    "changes_applied": 0,
                    "passes": 0,
                }
                seam_audit.append(audit_record)
            audit_record.update(
                {
                    "donor_feature_count": int(len(donors)),
                    "target_feature_count": int(len(targets)),
                    "shared_key_count": len(donor_keys & target_keys),
                    "matched_target_count": 0,
                }
            )
            audit_record["passes"] += 1
        if donors.empty or targets.empty:
            if audit_record is not None:
                audit_record["status"] = (
                    "no_donor_features" if donors.empty else "no_target_features"
                )
            continue
        seam_distances = _seam_distances_degrees(frame, seam)
        changes_before = len(changes)
        matched_targets = 0
        for target_index, target in targets.iterrows():
            code = match_keys.loc[target_index]
            if not code:
                continue
            matching = donors[match_keys.loc[donors.index] == code]
            if matching.empty:
                continue
            matched_targets += 1
            donor_index, donor = min(
                matching.iterrows(),
                key=lambda item: target.geometry.distance(item[1].geometry),
            )
            target_distance = float(seam_distances.loc[target_index])
            donor_distance = float(seam_distances.loc[donor_index])
            match_type = (
                "seam"
                if target_distance <= tolerance and donor_distance <= tolerance
                else "same_unit"
            )
            changed = [
                field
                for field in style_fields
                if not _scalar_values_equal(target[field], donor[field])
            ]
            if not changed:
                continue
            frame.loc[target_index, changed] = donor[changed].to_numpy()
            changes.append(
                {
                    "layer": target.get("source_layer"),
                    "code": _feature_display_code(target),
                    "match_key": code,
                    "donor_code": _feature_display_code(donor),
                    "donor_sheet": donor_code,
                    "donor_index": int(donor_index),
                    "target_sheet": target_code,
                    "target_index": int(target_index),
                    "donor_distance_degrees": donor_distance,
                    "target_distance_degrees": target_distance,
                    "match_type": match_type,
                    "style_scope": "same_layer",
                    "fields": changed,
                    "preference": preference,
                }
            )
        if audit_record is not None:
            applied = len(changes) - changes_before
            audit_record["changes_applied"] += applied
            audit_record["matched_target_count"] = matched_targets
            if audit_record["shared_key_count"] == 0:
                audit_record["status"] = "no_shared_keys"
            elif applied:
                audit_record["status"] = "changed"
            else:
                audit_record["status"] = "already_consistent"
    return changes


def _apply_cross_layer_unit_colors(
    frames: Sequence[gpd.GeoDataFrame],
    sheets: Sequence[SheetRecord],
    *,
    preference: Optional[str],
    tolerance: float,
) -> List[Dict[str, Any]]:
    """Keep shared-unit fill colours consistent across overlapping WP layers.

    Some sheets repeat a geological polygon in a thematic WP layer. If that
    copy is drawn later, its original fill hides the same-layer join fix.
    This colour-only pass uses the nearest same-code polygon on the preferred
    adjacent sheet without deduplicating or merging the thematic features.
    """
    if preference in (None, "none"):
        return []
    axes = _edge_preference_axes(preference)
    vertical_preference = next((item for item in ("west", "east") if item in axes), None)
    horizontal_preference = next((item for item in ("north", "south") if item in axes), None)
    entries = []
    for frame in frames:
        if frame.empty or "fill_color" not in frame or "source_sheet" not in frame:
            continue
        for index, row in frame.iterrows():
            code = _feature_match_key(row)
            if code:
                entries.append(
                    {
                        "frame": frame,
                        "index": index,
                        "row": row,
                        "sheet": row["source_sheet"],
                        "code": code,
                    }
                )
    changes: List[Dict[str, Any]] = []
    for seam, first_code, second_code, orientation in _shared_seams(sheets):
        if orientation == "vertical":
            if vertical_preference is None:
                continue
            donor_sheet = first_code if vertical_preference == "west" else second_code
            target_sheet = second_code if vertical_preference == "west" else first_code
        else:
            if horizontal_preference is None:
                continue
            donor_sheet = second_code if horizontal_preference == "north" else first_code
            target_sheet = first_code if horizontal_preference == "north" else second_code
        donors = [entry for entry in entries if entry["sheet"] == donor_sheet]
        targets = [entry for entry in entries if entry["sheet"] == target_sheet]
        distance_cache = {
            id(frame): _seam_distances_degrees(frame, seam)
            for frame in frames
            if not frame.empty
        }
        for target in targets:
            matching = [donor for donor in donors if donor["code"] == target["code"]]
            if not matching:
                continue
            # A thematic polygon on the donor sheet must not override the
            # target's already harmonized base-layer fill merely because it is
            # geometrically nearer. Prefer the same layer; cross-layer fallback
            # is for units genuinely absent from that donor-side layer.
            same_layer = [
                donor
                for donor in matching
                if donor["row"].get("source_layer")
                == target["row"].get("source_layer")
            ]
            donor = min(
                same_layer or matching,
                key=lambda entry: target["row"].geometry.distance(entry["row"].geometry),
            )
            target_frame = target["frame"]
            target_index = target["index"]
            donor_frame = donor["frame"]
            donor_index = donor["index"]
            donor_color = donor_frame.at[donor_index, "fill_color"]
            target_color = target_frame.at[target_index, "fill_color"]
            if _scalar_values_equal(target_color, donor_color):
                continue
            target_distance = float(
                distance_cache[id(target_frame)].loc[target_index]
            )
            donor_distance = float(
                distance_cache[id(donor_frame)].loc[donor_index]
            )
            target_frame.at[target_index, "fill_color"] = donor_color
            changes.append(
                {
                    "layer": target["row"].get("source_layer"),
                    "code": _feature_display_code(target["row"]),
                    "match_key": target["code"],
                    "donor_code": _feature_display_code(donor["row"]),
                    "donor_sheet": donor_sheet,
                    "donor_layer": donor["row"].get("source_layer"),
                    "donor_index": int(donor_index),
                    "target_sheet": target_sheet,
                    "target_index": int(target_index),
                    "donor_distance_degrees": donor_distance,
                    "target_distance_degrees": target_distance,
                    "match_type": (
                        "seam"
                        if target_distance <= tolerance and donor_distance <= tolerance
                        else "same_unit"
                    ),
                    "style_scope": "cross_layer_fill_color",
                    "fields": ["fill_color"],
                    "preference": preference,
                }
            )
    return changes


def _audit_scalar(value: Any) -> Any:
    """Convert a pandas/numpy scalar into a stable JSON report value."""
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (TypeError, ValueError):
            pass
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def _color_audit_values(frame: gpd.GeoDataFrame) -> List[Any]:
    values = {_audit_scalar(value) for value in frame["fill_color"]}
    return sorted(values, key=lambda value: (value is None, str(value)))


def _audit_changed_unit_colors(
    frame: gpd.GeoDataFrame, match_keys: Iterable[str]
) -> Dict[str, Dict[str, Any]]:
    """Audit final fills for every unit changed by sheet-join processing."""
    if frame.empty or "fill_color" not in frame:
        return {}
    frame_keys = frame.apply(_feature_match_key, axis=1)
    audit: Dict[str, Dict[str, Any]] = {}
    for match_key in sorted(set(match_keys)):
        selected = frame[frame_keys == match_key]
        if selected.empty:
            continue
        by_sheet_layer = []
        for (sheet, layer), group in selected.groupby(
            ["source_sheet", "source_layer"], sort=True, dropna=False
        ):
            by_sheet_layer.append(
                {
                    "sheet": sheet,
                    "layer": layer,
                    "feature_count": int(len(group)),
                    "fill_colors": _color_audit_values(group),
                }
            )
        colors = _color_audit_values(selected)
        audit[match_key] = {
            "display_codes": sorted(
                {_feature_display_code(row) for _, row in selected.iterrows()}
            ),
            "feature_count": int(len(selected)),
            "fill_colors": colors,
            "consistent_fill_color": len(colors) == 1,
            "by_sheet_layer": by_sheet_layer,
        }
    return audit


def _scalar_values_equal(left: Any, right: Any) -> bool:
    try:
        if pd.isna(left) and pd.isna(right):
            return True
    except (TypeError, ValueError):
        pass
    return left == right


def _resolve_layer_path(root: Any, layer_name: str) -> Optional[Path]:
    """Resolve a standard layer filename and its explicit Chinese aliases."""
    root_path = Path(root)
    if not root_path.is_dir():
        return None
    names = (layer_name, *LAYER_ALIASES.get(layer_name, ()))
    for name in names:
        candidate = root_path / name
        if candidate.is_file():
            return candidate
    # Some shares vary only by suffix case; use a case-insensitive fallback.
    files = {child.name.casefold(): child for child in root_path.iterdir() if child.is_file()}
    for name in names:
        candidate = files.get(name.casefold())
        if candidate is not None:
            return candidate
    return None


def extract_aoi_layers(
    catalog: AtlasCatalog,
    *,
    bbox: Optional[Sequence[float]] = None,
    boundary: Any = None,
    layers: Sequence[str] = STANDARD_LAYERS,
    search_buffer: float = 0.05,
    boundary_buffer: float = 0.0,
    deduplicate: bool = True,
    edge_preference: Optional[str] = "west",
    edge_tolerance: float = 1e-5,
    target_crs: Any = None,
) -> Tuple[Dict[str, gpd.GeoDataFrame], Dict[str, Any]]:
    """Read, clip and merge atlas layers for one AOI.

    The returned dictionary is keyed by ``wp``/``wl``/``wt`` and each frame is
    in the native MapGIS CRS. The report records selected sheets, missing
    files and per-layer feature counts.
    """
    bbox4326, mask4326 = _as_geographic_mask(bbox, boundary, boundary_buffer=boundary_buffer)
    sheets = catalog.search_bbox(bbox4326, buffer=search_buffer)
    if not sheets:
        raise ValueError(f"no atlas sheets intersect AOI: {bbox4326}")

    report: Dict[str, Any] = {
        "bbox4326": list(bbox4326),
        "search_buffer_degrees": float(search_buffer),
        "sheets": [sheet.code for sheet in sheets],
        "sheet_paths": {sheet.code: sheet.vector_root for sheet in sheets},
        "layers": {},
        "missing": [],
        "edge_style_preferences": {
            "preference": edge_preference,
            "tolerance_degrees": float(edge_tolerance),
            "changes": [],
            "seams": [],
            "nonconverged_layers": [],
            "unit_color_audit": {},
            "audited_unit_count": 0,
            "inconsistent_units": [],
        },
    }
    return _extract_aoi_layers_accumulate(
        catalog,
        bbox4326=bbox4326,
        mask4326=mask4326,
        sheets=sheets,
        layers=layers,
        deduplicate=deduplicate,
        edge_preference=edge_preference,
        edge_tolerance=edge_tolerance,
        target_crs=target_crs,
        report=report,
    )


def _extract_aoi_layers_accumulate(
    catalog: AtlasCatalog,
    *,
    bbox4326: Tuple[float, float, float, float],
    mask4326: Any,
    sheets: List[SheetRecord],
    layers: Sequence[str],
    deduplicate: bool,
    edge_preference: Optional[str],
    edge_tolerance: float,
    target_crs: Any,
    report: Dict[str, Any],
) -> Tuple[Dict[str, gpd.GeoDataFrame], Dict[str, Any]]:
    """Implementation detail kept separate to keep layer accumulation explicit."""
    del catalog
    family_frames: Dict[str, List[gpd.GeoDataFrame]] = {"wp": [], "wl": [], "wt": []}
    reference_crs = target_crs
    report["layers"] = {}
    for layer_name in layers:
        kind = _KIND_BY_SUFFIX.get(Path(layer_name).suffix.lower())
        if kind is None:
            raise ValueError(f"unsupported MapGIS layer suffix: {layer_name!r}")
        frames: List[gpd.GeoDataFrame] = []
        before = 0
        after = 0
        source_files: List[Dict[str, str]] = []
        for sheet in sheets:
            if not sheet.vector_root:
                continue
            path = _resolve_layer_path(sheet.vector_root, layer_name)
            if path is None:
                report["missing"].append({"sheet": sheet.code, "layer": layer_name})
                continue
            source_files.append({"sheet": sheet.code, "requested": layer_name, "actual": path.name})
            frame = Reader(path, read_graphic_params=True).geodataframe
            before += len(frame)
            if frame.empty:
                continue
            if frame.crs is None:
                raise ValueError(f"{sheet.code}/{layer_name} has no usable CRS header")
            mask = gpd.GeoSeries([mask4326], crs="EPSG:4326").to_crs(frame.crs).iloc[0]
            clipped = gpd.clip(frame, mask)
            clipped = clipped[~clipped.geometry.is_empty & clipped.geometry.notna()]
            clipped = _filter_kind(clipped, kind)
            if clipped.empty:
                continue
            clipped = clipped.copy()
            clipped["source_sheet"] = sheet.code
            clipped["source_layer"] = layer_name
            frames.append(clipped)
            after += len(clipped)
        # Fix one reference for the whole extraction. Otherwise a layer absent
        # from the first sheet would silently adopt a different datum and fail
        # the later WP/WL/WT family merge.
        if reference_crs is None and frames:
            reference_crs = frames[0].crs
        frames, crs_audit = _harmonize_frame_crs(frames, reference_crs, layer_name)
        merged = _merge_frames(frames, deduplicate=deduplicate)
        merged.attrs["source"] = f"AOI {layer_name} ({len(sheets)} sheets)"
        merged.attrs["kind"] = kind
        if kind == "wp" and len(merged):
            converged = False
            for _ in range(max(1, len(sheets))):
                changes = _apply_edge_style_preferences(
                    merged,
                    sheets,
                    preference=edge_preference,
                    tolerance=edge_tolerance,
                    seam_audit=report["edge_style_preferences"]["seams"],
                )
                report["edge_style_preferences"]["changes"].extend(changes)
                if not changes:
                    converged = True
                    break
            if not converged:
                report["edge_style_preferences"]["nonconverged_layers"].append(layer_name)
        if len(merged):
            family_frames[kind].append(merged)
        report["layers"][layer_name] = {
            "kind": kind,
            "input_features": before,
            "clipped_features": after,
            "merged_features": int(len(merged)),
            "source_files": source_files,
            "crs_harmonization": crs_audit,
        }

    cross_layer_converged = False
    for _ in range(max(1, len(sheets))):
        cross_layer_changes = _apply_cross_layer_unit_colors(
            family_frames["wp"],
            sheets,
            preference=edge_preference,
            tolerance=edge_tolerance,
        )
        report["edge_style_preferences"]["changes"].extend(cross_layer_changes)
        if not cross_layer_changes:
            cross_layer_converged = True
            break
    if not cross_layer_converged:
        report["edge_style_preferences"]["nonconverged_layers"].append(
            "cross_layer_fill_color"
        )

    output: Dict[str, gpd.GeoDataFrame] = {}
    for kind, frames in family_frames.items():
        # Per-layer deduplication has already run. Do not deduplicate across
        # different layer codes: distinct WL/WT roles may share geometry.
        merged = _merge_frames(frames, deduplicate=False)
        merged.attrs["source"] = f"AOI {kind.upper()} family ({len(sheets)} sheets)"
        merged.attrs["kind"] = kind
        output[kind] = merged
    report["family_features"] = {kind: int(len(frame)) for kind, frame in output.items()}
    edge_report = report["edge_style_preferences"]
    unit_color_audit = _audit_changed_unit_colors(
        output["wp"],
        (change["match_key"] for change in edge_report["changes"]),
    )
    edge_report["unit_color_audit"] = unit_color_audit
    edge_report["audited_unit_count"] = len(unit_color_audit)
    edge_report["inconsistent_units"] = [
        match_key
        for match_key, audit in unit_color_audit.items()
        if not audit["consistent_fill_color"]
    ]
    return output, report


def _albers_crs(bounds4326: Sequence[float], source_crs: Any) -> pyproj.CRS:
    minx, miny, maxx, maxy = (float(value) for value in bounds4326)
    central = (minx + maxx) / 2.0
    lat_1 = miny + (maxy - miny) / 6.0
    lat_2 = maxy - (maxy - miny) / 6.0
    parameters = [
        "+proj=aea",
        f"+lat_0={(miny + maxy) / 2.0:.15g}",
        f"+lon_0={central:.15g}",
        f"+lat_1={lat_1:.15g}",
        f"+lat_2={lat_2:.15g}",
        "+x_0=0",
        "+y_0=0",
        "+units=m",
    ]
    parameters.extend(f"+{key}={value}" for key, value in _datum_clause(source_crs))
    parameters.append("+no_defs")
    return pyproj.CRS.from_proj4(" ".join(parameters))


_SUBSCRIPT_CHARACTERS = dict(
    zip(
        "0123456789+-=()aeoxhklmnpst",
        "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜ",
    )
)
_SUPERSCRIPT_CHARACTERS = dict(
    zip(
        "0123456789+-=()abcdefghijklmnoprstuvwxyz",
        "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻ",
    )
)


def _annotation_to_unicode(code: str) -> str:
    """Render MapGIS script controls as same-size editable Unicode glyphs."""
    text = str(code).replace("#-", "↓").replace("#+", "↑").replace("#=", "→")
    mode = "normal"
    output = []
    for char in text:
        if char in "\x00\x01\x02\x03 ":
            continue
        if char in "→↓↑":
            mode = {"→": "normal", "↓": "sub", "↑": "sup"}[char]
            continue
        if mode == "sub":
            char = _SUBSCRIPT_CHARACTERS.get(char, char)
        elif mode == "sup":
            char = _SUPERSCRIPT_CHARACTERS.get(char, char)
        output.append(char)
    return "".join(output)


def _build_legend_entries(
    frame: Optional[gpd.GeoDataFrame], renderer: GraphicRenderer
) -> List[Dict[str, Any]]:
    """Build one legend entry per normalized unit from final WP attributes."""
    if frame is None or frame.empty:
        return []
    groups: Dict[str, Dict[str, Any]] = {}
    for _, row in frame.iterrows():
        if renderer._int(row.get("class", 1), 1) == 0:
            continue
        match_key = _geological_match_key(row)
        if not match_key:
            continue
        display_code = _geological_code(row)
        raw_label = renderer._unit_label(row) or display_code
        label = _annotation_to_unicode(raw_label)
        if not label:
            continue
        group = groups.setdefault(
            match_key,
            {
                "match_key": match_key,
                "code": display_code,
                "label": label,
                "feature_count": 0,
                "fill_colors": [],
                "source_sheets": set(),
                "source_layers": set(),
                "display_codes": set(),
                "first_row": row,
            },
        )
        group["feature_count"] += 1
        color_value = _audit_scalar(row.get("fill_color"))
        if color_value not in group["fill_colors"]:
            group["fill_colors"].append(color_value)
        group["display_codes"].add(display_code)
        if row.get("source_sheet") is not None:
            group["source_sheets"].add(str(row.get("source_sheet")))
        if row.get("source_layer") is not None:
            group["source_layers"].add(str(row.get("source_layer")))

    color_report: Dict[str, Any] = {"unknown_colors": {}, "overridden_colors": {}}
    entries: List[Dict[str, Any]] = []
    for match_key, group in groups.items():
        row = group.pop("first_row")
        unit_code = renderer._unit_code(row)
        rgb = renderer.unit_color_overrides.get(unit_code)
        if rgb is None:
            rgb = renderer._color(row.get("fill_color"), color_report, role="fill")
        if rgb is None:
            continue
        entries.append(
            {
                "match_key": match_key,
                "code": group["code"],
                "label": group["label"],
                "label_format": "unicode_scripts",
                "display_codes": sorted(group["display_codes"]),
                "feature_count": group["feature_count"],
                "fill_colors": group["fill_colors"],
                "consistent_fill_color": len(group["fill_colors"]) == 1,
                "source_sheets": sorted(group["source_sheets"]),
                "source_layers": sorted(group["source_layers"]),
                "rgb": [float(value) for value in rgb],
                "rgb255": [int(round(float(value) * 255.0)) for value in rgb],
                "swatch": "fill_only",
            }
        )
    return entries


def _compact_strict_scale_layout(
    result: Any,
    legend_report: Dict[str, Any],
    page_width_mm: float,
    page_height_mm: float,
) -> Tuple[Tuple[float, float], List[float], Optional[Tuple[float, float]], Dict[str, Any]]:
    """Compute a compact page from final map size and measured decorations."""
    figure = result.figure
    axes = result.axes
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    axes_bbox = axes.get_window_extent()
    text_boxes = [
        text.get_window_extent(renderer=renderer)
        for text in axes.texts
        if text.get_visible() and text.get_text().strip()
    ]
    dpi = float(figure.dpi)

    def mm(pixels: float) -> float:
        return float(pixels) * 25.4 / dpi

    left_overhang = max(
        [0.0] + [float(axes_bbox.x0 - box.x0) for box in text_boxes]
    )
    right_overhang = max(
        [0.0] + [float(box.x1 - axes_bbox.x1) for box in text_boxes]
    )
    bottom_overhang = max(
        [0.0] + [float(axes_bbox.y0 - box.y0) for box in text_boxes]
    )
    top_overhang = max(
        [0.0] + [float(box.y1 - axes_bbox.y1) for box in text_boxes]
    )
    outer = 3.0
    legend_gap = 4.0
    left = max(outer, mm(left_overhang) + outer)
    bottom = max(outer, mm(bottom_overhang) + outer)
    top = max(outer, mm(top_overhang) + outer)
    legend_width = 0.0
    legend_height = 0.0
    if legend_report.get("entry_count"):
        legend_width = mm(legend_report["bbox_px"][2])
        legend_height = mm(legend_report["bbox_px"][3])
        # Coordinate labels and the legend occupy separate, additive bands.
        # Taking max() here would place a right-edge label through the legend.
        right = mm(right_overhang) + legend_gap + legend_width + outer
    else:
        right = max(outer, mm(right_overhang) + outer)

    figure_width_mm = page_width_mm + left + right
    figure_height_mm = page_height_mm + bottom + top
    required_legend_height = legend_height + 2.0 * outer
    if required_legend_height > figure_height_mm:
        extra = (required_legend_height - figure_height_mm) / 2.0
        bottom += extra
        top += extra
        figure_height_mm = required_legend_height

    axes_rect = [
        left / figure_width_mm,
        bottom / figure_height_mm,
        page_width_mm / figure_width_mm,
        page_height_mm / figure_height_mm,
    ]
    anchor = (1.0 - outer / figure_width_mm, 0.5) if legend_width else None
    report = {
        "mode": "compact_strict_scale",
        "map_panel_size_mm": [page_width_mm, page_height_mm],
        "figure_size_mm": [figure_width_mm, figure_height_mm],
        "margins_mm": {
            "left": left,
            "right": right,
            "bottom": bottom,
            "top": top,
        },
        "outer_padding_mm": outer,
        "legend_gap_mm": legend_gap if legend_width else 0.0,
        "legend_size_mm": [legend_width, legend_height],
        "map_area_fraction": page_width_mm * page_height_mm
        / (figure_width_mm * figure_height_mm),
        "axes_rect": axes_rect,
    }
    return (
        (figure_width_mm / 25.4, figure_height_mm / 25.4),
        axes_rect,
        anchor,
        report,
    )


def _audit_final_layout(
    result: Any,
    legend_report: Dict[str, Any],
    compact_layout: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Measure final-pass text clearance rather than trusting preview margins."""
    from matplotlib.transforms import Bbox

    figure = result.figure
    axes = result.axes
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    axes_bbox = axes.get_window_extent()
    text_records = [
        (text, text.get_window_extent(renderer=renderer))
        for text in axes.texts
        if text.get_visible() and text.get_text().strip()
    ]
    canvas = figure.bbox
    clipped = [
        text.get_text()
        for text, box in text_records
        if box.x0 < canvas.x0 - 0.5
        or box.y0 < canvas.y0 - 0.5
        or box.x1 > canvas.x1 + 0.5
        or box.y1 > canvas.y1 + 0.5
    ]
    text_legend_overlap = []
    if legend_report.get("entry_count") and "bbox_px" in legend_report:
        legend_bbox = Bbox.from_bounds(*legend_report["bbox_px"])
        text_legend_overlap = [
            text.get_text()
            for text, box in text_records
            if box.overlaps(legend_bbox)
        ]

    margin_overflow = []
    if compact_layout is not None:
        dpi = float(figure.dpi)
        outer = float(compact_layout["outer_padding_mm"])
        margins = compact_layout["margins_mm"]
        right_decorations = 0.0
        if legend_report.get("entry_count"):
            right_decorations = (
                float(compact_layout["legend_gap_mm"])
                + float(compact_layout["legend_size_mm"][0])
            )
        actual = {
            "left": max(
                [0.0]
                + [float(axes_bbox.x0 - box.x0) * 25.4 / dpi for _, box in text_records]
            ),
            "right": max(
                [0.0]
                + [float(box.x1 - axes_bbox.x1) * 25.4 / dpi for _, box in text_records]
            ),
            "bottom": max(
                [0.0]
                + [float(axes_bbox.y0 - box.y0) * 25.4 / dpi for _, box in text_records]
            ),
            "top": max(
                [0.0]
                + [float(box.y1 - axes_bbox.y1) * 25.4 / dpi for _, box in text_records]
            ),
        }
        allowed = {
            "left": max(0.0, float(margins["left"]) - outer),
            "right": max(0.0, float(margins["right"]) - outer - right_decorations),
            "bottom": max(0.0, float(margins["bottom"]) - outer),
            "top": max(0.0, float(margins["top"]) - outer),
        }
        for direction in ("left", "right", "bottom", "top"):
            if actual[direction] > allowed[direction] + 0.05:
                margin_overflow.append(
                    {
                        "direction": direction,
                        "actual_mm": actual[direction],
                        "allowed_mm": allowed[direction],
                    }
                )

    map_legend_overlap = bool(legend_report.get("map_overlap", False))
    legend_clipped = bool(legend_report.get("clipped", False))
    passed = not (
        clipped
        or text_legend_overlap
        or margin_overflow
        or map_legend_overlap
        or legend_clipped
    )
    return {
        "checked_text_artists": len(text_records),
        "figure_clipped_text": clipped,
        "text_legend_overlap": text_legend_overlap,
        "margin_overflow": margin_overflow,
        "map_legend_overlap": map_legend_overlap,
        "legend_clipped": legend_clipped,
        "passed": passed,
    }


def render_aoi_map(
    extracted: Dict[str, gpd.GeoDataFrame],
    output_dir: Any,
    *,
    scale: float = 250000,
    slib_dir: Any = None,
    target_crs: Any = None,
    formats: Sequence[str] = ("png", "svg", "geopdf"),
    dpi: int = 160,
    figsize: Tuple[float, float] = (12.0, 10.0),
    polygon_label_max_offset_pt: float = 48.0,
    polygon_label_fontsize: float = 5.0,
    attitude_dip_fontsize: float = 3.5,
    max_page_m: float = 2.0,
    legend: bool = True,
    legend_title: str = "地质单元",
    legend_fontsize: float = 7.2,
    legend_columns: Optional[int] = None,
    border: bool = True,
    border_width: float = 0.8,
    graticule: bool = True,
    graticule_fontsize: float = 6.0,
) -> Dict[str, Any]:
    """Render extracted AOI layers and write a QA report."""
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("scale must be positive and finite")
    if not math.isfinite(max_page_m) or max_page_m <= 0:
        raise ValueError("max_page_m must be positive and finite")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    layers = [
        extracted[kind] for kind in ("wp", "wl", "wt") if kind in extracted and len(extracted[kind])
    ]
    if not layers:
        raise ValueError("no extracted features to render")

    bounds4326 = [
        min(float(frame.to_crs("EPSG:4326").total_bounds[0]) for frame in layers),
        min(float(frame.to_crs("EPSG:4326").total_bounds[1]) for frame in layers),
        max(float(frame.to_crs("EPSG:4326").total_bounds[2]) for frame in layers),
        max(float(frame.to_crs("EPSG:4326").total_bounds[3]) for frame in layers),
    ]
    requested_crs = target_crs
    if requested_crs is None and bounds4326[2] - bounds4326[0] > 9.0:
        requested_crs = _albers_crs(bounds4326, layers[0].crs)

    prepared, resolved_crs, projection_report = prepare_render_layers(
        layers,
        target_crs=requested_crs,
        zone_width=6,
    )
    if resolved_crs is None or not resolved_crs.is_projected:
        raise ValueError("AOI rendering requires a projected target CRS; do not use degrees")
    resolved_crs = pyproj.CRS.from_user_input(resolved_crs)
    axis = resolved_crs.axis_info[0] if resolved_crs.axis_info else None
    metres_per_unit = getattr(axis, "unit_conversion_factor", None) if axis else None
    if (
        metres_per_unit is None
        or not math.isfinite(metres_per_unit)
        or metres_per_unit <= 0
    ):
        raise ValueError("AOI rendering requires a projected CRS with a metric axis conversion")

    libraries = GraphicLibraries.from_directory(slib_dir or slib_path())
    renderer = GraphicRenderer(
        libraries,
        scale=scale,
        fixed_line_widths=True,
        # Verified against the J43C001003 reference JPG: hydrology colour 503
        # must be cyan (Pcolor 503 / Colorlib 2), not Colorlib 503 yellow.
        line_color_overrides={503: (0.0, 1.0, 1.0)},
        # MapGIS numeric RGB for 1239 is (242,242,242), while its verified
        # reference/display swatch is orange (242,77,38). Keep the parser's
        # numeric result intact and override only this display workflow.
        color_overrides={1239: (242.0 / 255.0, 77.0 / 255.0, 38.0 / 255.0)},
        vector_patterns=True,
        native_text_layout=True,
        polygon_labels=True,
        polygon_label_fontsize=polygon_label_fontsize,
        # Fixed paper/font sizes: no historical 0.7 multiplier and no
        # region- or scale-dependent text scaling.
        polygon_label_scale=1.0,
        text_scale=1.0,
        attitude_text_scale=1.0,
        attitude_dip_fontsize=attitude_dip_fontsize,
        polygon_label_avoid_collisions=True,
        polygon_label_randomize=True,
        polygon_label_seed=42,
        polygon_label_buffer_pt=2.0,
        polygon_label_max_offset_pt=polygon_label_max_offset_pt,
        text_font_family=[
            "Microsoft YaHei",
            "SimSun",
            "Noto Sans CJK JP",
            "Droid Sans Fallback",
            "DejaVu Sans",
        ],
        font_zh_map={1: "AR PL UMing CN", 4: "Droid Sans Fallback"},
        font_en_map={0: "DejaVu Sans"},
        exclude_text_categories=(
            "代号",
            "产状",
            "地质注释",
            "产状注释",
            "辅助点",
        ),
        # Remove only the literal generic placeholder. Numeric annotations in
        # the same 断层性质 category can be real fault-dip values.
        exclude_text_values=("断层性质",),
        attitude_dip_labels=True,
        attitude_dip_label_direction="symbol",
        attitude_dip_tick_mm=2.0,
        attitude_dip_label_buffer_pt=0.5,
        attitude_symbol_scale=1.0,
    )

    def render_with_decorations(
        size: Tuple[float, float],
        axes_rect: Optional[Sequence[float]] = None,
        legend_anchor: Optional[Tuple[float, float]] = None,
    ):
        rendered = renderer.render(
            prepared, None, figsize=size, dpi=dpi, axes_rect=axes_rect
        )
        entries = _build_legend_entries(extracted.get("wp"), renderer) if legend else []
        legend_result = (
            add_map_legend(
                rendered.figure,
                entries,
                title=legend_title,
                fontsize=legend_fontsize,
                columns=legend_columns,
                font_family=renderer.text_font_family,
                adjust_layout=axes_rect is None,
                anchor=legend_anchor,
            )
            if legend
            else {"enabled": False, "entry_count": 0, "entries": []}
        )
        frame_result = add_map_frame(
            rendered.axes,
            resolved_crs,
            border=border,
            graticule=graticule,
            border_width=border_width,
            fontsize=graticule_fontsize,
            font_family=renderer.text_font_family,
        )
        return rendered, legend_result, frame_result

    result, legend_report, frame_report = render_with_decorations(figsize)
    layout_passes = 1
    compact_layout = None
    minx, miny, maxx, maxy = result.bounds
    page_width_mm = abs(maxx - minx) * metres_per_unit / scale * 1000.0
    page_height_mm = abs(maxy - miny) * metres_per_unit / scale * 1000.0
    geopdf_skipped = None
    geopdf_info = None
    geopdf_requested = "geopdf" in formats
    if geopdf_requested and (
        page_width_mm > max_page_m * 1000.0 or page_height_mm > max_page_m * 1000.0
    ):
        geopdf_skipped = (
            f"page would be {page_width_mm:.1f}×{page_height_mm:.1f} mm; "
            "use a smaller AOI, a larger scale denominator, or tiled output"
        )

    if geopdf_requested and geopdf_skipped is None:
        # Collision avoidance must run at the final physical size. Derive a
        # compact page from the measured labels/legend, then rerender all
        # artwork into an explicit map rectangle at that size.
        (
            final_size,
            final_axes_rect,
            final_legend_anchor,
            compact_layout,
        ) = _compact_strict_scale_layout(
            result, legend_report, page_width_mm, page_height_mm
        )
        composed_width_mm, composed_height_mm = compact_layout["figure_size_mm"]
        if (
            composed_width_mm > max_page_m * 1000.0
            or composed_height_mm > max_page_m * 1000.0
        ):
            geopdf_skipped = (
                f"composed page would be {composed_width_mm:.1f}×{composed_height_mm:.1f} mm "
                f"after labels/legend; limit is {max_page_m:.3f} m per side; "
                "use a smaller AOI, a larger scale denominator, fewer legend columns, "
                "or tiled output"
            )
        previous_figure = result.figure
        result, legend_report, frame_report = render_with_decorations(
            final_size, final_axes_rect, final_legend_anchor
        )
        previous_figure.clear()
        layout_passes += 1
    else:
        # PNG/SVG-only and skipped-GeoPDF paths also need a final-layout pass:
        # the first legend insertion can shrink the equal-aspect map Axes after
        # labels have already competed for space.
        final_axes_rect = list(result.axes.get_position().bounds)
        previous_figure = result.figure
        result, legend_report, frame_report = render_with_decorations(
            figsize, final_axes_rect, None
        )
        previous_figure.clear()
        layout_passes += 1

    final_layout_audit = _audit_final_layout(result, legend_report, compact_layout)
    outputs: Dict[str, str] = {}
    png_path = output / "aoi_map.png"
    if "png" in formats:
        result.figure.savefig(png_path, format="png", dpi=dpi)
        result.output = png_path
        outputs["png"] = str(png_path)

    if "svg" in formats:
        import matplotlib as mpl

        svg_path = output / "aoi_map.svg"
        with mpl.rc_context({"svg.fonttype": "none"}):
            result.figure.savefig(svg_path, format="svg")
        outputs["svg"] = str(svg_path)

    if geopdf_requested and geopdf_skipped is None:
        from pymapgis.geopdf import write_vector_geopdf

        pdf_path = output / "aoi_map_geopdf.pdf"
        import matplotlib as mpl

        with mpl.rc_context({"pdf.fonttype": 42}):
            geopdf_info = write_vector_geopdf(
                pdf_path,
                result.figure,
                result.axes,
                resolved_crs,
                scale_denominator=scale,
                title="AOI geological map",
            )
        outputs["geopdf"] = str(pdf_path)

    collision_audit = renderer.inspect_text_collisions(result.axes)
    report = {
        "scale_denominator": float(scale),
        "metres_per_unit": float(metres_per_unit),
        "dpi": int(dpi),
        "outputs": outputs,
        "geopdf_skipped": geopdf_skipped,
        "page_size_mm_at_scale": [page_width_mm, page_height_mm],
        "geopdf_page_size_mm": (
            [geopdf_info["page_width_mm"], geopdf_info["page_height_mm"]]
            if geopdf_info is not None
            else (
                list(compact_layout["figure_size_mm"])
                if compact_layout is not None
                else None
            )
        ),
        "projection": projection_report,
        "cartography": {
            "legend": legend_report,
            "frame": frame_report,
            "size_policy": "fixed_points",
            "layout_passes": layout_passes,
            "collision_layout_at_export_size": layout_passes > 1,
            "figure_size_inches": [float(value) for value in result.figure.get_size_inches()],
            "compact_layout": compact_layout,
            "final_layout_audit": final_layout_audit,
        },
        "rendering": {
            "mode": "full_label_avoidance",
            "size_policy": "fixed_points_and_native_mm",
            "fixed_line_widths": renderer.fixed_line_widths,
            "line_color_overrides": {
                str(no): list(rgb) for no, rgb in renderer.line_color_overrides.items()
            },
            "fill_color_overrides": {
                str(no): list(rgb) for no, rgb in renderer.color_overrides.items()
            },
            "polygon_label_fontsize_pt": renderer.polygon_label_fontsize
            * renderer.polygon_label_scale,
            "attitude_dip_fontsize_pt": renderer.attitude_dip_fontsize,
            "text_scale": renderer.text_scale,
            "attitude_text_scale": renderer.attitude_text_scale,
            "excluded_text_categories": list(renderer.exclude_text_categories),
            "excluded_text_values": sorted(renderer.exclude_text_values),
            "polygon_label_buffer_pt": renderer.polygon_label_buffer_pt,
            "polygon_label_max_offset_pt": renderer.polygon_label_max_offset_pt,
            "layers": result.reports,
        },
        "text_collisions": collision_audit,
    }
    report_path = output / "aoi_render_report.json"
    outputs["report"] = str(report_path)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    try:
        import matplotlib.pyplot as plt

        plt.close(result.figure)
    except Exception:
        pass
    return report
