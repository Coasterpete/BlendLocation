# BlendLocation 0.5.0 qualification · Thunder Ridge

**2026-12-23 · develop/0.5.x · baseline 98ecc6e**

The corrected direct USGS import, comparison with the preserved demonstration, and offline inspection copy passed. Human visual acceptance remains open. The separate live USGS aerial picker preview timed out on both attempts.

## Provider diagnosis and regression

Three independent checks separate coordinate precision from missing data.

1. The original [USGS project tiles](https://www.sciencebase.gov/catalog/item/64b61da9d34e70357a2b1378) have 1 m cells in EPSG:26917. The two Y origins are 4,530,006.000046933 m and 4,540,006.000053378 m. The separation is 10,000.000006444752 cells. The residual of about 6.445 micrometers is encoded in the headers, thousands of binary64 units in the last place at that magnitude. The old absolute 0.000001-pixel check split the neighbors into two groups. Validation saw native NoData in each incomplete group even where the other supplied valid elevations.
2. The new [grid test](TERRAIN_M3_0.5.0.md#joining-native-tiles) validates both affine bases and relative origins before reusing an integer offset. The only extra source allowance applies to the independently recognizable [USGS project layout](https://pubs.usgs.gov/publication/tm11B7). Header transforms stay in the product records, and the reference transform controls sampling. No GeoTIFF was prepared for the corrected import. No resolution, vertical datum, source value or NoData rule was changed.
3. Four remote files occupied 432 distinct cache blocks. A separate HTTP request per block plus four HEADs would reserve 1,308 attempts, beyond the 1,024 limit. Combining contiguous missing blocks within each read completed the cold run in **105.61 s**. Range validation, retry reservation, cancellation and the 128,000,000-byte ceiling remain active. Native support visits totaled 9,534,450 of 64,000,000. The peak provider workspace estimate was 32.17 MB. The terrain budget remained 5,000,000 stored vertices and 1,536 MB.

The offline [regressions](../tests/test_terrain_m2.py) use sparse GeoTIFFs with the actual header values and a synthetic analytical plane across the collar. Both whole and streamed reads are checked. Additional cases cover positive and negative tile offsets, common fractional origins, representable rounding, rotation, CRS, scale, header drift, true misalignment, ambiguous coordinate precision, invalid HTTP responses and reuse of partial caches. Existing tests cover vertical datums, holes between samples, cancellation and rollback.

## Direct site import in Blender 5.3.1

The study square measures 3,000 × 3,000 m around the arbitrary WGS84 reference **40.9074583333, −82.1340583333**. East is +X and north is +Y. The 2 m mesh uses true-scale NAVD88 elevations. The geographic extent, grid and source IDs match the original demonstration.

The National Map catalog intermittently timed out, including during the first combined import. The successful run used the installed extension's imagery acquisition followed by direct USGS terrain acquisition with that asset and one site transaction. This retained the exact double-precision reference. The 36 valid Ohio cache entries were reused. The terrain provider discovered and version-checked the four COGs directly, reading its own checksum-verified range cache from the cold run. No local DEM was configured. The successful import took 122.39 s, including 86.44 s for OSIP, 34.06 s for terrain and 1.88 s for Blender scene creation and packing. Peak process working set through Material Preview and saving was 2,116 MB. This includes Blender, images and viewport allocations outside the terrain estimate.

| Comparison after reopen | Result |
| --- | --- |
| Mesh | 36 editable chunks, 2,268,036 stored vertices, 2,250,000 quads |
| Ground | 1 m native, 2 m mesh, 300.567902–375.195709 m NAVD88 |
| Geographic alignment | Identical bounds, X/Y positions and face corner indices |
| UVs | All 9,000,000 face corners bit-identical |
| Chunk seams | All 60 neighboring pairs had identical positions and UVs at shared vertices. Largest normal difference 0.02946° |
| Z relative to original | 193,810 stored values differed. Maximum absolute difference 0.18311 mm, RMS 0.00911 mm |
| Aerial | Identical packed [Ohio OSIP](https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer) PNG, 5,656 × 5,656, 0.53041 m/px, 99.999587% coverage |

The original file used a prepared raster with whole-meter origins. Direct sampling retains the reference product's fractional origin. The small Z differences measure the effect on the saved float32 meshes. This comparison does not establish real-world survey accuracy. The photograph is predominantly Ashland 2019, nominally 6 inches per pixel. Wayne 2025 overlaps the eastern portion. The original uncertainty for 229 pixels and 132 transparent pixels remains.

## Contour inspection copy

**Thunder Ridge - Contours.blend** contains the direct import and the extension's 5 m evaluated contours at zero lift. All 142,048 segments fit under the existing 200,000 limit. The line meshes are split into 15 levels from 305 through 375 m. Their removable Geometry Nodes modifiers provide display thickness. Source edges retain their exact levels. The 325, 350 and 375 m index lines use amber. The other twelve levels use aqua.

Offline reopen verified all 142,048 edges against fresh intersections. There were no missing or extra segments and no dangling endpoints at the 266 internal seam vertices. Both collection toggles left the terrain visible. Both views retained Material Preview, full-footprint framing and 0.5–50,000 m clipping.

## Automated acceptance

| Run | Result |
| --- | --- |
| CPython 3.12 with Rasterio and pyproj | 129 passed |
| CPython 3.12 without site packages | 111 passed, 18 optional raster tests skipped |
| Blender 5.2.2 LTS, build d13f752e3b9c | ZIP validation, install and integration passed with geospatial dependencies and separately without them |
| Blender 5.3.1, build 6dba84d904e6 | Same two integration runs passed, plus interactive tests on Windows 11, RTX 4070, Vulkan |

The ZIP integration runs exercised registration, picker search, preview, sites, updates, save/reopen and M3. The geospatial runs exercised the M2 raster suite. Plain runs verified the missing-dependency error. Geospatial dependencies remain optional and separate from the ZIP.

Blender 5.3.1 foreground automation used private profiles and simulated inputs. It verified picker resize and selection at 1.0× and 1.5× UI scale, outside clicks, DMS, corrupt preview recovery, late worker handling, cancel, confirm and import. Live OpenStreetMap and Photon place and address lookups succeeded. The separate USGS NAIP preview timed out twice and retained the map. This is independent of USGS elevation and the Ohio site texture.

For the synthetic multi-chunk case, orbit and pan worked during acquisition and commit. Canceling import, terrain replacement and image replacement during acquisition and again after three staged meshes preserved the prior site. Disable and re-enable tests covered an open picker, active worker and staged data. Other checks included object identity, edited topology archives, retile, a packed reopen with the external cache moved, grade, a 0.75 m contour interval after a modifier, Geometry Nodes and RidgePath 0.7.3 drawing on single and realized terrain before and after replacement. A disposable path crossed chunk seams. Material Preview, Rendered and grazing-light captures are available for visual review.

| Foreground fixture | Import | Longest draw gap | Undo through redraw | Redo through redraw |
| --- | ---: | ---: | ---: | ---: |
| 1 km at 1 m | 1.628 s | 122.49 ms | 5.42 ms | 159.71 ms |
| 2 km at 1 m | 5.110 s | 514.28 ms | 8.74 ms | 424.38 ms |
| 5 km at 5 m | 1.605 s | 90.84 ms | 5.36 ms | 87.82 ms |

These are single-run Blender draw callback measurements. The 2 km fixture paused for about half a second around publication. In a separate five-second orbit on the direct site, the median changed-draw interval was 9.93 ms and the maximum was 61.20 ms. Display latency was not measured.

A separate Blender modal run set the Location dimensions to 600 m while keeping the full 3 km site active. Native coverage completed in 29.66 s and reported a 1 m NAVD88 raster. A direct terrain update finished in 52.49 s with the same 36 objects and bit-identical vertex, loop-index and UV buffers. These test changes were discarded.

## Local evidence and remaining review

The new candidate and real-site files are in `dist/stabilization-050`. Earlier ZIPs and their pinned acceptance launchers were kept intact. Detailed evidence includes `coverage.json`, `build.json`, `match.json`, `modal.json`, `validation.json` and the integration logs. The synthetic checks and live picker logs are in `dist/stabilization-fg-050`. These generated outputs are excluded from Git. The original Thunder Ridge and Terrain M3 files retained their SHA-256 hashes. All 1,465 files in the normal 5.3 config, scripts and extensions snapshot matched.

| File | SHA-256 |
| --- | --- |
| blendlocation-0.5.0.zip | `689fcbdb71616285c3afd757df56c063963e1ba96ed751b6bd7d3a3e9dcd4d0b` |
| Thunder Ridge.blend (baseline) | `f107c655b9cd2d9818094eb7b6cc32835cbce808a0366143311dd1824952c7cf` |
| Thunder Ridge - Direct.blend | `5f577e3e3d5cc82e9b9a20a100e8f3a030087e134454448eede718f9daad15e4` |
| Thunder Ridge - Contours.blend | `6e60d1ba5f9d6b2aa20897a59bdba2103948a9b276aa351202bd5accf6d6a799` |

The automation installed the ZIP with Blender's extension CLI. A human pass through Install from Disk, visual assessment of picker labels and attribution at the intended display scale, and final judgment of navigation, shading and line readability remain open. Retest the independent USGS aerial preview when responsive. The [legacy manual checklist](MANUAL_TESTING.md) remains a separate sign-off.

For the contour review, switch between **Oblique** and **North up**. Toggle **25 m | Index** and **5 m | Minor** in the Outliner. Zoom into the low creek flats to judge dense small loops and follow the western slopes across chunk boundaries. Switch off both layers to inspect the original aerial material.
