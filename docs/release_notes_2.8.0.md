# mapgis2shp 2.8.0 release notes

**Release candidate date:** 2026-12-02  
**Import name:** `pymapgis`  
**Python:** 3.9 or later

## Highlights

### Native WT annotation recovery

Reader can now decode the native WT section-1 annotation text pool when `read_point_params=True` or `read_graphic_params=True` is enabled. Per-record uint16 lengths and pool offsets recover `annotation_text` without overwriting `CHFCED`. Invalid indexes raise `MapGISError` instead of returning clipped or misaligned annotations.

Real K45C002001 data verify six WT layers and the target record `CHFCAC=000268`: `CHFCED='断层性质'` remains unchanged while `annotation_text='65'` is recovered. All 1,913 `LDZOFBB099` geometries match the native SHP, with no `CHFCED` differences after empty/null normalization.

The AOI renderer uses non-empty decoded `annotation_text` for native WT display and exact placeholder comparisons, with `CHFCED` as fallback. This closes the K45-style integration gap where the attribute contains a generic category placeholder but the native pool contains the actual annotation.

### Stable annotation round-trips

When an existing attribute occupies `annotation_text`, Reader exposes the independently decoded pool as `annotation_text_pool`. Reader marks this collision-derived channel as transient so Writer preserves it for callers without repeatedly materializing it as a truncated native attribute. Consecutive Reader→Writer→Reader cycles no longer produce `annotation_text_poo` schema drift.

Writer still does not provide complete native text-pool editing/rebuilding. Unchanged source sections can be passed through, and decoded text can be retained as an attribute, but native annotation authoring remains an explicit boundary.

### AOI rendering helpers

The `pymapgis.atlas` API supports explicitly supplied atlas roots, sheet cataloguing, bbox/center-radius/boundary AOIs, clipping, layer-aware merging, multi-sheet style harmonization, fixed-paper-size rendering, legends, frames and PNG/SVG/vector GeoPDF output. Callers provide the database location directly and keep all catalogs and outputs local; the national database is not bundled.

Catalogs should be built from the caller's confirmed atlas root and saved locally. Reusing a catalog from an unrelated database can produce incorrect retrieval and must be avoided.

Multi-sheet processing includes compound join directions, fixpoint propagation, per-seam audits, same-layer-prioritized cross-layer unit-colour synchronization, one fixed extraction CRS reference and non-geological GB-class matching. Style harmonization does not alter source geometry. GeoPDF page limits apply to the final composed page, including labels and legends.

### Fault and attitude annotations

Attribute-derived dip labels now cover empty, `产状` and `断层产状` Subgraph categories while excluding lineation and auxiliary points. The AOI workflow also distinguishes literal placeholders from informative same-category text: only the exact `断层性质` placeholder is removed, preserving numeric fault annotations and Subgraph symbols.

The real four-sheet test retains 218 WP, 810 WL and 377 WT features, restores lower-right-sheet fault values 50 and 76, reports no unresolved seam propagation or inconsistent audited units, and keeps GeoPDF fully vector.

### Reader/Writer and release hardening

This release also includes stricter malformed-section handling, finite-coordinate and graphic-parameter validation, attribute encoding error wrapping, Colorlib signature checks, exact source-section passthrough decisions, source-CRS verification comparisons, and fixed-scale GeoPDF layout.

## Upgrade notes

- Existing default `Reader(path)` behavior is unchanged. Enable a WT parameter option to obtain `annotation_text`.
- Opting into derived annotation fields can change exported schemas. OGR formats with short field-name limits may truncate or normalize `annotation_text`; drop derived fields explicitly if they are not needed in that output.
- AOI extraction requires an explicit atlas root chosen by the caller. Keep catalogs and rendered outputs local and do not reuse unrelated database catalogs.
- Source geometrical mismatches at sheet joins are reported, not automatically snapped or repaired.
- `annotation_text_pool` is a Reader-transient channel; code that intentionally serializes it must first make an explicit ordinary-attribute copy.

## Verification

- Full source suite: **588 passed, 35 skipped**.
- Full-project Ruff: passed.
- Isolated wheel and sdist build: passed.
- Release-content inspection: wheel and sdist passed.
- Twine metadata validation: both artifacts passed with Metadata 2.4.
- Isolated wheel installation: version, CLI, dependencies, K45 annotation recovery and release/round-trip tests passed.

The 35 skips remain meaningful: optional original JWD/SHP, USGS native Writer references and other external integrations are not all available in the clean test environment. These results do not claim complete MapGIS native visual acceptance. The dense four-sheet map also remains outside Nature-style publication compliance because of its 3.5 pt labels and unresolved general map-interior collision findings.

## Release artifacts

Package artifacts are under `dist/release-2.8.0/`:

- `mapgis2shp-2.8.0-py3-none-any.whl`
- `mapgis2shp-2.8.0.tar.gz`

Use the accompanying `SHA256SUMS.txt` and `release-manifest.json` for integrity verification. These are local release candidates until a maintainer explicitly uploads and publishes them.
