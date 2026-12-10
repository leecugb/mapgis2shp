"""Tests for AOI atlas catalog, extraction and merge helpers."""

import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Polygon, box

from pymapgis import GraphicLibraries, GraphicRenderer
from pymapgis.atlas import (
    AtlasCatalog,
    SheetRecord,
    _geological_code,
    _geological_match_key,
    _resolve_layer_path,
    extent_from_boundary,
    extract_aoi_layers,
    render_aoi_map,
    sheet_code_footprint,
)
from pymapgis.testing import slib_path


def test_sheet_code_footprint_j43_kuerqian():
    assert sheet_code_footprint("J43C001002") == (73.5, 39.0, 75.0, 40.0)


def _sheet(root, province, code, with_vectors=True):
    sheet_dir = root / province / f"{code}测试"
    vector = sheet_dir / code / "MAPGIS" / "JWD"
    if with_vectors:
        vector.mkdir(parents=True)
        (vector / "TEST.WP").write_bytes(b"placeholder")
        (vector / "TEST.WL").write_bytes(b"placeholder")
    else:
        sheet_dir.mkdir(parents=True)
    return sheet_dir


def test_catalog_build_save_load_and_search(tmp_path):
    root = tmp_path / "atlas"
    _sheet(root, "新疆115", "J43C001002")
    _sheet(root, "新疆115", "J43C001003")
    _sheet(root, "新疆115", "J43C001004", with_vectors=False)

    catalog = AtlasCatalog.build(root)
    assert catalog.summary()["sheets"] == 3
    assert catalog.summary()["with_vectors"] == 2

    output = tmp_path / "catalog.json"
    catalog.save(output)
    loaded = AtlasCatalog.load(output)
    assert loaded.summary() == catalog.summary()

    matches = loaded.search_bbox((74.0, 39.2, 75.2, 39.8), buffer=0.0)
    assert [sheet.code for sheet in matches] == ["J43C001002", "J43C001003"]
    all_matches = loaded.search_bbox((76.6, 39.2, 76.8, 39.8), buffer=0.0, require_vectors=False)
    assert [sheet.code for sheet in all_matches] == ["J43C001004"]


def test_extract_aoi_layers_clips_merges_and_deduplicates_per_layer(tmp_path, monkeypatch):
    root = tmp_path / "atlas"
    for code in ("J43C001002", "J43C001003"):
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            assert read_graphic_params
            code = path.parents[2].name
            if path.suffix == ".WP":
                # Both sheets return the same clipped polygon; per-layer
                # deduplication should keep one copy.
                geometries = [box(74.0, 39.1, 75.2, 39.4)]
                data = {"QDUECC": ["Jtest"], "class": [2]}
            else:
                geometries = [
                    LineString([(73.8, 39.2), (74.8, 39.3)]),
                    LineString([(75.0, 39.5), (76.0, 39.6)]),
                ]
                if code == "J43C001003":
                    geometries = [LineString([(75.1, 39.5), (76.0, 39.6)])]
                data = {"linetype": [1] * len(geometries)}
            self.geodataframe = gpd.GeoDataFrame(
                data,
                geometry=geometries,
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.0, 39.0, 76.0, 40.0),
        layers=("TEST.WP", "TEST.WL"),
        search_buffer=0.0,
    )

    assert report["sheets"] == ["J43C001002", "J43C001003"]
    assert len(extracted["wp"]) == 1
    assert extracted["wp"].iloc[0]["source_sheet"] in {"J43C001002", "J43C001003"}
    assert len(extracted["wl"]) == 3
    assert set(extracted["wl"]["source_sheet"]) == {"J43C001002", "J43C001003"}
    assert report["layers"]["TEST.WP"]["merged_features"] == 1
    json.dumps(report)


