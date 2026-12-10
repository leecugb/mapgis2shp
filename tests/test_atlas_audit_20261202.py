"""Regressions from the 2026-12-02 quick-atlas audit."""

from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box

from pymapgis.atlas import (
    AtlasCatalog,
    SheetRecord,
    _apply_cross_layer_unit_colors,
    _audit_final_layout,
    extent_from_boundary,
    extract_aoi_layers,
    render_aoi_map,
    sheet_code_footprint,
)
from pymapgis.map_decorations import add_map_legend
from pymapgis.testing import slib_path


def _sheet(root, code, layers=("TEST.WP",)):
    vector = root / "测试" / f"{code}测试" / code / "MAPGIS" / "JWD"
    vector.mkdir(parents=True)
    for name in layers:
        (vector / name).write_bytes(b"placeholder")
    return vector


def _sheet_record(code):
    return SheetRecord(
        code=code,
        name=code,
        province="测试",
        path=code,
        vector_root=code,
        shp_root=None,
        footprint=sheet_code_footprint(code),
    )


def test_cross_layer_colour_prefers_same_layer_before_nearest_other_layer():
    sheets = [_sheet_record("J43C001002"), _sheet_record("J43C001003")]

    def frame(layer, west_colour, east_colour, west_x, east_x):
        return gpd.GeoDataFrame(
            {
                "QDUECC": ["P2q", "P2q"],
                "fill_color": [west_colour, east_colour],
                "source_sheet": ["J43C001002", "J43C001003"],
                "source_layer": [layer, layer],
            },
            geometry=[
                box(west_x, 39.1, west_x + 0.05, 39.2),
                box(east_x, 39.1, east_x + 0.05, 39.2),
            ],
            crs="EPSG:4326",
        )

    base = frame("BASE.WP", 914, 914, 74.80, 75.05)
    theme = frame("THEME.WP", 555, 555, 74.95, 75.20)
    # A unit present only in the donor base layer and target theme layer must
    # still exercise the intentional cross-layer fallback.
    fallback = gpd.GeoDataFrame(
        {
            "QDUECC": ["Other", "Other"],
            "fill_color": [321, 999],
            "source_sheet": ["J43C001002", "J43C001003"],
            "source_layer": ["BASE.WP", "THEME.WP"],
        },
        geometry=[box(74.8, 39.3, 74.9, 39.4), box(75.1, 39.3, 75.2, 39.4)],
        crs="EPSG:4326",
    )
    base = gpd.GeoDataFrame(
        pd.concat([base, fallback.iloc[[0]]], ignore_index=True), crs="EPSG:4326"
    )
    theme = gpd.GeoDataFrame(
        pd.concat([theme, fallback.iloc[[1]]], ignore_index=True), crs="EPSG:4326"
    )

    changes = _apply_cross_layer_unit_colors(
        [base, theme], sheets, preference="west", tolerance=1e-5
    )
    p2q = pd.concat([base, theme]).query("QDUECC == 'P2q'")
    assert p2q["fill_color"].tolist() == [914, 914, 555, 555]
    assert len(changes) == 1
    assert changes[0]["match_key"] == "other"
    assert changes[0]["donor_layer"] == "BASE.WP"
    assert changes[0]["layer"] == "THEME.WP"
    assert base.iloc[-1]["fill_color"] == 321
    assert theme.iloc[-1]["fill_color"] == 321


def test_mixed_datum_reference_is_shared_when_first_sheet_lacks_layer(tmp_path, monkeypatch):
    _sheet(tmp_path, "J43C001002")
    _sheet(tmp_path, "J43C001003", layers=("TEST.WP", "OTHER.WP"))
    catalog = AtlasCatalog.build(tmp_path)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            other = path.name == "OTHER.WP"
            geometry = (
                box(75.05, 39.25, 75.15, 39.35)
                if other
                else (
                    box(74.85, 39.1, 74.95, 39.2)
                    if code == "J43C001002"
                    else box(75.05, 39.1, 75.15, 39.2)
                )
            )
            self.geodataframe = gpd.GeoDataFrame(
                {"QDUECC": ["P2q"], "class": [2], "fill_color": [914]},
                geometry=[geometry],
                crs="EPSG:4326" if code == "J43C001003" else "EPSG:4214",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.8, 39.0, 75.2, 39.4),
        layers=("TEST.WP", "OTHER.WP"),
        search_buffer=0.0,
        edge_preference="none",
    )
    assert len(extracted["wp"]) == 3
    assert extracted["wp"].crs.to_epsg() == 4214
    audit = report["layers"]["OTHER.WP"]["crs_harmonization"]
    assert len(audit) == 1
    assert audit[0]["sheet"] == "J43C001003"
    assert "4214" in audit[0]["target_crs"]


