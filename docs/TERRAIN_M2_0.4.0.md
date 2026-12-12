# BlendLocation 0.4.0 — Terrain M2: native USGS DEM integration

M2 adds USGS TNM discovery, project 1-meter and S1M GeoTIFF/COG acquisition,
an explicit 1/3 arc-second alternative, and local GeoTIFF imports. Mapzen, the
six sampling presets, local site coordinates, imagery and replacement paths
remain. Multi-object commits remain reserved for M3; the 1,100,000-vertex
single-mesh ceiling is enforced before acquisition and again before commit.

## Workflow

1. Set the site footprint. Select **USGS 3DEP** in Terrain.
2. Choose **Project-based 1 meter** (default), **Seamless 1 meter (S1M)**, or
   deliberately choose **1/3 arc-second (~10 m)**. S1M coverage is growing,
   not nationwide. No Mapzen or lower-resolution fallback is automatic.
3. Choose a mesh preset and review vertices and memory. **Check Native DEM
   Availability** validates catalog footprints, actual raster metadata,
   native windows, NoData and output interpolation kernels without building a
   mesh-ready elevation grid. It caches the bounded byte ranges. The Terrain
   panel names the target and displays its coordinates and dimensions. The
   active site takes precedence over Location when selected. Changed settings
   invalidate the displayed result. Import independently revalidates the source.
4. **Create Geographic Site**, or **Replace Source Terrain** for an existing
   site. The active site's original footprint drives replacement. Existing
   transforms, modifiers, materials, imagery, independent objects and site
   identity follow the established M1 replacement path.

An availability check distinguishes missing catalog coverage, partial
intersection, a lower-resolution catalog alternative, verified raster
coverage, incomplete interpolation, native NoData and inconclusive verification.
The lower-resolution catalog alternative needs full footprint coverage before
the panel describes it as a complete candidate. Select it explicitly to verify
its raster coverage.