def test_cross_layer_duplicates_are_not_removed(tmp_path, monkeypatch):
    for name in ("ROLE_A.WL", "ROLE_B.WL"):
        (tmp_path / name).write_bytes(b"placeholder")
    sheet = SheetRecord(
        code="J43C001002",
        name="J43C001002测试",
        province="新疆115",
        path=str(tmp_path),
        vector_root=str(tmp_path),
        shp_root=None,
        footprint=sheet_code_footprint("J43C001002"),
    )
    catalog = AtlasCatalog("unused", [sheet])

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            line = LineString([(74.0, 39.0), (74.5, 39.5)])
            self.geodataframe = gpd.GeoDataFrame(
                {"linetype": [1], "role": [Path(path).stem]},
                geometry=[line],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, _ = extract_aoi_layers(
        catalog,
        bbox=(73.9, 38.9, 74.6, 39.6),
        layers=("ROLE_A.WL", "ROLE_B.WL"),
        search_buffer=0.0,
    )
    assert len(extracted["wl"]) == 2
    assert set(extracted["wl"]["role"]) == {"ROLE_A", "ROLE_B"}


def test_boundary_extent_uses_union_and_crs(tmp_path):
    boundary = gpd.GeoDataFrame(
        geometry=[Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])],
        crs="EPSG:4326",
    )
    bbox, mask = extent_from_boundary(boundary)
    assert bbox == (0.0, 0.0, 1.0, 1.0)
    assert mask.equals(boundary.geometry.iloc[0])


@pytest.mark.parametrize("scale", [250000, 500000])
def test_aoi_font_size_is_fixed_across_scales(tmp_path, scale):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["Qa"], "class": [2], "fill_color": [602]},
            geometry=[box(74.0, 39.0, 74.2, 39.2)],
            crs="EPSG:4326",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path / str(scale),
        scale=scale,
        slib_dir=slib_path(),
        formats=(),
        dpi=60,
        figsize=(4.0, 4.0),
    )
    assert report["rendering"]["size_policy"] == "fixed_points_and_native_mm"
    assert report["rendering"]["polygon_label_fontsize_pt"] == 5.0
    assert report["rendering"]["attitude_dip_fontsize_pt"] == 3.5
    assert report["rendering"]["text_scale"] == 1.0
    assert report["rendering"]["attitude_text_scale"] == 1.0
    assert report["cartography"]["legend"]["fontsize_pt"] == 7.2
    assert report["cartography"]["frame"]["fontsize_pt"] == 6.0
    assert report["cartography"]["frame"]["border_width_pt"] == 0.8
    assert "断层性质" not in report["rendering"]["excluded_text_categories"]
    assert "断层性质" in report["rendering"]["excluded_text_values"]
    assert "辅助点" in report["rendering"]["excluded_text_categories"]
    stored = json.loads(Path(report["outputs"]["report"]).read_text(encoding="utf-8"))
    assert stored["outputs"]["report"] == report["outputs"]["report"]


def test_aoi_fixed_line_widths_across_scales():
    frame = gpd.GeoDataFrame(
        {
            "linetype": [1],
            "aux_linetype": [0],
            "aux_flag": [0],
            "color": [1],
            "width": [0.1],
            "x_coef": [1.0],
            "y_coef": [1.0],
            "aux_color": [0],
            "layer": [0],
            "transparent": [0],
        },
        geometry=[LineString([(74.0, 39.0), (74.2, 39.2)])],
        crs="EPSG:4326",
    )
    libraries = GraphicLibraries.from_directory(slib_path())
    widths = []
    for scale in (250000, 500000):
        renderer = GraphicRenderer(
            libraries,
            scale=scale,
            fixed_line_widths=True,
        )
        result = renderer.render([frame], figsize=(4.0, 4.0), dpi=60)
        widths.append([line.get_linewidth() for line in result.axes.lines])

    assert widths[0] == widths[1]
    assert widths[0] == [pytest.approx(0.1 * 72.0 / 25.4)]


