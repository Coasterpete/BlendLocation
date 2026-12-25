# BlendLocation 0.4.0 — Terrain M1 foundation

This report records the M1 milestone. The [M2 report](TERRAIN_M2_0.4.0.md) covers the USGS and local GeoTIFF ingestion delivered later in 0.4.0.

This release implements selectable **mesh spacing**, not a promise of native
1-meter elevation data. Mapzen remains the online terrain adapter. USGS 3DEP
downloadable DEM ingestion and multi-object Blender chunk commits are **not
implemented** in M1. No unavailable provider is presented as a working option.

## Sampling and provenance

| Preset | Requested mesh spacing |
| --- | --- |
| Ultra | 1 m |
| Very High | 2 m |
| High | 5 m |
| Standard (default) | 10 m |
| Low | 25 m |
| Regional | 90 m |

The mesh uses `ceil(width / spacing) + 1` columns and the corresponding number
of rows. Intervals are equal along each axis and no larger than the requested
spacing; non-divisible dimensions result in slightly finer spacing to retain
the exact footprint. Elevations are bilinearly resampled in geographic axes.
Resampling does not add elevation detail or improve vertical accuracy.

`SourceInfo` separates known native dataset resolution from delivered tile
pixel spacing, vertical datum and synthetic provenance. Unknown native
resolution remains unknown. Saved sites record requested sampling, source
pixel spacing, native resolution (or -1 for unknown), resampling method,
synthetic status and provider notices. Existing origin, CRS, meter units and
local WGS84 approximation remain in use; no vertical-datum conversion occurs.

The six sampling enum values retain the old numeric encodings for 10, 25 and
90 meters so explicitly saved settings keep their meaning. Files without an
explicitly stored setting use the new 10-meter default. Schema 1/2 terrain
collections retain the existing upgrade and object-preserving replacement path.

## Mapzen audit and behavior

Previously the zoom loop stopped at 14, and silently lowered zoom until both
16 tiles and 512 × 512 support samples fit. Now:

- The documented 256-pixel Terrarium zoom range **0–15** is supported.
- Zoom is selected independently from the requested output lattice, using
  approximate ground pixel spacing at the site center. If zoom 15 cannot meet
  the request, the mesh keeps its requested spacing and an explicit notice
  explains that it interpolates coarser tile pixels.
- Native dataset resolution is reported as **varies / unknown**, including at
  zoom 15. Mapzen blends multiple DEM datasets; delivered pixels do not establish
  the native resolution or vertical accuracy at a site.
- Tile, support-raster and memory budgets fail explicitly without lowering zoom.
  Defaults: 64 DEM tiles (UI configurable to 256), 4 million support samples
  (adapter constructor configurable). Smaller areas or a deliberately selected
  coarser preset are the available resource fallback.
- A missing tile fails with an actionable error. There is no hidden lower-zoom,
  alternate-provider, zero-height or synthetic fallback. Transient network errors
  retain bounded retries. Users can explicitly select Mapzen when native DEM
  data is unavailable, accepting its reported limitations.
- The original disk-cache layout, validation, atomic writes and corrupt-entry
  recovery remain. Acquisition copies one decoded tile at a time into the
  bounded support grid instead of retaining every decoded tile simultaneously.

Primary references checked October 31, 2026:

