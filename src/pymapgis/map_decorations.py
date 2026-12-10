# SPDX-License-Identifier: Apache-2.0
"""Matplotlib cartographic decorations for projected AOI maps.

The helpers in this module add non-data artwork only. They do not alter source
geometries, geological attributes, native colours, or the map Axes extent.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pyproj
import shapely.geometry


def _available_font_families(font_family: Any) -> Optional[List[str]]:
    """Keep installed fallback families without probing missing-font warnings."""
    if font_family is None:
        return None
    candidates = [font_family] if isinstance(font_family, str) else list(font_family)
    from matplotlib.font_manager import FontProperties, findfont

    available = []
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            findfont(FontProperties(family=candidate), fallback_to_default=False)
        except ValueError:
            continue
        available.append(candidate)
    return available or None


def add_map_legend(
    figure: Any,
    entries: Sequence[Dict[str, Any]],
    *,
    title: str = "地质单元",
    fontsize: float = 7.2,
    columns: Optional[int] = None,
    max_rows: int = 24,
    font_family: Any = None,
    adjust_layout: bool = True,
    anchor: Optional[Tuple[float, float]] = None,
) -> Dict[str, Any]:
    """Add a fixed-point geological-unit legend outside the map Axes.

    ``entries`` are prepared by the atlas renderer and already contain final
    display labels and resolved RGB colours. Source-order entries are retained;
    no unsupported stratigraphic-age ordering is inferred from unit codes.
    """
    if not math.isfinite(fontsize) or fontsize <= 0:
        raise ValueError("legend fontsize must be positive and finite")
    if max_rows <= 0:
        raise ValueError("legend max_rows must be positive")
    if columns is not None and columns <= 0:
        raise ValueError("legend columns must be positive")
    report: Dict[str, Any] = {
        "enabled": True,
        "entry_count": len(entries),
        "entries": list(entries),
        "title": title,
        "fontsize_pt": float(fontsize),
        "order": "source_appearance",
        "frameon": False,
    }
    if not entries:
        report.update({"columns": 0, "rows": 0, "clipped": False, "map_overlap": False})
        return report

    from matplotlib.patches import Patch

    column_count = columns or max(1, math.ceil(len(entries) / max_rows))
    column_count = min(column_count, len(entries))
    # Reserve figure space instead of placing a legend over geological data.
    reserved = min(0.45, 0.10 + 0.14 * column_count)
    if adjust_layout:
        # Preview/default layout only. Compact strict-scale exports supply an
        # explicit Axes rectangle measured from the final decoration sizes.
        figure.subplots_adjust(right=1.0 - reserved)
    handles = [
        Patch(
            facecolor=tuple(entry["rgb"]),
            edgecolor=(0.25, 0.25, 0.25),
            linewidth=0.4,
            label=entry["label"],
        )
        for entry in entries
    ]
    legend = figure.legend(
        handles=handles,
        labels=[entry["label"] for entry in entries],
        title=title,
        loc="center right",
        bbox_to_anchor=anchor or (0.985, 0.5),
        ncol=column_count,
        frameon=False,
        fontsize=fontsize,
        title_fontsize=fontsize + 0.5,
        handlelength=1.4,
        handleheight=1.0,
        handletextpad=0.5,
        labelspacing=0.45,
        columnspacing=1.0,
        borderaxespad=0.0,
    )
    if font_family is not None:
        font_family = _available_font_families(font_family)
    if font_family is not None:
        legend.get_title().set_fontfamily(font_family)
        for text in legend.get_texts():
            text.set_fontfamily(font_family)
    figure.canvas.draw()
    bbox = legend.get_window_extent()
    if adjust_layout and figure.axes:
        # The initial reservation is only an estimate. Measure the actual
        # fixed-point legend and shrink the preview Axes further if needed.
        gap_px = 4.0 * figure.dpi / 25.4
        anchor_x = (anchor or (0.985, 0.5))[0]
        required_right = anchor_x - (bbox.width + gap_px) / figure.bbox.width
        current_right = max(axes.get_position().x1 for axes in figure.axes)
        if required_right < current_right and required_right > figure.subplotpars.left:
            for map_axes in figure.axes:
                position = map_axes.get_position()
                if required_right > position.x0:
                    map_axes.set_position(
                        [
                            position.x0,
                            position.y0,
                            required_right - position.x0,
                            position.height,
                        ]
                    )
            reserved = max(reserved, 1.0 - required_right)
            figure.canvas.draw()
            bbox = legend.get_window_extent()
    canvas = figure.bbox
    clipped = (
        bbox.x0 < canvas.x0
        or bbox.y0 < canvas.y0
        or bbox.x1 > canvas.x1
        or bbox.y1 > canvas.y1
    )
    map_overlap = any(
        bbox.overlaps(axes.get_window_extent()) for axes in figure.axes
    )
    report.update(
        {
            "columns": int(column_count),
            "rows": int(math.ceil(len(entries) / column_count)),
            "reserved_figure_fraction": float(reserved) if adjust_layout else None,
            "bbox_px": [float(value) for value in bbox.bounds],
            "clipped": bool(clipped),
            "map_overlap": bool(map_overlap),
        }
    )
    return report


def _nice_interval(span: float, max_lines: int) -> float:
    raw = max(span, 1e-9) / max_lines
    magnitude = 10.0 ** math.floor(math.log10(raw))
    for multiplier in (1.0, 2.0, 5.0, 10.0):
        interval = multiplier * magnitude
        if interval >= raw:
            return interval
    return 10.0 * magnitude


def _grid_values(minimum: float, maximum: float, interval: float) -> List[float]:
    first = math.ceil(minimum / interval) * interval
    count = int(math.floor((maximum - first) / interval))
    epsilon = interval * 1e-8
    return [
        first + index * interval
        for index in range(max(0, count + 1))
        if minimum + epsilon < first + index * interval < maximum - epsilon
    ]


def _intersection_points(geometry: Any) -> List[Any]:
    if geometry.is_empty:
        return []
    if isinstance(geometry, shapely.geometry.Point):
        return [geometry]
    if isinstance(geometry, shapely.geometry.MultiPoint):
        return list(geometry.geoms)
    if isinstance(geometry, shapely.geometry.GeometryCollection):
        points = []
        for part in geometry.geoms:
            points.extend(_intersection_points(part))
        return points
    return []


def _degree_label(value: float, interval: float, positive: str, negative: str) -> str:
    decimals = min(6, max(0, int(math.ceil(-math.log10(interval))) + 1))
    hemisphere = positive if value >= 0 else negative
    return f"{abs(value):.{decimals}f}°{hemisphere}"


def add_map_frame(
    axes: Any,
    crs: Any,
    *,
    border: bool = True,
    graticule: bool = True,
    border_width: float = 0.8,
    fontsize: float = 6.0,
    max_lines: int = 6,
    font_family: Any = None,
) -> Dict[str, Any]:
    """Add a neatline and optional geographic graticule/coordinate labels.

    Coordinates are computed in the projected CRS's own geodetic reference
    frame. Labels are placed at actual gridline/border intersections rather
    than relabelling projected axis ticks as longitude/latitude.
    """
    if not math.isfinite(border_width) or border_width <= 0:
        raise ValueError("border width must be positive and finite")
    if not math.isfinite(fontsize) or fontsize <= 0:
        raise ValueError("frame fontsize must be positive and finite")
    if max_lines <= 0:
        raise ValueError("graticule max_lines must be positive")
    report: Dict[str, Any] = {
        "border_enabled": bool(border),
        "border_width_pt": float(border_width),
        "graticule_enabled": bool(graticule),
        "fontsize_pt": float(fontsize),
        "meridians": [],
        "parallels": [],
        "coordinate_labels": [],
    }
    if border:
        from matplotlib.patches import Rectangle

        neatline = Rectangle(
            (0.0, 0.0),
            1.0,
            1.0,
            transform=axes.transAxes,
            fill=False,
            edgecolor="black",
            linewidth=border_width,
            zorder=30,
            clip_on=False,
        )
        axes.add_artist(neatline)
    if not graticule:
        return report

    font_family = _available_font_families(font_family)
    target = crs if isinstance(crs, pyproj.CRS) else pyproj.CRS.from_user_input(crs)
    geographic = target.geodetic_crs
    if geographic is None:
        report["skipped_reason"] = "projected CRS has no geodetic reference frame"
        return report
    transformer = pyproj.Transformer.from_crs(target, geographic, always_xy=True)
    to_map = pyproj.Transformer.from_crs(geographic, target, always_xy=True)
    xmin, xmax = sorted(float(value) for value in axes.get_xlim())
    ymin, ymax = sorted(float(value) for value in axes.get_ylim())
    if not all(math.isfinite(value) for value in (xmin, ymin, xmax, ymax)):
        raise ValueError("map frame requires finite Axes extents")
    if xmax <= xmin or ymax <= ymin:
        raise ValueError("map frame requires non-zero Axes extents")

    axes.figure.canvas.draw()
    axes_bbox = axes.get_window_extent()
    dpi = float(axes.figure.dpi)
    map_x_per_pt = (xmax - xmin) / float(axes_bbox.width) * dpi / 72.0
    map_y_per_pt = (ymax - ymin) / float(axes_bbox.height) * dpi / 72.0
    tick_pt = 3.0

    edge_samples = []
    for fraction in [index / 50.0 for index in range(51)]:
        x = xmin + fraction * (xmax - xmin)
        y = ymin + fraction * (ymax - ymin)
        edge_samples.extend(((x, ymin), (x, ymax), (xmin, y), (xmax, y)))
    longitudes, latitudes = transformer.transform(
        [point[0] for point in edge_samples],
        [point[1] for point in edge_samples],
    )
    geographic_points = [
        (float(lon), float(lat))
        for lon, lat in zip(longitudes, latitudes)
        if math.isfinite(lon) and math.isfinite(lat)
    ]
    if not geographic_points:
        report["skipped_reason"] = "map extent has no finite geographic coordinates"
        return report
    lon_values, lat_values = zip(*geographic_points)
    lon_min, lon_max = min(lon_values), max(lon_values)
    lat_min, lat_max = min(lat_values), max(lat_values)
    interval = _nice_interval(max(lon_max - lon_min, lat_max - lat_min), max_lines)
    report["interval_degrees"] = float(interval)
    report["geographic_crs"] = geographic.to_string()

    def projected_line(lon: Optional[float], lat: Optional[float]):
        if lon is not None:
            coordinates = [(lon, lat_min + (lat_max - lat_min) * i / 100.0) for i in range(101)]
        else:
            coordinates = [(lon_min + (lon_max - lon_min) * i / 100.0, lat) for i in range(101)]
        xs, ys = to_map.transform(
            [point[0] for point in coordinates], [point[1] for point in coordinates]
        )
        points = [
            (float(x), float(y))
            for x, y in zip(xs, ys)
            if math.isfinite(x) and math.isfinite(y)
        ]
        return points

    edges = {
        "bottom": shapely.geometry.LineString([(xmin, ymin), (xmax, ymin)]),
        "top": shapely.geometry.LineString([(xmin, ymax), (xmax, ymax)]),
        "left": shapely.geometry.LineString([(xmin, ymin), (xmin, ymax)]),
        "right": shapely.geometry.LineString([(xmax, ymin), (xmax, ymax)]),
    }
    label_offsets = {
        "bottom": (0.0, -4.0, "center", "top"),
        "top": (0.0, 4.0, "center", "bottom"),
        "left": (-4.0, 0.0, "right", "center"),
        "right": (4.0, 0.0, "left", "center"),
    }

    def draw_grid(points, value, kind):
        if len(points) < 2:
            return None
        xs, ys = zip(*points)
        axes.plot(
            xs,
            ys,
            color=(0.25, 0.25, 0.25),
            linewidth=0.3,
            linestyle=(0, (2.0, 2.0)),
            alpha=0.28,
            zorder=9,
            clip_on=True,
        )
        report[kind].append(float(value))
        return shapely.geometry.LineString(points)

    def draw_tick_and_label(edge_name, point, text):
        x, y = point.x, point.y
        if border:
            if edge_name in {"bottom", "top"}:
                direction = 1.0 if edge_name == "bottom" else -1.0
                axes.plot(
                    [x, x],
                    [y, y + direction * tick_pt * map_y_per_pt],
                    color="black",
                    linewidth=border_width * 0.7,
                    zorder=30,
                    clip_on=False,
                )
            else:
                direction = 1.0 if edge_name == "left" else -1.0
                axes.plot(
                    [x, x + direction * tick_pt * map_x_per_pt],
                    [y, y],
                    color="black",
                    linewidth=border_width * 0.7,
                    zorder=30,
                    clip_on=False,
                )
        dx, dy, horizontal, vertical = label_offsets[edge_name]
        annotation = axes.annotate(
            text,
            xy=(x, y),
            xytext=(dx, dy),
            textcoords="offset points",
            ha=horizontal,
            va=vertical,
            fontsize=fontsize,
            color="black",
            annotation_clip=False,
            zorder=31,
        )
        if font_family is not None:
            annotation.set_fontfamily(font_family)
        report["coordinate_labels"].append(
            {"text": text, "edge": edge_name, "x": float(x), "y": float(y)}
        )

    for longitude in _grid_values(lon_min, lon_max, interval):
        points = projected_line(lon=longitude, lat=None)
        line = draw_grid(points, longitude, "meridians")
        if line is None:
            continue
        for edge_name in ("bottom", "top"):
            intersections = _intersection_points(line.intersection(edges[edge_name]))
            if intersections:
                draw_tick_and_label(
                    edge_name,
                    intersections[0],
                    _degree_label(longitude, interval, "E", "W"),
                )
                break

    for latitude in _grid_values(lat_min, lat_max, interval):
        points = projected_line(lon=None, lat=latitude)
        line = draw_grid(points, latitude, "parallels")
        if line is None:
            continue
        for edge_name in ("left", "right"):
            intersections = _intersection_points(line.intersection(edges[edge_name]))
            if intersections:
                draw_tick_and_label(
                    edge_name,
                    intersections[0],
                    _degree_label(latitude, interval, "N", "S"),
                )
                break

    return report