**Local DEM GeoTIFF** accepts absolute file paths separated by `|`. Supply a
documented vertical datum and elevation unit only when absent from the file.
Overrides that contradict raster metadata are rejected. Local files have
user-supplied provenance; a 1 m pixel grid alone cannot establish their original
survey resolution or accuracy. Download official USGS GeoTIFFs through
[The National Map](https://apps.nationalmap.gov/downloader/) when remote access
is unavailable. ZIP/IMG products must be converted/extracted outside Blender.

S1M imports expose a **1 m delivered raster grid**, not verified native input
detail: USGS documents lower-resolution backfill, blending and interpolation in
these products. M2 does not inspect the companion spatial-lineage GeoPackage.
Its native source resolution therefore remains **unknown**, with an explicit
notice. Use project-based products for the validated native 1 m workflow.

## Optional raster dependencies

Mapzen and legacy projects require no new packages. GeoTIFF sources require
**Rasterio 1.4.4** and **pyproj 3.7.2** with NumPy and their wheel dependencies.
No binary wheels are bundled, downloaded or installed by the extension. Missing
or unloadable libraries produce an actionable error while Mapzen stays usable.

The tested Windows x64 Blender 5.2.2, 5.3.0 and 5.3.1 runtimes use the
**CPython 3.13** ABI. The developer interpreter uses 3.12. Use Blender's
bundled Python and its user scripts `modules` directory.
Find paths in Blender's Python Console:

```python
import bpy, sys, pathlib
print(pathlib.Path(sys.prefix) / "bin" / "python.exe")  # Windows
print(bpy.utils.user_resource('SCRIPTS', path='modules', create=True))
```

Close Blender, then use those exact paths in PowerShell:

```powershell
& 'PATH_TO_BLENDER_PYTHON.exe' -m pip install --only-binary=:all: --target 'USER_SCRIPTS_MODULES_PATH' 'rasterio==1.4.4' 'pyproj==3.7.2'
```

Restart Blender normally and verify in its Python Console. Factory startup can
skip user script modules:

```python
import rasterio, pyproj
print(rasterio.__version__, rasterio.__gdal_version__, pyproj.__version__)
```

Use a clean target for a different Blender/Python ABI. If no compatible binary
wheel exists, the command fails instead of compiling an unverified dependency;
use Mapzen or a compatible supported environment. Linux/macOS/ARM wheels have
not been validated in this development pass. Rasterio's wheel documentation
also warns that binary compatibility with other GDAL/QGIS packages is not
universal. Do not copy GDAL DLLs between environments.

## Discovery, raster processing and accuracy

TNM Access `/api/v1/products` requests use the WGS84 bbox, dataset tag,
`prodFormats=GeoTIFF`, JSON, max and offset. The current API response is checked
for `total`, `items`, `errors`, `sourceId`, `boundingBox`, `downloadURLRaster`,
`urls.TIFF`/`downloadURL`, `body` and metadata links. Queries paginate with bounded
pages; malformed/incomplete replies fail. Only official TNM HTTPS TIFF URLs
are accepted. Newest products take priority when mosaicking compatible cells.
Identical URLs are deduplicated. Distinct rasters with matching catalog
bounds still reach inspection so older valid cells can fill NoData. An exact
rectangle-union sweep rejects catalog gaps before data reads.

Rasterio decodes real GeoTIFF/COG pixels and masks. pyproj transforms WGS84 site
axes to each inspected horizontal CRS with `always_xy=True`, ballpark operations
disabled and best-operation selection. Pixel centers use the full inverse affine
transform (including rotation); selected native windows include a bilinear halo.
Windows are budgeted from headers before pixel allocation. Coarser mesh sampling
does not conceal native NoData: native pixel centers inside the site are checked
as well as output samples. Bilinear interpolation never renormalizes around
missing pixels or fills them with zeros.

Same-CRS, same-resolution, integer-aligned rasters share one native mosaic,
including adjacent tiles' bilinear kernels. Overlaps use the first valid/newest
product. Different CRSs/affine lattices are transformed and sampled separately;
incompatible seams that cannot provide complete kernels/coverage are rejected
conservatively. Automatic seam blending or vertical reconciliation is not
implemented. This can reject a site whose catalog boxes appear complete; use
a smaller footprint or prepare a verified common-grid mosaic externally.

Horizontal projected units and geographic angular pixels are inspected;
geographic ground spacing is measured at the site center. Elevation units
support meters, international feet and US survey feet. Scale and offset are
applied before conversion to meters. A source datum comes from the raster CRS,
explicit tags, the selected TNM product's description, or a local user declaration.
The provider records that evidence and rejects incompatible vertical datums.
Missing units/datum require a documented local declaration, never an assumed
CONUS default. No vertical-datum conversion occurs.

Site provenance stores each product's URL/id, metadata link, dataset, CRS WKT,
affine, dimensions, raster X/Y spacing, NoData, blocks/layout, scale/offset,
datum, units and evidence. Delivered raster spacing is independent of source
lineage, requested mesh spacing and generated mesh spacing. Local file cells
alone do not establish native source detail. A 1 m mesh generated from a 1/3
arc-second source keeps the coarser source spacing in its metadata. NAD83 to
WGS84 transformation uncertainty, the existing local linear coordinate
approximation, source uncertainty and project seams prevent survey-grade claims.
Elevation values and source datum are retained; imagery UVs still use the same
site geographic-to-local transform as M1.

## Network, cache and resource bounds

Rasterio uses a Python filesystem opener (available since 1.4), backed by
BlendLocation's seekable HTTP range reader, rather than unbounded GDAL network
downloads. Metadata HEAD and range GETs use 20-second timeouts and up to three
attempts for transient failures. Cancellation is checked around requests,
blocks, native validation rows and output rows. One in-flight request can take
its timeout; Blender mesh commit remains synchronous as in M1.

64 KiB range blocks are keyed by URL, ETag/Last-Modified and content length.
Every block has a SHA256 checksum and exact-length validation; temporary files
are atomically finalized. Bad cached blocks are removed and fetched again.
Conditional requests prevent mixing remote versions; status, Content-Range,
size and ETag are checked. Servers without safe range/version support require
local GeoTIFF import. No automatic full-raster download occurs. Completed,
validated blocks survive cancellation; `.part` files are cleaned up.

Per acquisition: at most 32 selected products, 800 queried catalog entries per
dataset, 4,000,000 native support pixels, 128 MB conservative transfer allowance
(including retry reservations), 1024 request-attempt reservations, 8 MB per
individual read, and bounded raster decode blocks. Metadata HEAD requests count
toward the range budget. Cache blocks accumulate across sites and can be removed
by deleting the `usgs_3dep` cache directory. M1 memory/vertex budgets are retained;
actual native-window counts refine the sidebar estimate before allocation.
Mapzen cache layout and behavior are unchanged.

## Validation

Executed October 31, 2026:

- Initial Python baseline: **59 tests passed** before implementation.
- Python 3.12.10 with isolated optional dependencies: **82 tests passed**, no
  skips (59 preserved M1/site tests plus 23 M2 tests). Synthetic fixtures verify
  TNM schema/pagination/coverage selection, GeoTIFF and COG codecs, known plane
  elevations, rotation, UTM/geographic/projected-foot CRSs, unit conversion,
  scale/offset, NoData between coarse mesh points, adjacent/overlapping rasters,
  range caching/corruption/retries/cancellation, budgets, source selection and
  S1M provenance. These verify software mathematics, not measured terrain accuracy.
- Without optional dependencies: **70 tests passed, 12 raster tests skipped**;
  dependency errors and dependency-free Mapzen planning were verified.
- Blender **5.2.2 LTS**, CPython **3.13.13**, isolated profile: source and ZIP
  validation, build, install/enable, existing M1 smoke and separate-process
  save/reopen checks passed. New headless M2 checks passed for actual synthetic
  GeoTIFF decoding, 2,601-vertex 1 m import, elevations, positioning, geographic
  UVs, 2 m replacement, preserved identity/transforms/modifiers/unrelated objects,
  UV-failure rollback, NoData rejection before replacement, availability state,
  stale-result detection and save/reopen provenance.
- **Genuine live project-based acquisition and Blender headless import passed**:
  50 × 50 m at 40°N, 80°W, **USGS 1 Meter 17 x58y443
  PA_WesternPA_2019_D20**, source id `61a5bf37d34eb622f6975587`. The official
  raster is a 10,012 × 10,012 COG with **1 × 1 m** pixels, **EPSG:26917**,
  **NAVD88** and meter elevations. BlendLocation acquired selected byte ranges
  and generated a 51 × 51 mesh. Acquired elevations range approximately
  **271.933–278.863 m**, center **277.183 m**. Blender imported 2,601 vertices
  and verified geographic UVs, then saved `dist/usgs-live/usgs-1m-site.blend`.
  Its test texture is synthetic; no live aerial-imagery acquisition is claimed.
- Additional genuine provider-only probes acquired **1/3 arc-second** DEMs at
  40°N, 80°W (measured spacing up to **10.281 m**, EPSG:4269, NAVD88) and **S1M**
  at 25.9728°N, 80.946°W (EPSG:6350, NAVD88, 1 m delivered pixels; native input
  resolution unknown). These were not separate Blender import tests.
- Tested Rasterio **1.4.4**, GDAL **3.10.3**, pyproj **3.7.2** on both Python
  ABIs. Installed from binary wheels into ignored `dist/geodeps312` and
  `dist/geodeps313`; no dependency binaries are included in the extension ZIP.
- No Blender GUI acceptance, independent elevation survey comparison, live
  cross-project seam acceptance, non-Windows runtime validation, or S1M spatial
  lineage validation was performed. M3 was not started.

Reproduce the offline checks (install optional dependencies in the chosen
interpreter first). This development run used isolated test dependency paths:

```powershell
$env:PYTHONPATH = (Resolve-Path dist/geodeps312).Path
python -m unittest discover -s tests -v
python tools/blender.py test --geodeps dist/geodeps313
```

Opt-in genuine network probes:

```powershell
python tools/usgs_probe.py
python tools/usgs_probe.py --dataset 10M --output dist/terrain-m2-live-10M.json
python tools/usgs_probe.py --dataset S1M --latitude 25.9728 --longitude -80.946 --output dist/terrain-m2-live-S1M.json
python tools/blender.py test --geodeps dist/geodeps313 --live-usgs-dem
```

`tools/blender.py test` without `--geodeps` retains dependency-free smoke tests
and verifies the missing-library message when the optional libraries are absent.
The fixture-based M2 Blender raster checks require the optional libraries; this
is printed explicitly. Raster tests never call real HTTP; the live probes are
separate and opt-in. The test-only `--geodeps` path is not an extension runtime
setting or dependency installer.

Logs/artifacts (git-ignored): `dist/terrain-m2-baseline.log`,
`dist/terrain-m2-python-test.log`, `dist/terrain-m2-no-geodeps-test.log`,
`dist/terrain-m2-blender-test.log`, `dist/terrain-m2-live-report.json`,
`dist/terrain-m2-live-10M.json`, `dist/terrain-m2-live-S1M.json`,
`dist/usgs-live/blender-report.json`, `dist/usgs-live/usgs-1m-site.blend`,
`dist/usgs-datasets.json`, `dist/usgs-products.json`, and
`dist/blendlocation-0.4.0.zip`.

## Changed files

| Files | M2 change |
| --- | --- |
| `dem_base.py`, `providers.py` | Extract/re-export the existing provider contract; register USGS and local GeoTIFF adapters |
| `usgs.py`, `dem_http.py` | Bounded TNM discovery, native metadata/window processing, CRS/units/datum validation, mosaics and atomic range cache |
| `terrain.py`, `sites.py` | Add optional source lineage/CRS/units fields and persist metadata without breaking old constructors/projects |
| `operators.py`, `ui.py`, `acquisition.py` | Explicit source/product selection, cancellable coverage worker, availability state and raster progress |
| `tests/test_terrain_m2.py`, `tests/blender_terrain_m2.py` | Offline fixture, headless integration and opt-in genuine acquisition checks |
| `tools/blender.py`, `tools/usgs_probe.py` | Matching-ABI test dependency path and reproducible live DEM diagnostics |
| `blender_manifest.toml`, `README.md`, `docs/MANUAL_TESTING.md`, this report | Package source files, dependency instructions, workflow and limitations |

## Official references verified October 31, 2026

- [TNM Access API documentation](https://tnmaccess.nationalmap.gov/api/v1/docs)
  and live `/datasets` and `/products` JSON responses (saved under `dist`).
- [USGS TNM download methods](https://www.usgs.gov/faqs/how-do-i-download-national-map-data-products).
- [USGS S1M description and coverage in progress](https://www.usgs.gov/3d-elevation-program/new-product-3d-elevation-program-seamless-1-meter-digital-elevation-model-s1m).
- [Rasterio installation and wheel limitations](https://rasterio.readthedocs.io/en/stable/installation.html).
- [Rasterio custom filesystem openers](https://rasterio.readthedocs.io/en/stable/topics/vsi.html).
- [Rasterio native windows and storage block behavior](https://rasterio.readthedocs.io/en/stable/topics/windowed-rw.html).
- [GDAL virtual filesystem behavior](https://gdal.org/en/stable/user/virtual_file_systems.html).