def test_aoi_legend_deduplicates_units_and_matches_display_colors(tmp_path):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {
                "QDUECC": ["→P↓2→q", "p2q", "→ChSt.", "Chst"],
                "class": [2, 2, 2, 2],
                "fill_color": [914, 914, 1239, 1239],
            },
            geometry=[
                box(74.0, 39.0, 74.1, 39.1),
                box(74.1, 39.0, 74.2, 39.1),
                box(74.2, 39.0, 74.3, 39.1),
                box(74.3, 39.0, 74.4, 39.1),
            ],
            crs="EPSG:4326",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path,
        slib_dir=slib_path(),
        formats=(),
        dpi=60,
        figsize=(6.0, 4.0),
    )

    legend = report["cartography"]["legend"]
    assert legend["enabled"] is True
    assert legend["entry_count"] == 2
    assert legend["fontsize_pt"] == 7.2
    assert legend["clipped"] is False
    entries = {entry["match_key"]: entry for entry in legend["entries"]}
    assert entries["p2q"]["feature_count"] == 2
    assert entries["p2q"]["code"] == "P2q"
    assert entries["p2q"]["label"] == "P₂q"
    assert entries["p2q"]["label_format"] == "unicode_scripts"
    assert entries["p2q"]["consistent_fill_color"] is True
    assert entries["chst"]["feature_count"] == 2
    assert entries["chst"]["rgb255"] == [242, 77, 38]

    frame = report["cartography"]["frame"]
    assert frame["border_enabled"] is True
    assert frame["border_width_pt"] == 0.8
    assert frame["graticule_enabled"] is True
    assert frame["interval_degrees"] > 0
    assert frame["coordinate_labels"]
    assert frame["geographic_crs"]


def test_aoi_legend_border_and_graticule_can_be_disabled(tmp_path):
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["Qa"], "class": [2], "fill_color": [602]},
            geometry=[box(74.0, 39.0, 74.2, 39.2)],
            crs="EPSG:4326",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path,
        slib_dir=slib_path(),
        formats=(),
        dpi=60,
        figsize=(4.0, 4.0),
        legend=False,
        border=False,
        graticule=False,
    )
    assert report["cartography"]["legend"] == {
        "enabled": False,
        "entry_count": 0,
        "entries": [],
    }
    assert report["cartography"]["frame"]["border_enabled"] is False
    assert report["cartography"]["frame"]["graticule_enabled"] is False
    assert report["cartography"]["frame"]["coordinate_labels"] == []

    no_border = render_aoi_map(
        extracted,
        tmp_path / "labels-without-border",
        slib_dir=slib_path(),
        formats=(),
        dpi=60,
        figsize=(4.0, 4.0),
        legend=False,
        border=False,
        graticule=True,
    )
    assert no_border["cartography"]["frame"]["border_enabled"] is False
    assert no_border["cartography"]["frame"]["coordinate_labels"]


def test_aoi_geopdf_layout_is_recomputed_at_final_physical_size(tmp_path):
    pytest.importorskip("pymupdf")
    extracted = {
        "wp": gpd.GeoDataFrame(
            {"QDUECC": ["P2q"], "class": [2], "fill_color": [914]},
            geometry=[box(74.0, 39.0, 74.2, 39.2)],
            crs="EPSG:4326",
        )
    }
    report = render_aoi_map(
        extracted,
        tmp_path,
        slib_dir=slib_path(),
        formats=("geopdf",),
        dpi=60,
        figsize=(6.0, 4.0),
    )
    assert report["cartography"]["layout_passes"] == 2
    assert report["cartography"]["collision_layout_at_export_size"] is True
    compact = report["cartography"]["compact_layout"]
    assert compact["mode"] == "compact_strict_scale"
    assert compact["map_area_fraction"] > 0.5
    assert compact["map_panel_size_mm"] == pytest.approx(report["page_size_mm_at_scale"])
    assert compact["figure_size_mm"] == pytest.approx(report["geopdf_page_size_mm"])
    assert len(compact["axes_rect"]) == 4
    assert 0 < compact["axes_rect"][0] < 1
    assert 0 < compact["axes_rect"][1] < 1
    assert report["cartography"]["legend"]["clipped"] is False
    assert report["cartography"]["legend"]["entry_count"] == 1
    assert report["text_collisions"]["overlap_count"] == 0
    from pymapgis.geopdf import inspect_geopdf

    info = inspect_geopdf(report["outputs"]["geopdf"])
    assert info["image_xobject_count"] == 0
    assert info["text_character_count"] > 0


