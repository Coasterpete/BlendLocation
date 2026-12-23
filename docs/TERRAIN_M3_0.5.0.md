# BlendLocation 0.5.0 Terrain M3

Terrain M3 imports geographic sites as editable Blender meshes in a site-owned **Terrain** collection. The site keeps its UUID, origin, footprint, terrain and imagery revisions, and the existing References, Boundaries, and Development collections.

## Sampling and resource bounds

- The sample lattice divides the requested dimensions into equal intervals no larger than the requested spacing. Its first and last samples land on the footprint. Adjacent chunks use the same lattice indices for shared vertices and generate faces only for their own cells.
- Shared vertices start with identical coordinates, elevations, and geographic UVs. Quad winding is upward and Blender evaluates the triangles in the usual way. A one-sample halo gives both sides the same slope for custom seam normals. Blender encodes those normals in each corner's local basis, which can produce small angular differences in the stored normals.
- Start with **256 × 256 cells**. Use **128 × 128** to reduce individual main-thread stages and **512 × 512** to reduce object count where longer mesh calls are acceptable. A footprint that fits the selected chunk size uses one object.
- The default budget is **5,000,000 stored vertices including seam duplicates** and **1,536 MB** estimated terrain memory. The hard limits are **6,000,000 stored vertices**, **512 chunks**, and **263,169 vertices per chunk**. The estimate includes new terrain, chunk preparation, and provider workspace. Existing objects, archived terrain, undo, imagery, and evaluated modifier output add to actual process memory.
- Prepared positions, loop UVs, and seam normals spool through the OS temporary directory. The worker checks free space, and Blender removes each file after reading it. The job cleans up the rest on completion, cancellation, or failure, including a result that arrives after the scene closes. Requests over a budget fail with the requested sampling preserved.

## Elevation windows

`DEMProvider.iter_windows(plan, progress, stop)` yields a core chunk and the elevations for `plan.halo(chunk)` in row-major order. Providers select sources for the entire site before sampling. The legacy `fetch(area, ...)` remains available for bounded whole-grid callers. Blender imports use the streaming interface in background and synchronous modes.

| Provider | Window behavior |
| --- | --- |
| Mapzen Terrarium | Uses one zoom and native pixel lattice for the footprint. Reuses up to four decoded tiles and honors the full-site tile and support limits. |
| USGS project DEM, S1M, and 1/3 arc-second | Discovers and opens a deterministic product set once. Reads native mosaics with interpolation padding through the existing range-byte cache and shared network budget. Checks delivered spacing for nominal 1 m products. S1M lineage remains unverified. |
| Local GeoTIFF | Opens up to 32 rasters once and uses the same windows, CRS, units, datum, and NoData validation as USGS. |
| Offline fixture | Keeps the small synthetic source in memory and interpolates lattice windows on demand. Works without optional raster dependencies. |

GeoTIFF checks a maximum of **4,000,000 support pixels per window** and **64,000,000 visits per site**, including repeated support pixels. When a fine raster needs a window beyond its workspace budget, source I/O subdivides on the same sampling lattice. NoData between output samples is an error, as are incomplete kernels or incompatible datums. Compatible rasters share interpolation kernels, and valid older pixels can fill overlapping gaps in established product order. Remote cache blocks retain checksum, range, and version validation. Missing coverage, incompatible seams, and network failures preserve the selected source and spacing and return an error.

### Joining native tiles

Each raster retains its original transform in site metadata. The first product in an aligned group anchors sampling. The reader solves for relative origins in the native basis, checks the proposed integer displacement in both axes, and reuses that validated offset for every window. It bounds binary64 rounding in the origins, coefficients and projected displacement, including drift to the far tile edges. A shared fractional origin is valid. Different CRSs stay separate and incompatible vertical datums fail.

