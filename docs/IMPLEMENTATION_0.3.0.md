# BlendLocation 0.3.0 implementation report

Development date: October 18, 2026. Repository: `Coasterpete/BlendLocation`. Feature branch: `codex/integrated-sites-0.3.0`.

## Baseline and scope

The initial working tree was clean at `9f8f7b7` (0.2.0 native location picker). After fetching GitHub, the feature branch was fast-forwarded to `origin/main` at `124f432`, whose source tree matched that 0.2.0 implementation. Existing native picker, OSM and USGS preview providers, Mapzen Terrarium importer, fixtures and geographic metadata were retained. Development and generated artifacts remain in the BlendLocation workspace; Blender validation uses a portable 5.2.2 runtime and disposable preferences/extension repositories, not the normal Blender profile.

## Delivered functionality

Real imagery is now applied to terrain through a generated node material and a named geographic UV layer. Online exports are independent of picker resolution and mesh density. The implementation downloads bounded image tiles, verifies their CRS/extents/dimensions, assembles a correctly oriented RGBA mosaic, retains gaps as transparency and records attribution, coverage, source catalog names and acquisition fields where available. Textures are packed by default.

DEM support pixels bracket the selected footprint; edge elevations are bilinearly interpolated so mesh dimensions match selected bounds exactly. Terrain, imagery and geographic inputs share the existing WGS84 local metric conversion. The previous coordinate-order mistake in area-limit validation is corrected. The UI diagnoses local scale variation and documents projection/source/vertical-datum limits.

Sites have ordinary collections, editable terrain meshes, a geographic reference origin, stable UUIDs and independent terrain/imagery revisions. Imagery replacement leaves terrain vertex coordinates, object identity, modifiers, independent development objects and custom object properties intact. Terrain replacement preserves object identity, transforms, material slots and independently modeled objects while replacing source geometry. Failed image/material preparation rolls back. Existing 0.2.0 collections can be selected; successful updates add schema/identity metadata.

The sidebar provides Location, Terrain, Imagery and Site sections; background acquisition, progress and cancellation; source/quality/resource controls; coverage checks; naming and visibility; local imagery; boundaries from local/geographic coordinate pairs; actual evaluated-mesh elevation/range and distance/grade inspection; square meters/acres/perimeter; and optional editable contour edges.

No additional Python dependencies, specialized path-building system, LOD subsystem, proprietary mapping source or project-specific product features are introduced. RidgePath source is untouched. The standard terrain mesh, Blender update notifications and `terrain_revision` provide downstream compatibility hooks.

## Important files

| Files | Responsibility |
| --- | --- |
| `imagery.py` | Site imagery providers, world files, bounded tile planning, cache, mosaic assembly and geographic UV coordinates |
| `acquisition.py` | Blender-independent acquisition and cancellation |
| `sites.py` | Site collections/schema, UUID/revisions, materials, packing and transactional updates |
| `operators.py`, `ui.py` | Worker/modal bridge, integrated native interface and site tools |
| `geo.py`, `terrain.py`, `providers.py`, `terrarium.py` | Metric transforms, source support, edge interpolation and validated PNG/DEM acquisition |
| `site_tools.py` | Boundary area/perimeter, distances/grade, contour intersections |
| `picker.py`, `map_math.py`, `map_imagery.py` | Preserved map selection and preview behavior |
| `tests/test_sites.py` | Offline alignment, provider, cache, interruption, local raster, acquisition and measurement regressions |
| `tests/blender_smoke.py`, `tests/blender_live.py` | Isolated Blender integration, rollback, persistence and live acceptance |
| `tools/blender.py`, `tools/live_smoke.py` | Reproducible packaging and optional live diagnostics |

## Supported sources

- Elevation: Mapzen Terrarium public AWS tiles, plus a bundled synthetic offline fixture. Regional source attribution and source vertical-datum limitations are retained.
- Site imagery: USGS NAIP Plus ImageServer (NaturalColor); verified Ohio OSIP ImageServer; north-up 8-bit RGB/RGBA PNG/world files in explicitly selected EPSG:4326 or EPSG:3857; synthetic offline orientation imagery.
- Picker backgrounds: existing OpenStreetMap standard tiles and USGS aerial previews. OSM is never used for bulk site texture downloads.

Online imagery uses one network request at a time, 1024-pixel export tiles, configurable 1–32 MP and 1–64-export limits, an 8192-pixel axis cap, bounded HTTP response sizes and up to three transient-error attempts. Completed tiles are reusable after an interrupted import. Tile files are written atomically with hashes and recoverable metadata. Effective resolution coarsens to fit the requested resource budget.

## Validation results