def test_verified_hydrology_line_color_override():
    frame = gpd.GeoDataFrame(
        {
            "linetype": [1],
            "aux_linetype": [0],
            "aux_flag": [0],
            "color": [503],
            "width": [0.1],
            "x_coef": [1.0],
            "y_coef": [1.0],
            "aux_color": [0],
            "layer": [0],
            "transparent": [0],
        },
        geometry=[LineString([(74.0, 39.0), (74.2, 39.2)])],
        crs="EPSG:4326",
    )
    renderer = GraphicRenderer(
        GraphicLibraries.from_directory(slib_path()),
        line_color_overrides={503: (0.0, 1.0, 1.0)},
    )
    result = renderer.render([frame], figsize=(4.0, 4.0), dpi=60)
    assert [line.get_color() for line in result.axes.lines] == [(0.0, 1.0, 1.0)]
    assert result.reports[0]["overridden_colors"] == {"503": 1}


def test_display_reference_color_override():
    frame = gpd.GeoDataFrame(
        {"class": [2], "fill_color": [1239]},
        geometry=[box(74.0, 39.0, 74.2, 39.2)],
        crs="EPSG:4326",
    )
    renderer = GraphicRenderer(
        GraphicLibraries.from_directory(slib_path()),
        color_overrides={1239: (242.0 / 255.0, 77.0 / 255.0, 38.0 / 255.0)},
    )
    result = renderer.render([frame], figsize=(4.0, 4.0), dpi=60)
    facecolors = []
    for collection in result.axes.collections:
        if hasattr(collection, "get_facecolor"):
            facecolors.extend(collection.get_facecolor())
    assert len(facecolors) == 1
    assert facecolors[0][:3] == pytest.approx((242.0 / 255.0, 77.0 / 255.0, 38.0 / 255.0))
    assert result.reports[0]["overridden_colors"] == {"1239": 1}


def test_edge_preference_copies_style_only_for_shared_unit(tmp_path, monkeypatch):
    root = tmp_path / "atlas"
    for code in ("J43C001002", "J43C001003"):
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            west = code == "J43C001002"
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "QDUECC": ["→Qp↓3↑pal"],
                    "class": [2],
                    "fill_color": [602 if west else 904],
                    "pattern": [0],
                    "pattern_height": [0.0],
                    "pattern_width": [0.0],
                    "pattern_color": [0],
                    "layer": [0],
                },
                geometry=[box(74.9, 39.1, 75.0, 39.2) if west else box(75.0, 39.1, 75.1, 39.2)],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    for preference, expected in (("west", 602), ("east", 904)):
        extracted, report = extract_aoi_layers(
            catalog,
            bbox=(74.9, 39.1, 75.1, 39.2),
            layers=("TEST.WP",),
            search_buffer=0.0,
            edge_preference=preference,
        )
        assert extracted["wp"]["fill_color"].tolist() == [expected, expected]
        assert len(report["edge_style_preferences"]["changes"]) == 1
        assert report["edge_style_preferences"]["changes"][0]["preference"] == preference


def test_four_sheet_northwest_preference_unifies_both_join_directions(tmp_path, monkeypatch):
    root = tmp_path / "atlas"
    colors = {
        "J43C001002": 914,
        "J43C001003": 790,
        "J43C002002": 865,
        "J43C002003": 1119,
    }
    geometries = {
        "J43C001002": box(74.9, 39.0, 75.0, 39.1),
        "J43C001003": box(75.0, 39.0, 75.1, 39.1),
        "J43C002002": box(74.9, 38.9, 75.0, 39.0),
        "J43C002003": box(75.0, 38.9, 75.1, 39.0),
    }
    for code in colors:
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            code = path.parents[2].name
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "QDUECC": ["P2q"],
                    "class": [2],
                    "fill_color": [colors[code]],
                    "pattern": [0],
                    "pattern_height": [0.0],
                    "pattern_width": [0.0],
                    "pattern_color": [0],
                    "layer": [0],
                },
                geometry=[geometries[code]],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.9, 38.9, 75.1, 39.1),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="northwest",
    )

    assert len(extracted["wp"]) == 4
    assert extracted["wp"]["fill_color"].tolist() == [914, 914, 914, 914]
    edge = report["edge_style_preferences"]
    assert edge["inconsistent_units"] == []
    assert edge["unit_color_audit"]["p2q"]["feature_count"] == 4
    assert edge["unit_color_audit"]["p2q"]["fill_colors"] == [914]
    targets = {(change["donor_sheet"], change["target_sheet"]) for change in edge["changes"]}
    assert targets == {
        ("J43C001002", "J43C001003"),
        ("J43C001002", "J43C002002"),
        ("J43C001003", "J43C002003"),
    }
    audited_targets = {
        (seam["donor_sheet"], seam["target_sheet"])
        for seam in edge["seams"]
        if seam["layer"] == "TEST.WP"
    }
    assert audited_targets == targets | {("J43C002002", "J43C002003")}
    assert edge["nonconverged_layers"] == []
    assert all(seam["status"] == "already_consistent" for seam in edge["seams"])
    json.dumps(report)


