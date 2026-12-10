"""Regression tests for the 2026-11-26 quick-atlas audit."""

from types import SimpleNamespace

import geopandas as gpd
import pytest
from shapely.geometry import LineString, box

from pymapgis.atlas import (
    AtlasCatalog,
    _compact_strict_scale_layout,
    _seam_distances_degrees,
    extract_aoi_layers,
    render_aoi_map,
)
from pymapgis.testing import slib_path


def _sheet(root, code):
    vector = root / "测试" / f"{code}测试" / code / "MAPGIS" / "JWD"
    vector.mkdir(parents=True)
    (vector / "TEST.WP").write_bytes(b"placeholder")
    return vector


def test_horizontal_seam_across_million_row_letter(tmp_path, monkeypatch):
    for code in ("I43C001001", "J43C004001"):
        _sheet(tmp_path, code)
    catalog = AtlasCatalog.build(tmp_path)
    colors = {"I43C001001": 790, "J43C004001": 914}

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            geometry = (
                box(72.1, 35.9, 72.2, 36.0)
                if code == "I43C001001"
                else box(72.1, 36.0, 72.2, 36.1)
            )
            self.geodataframe = gpd.GeoDataFrame(
                {"QDUECC": ["P2q"], "class": [2], "fill_color": [colors[code]]},
                geometry=[geometry],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(72.1, 35.9, 72.2, 36.1),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="north",
    )
    assert extracted["wp"]["fill_color"].tolist() == [914, 914]
    assert len(report["edge_style_preferences"]["changes"]) == 1
    seam = report["edge_style_preferences"]["seams"][0]
    assert seam["orientation"] == "horizontal"
    assert seam["donor_sheet"] == "J43C004001"
    assert seam["target_sheet"] == "I43C001001"


@pytest.mark.parametrize("preference", ["east", "south"])
def test_three_sheet_reverse_direction_reaches_fixpoint(tmp_path, monkeypatch, preference):
    codes = (
        ("J43C001001", "J43C001002", "J43C001003")
        if preference == "east"
        else ("J43C001001", "J43C002001", "J43C003001")
    )
    colors = dict(zip(codes, (100, 200, 300)))
    for code in codes:
        _sheet(tmp_path, code)
    catalog = AtlasCatalog.build(tmp_path)
    geometries = (
        {
            codes[0]: box(72.0, 39.1, 73.5, 39.2),
            codes[1]: box(73.5, 39.1, 75.0, 39.2),
            codes[2]: box(75.0, 39.1, 76.5, 39.2),
        }
        if preference == "east"
        else {
            codes[0]: box(72.1, 35.0, 72.2, 36.0),
            codes[1]: box(72.1, 34.0, 72.2, 35.0),
            codes[2]: box(72.1, 33.0, 72.2, 34.0),
        }
    )

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            self.geodataframe = gpd.GeoDataFrame(
                {"QDUECC": ["P2q"], "class": [2], "fill_color": [colors[code]]},
                geometry=[geometries[code]],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(72.0, 33.0, 76.5, 39.2),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference=preference,
    )
    assert extracted["wp"]["fill_color"].tolist() == [300, 300, 300]
    assert report["edge_style_preferences"]["nonconverged_layers"] == []
    assert report["edge_style_preferences"]["inconsistent_units"] == []


def test_mixed_crs_frames_are_harmonized_before_merge(tmp_path, monkeypatch):
    for code in ("J43C001002", "J43C001003"):
        _sheet(tmp_path, code)
    catalog = AtlasCatalog.build(tmp_path)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            geometry = (
                box(74.9, 39.1, 75.0, 39.2)
                if code == "J43C001002"
                else box(75.0, 39.1, 75.1, 39.2)
            )
            frame = gpd.GeoDataFrame(
                {"QDUECC": ["P2q"], "class": [2], "fill_color": [914]},
                geometry=[geometry],
                crs="EPSG:4326",
            )
            self.geodataframe = frame if code == "J43C001002" else frame.to_crs("EPSG:3857")

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.9, 39.1, 75.1, 39.2),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="none",
        target_crs="EPSG:3857",
    )
    assert len(extracted["wp"]) == 2
    assert extracted["wp"].crs.to_epsg() == 3857
    audit = report["layers"]["TEST.WP"]["crs_harmonization"]
    assert len(audit) == 1
    assert audit[0]["sheet"] == "J43C001002"
    assert audit[0]["method"] == "geopandas.to_crs"