def test_catalog_build_resolves_relative_root_and_search_buffer(tmp_path, monkeypatch):
    root = tmp_path / "atlas"
    _sheet(root, "J43C001002")
    monkeypatch.chdir(tmp_path)
    catalog = AtlasCatalog.build(Path("atlas"))
    assert Path(catalog.root).is_absolute()
    assert Path(catalog.sheets[0].path).is_absolute()
    output = tmp_path / "catalog.json"
    catalog.save(output)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    loaded = AtlasCatalog.load(output)
    assert Path(loaded.sheets[0].vector_root).is_dir()
    assert loaded.search_bbox((75.01, 39.1, 75.02, 39.2), buffer=0.0) == []
    assert len(loaded.search_bbox((75.01, 39.1, 75.02, 39.2), buffer=0.02)) == 1


def test_geopdf_limit_uses_composed_page_and_reports_correct_advice(tmp_path):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["Qa"], "class": [2], "fill_color": [602]},
            geometry=[box(0.0, 0.0, 1000.0, 500.0)],
            crs="EPSG:32643",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path,
        scale=1000,
        max_page_m=1.025,
        slib_dir=slib_path(),
        target_crs="EPSG:32643",
        formats=("geopdf",),
        legend=False,
        border=False,
        graticule=False,
    )
    assert report["page_size_mm_at_scale"][0] == pytest.approx(1020.0)
    assert report["geopdf_page_size_mm"][0] > 1025.0
    assert "composed page" in report["geopdf_skipped"]
    assert "larger scale denominator" in report["geopdf_skipped"]
    assert "smaller scale denominator" not in report["geopdf_skipped"]
    assert not (tmp_path / "aoi_map_geopdf.pdf").exists()

    with pytest.raises(ValueError, match="max_page_m"):
        render_aoi_map(extracted, tmp_path / "bad", max_page_m=0)


def test_boundary_buffer_happy_path():
    boundary = gpd.GeoDataFrame(geometry=[box(74.0, 39.0, 74.1, 39.1)], crs="EPSG:4326")
    bbox, mask = extent_from_boundary(boundary, buffer=0.5)
    assert bbox == pytest.approx((73.5, 38.5, 74.6, 39.6))
    assert mask.area == pytest.approx(boundary.geometry.iloc[0].buffer(0.5).area)


def test_preview_legend_uses_measured_width_without_map_overlap():
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(8.0, 5.0), dpi=100)
    FigureCanvasAgg(figure)
    axes = figure.add_axes([0.08, 0.1, 0.75, 0.8])
    axes.set_xlim(0.0, 1.0)
    axes.set_ylim(0.0, 1.0)
    entries = [
        {"label": f"Qp₃ᵖᵃˡ-long-{index}", "rgb": (0.5, 0.5, 0.5)}
        for index in range(24)
    ]
    report = add_map_legend(
        figure, entries, title="Units", columns=6, adjust_layout=True
    )
    figure.canvas.draw()
    legend_x0 = report["bbox_px"][0]
    assert report["map_overlap"] is False
    assert report["clipped"] is False
    assert axes.get_window_extent().x1 < legend_x0
    figure.clear()


def test_final_layout_audit_detects_clipping_and_legend_intrusion():
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(2.0, 2.0), dpi=100)
    FigureCanvasAgg(figure)
    axes = figure.add_axes([0.25, 0.25, 0.5, 0.5])
    axes.set_xlim(0.0, 1.0)
    axes.set_ylim(0.0, 1.0)
    axes.text(0.5, 0.5, "inside")
    result = type("Result", (), {"figure": figure, "axes": axes})()
    legend = {"entry_count": 0, "clipped": False, "map_overlap": False}
    assert _audit_final_layout(result, legend, None)["passed"] is True

    figure.canvas.draw()
    text_box = axes.texts[0].get_window_extent()
    legend = {
        "entry_count": 1,
        "bbox_px": list(text_box.bounds),
        "clipped": False,
        "map_overlap": False,
    }
    overlap = _audit_final_layout(result, legend, None)
    assert overlap["passed"] is False
    assert overlap["text_legend_overlap"] == ["inside"]

    axes.text(-1.0, 0.5, "outside")
    clipped = _audit_final_layout(result, {"entry_count": 0}, None)
    assert clipped["passed"] is False
    assert "outside" in clipped["figure_clipped_text"]
    figure.clear()