def test_landform_gb_fallback_unifies_snow_style_without_unit_code(tmp_path, monkeypatch):
    root = tmp_path / "atlas"
    for code in ("J43C001002", "J43C001003"):
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            west = path.parents[2].name == "J43C001002"
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "GB": ["73020"] if west else ["73020", "99999"],
                    "class": [2] if west else [2, 2],
                    "fill_color": [9] if west else [530, 530],
                    "pattern": [9] if west else [0, 0],
                    "pattern_height": [1.0] if west else [0.0, 0.0],
                    "pattern_width": [1.0] if west else [0.0, 0.0],
                    "pattern_color": [2] if west else [0, 0],
                    "layer": [0] if west else [0, 0],
                },
                geometry=[box(74.9, 39.1, 75.0, 39.2)]
                if west
                else [
                    box(75.0, 39.1, 75.1, 39.2),
                    box(75.0, 39.2, 75.1, 39.3),
                ],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.9, 39.1, 75.1, 39.3),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="west",
    )

    assert extracted["wp"]["fill_color"].tolist() == [9, 9, 530]
    assert extracted["wp"]["pattern"].tolist() == [9, 9, 0]
    changes = report["edge_style_preferences"]["changes"]
    assert len(changes) == 1
    assert changes[0]["code"] == "GB 73020"
    assert changes[0]["match_key"] == "test.wp:gb:73020"
    audit = report["edge_style_preferences"]["unit_color_audit"]["test.wp:gb:73020"]
    assert audit["feature_count"] == 2
    assert audit["fill_colors"] == [9]
    assert audit["consistent_fill_color"] is True


def test_edge_preference_includes_non_touching_same_unit_polygons(tmp_path, monkeypatch):
    """All P2q parts on the target sheet follow the west-side fill colour."""
    root = tmp_path / "atlas"
    for code in ("J43C001002", "J43C001003"):
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            west = path.parents[2].name == "J43C001002"
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "QDUECC": ["→P↓2→q", "p2q"],
                    "class": [9, 8],
                    "fill_color": [914, 914] if west else [790, 790],
                    "pattern": [0, 0],
                    "pattern_height": [0.0, 0.0],
                    "pattern_width": [0.0, 0.0],
                    "pattern_color": [0, 0],
                    "layer": [0, 0],
                },
                geometry=[
                    box(74.9, 39.1, 75.0, 39.2),
                    box(74.96, 39.21, 74.98, 39.23)
                    if west
                    else box(75.02, 39.21, 75.04, 39.23),
                ]
                if west
                else [
                    box(75.0, 39.1, 75.1, 39.2),
                    box(75.02, 39.21, 75.04, 39.23),
                ],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.9, 39.1, 75.1, 39.3),
        layers=("TEST.WP",),
        search_buffer=0.0,
        edge_preference="west",
    )

    east = extracted["wp"][extracted["wp"]["source_sheet"] == "J43C001003"]
    assert east["fill_color"].tolist() == [914, 914]
    changes = report["edge_style_preferences"]["changes"]
    assert len(changes) == 2
    assert {change["match_type"] for change in changes} == {"seam", "same_unit"}
    propagated = next(change for change in changes if change["match_type"] == "same_unit")
    assert propagated["code"] == "p2q"
    assert propagated["match_key"] == "p2q"
    assert propagated["target_distance_degrees"] > 1e-5
    assert "fill_color" in propagated["fields"]