- [Tilezen service documentation: tile sizes, zoom limits and AWS endpoints](https://github.com/tilezen/joerd/blob/master/docs/use-service.md)
- [Tilezen sources, ground pixel spacing and variable native datasets](https://github.com/tilezen/joerd/blob/master/docs/data-sources.md)
- [AWS Terrain Tiles registry](https://registry.opendata.aws/terrain-tiles/)

## Genuine 1-meter US elevation data: investigated, integration deferred

**USGS 3DEP project-based 1-meter DEMs** provide native 1-meter raster products
where available. **USGS Seamless 1-Meter (S1M)** is another 1-meter product;
production began in 2025 and coverage is still being added. Neither should be
assumed available for an arbitrary US footprint. A requested pixel size from a
dynamic elevation/visualization service alone does not verify native resolution.

The future adapter must query product footprints, verify complete coverage and
native resolution, read windowed GeoTIFF/COG elevations, handle nodata explicitly,
transform the actual horizontal CRS/datum, inspect vertical datum and units, and
retain per-product lineage. Project-based 1-meter products use UTM; inspect each
file's CRS instead of assuming that every 3DEP product uses that projection.
No raster/CRS dependency has been bundled without validation. The current
`DEMProvider.plan` supplies an allocation-free support-sample estimate and source
metadata before acquisition. The registry selects adapters without provider-specific
branches in acquisition. The `DEMProvider.fetch` contract requires WGS84 sampling
axes, meter elevations, explicit `SourceInfo`, cancellation and rejection of missing
coverage; future adapters can feed the same planner and chunk sampler without
region-specific code.

- [USGS products and current S1M description](https://www.usgs.gov/3d-elevation-program/about-3dep-products-services)
- [USGS S1M availability and processing](https://www.usgs.gov/3d-elevation-program/new-product-3d-elevation-program-seamless-1-meter-digital-elevation-model-s1m)
- [USGS coverage and availability viewers](https://www.usgs.gov/faqs/what-coverage-3d-elevation-program-3dep-dems)
- [USGS CRS, units and datum guidance](https://www.usgs.gov/faqs/what-projection-horizontal-datum-vertical-datum-and-resolution-a-usgs-digital-elevation-model)

Ohio's OSIP imagery endpoint is not treated as an elevation source. Ohio's 3DEP
partnership and public downloadable DEMs are candidates for the same general
raster adapter. Product metadata must establish resolution, CRS, units and datum;
imagery resolution and a rendered elevation MapServer are not evidence of raw
DEM resolution. No Ohio-specific branch was added to terrain acquisition.

- [Ohio 3DEP program](https://das.ohio.gov/technology-and-strategy/ogrip/projects/3dep)
- [Ohio public DEM downloads](https://gis1.oit.ohio.gov/ZIPARCHIVES_III/ELEVATION/3DEP/DEM/)

## Resource and chunk foundation

`TerrainPlan` estimates samples without allocating arrays. Vertex and estimated
memory budgets are validated in the operator before launching a worker, again
before provider acquisition and before resampling. The memory estimate includes
Python geometry/topology, Blender mesh and UV working arrays, support raster
interpolation and tile buffers. It is an estimate, **not an OS memory guarantee**;
existing scene geometry, undo history and imagery are additional costs. Defaults
are 1,100,000 vertices and 1024 MB. The Blender commit has a fixed 1,100,000 vertex
safety ceiling in M1, even if an external caller supplies a larger plan budget.

The old 512 × 512 restriction is removed. For example, 600 × 600 meters at
1-meter spacing imports a 601 × 601 mesh. A 5 × 5 km site at 1 meter needs
25,010,001 vertices and is rejected clearly in M1; it is not imported at a hidden
lower resolution. Large areas remain possible at explicitly chosen lower mesh
density, within source and output budgets.

`iter_terrain_chunks` prepares bounded grids (256 × 256 cells by default), with
shared border samples from one global integer lattice. Partial final chunks
retain the exact site extent. Tests verify bit-identical coordinates/elevations
and geographic UV continuity across every adjacent edge, with no missing or
overlapping cells. The source grid itself is still bounded and in memory.
This iterator is a **foundation API, not an enabled multi-object import path**.

Acquisition progress reports tile and resampling rows. Cancellation is checked
between tiles and each interpolation row; a running HTTP request may take up to
its 20-second timeout. The existing Blender mesh/UV commit remains synchronous
and cannot be interrupted once started. Multi-object imports need a transactional
modal commit, rollback of staged objects, complete site-tool/imagery support for
multiple meshes, and independent source-window streaming before safely accepting
tens of millions of vertices. Smooth normals across separate objects and later
editing would also need validation. These are remaining work, not claimed features.

Terrain and imagery replacement retain object identity, transforms, modifiers,
materials, site UUID/revisions, references and development objects. Successful
replacement releases unused old mesh datablocks to avoid accumulating large
orphan meshes; shared datablocks remain. Mesh-specific terrain edits/attributes
are still replaced, as in 0.3.0.

## Validation

Run `python -m unittest discover -s tests -v` and `python tools/blender.py test`.
The new offline suite covers all presets, source reporting, zoom selection,
maximum-zoom interpolation notice, missing-tile failure, cache recovery, tile
borders, fractional/negative elevation fixtures, chunk coverage/continuity,
geographic UVs, memory/vertex checks and cancellation. The Blender suite adds a
601 × 601 synthetic 1-meter mesh, metadata, resampled UVs, legacy-site replacement,
memory rejection and terrain UV-failure rollback, alongside the existing site,
imagery, contour, boundary, measurement and save/reopen checks.

The fixtures are explicitly synthetic. Their exact-value assertions verify
decoding and interpolation mathematics, not real-world DEM elevation accuracy.
No Blender GUI interaction, native 1-meter DEM import or survey accuracy is
claimed.

Execution results on October 31, 2026:

- Python 3.12: **59 tests passed** (41 existing tests plus 18 new Terrain M1 tests).
  The old automatic-coarsening assertion now verifies explicit resource failure;
  two existing fixture patches target the provider registry implementation.
- Blender **5.2.2 LTS**, isolated temporary profile: source manifest validation,
  ZIP build/validation, installation/enablement, headless smoke suite and a
  separate-process save/reopen check **passed**. The new high-density case used
  361,201 vertices and explicitly synthetic elevations. Legacy enum numbers,
  site upgrade, object transforms/properties, UVs and memory rejection passed.
- Live AWS Mapzen probe: a 100 × 100 m test footprint at 40°N, 80°W fetched zoom
  15 successfully and produced 10,201 mesh samples at requested 1 m spacing.
  Delivered tile pixels were approximately **3.66 m** at the site center;
  native resolution remained unknown, with an explicit interpolation notice.
  This checks live access/decoding/resampling, not independent elevation accuracy.
- No Blender GUI acceptance pass or live USGS/Ohio DEM ingestion was performed.

Local build/test artifacts: `dist/blendlocation-0.4.0.zip`,
`dist/terrain-m1-python-test.log`, `dist/terrain-m1-blender-test.log` and
`dist/terrain-m1-live-report.json`. Build artifacts are intentionally git-ignored.

## Changed files

| Files | Change |
| --- | --- |
| `terrain.py` | Presets, source metadata, allocation-free planning, budgets, resampling, shared-edge chunk foundation |
| `providers.py` | Provider registry/planning contract, zoom 15, explicit fallback notices/errors, bounded tile decoding and cancellation |
| `acquisition.py` | Shared preflight, provider-independent selection, requested-spacing resampling, throttled progress |
| `operators.py`, `ui.py` | Compatible saved enum values, 10 m default, budgets, source/mesh estimates and warnings |
| `sites.py` | Provenance persistence, mesh ceiling, release unused replaced meshes |
| `tests/test_terrain_m1.py`, `tests/test_core.py`, `tests/test_sites.py`, `tests/blender_smoke.py` | New M1 coverage and updated regression/integration checks |
| `blender_manifest.toml`, `README.md`, `docs/MANUAL_TESTING.md`, this file | 0.4.0 package version, workflow, provider research, limits and verification notes |