| Command / workflow | Exact outcome |
| --- | --- |
| Baseline `python -m unittest discover -s tests -v` | 12 tests passed, 0 failures |
| Expanded `python -m unittest discover -s tests -v` | 41 tests passed, 0 failures |
| Blender 5.2.2 manifest and ZIP validation | Source manifest valid; extension ZIP built; ZIP manifest valid |
| Temporary-profile extension installation | Install/enable succeeds; user Blender preferences are not used |
| Offline Blender imports | 1 × 1, 2 × 2, 5 × 5 and 20 × 20 km synthetic sites created with exact footprints, materials, packed images and correct north/east UV orientation |
| Offline Blender source updates | Terrain and imagery revisions verified; terrain object identity, custom properties, modifier and independent development object preserved |
| Injected failure tests | Material creation / UV replacement failures leave prior mesh/revision intact without new mesh/material/image leaks |
| Offline Blender site tools | Editable boundary creation/remeasurement, area/acres/perimeter, A/B distance/grade, cursor elevation, evaluated min/max and contours pass |
| Offline persistence and lifecycle | Save succeeds; a separate Blender process reopens all 4 sites after fixture cache deletion; packed pixels, UVs, metadata and independent objects pass; unregister/re-register cleanup passes |
| Live Ohio provider diagnostic | Real 1 km Ohio imagery and Mapzen elevation import succeeds with full image coverage |
| Live 5 km Blender acceptance | PASS in Blender **5.2.2 LTS**, build `d13f752e3b9c`; 122,499 terrain vertices, 121,800 faces; 2500 × 2500 aerial image; coverage fraction **0.99999824**; source elevation range **212.32421875–241.55494057667255 m** |
| Live update/persistence/render | Imagery replacement preserves terrain identity and independent modeled cube; a real geographic boundary and measurements succeed; packed scene saves/reopens; rendered preview contains visible imagery detail |
| Live USGS catalog/import attempts | NOT VERIFIED: repeated HTTP 504/read timeouts, including a small point-count query; bounded retries and useful error return exercised; no TLS verification is disabled |

The default Blender test suite is offline and repeatable. `python tools/blender.py test --live-provider OHIO` opts into network acquisition and a rendered real-site acceptance check. Test runtime and network timing are not guaranteed; the successful recorded live run took 68.14 seconds, including rendering. A validation-camera clipping issue was corrected and a rendered-pixel variation assertion added; the final preview was visually inspected.

## Usage and delivery

Install `dist/blendlocation-0.3.0.zip` manually, then open **N sidebar → BlendLocation**. Set a location/footprint, terrain source/sampling and imagery source/quality, then **Create Geographic Site** or picker **Import Site**. View results in Material Preview or Rendered mode. Use **Active site** and **Import / Replace Site Imagery** for independent updates. The README documents each control and supported local world-file input. See `docs/MANUAL_TESTING.md` for GUI acceptance.

Generated development artifacts:

- `dist/blendlocation-0.3.0.zip`: installable extension with source, GPL license and usage/validation documentation.
- `dist/live-validation/live-site.blend`: packed, real 5 km Ohio site, independent modeled object and preview scene.
- `dist/live-validation/site-preview.png`: headless-rendered real textured terrain.
- `dist/live-validation/blender-live-report.json`: exact live validation metrics.
- `dist/runtime/`: checksum-verified portable Blender 5.2.2 used for validation; not part of the extension ZIP or Git source.

Artifacts under `dist` are intentionally ignored by Git. The feature branch and pull request carry the implementation, tests and documentation; ZIP and live artifacts are available in the local workspace.

## Remaining limitations / manual verification

1. USGS live service availability prevented a successful live NAIP import in this pass. The implemented paths have offline regression coverage. Real imagery on terrain was validated end to end using Ohio OSIP.
2. GeoTIFF, automatic CRS discovery, rotated world files and other local raster formats/CRSs are not implemented; convert to the documented georeferenced PNG input. The normal supported online workflow needs no external GIS software.
3. The coordinate convention remains a WGS84 local linear approximation, not a survey-grade projected CRS. No vertical datum conversion or DEM accuracy improvement is claimed. Geographic tool inputs assume the original geographic frame at the Blender origin; changing terrain object transforms requires care. Site dimensions/source bounds describe the requested source footprint even after manual mesh edits.
4. Source terrain replacement intentionally replaces mesh edits/attributes; duplicate edited terrain first. User material slots are retained, but custom polygon assignments need review when topology changes. Existing boundaries/contours are retained and must be adjusted/regenerated when source terrain changes.
5. Boundary measurements assume one simple, non-self-intersecting closed edge loop. Distances are endpoint straight-line measurements, not surface-route lengths. Contours are editable segments, not merged GIS polylines.
6. Packed imagery is portable; unpacked assets rely on their recorded external paths. Cache eviction/automatic age-based disk cleanup is not included. Partial coverage is reported rather than synthesized.
7. Automated checks verify conventional meshes, raycasts, modifiers, registration and persistence. Native picker gestures, DPI/UI layout, GUI responsiveness/cancellation, lifecycle while the GUI is active and use within RidgePath require the documented manual checks. These are not represented as manual passes.
