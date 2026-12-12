# BlendLocation 0.4.0 release candidate validation

December 10, 2026. The declared minimum is Blender 5.2.2. All current hardening checks used command-line or background Blender. Foreground acceptance remains open.

## Automated and headless

| Environment | Scope |
| --- | --- |
| CPython 3.12 with existing raster packages | **117 passed**, including exact-lattice reuse, equal-footprint raster candidates, native NoData, cache invalidation, and explicit imagery failure. |
| CPython 3.12 with third-party packages excluded | **104 passed, 13 optional raster cases skipped**. |
| Blender 5.2.2 LTS, Windows x64, build `d13f752e3b9c` | Package validation, installation and enablement, headless integration and save/reopen passed with and without optional raster packages. |
| Blender 5.3.0, Windows x64, build `02f0899d78e3` | Official portable build. Same package and headless passes in both dependency configurations. Live USGS project import and combined Mapzen/Ohio OSIP import passed. |
| Blender 5.3.1, Windows x64, build `6dba84d904e6` | Steam build. Same package and headless passes in both dependency configurations. |

Preview integration uses real Blender images with GPU upload stubbed. The Ohio site test rendered through Cycles on the CPU. Prior 5.2.2 real GPU timing evidence is in the [preview report](PREVIEW_PERFORMANCE_0.4.md). See [manual testing](MANUAL_TESTING.md) for the interactive picker, DPI, display backend, GPU lifecycle, Geometry Nodes and RidgePath checks.

On exact 5.3.0, normal startup with a clean temporary Blender profile resolved its user scripts `modules` path and loaded an existing Windows x64 CPython 3.13 wheel tree via a directory junction. The test injected no Python search paths. The factory-startup probe did not load user modules. Verified versions were Rasterio 1.4.4, GDAL 3.10.3, pyproj 3.7.2 and NumPy 2.5.4. The release ZIP carries zero dependency wheels. See [optional dependency setup](TERRAIN_M2_0.4.0.md#optional-raster-dependencies) and the local [environment report](../dist/release-hardening/user-modules.json).

## Live geographic checks

| Check | Result |
| --- | --- |
| USGS 3DEP project 1 m | Blender 5.3.0 imported the 50 m western Pennsylvania site with **2,601 vertices**, **1 × 1 m** delivered cells, EPSG:26917, NAVD88 and aligned synthetic imagery UVs. The run reused valid COG range-cache entries alongside live discovery and validation. [Report](../dist/release-hardening/usgs-live/blender-report.json) |
| USGS S1M and 1/3 arc-second | Live discovery and provider acquisition passed using the existing range-cache directories. S1M delivered a 1 m grid with unverified upstream detail. The 1/3 arc-second sample was approximately **7.91 × 10.28 m** at the site. Both probes generated a 51 × 51 mesh-ready grid. [S1M](../dist/release-hardening/usgs-s1m.json) · [1/3 arc-second](../dist/release-hardening/usgs-10m.json) |
| Mapzen and Ohio OSIP | A **250 × 250 m** combined site passed on Blender 5.3.0. The site had **2,601 vertices** and a **125 × 125 px** OSIP texture with full pixel coverage. Imagery replacement preserved object identity. CPU render and packed-image reopening passed. The older 5 km Ohio run remains independent evidence. [Current report](../dist/release-hardening/live-validation/blender-live-report.json) |
| Photon | One explicit Redhaw place lookup returned five results in **1.51 s**. Its in-session cache revisit took **0.53 ms** with zero requests. [Probe](../dist/release-hardening/preview-providers.json) |
| USGS NAIP Aerial and site imagery | One Redhaw preview returned one image in **5.68 s**, including catalog and export. A separate **50 × 50 m** provider-only site probe returned a **25 × 25 px** texture with full coverage in **3.91 s**. Earlier catalog timeouts document intermittent availability. [Preview](../dist/release-hardening/preview-providers.json) · [Site imagery](../dist/release-hardening/naip-validation.json) |

## Performance observations

Single Windows x64 samples. Terrain used local synthetic GeoTIFF and tiny synthetic imagery on Blender 5.3.0. These figures are local compute measurements. Actual network/catalog stages were measured separately in the live preview probe. The controlled 12-tile preview run took **419 ms** from an empty cache with simulated request latency and **2.08 ms** warm with zero requests. No automated live OSM tile sweep was used.

| Terrain stage | 250 m / 63,001 vertices | 1 km / 1,002,001 vertices |
| --- | ---: | ---: |
| Local raster total | 0.149 s | 0.808 s |
| Header inspection / CRS transformations / raster-window decode | 68 / 20 / 0.74 ms | 70 / 288 / 4.43 ms |
| Prior second resample → exact-lattice validation | 30.7 → 3.2 ms | 440 → 49 ms |
| Geometry preparation / Blender mesh commit | 0.070 / 0.205 s | 1.135 / 3.535 s |
| Geographic UVs / image and material load / pack | 0.269 / 0.058 / <0.001 s | 4.046 / 0.064 / <0.001 s |
| Total synchronous creation / replacement | 0.604 / 0.508 s | 8.808 / 8.646 s |
| Evaluated geometry and BVH / single ray on built BVH / contours | 0.210 s / 0.038 ms / 0.134 s | 3.463 s / 0.040 ms / 2.348 s |
| Save / reopen | 0.019 / 0.029 s | 0.072 / 0.175 s |
| Peak process working set | 342 MB | 1,346 MB |

Header inspection includes CRS setup, so those timings overlap. Peak memory includes Blender, replacement and evaluated geometry. Packing measured the small fixture only. The prior resample was reproduced on the same input and compared with the new path. The generated elevations were identical and the optimized path reused the source grid.

The headless picker comparison against the saved pre-preview baseline measured **364 → 330 ms** to first visible Map image, **364 → 590 ms** to a fully loaded initial cached view, and **1,087 → 405 ms** to return to Map while Aerial was blocked. Reloads dropped from 12 to zero. The longest headless timer batch rose from **3.10 to 9.45 ms** with GPU upload stubbed. The earlier real-GPU comparison measured a reduction from **19.72 to 8.37 ms**. Individual decode/upload calls can still exceed the batch target.

Dense synchronous mesh creation and UV work dominate the 1 km sample. A future experiment should compare Blender bulk mesh APIs and preallocated coordinate/loop arrays against `from_pydata`, with identical topology, normals and UVs. Keep the vertex ceiling at **1.1 million** until larger scenes can be staged and cancelled. See [profile tool](../tools/profile_terrain.py) and local [terrain](../dist/release-hardening/terrain-1000.json) and [picker](../dist/release-hardening/picker-headless.json) reports.

## Release boundaries

Working paths include project 1 m acquisition, existing editable sites, optional raster dependencies and explicit imagery. Remaining risks include GUI/GPU sign-off, service availability, non-Windows native wheels, cross-project/CRS seam handling and independent elevation accuracy. The next scaling milestone remains Terrain M3. See the [roadmap](../ROADMAP.md) and [provider evaluation](GEOGRAPHIC_PROVIDERS.md).