def test_shared_unit_color_is_synchronized_across_overlapping_wp_layers(tmp_path, monkeypatch):
    """A later thematic WP copy must not hide the corrected base-unit colour."""
    root = tmp_path / "atlas"
    for code in ("J43C001002", "J43C001003"):
        _sheet(root, "新疆115", code)
    catalog = AtlasCatalog.build(root)
    east = next(sheet for sheet in catalog.sheets if sheet.code == "J43C001003")
    (Path(east.vector_root) / "THEME.WP").write_bytes(b"placeholder")

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            west = path.parents[2].name == "J43C001002"
            self.geodataframe = gpd.GeoDataFrame(
                {
                    "QDUECC": ["P2q"],
                    "class": [9 if west else 8],
                    "fill_color": [914 if west else 790],
                    "pattern": [0],
                    "pattern_height": [0.0],
                    "pattern_width": [0.0],
                    "pattern_color": [0],
                    "layer": [0],
                },
                geometry=[box(74.9, 39.1, 75.0, 39.2) if west else box(75.0, 39.1, 75.1, 39.2)],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(74.9, 39.1, 75.1, 39.2),
        layers=("TEST.WP", "THEME.WP"),
        search_buffer=0.0,
        edge_preference="west",
    )

    assert len(extracted["wp"]) == 3
    assert extracted["wp"]["fill_color"].tolist() == [914, 914, 914]
    cross_layer = [
        change
        for change in report["edge_style_preferences"]["changes"]
        if change["style_scope"] == "cross_layer_fill_color"
    ]
    assert len(cross_layer) == 1
    assert cross_layer[0]["layer"] == "THEME.WP"
    assert cross_layer[0]["donor_layer"] == "TEST.WP"
    assert cross_layer[0]["fields"] == ["fill_color"]
    audit = report["edge_style_preferences"]["unit_color_audit"]["p2q"]
    assert audit["feature_count"] == 3
    assert audit["fill_colors"] == [914]
    assert audit["consistent_fill_color"] is True
    assert len(audit["by_sheet_layer"]) == 3
    assert report["edge_style_preferences"]["inconsistent_units"] == []
    json.dumps(report)


def test_geological_code_ignores_case_and_trailing_period():
    assert _geological_code({"QDUECC": "→ChSt."}) == "ChSt."
    assert _geological_code({"QDUECC": "→Chst"}) == "Chst"
    assert _geological_match_key({"QDUECC": "→ChSt."}) == "chst"
    assert _geological_match_key({"QDUECC": "→Chst"}) == "chst"
    assert _geological_code({"QDUECC": "→P↓2→q"}) == "P2q"
    assert _geological_match_key({"QDUECC": "→P↓2→q"}) == "p2q"
    assert _geological_code({"QDUECC": pd.NA}) == ""
    assert _geological_match_key({"QDUECC": pd.NA}) == ""


def test_stale_layer_root_is_reported_as_missing(tmp_path):
    assert _resolve_layer_path(tmp_path / "unmounted", "LDLYAAE002.WP") is None


def test_chinese_volcanic_layer_alias(tmp_path, monkeypatch):
    alias = tmp_path / "火山岩性岩相.WP"
    alias.write_bytes(b"placeholder")
    sheet = SheetRecord(
        code="J43C001003",
        name="J43C001003新疆喀什市",
        province="新疆115",
        path=str(tmp_path),
        vector_root=str(tmp_path),
        shp_root=None,
        footprint=sheet_code_footprint("J43C001003"),
    )
    catalog = AtlasCatalog("unused", [sheet])

    class FakeReader:
        def __init__(self, path, read_graphic_params=False):
            self.geodataframe = gpd.GeoDataFrame(
                {"QDUECC": ["→D↓2→t"], "class": [2]},
                geometry=[box(75.0, 39.1, 75.1, 39.2)],
                crs="EPSG:4326",
            )

    monkeypatch.setattr("pymapgis.atlas.Reader", FakeReader)
    extracted, report = extract_aoi_layers(
        catalog,
        bbox=(75.0, 39.1, 75.1, 39.2),
        layers=("LDZOFBB002.WP",),
        search_buffer=0.0,
    )
    assert len(extracted["wp"]) == 1
    assert report["missing"] == []
    assert report["layers"]["LDZOFBB002.WP"]["source_files"] == [
        {
            "sheet": "J43C001003",
            "requested": "LDZOFBB002.WP",
            "actual": "火山岩性岩相.WP",
        }
    ]