The [USGS 1 m product specification](https://pubs.usgs.gov/publication/tm11B7) defines 10 km blocks with a six-cell collar. Some project files encode slightly different origins for adjacent blocks. Their discrepancies exceed binary64 arithmetic noise. Only north-up, meter-based 10,012 × 10,012 PROJECT grids with 1 m cells and origins on that block layout qualify for a source precision allowance. Both origins and the relative displacement must agree with the layout within 0.1 mm per axis. This independent bound uses one [projected XY resolution unit](https://pro.arcgis.com/en/pro-app/3.3/tool-reference/environment-settings/xy-resolution.htm) as a conservative limit. It is a reader policy, not a claim about the software that produced a tile. No grid can lose more than that fraction of a 1 m cell to numerical uncertainty. Same-CRS project tiles that disagree fail before sampling.

Matching cells enter the native mosaic unchanged with no intermediate resampling. Normal bilinear sampling onto the requested mesh and full native NoData checks still apply. Consecutive missing cache blocks within a single raster read can share one validated HTTP range. Each block retains its checksum and version key. Response bytes and all three possible attempts count against the existing budgets.

## Scene publication and editing

The worker acquires the source and prepares numeric buffers without calling Blender. The main-thread timer commits at most one chunk per step using bulk writes for positions, regular-grid edges and corners, polygons, and UVs. Edit detection reads Blender's stored mesh attributes and encoded normals directly. Pre-hardening mesh fingerprints are still recognized. The synchronous `bpy.ops.blendlocation.import_terrain('EXEC_DEFAULT', mode=...)` follows the same path.

Acquisition and commit show separate progress. A new site stays in an unlinked collection until publication. Replacements stage meshes while the existing objects and revisions remain live. Final publication exchanges pointers, changes membership, and updates revisions together. An error during preparation or publication rolls back staged data. Press **Esc** or **Cancel Import** before publication. An in-flight HTTP request can take its timeout to return. Mesh allocation, edge and normal calculation, image loading and packing, imagery mesh copying, final publication, dependency graph evaluation, and undo can each block until the call returns.

Terrain replacement preserves object identities, transforms, modifiers, and material slots where the geographic chunk footprint matches. Edited meshes, including changes to topology, shape keys, weights, custom attributes, and polygon materials, are retained in a hidden **Previous terrain** collection. An unsigned legacy mesh is archived conservatively. If the layout changes, displaced objects move to that archive with their meshes and modifiers. New footprints get new objects and inherit standard site imagery. Reapply object-specific modifiers or materials to new objects where appropriate. Review hidden archives when managing file size.

Imagery replacement keeps terrain object identities, modifiers, coordinates, custom UV layers, and the terrain revision. It updates the generated geographic UV layer and imagery slots. The two vertices at a shared boundary remain independent in Edit Mode. Edit both copies or apply the same modifier operation to each chunk to maintain the seam.

## Downstream access

From the enabled extension's `sites` and `terrain_access` modules:

~~~python
site = sites.active_site(bpy.context)
area = sites.area_for_site(site)
objects = sites.terrain_objects(site)
revision = site.get("terrain_revision", 1)
surface = terrain_access.SiteSurface(bpy.context, site)
east, north, elevation = surface.sample(0.0, 0.0)
minimum, maximum = surface.elevation_range()
~~~

`area` supplies the WGS84 origin, dimensions, and bounds. World X is east, Y north, and Z is elevation in source meters. The horizontal coordinate system is a local metric approximation. The site stores the source vertical datum. `terrain_objects` returns active meshes in lattice order and accepts single-mesh legacy sites. Obtain evaluated objects from Blender's dependency graph or iterate `surface.triangles()` for evaluated world geometry by chunk. Recreate the surface after scene and modifier edits or a revision change.

Elevation queries use the highest evaluated vertical hit, with a millimeter-scale border fallback. Boundaries, point distances, and endpoint grade use the same query. Contours skip chunks outside the requested levels, filter triangles using numeric height buffers, and weld coincident endpoints. Contours retain their source revision and are capped at 200 elevation levels and 200,000 unique segments. NumPy accelerates triangle filtering when available in Blender. The standard-library fallback uses the same intersection algorithm. Each contour request gets a fresh evaluated scene snapshot. It retains no geometry or contour cache across edits, modifier changes, or revisions. A separate spatial index offered little leverage for a whole-site contour request once the chunk elevation ranges filter the work.

Geometry Nodes can use **Collection Info** on **Terrain**, followed by **Realize Instances** for direct mesh geometry. Realize node-generated surfaces for the site query. Headless integration exercises this setup through a layout-changing replacement.

The local RidgePath drawing contract accepts a single terrain object and builds an evaluated BVH. A single BlendLocation mesh fits directly. For a chunked site, use a separate Blender mesh object in Development and a Geometry Nodes modifier that realizes the Terrain collection. Point RidgePath at that object. It follows the active collection through terrain replacement. A RidgePath test across a seam remains part of foreground acceptance.

## Performance qualification

Single Windows x64 background runs on Blender 5.3.0. Each used a tiled, synthetic GeoTIFF whose cell spacing matched the requested mesh spacing and a small packed synthetic image. Creation and replacement include acquisition, temporary-file I/O, and Blender commits. Peak process working set covers the full run, including replacement, evaluated queries, contours, save, and reopen. The longest step is timed inside the transaction and excludes timer delays and later viewport drawing.

| Footprint and mesh spacing | Objects | Stored vertices | Create / replace | Longest create / replace step | Peak working set | Spool |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 250 m square at 1 m | 1 | 63,001 | 0.29 / 0.23 s | 82 / 127 ms | 340 MB | 2.8 MB |
| 500 m square at 1 m | 4 | 252,004 | 1.01 / 0.87 s | 109 / 163 ms | 556 MB | 11.0 MB |
| 1 km square at 1 m | 16 | 1,008,016 | 2.04 / 2.52 s | 220 / 169 ms | 1,031 MB | 44.2 MB |
| 2 km square at 1 m | 64 | 4,032,064 | 5.81 / 8.51 s | 67 / 170 ms | 2,625 MB | 177.1 MB |
| 5 km square at 5 m | 16 | 1,008,016 | 2.61 / 3.24 s | 108 / 170 ms | 1,019 MB | 44.2 MB |

The historical 0.4.0 1 km fixture measured **8.81 s** creation, **8.65 s** replacement, and **1,346 MB** peak working set for 1,002,001 unique vertices. The M3 1 km run used about **569 MB** peak through creation and **1,031 MB** over the full run. Acquisition peaked at **296 MB** after a **247 MB** starting high-water mark. The provider workspace estimate was **20.1 MB**. The process measurement includes allocations beyond the terrain buffers.

For the 1 km creation, planning took **0.10 ms**, raster headers **37 ms**, source window planning **2.5 ms**, raster reads and decode **9 ms**, CRS conversion **137 ms**, interpolation **51 ms**, and native NoData validation **8 ms**. Geometry buffer preparation took **212 ms**, worker UV preparation **61 ms**, worker seam normal preparation **19 ms**, and spool writes **26 ms**. The Blender mesh API took **483 ms**, UV assignment **6 ms**, and normal assignment **141 ms** in total. The input is validated and written as chunks, with no site-wide second resample. These stage timings exclude some orchestration and signature work and do not sum to the end-to-end time.

The preliminary 1 km chunk-size comparison preceded the row-buffer optimization. It measured **128 cells** at 64 objects, **57 ms** maximum step and **510 MB** creation peak. **256 cells** used 16 objects, **106 ms** and **570 MB**. **512 cells** used four objects, **459 ms** and **682 MB**. The 256-cell default balances object and timer count against the measured duration and memory per step. The 128-cell option favors shorter steps. Individual calls and OS scheduling still vary, as the final qualification shows.

At 1 km, the first evaluated query took **2.7 ms**, 100 cached queries took **0.45 ms**, contour intersections took **2.25 s**, and save/reopen took **0.04 / 0.16 s**. At 2 km they took **5.3 ms**, **1.33 ms**, **15.81 s**, and **0.27 / 1.06 s** respectively. The 2 km run peaked at **1.22 GB** through creation and **2.62 GB** over the full run. Existing terrain plus staged replacements and evaluated geometry make the full-run peak higher than the new-terrain planning estimate.

The 1 km cancellation sample observed an already-set stop event after one staged mesh and rolled back in **6.1 ms**. This measures headless processing and cleanup. Foreground event delivery and an in-flight request have separate costs. The 5 × 5 km case at 2 m exceeds the hard stored-vertex ceiling even before testing, so the largest measured vertex count is the **2 × 2 km at 1 m** run. The largest tested footprint is **5 × 5 km at 5 m**.

Raw runs and a reproducer are in `dist/terrain-m3` (ignored) and [tools/profile_terrain_m3.py](../tools/profile_terrain_m3.py). The historical comparison is from the [0.4.0 release record](RELEASE_VALIDATION_0.4.0.md).

## Performance hardening

The same Windows Blender 5.3.0 fixture, 1 m spacing, 256-cell chunks, imagery, and profiler were used for the hardening runs. Contour intersection timings include evaluated mesh extraction and raw intersections. The separate operator timings also include welding and publishing the contour object. The full-run working-set high-water mark covers the same workload as the original M3 benchmark.

| Metric | Original M3 | Hardened |
| --- | ---: | ---: |
| 1 km create / replace | 2.04 / 2.52 s | 2.09 / 1.66 s |
| 1 km peak working set | 1,031 MB | 943 MB |
| 1 km contour intersections | 2.25 s | 0.32 s |
| 1 km longest create / replace step | 220 / 169 ms | 81 / 50 ms |
| 2 km create / replace | 5.81 / 8.51 s | 4.76 / 7.04 s |
| 2 km peak working set | 2,625 MB | 2,325 MB |
| 2 km contour intersections | 15.81 s | 1.24 s |
| 2 km longest create / replace step | 67 / 170 ms | 113 / 171 ms |

The 2 km contour run produced the same **24,056 intersections**. The complete operator after reopen took **1.27 s**. The new 1 km creation and 2 km reopen samples were slower. The 2 km reopen rose from **1.06 to 1.31 s**. The longest 2 km creation step also rose, despite the lower total creation time.

The median 1 km creation / replacement steps were **35 / 46 ms**. The median 2 km steps were **36 / 48 ms**. Two of the 18 steps exceeded 50 ms in each 1 km run. In the 2 km runs, six creation and eight replacement steps out of 66 exceeded 50 ms. The worst 1 km creation step was imagery initialization. These are headless timings. Viewport updates, undo, GPU upload, and event delivery have separate costs.

| 1 km creation stage | Total | Slowest call |
| --- | ---: | ---: |
| Mesh allocation, topology writes, and update | 204 ms | 20.3 ms |
| UV assignment | 6.2 ms | 0.45 ms |
| Seam normal assignment | 165 ms | 18.6 ms |
| Object creation and linking | 0.55 ms | 0.04 ms |
| Publication | 0.58 ms | 0.58 ms |

UV preparation also took **109 ms** in the acquisition worker. In an instrumented replay before the changes, the 1 km mesh fingerprint alone took **522 ms** across creation and **544 ms** across replacement edit checks. The hardened versions took **171 ms** and **196 ms**. An intermediate trial that assigned edges and read normals through individual RNA properties was slower. Using Blender's contiguous storage attributes avoided that cost.

Maximum spool usage stayed at **44.2 MB** for 1 km and **177.1 MB** for 2 km. It now decreases during commit as files are read. Replacement archives are retained for edited chunks and displaced footprints. The 1 km sampled cancellation and teardown took **9 ms** after the stop event was set, versus 6.1 ms in the original sample. Cancellation, simulated failures, and late worker delivery are covered by tests. Raw hardening results are under `dist/terrain-m3/hardening`.

## Headless acceptance scope and remaining work

Offline regression covers bounded windows and raster gaps, exact shared coordinates, elevations and UVs, normals after Blender's custom-normal encoding, archive behavior, cancellation after staging, and injected failures during mesh preparation and publication. It exercises exact seam queries, welded contour crossings, legacy single-mesh updates, imagery replacement, a Geometry Nodes collection consumer, and saving and reopening.

CPython 3.12 ran **123 tests with Rasterio and pyproj** and **109 passed with 14 optional cases skipped** using only the standard library. In the focused Blender 5.3.0 test, **2,148 shared-corner comparisons** agreed exactly in elevation and UV at matching positions. The worst observed normal difference was approximately **0.043°**. The reopened retiled site passed the same checks. The hardening tests also compare both contour implementations on modified terrain and verify legacy signatures, archived normal edits, and abandoned spool cleanup.

For the subsequent Blender 5.3.1 foreground checks, viewport and undo measurements, direct USGS regression and outstanding human review, see `docs/QUALIFICATION_0.5.0.md` in the source repository.

## Adaptive-resolution proposal

Keep one geographic coordinate and UV system. Lay out explicit resolution regions on an integer lattice with neighbor refinement limited to 2:1. Refine each coarse boundary to include the fine side's edge vertices, and triangulate a finite transition strip. Use shared height and normal samples at each transition to avoid T-junctions and shading seams.

Keep published geometry editable. Validate source support and memory by region before committing, and compare contour and raycast errors against a uniform high-resolution reference. A possible distance-dependent viewport LOD can use a separate display representation so measurement and editing keep stable topology. M3 implements uniform resolution.

## Foreground acceptance checklist

1. Install the ZIP from disk. Record Blender's exact build, GPU backend, OS, and display scale. Check normal and high DPI with the picker and sidebar resized. Pan, zoom, select a footprint, and check attribution and input outside the picker.
2. Import a fixture with several chunks and explicit imagery. Orbit and pan during acquisition and commit, then undo a completed import. Record visible stalls, especially when imagery initializes, the site appears, or Blender evaluates undo. Check progress, direction, texture continuity, and shading at seams in Material Preview and Rendered modes. Use a grazing light to inspect normals.
3. Cancel during acquisition and after several Blender chunks have staged. Check the old scene, active site, revisions, and materials. Repeat for terrain and imagery replacement, then complete a retry. Disable the extension during an open picker and a disposable import. Check the temporary terrain folder, staged datablocks, timers, images, and overlay cleanup.
4. Edit vertices and topology, then replace terrain with the same settings. Inspect the hidden previous revision. Change sampling to retile. Check active and archived visibility and confirm Development geometry and references survive. Save with packed imagery, move the disposable cache, and reopen.
5. Test grade, cursor elevation, and contours across a shared edge. Change an elevation modifier and regenerate at a fractional contour interval. Compare the new lines with the visible surface. Check a standard Geometry Nodes collection consumer and, if installed, RidgePath on a single mesh and a realized collection before and after replacement.

The separate [0.4.0 foreground sign-off](MANUAL_TESTING.md) remains open.