def test_missing_crs_names_sheet_and_layer(tmp_path, monkeypatch):
    _sheet(tmp_path, "J43C001002")
    catalog = AtlasCatalog.build(tmp_path)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            self.geodataframe = gpd.GeoDataFrame(
                {"QDUECC": ["P2q"], "class": [2], "fill_color": [914]},
                geometry=[box(74.9, 39.1, 75.0, 39.2)],
                crs=None,
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    with pytest.raises(ValueError, match="J43C001002/TEST.WP.*CRS"):
        extract_aoi_layers(
            catalog,
            bbox=(74.9, 39.1, 75.0, 39.2),
            layers=("TEST.WP",),
            search_buffer=0.0,
        )


def test_geographic_target_crs_is_rejected_before_render(tmp_path):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["Qa"], "class": [2], "fill_color": [602]},
            geometry=[box(74.0, 39.0, 74.2, 39.2)],
            crs="EPSG:4326",
        )
    }
    with pytest.raises(ValueError, match="projected target CRS"):
        render_aoi_map(
            extracted,
            tmp_path,
            slib_dir=slib_path(),
            target_crs="EPSG:4326",
            formats=(),
        )


def test_non_metric_projected_units_are_used_in_page_scale(tmp_path):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["Qa"], "class": [2], "fill_color": [602]},
            geometry=[box(0.0, 0.0, 1000.0, 500.0)],
            crs="EPSG:2263",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path,
        scale=1000,
        slib_dir=slib_path(),
        target_crs="EPSG:2263",
        formats=(),
        legend=False,
        border=False,
        graticule=False,
    )
    assert report["metres_per_unit"] == pytest.approx(0.3048006096)
    # Renderer pads both axes by 1% of the larger span: 1020 x 520 feet.
    metres_per_foot = report["metres_per_unit"]
    assert report["page_size_mm_at_scale"] == pytest.approx(
        [1020.0 * metres_per_foot, 520.0 * metres_per_foot]
    )


def test_compact_layout_adds_right_labels_and_legend_bands():
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(4.0, 4.0), dpi=100)
    FigureCanvasAgg(figure)
    axes = figure.add_axes([0.2, 0.2, 0.5, 0.5])
    axes.set_xlim(0.0, 100.0)
    axes.set_ylim(0.0, 100.0)
    axes.annotate(
        "39.50°N",
        xy=(1.0, 0.5),
        xycoords="axes fraction",
        xytext=(4.0, 0.0),
        textcoords="offset points",
        ha="left",
        fontsize=6.0,
    )
    figure.canvas.draw()
    axes_bbox = axes.get_window_extent()
    text_bbox = axes.texts[0].get_window_extent()
    overhang_mm = max(0.0, text_bbox.x1 - axes_bbox.x1) * 25.4 / 100.0
    legend = {"entry_count": 1, "bbox_px": [0.0, 0.0, 100.0, 200.0]}
    _, _, _, report = _compact_strict_scale_layout(
        SimpleNamespace(figure=figure, axes=axes), legend, 100.0, 80.0
    )
    # 100 px legend = 25.4 mm, plus 4 mm gap and 3 mm outer padding.
    assert report["margins_mm"]["right"] == pytest.approx(
        overhang_mm + 25.4 + 4.0 + 3.0
    )


def test_hidden_donor_does_not_hide_visible_target(tmp_path, monkeypatch):
    for code in ("J43C001002", "J43C001003"):
        _sheet(tmp_path, code)
    catalog = AtlasCatalog.build(tmp_path)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            west = path.parents[2].name == "J43C001002"
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "QDUECC": ["P2q"],
                    "class": [0 if west else 2],
                    "fill_color": [914 if west else 790],
                },
                geometry=[box(74.9, 39.1, 75.0, 39.2) if west else box(75.0, 39.1, 75.1, 39.2)],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, _ = extract_aoi_layers(
        catalog,
        bbox=(74.9, 39.1, 75.1, 39.2),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="west",
    )
    assert extracted["wp"]["class"].tolist() == [0, 2]
    assert extracted["wp"]["fill_color"].tolist() == [914, 914]


def test_projected_seam_audit_distances_remain_degrees():
    geographic = gpd.GeoDataFrame(
        geometry=[box(74.99, 39.0, 75.0, 39.01)], crs="EPSG:4326"
    ).to_crs("EPSG:3857")
    seam = LineString([(75.0, 39.0), (75.0, 40.0)])
    distances = _seam_distances_degrees(geographic, seam)
    assert distances.iloc[0] == pytest.approx(0.0, abs=1e-9)


