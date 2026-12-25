# BlendLocation 0.6.0 development · Imagery M1

BlendLocation is a GPL-3.0 extension for Blender **5.2.2+** that creates editable geographic sites: real elevation terrain, geographically aligned aerial materials, persistent site metadata, boundaries, measurements and contour lines. No paid mapping account is required. Mapzen needs no additional Python packages; native GeoTIFF sources require optional Rasterio and pyproj dependencies matching Blender's Python.

## Install and create a site

1. In Blender, use **Preferences → Get Extensions → Install from Disk** and choose `dist/blendlocation-0.6.0.zip`.
2. Open **3D View → N sidebar → BlendLocation**. Use a scene with **Unit Scale = 1**; one Blender unit represents one meter.
3. In **Location**, open **Add Location**. Search for a place, street address, or coordinates with **Search**, then click a result to move the map and rectangle there while keeping its width and height. Draw a rectangle, move it by dragging inside, resize its corners, pan with middle/right drag, and zoom with the mouse wheel. OSM street maps and USGS aerial previews remain available. Numerical latitude, longitude, width and height are also supported.
4. In **Terrain**, choose Mapzen, USGS 3DEP, or a local DEM GeoTIFF and a sampling setting. For USGS, set up the optional raster dependencies and use **Check Native DEM Availability**. New scenes start with **DEM only**. Select USGS NAIP Plus, Ohio OSIP or a local georeferenced PNG explicitly to add imagery during import or later. Texture quality and terrain sampling are independent. Explicit imagery failures leave the site unchanged.
5. In **Imagery** or the open picker, choose **Refresh Available Imagery**. Keep **Service mosaic** for the original provider behavior, or pick **Latest available**, **Year**, **Exact date** or an inclusive **Date range**. Check footprint coverage, native and delivered resolution and transfer estimates before using **Preview Selected Imagery**. For independent replacement choose **Active Site** and **Import / Replace Site Imagery**. [M1 guide and Thunder Ridge measurements](docs/IMAGERY_M1_0.6.0.md)
6. In the picker, **Confirm** copies the footprint into Location; **Import Site** confirms and creates terrain and imagery together. **Cancel / Esc** discards the picker footprint. **Create Geographic Site** also works directly from numerical input.
7. Switch the viewport to **Material Preview** or **Rendered** to see the aerial material on the actual terrain. Solid viewport mode does not show image textures.

GUI acquisition and buffer preparation run in a background worker. Blender stages one terrain chunk per timer step and publishes the site after preparation succeeds. Acquisition and commit have separate progress. Use **Cancel Import** or **Esc** before publication to roll back the staged work. An active HTTP request can take its timeout to finish. Python EXEC_DEFAULT calls use the same path synchronously.

## Terrain chunks, mesh spacing and source detail

Choose **Ultra 1 m**, **Very High 2 m**, **High 5 m**, **Standard 10 m** (default), **Low 25 m** or **Regional 90 m**. Exact-footprint meshes use equal intervals no larger than the requested spacing. The Terrain panel distinguishes the requested and generated mesh spacings, delivered raster spacing, and established native source resolution. Site metadata keeps source CRS, datum, units, lineage and sampling method. Finer interpolation adds vertices while preserving the limits of source detail and accuracy.

Mapzen supports zooms 0–15 for 256-pixel Terrarium tiles. Its mixed native DEM resolution varies and remains **unknown** at the site level in this release. The zoom-15 limit is reported when tile pixels are coarser than the requested mesh. Resource limits and missing tiles produce explicit errors, without changing the selected mesh spacing or substituting synthetic elevation.

Sites use **256 × 256 cells per chunk** by default. The Terrain panel also offers 128 and 512 cells. Chunks share exact geographic edge samples and UVs. The default site budget is **5 million stored vertices** (including shared edges), with a **1,536 MB** terrain estimate and the existing **64-tile** default Mapzen budget. A 5 × 5 km site at 1 m still exceeds the available budget. See the [Terrain M3 report](docs/TERRAIN_M3_0.5.0.md) for the measured resource envelope, provider windows, and foreground checks.

**USGS 3DEP:** project-based 1-meter DEMs are discovered through TNM Access, checked for complete catalog and native raster coverage, then acquired through bounded cached GeoTIFF/COG byte ranges. CRS, pixel spacing, elevation units, vertical datum and per-product lineage are recorded. Select Ultra to use genuine project 1 m data where available. Lower-resolution 1/3 arc-second DEMs require an explicit choice. S1M is a separate limited-coverage option: its delivered 1 m grid can contain coarser backfill, so native input resolution remains unknown without spatial-lineage validation. No automatic Mapzen fallback occurs.

**Local DEM GeoTIFF:** import downloaded DEMs using their actual CRS and affine transform. The affine establishes delivered cell spacing. Upstream source detail depends on independently documented lineage. Adjacent same-grid files can be separated with `|`; missing vertical datum/units require a documented user declaration. GeoTIFF support is optional and no binary dependency is bundled. See [Terrain M2 dependency installation, supported products, accuracy and validation](docs/TERRAIN_M2_0.4.0.md).

**Source limitations:** cross-project vertical reconciliation, incompatible-lattice seam blending, and S1M lineage validation remain future work. Downloaded Ohio elevation GeoTIFFs can use the general local DEM pipeline.

## Manage a site

Select **Active site** at the top of the sidebar. Each site is an ordinary Blender collection containing **Terrain**, **Geographic references**, **Site boundaries** and **Development**. The reference collection contains a geographic-origin axes object. Sites receive a persistent UUID; source terrain and imagery have independent revision counters.

- **Import / Replace Site Imagery** uses the active site's stored origin and footprint. It updates the geographic UV layer and the generated imagery material without rebuilding terrain vertices. Terrain object identity, transforms, modifiers, custom properties, other UV layers and independent objects survive. Existing custom material slots remain available.
- **Replace Source Terrain** uses the active site's footprint. When a chunk footprint matches, the object, transform, modifiers, and material slots survive. Edited meshes and chunks displaced by a new layout are saved in a hidden **Previous terrain** collection. Review the archive if custom attributes, materials, or modifiers need to be applied to the replacement.
- **Toggle Terrain**, **Toggle Imagery** and **Toggle References / Boundaries** work independently. Imagery visibility changes the generated material, including rendered output.
- **Rename Site** preserves the UUID. **Load Site Footprint into Location** prepares a new import at the same location. **Link Selected Objects to Development** adds collection membership while preserving existing memberships.
- **Pack imagery into .blend** is enabled by default. Packed images survive cache deletion and reopening on another machine. **Pack Site Imagery Now** also packs existing site materials. When packing is disabled, preserve the absolute imagery asset paths or use Blender's normal external-data tools.

Existing single-mesh sites can be opened and updated. The active terrain objects are ordinary meshes in a Terrain collection. The site and its active meshes record the terrain revision. Geometry Nodes can consume the collection and downstream tools can query the evaluated surface across chunks. See the [site-wide contract and RidgePath workflow](docs/TERRAIN_M3_0.5.0.md#downstream-access).

## Boundaries and measurements

In **Site**, leave **Boundary points** empty to create the rectangular site footprint. Or enter a simple polygon as JSON coordinate pairs, for example `[[0,0],[100,0],[100,50],[0,50]]`, using **Local meters** (east, north) or **Latitude / longitude** (WGS84 degrees). Boundary vertices are placed on the actual terrain with a configurable reference lift. Points must lie on the terrain; use normal mesh editing to adjust the resulting closed edge loop.

After editing, return to Object Mode, select the boundary and click **Measure Edited Boundary**. Area is horizontal projected area in square meters and acres; perimeter is horizontal distance. Use a simple, non-self-intersecting single loop. Boundary objects retain numeric measurement properties.

Enter points A/B in local meters or geographic coordinates and click **Measure Actual Terrain**. The extension raycasts the evaluated terrain, including modifiers, and reports horizontal distance, 3D straight-line distance, rise and endpoint grade. **Elevation at 3D Cursor** samples the actual terrain beneath the cursor. **Refresh Elevation Information** updates min/max elevations from evaluated geometry. Display units can be meters or feet; stored measurements remain meters. BVH border sampling allows a millimeter-scale numerical tolerance at mesh edges.

**Generate Contour Lines** intersects evaluated terrain triangles at the selected interval and welds the lines across chunk seams. The result is ordinary editable mesh edges in Geographic references, marked with their source terrain revision. The limit is 200 elevation levels and 200,000 unique segments. Generate new contours after terrain or modifier edits. On the headless 2 km fixture at 1 m, contour intersections took 1.24 s after hardening. [Benchmark and foreground checklist](docs/TERRAIN_M3_0.5.0.md#performance-hardening)

## Imagery sources

### USGS NAIP Plus

Uses the existing [USGS NAIP Plus ImageServer](https://imagery.nationalmap.gov/arcgis/rest/services/USGSNAIPPlus/ImageServer?f=pjson) with its NaturalColor rendering rule. Catalog envelopes are checked per tile. WGS84 `exportImage` requests explicitly disable aspect-ratio adjustment; returned extents, CRS and pixel dimensions must match the request. Available acquisition-date/year fields, catalog names, access time and attribution are recorded. Imagery dates and detail vary; higher requested resolution cannot create source detail.

**Service availability varies.** Earlier catalog requests timed out. The 0.4.0 hardening pass acquired one live aerial preview and one 50 × 50 m site-imagery asset at Redhaw, Ohio. A failed explicit imagery request leaves the scene intact. Retry, choose DEM only or choose another imagery source if the service is unavailable. Ohio OSIP has live Blender site-import evidence.

### Ohio Statewide Imagery Program

The service mosaic uses the verified public [Ohio OSIP most-current ImageServer](https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer), documented by the [State of Ohio](https://das.ohio.gov/technology-and-strategy/ogrip/projects/osip). The [service's usage information](https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer/info/iteminfo) permits public use at the user's own risk, with imagery provided as is. Coverage is Ohio; source dates/resolutions vary. Catalog source names are retained; this service does not expose a dedicated acquisition-date field used by this implementation. Server-side reprojection supplies WGS84 imagery, so its native Ohio State Plane CRS is not treated as Blender coordinates.

Historical discovery joins state tile indexes, ground-condition XML and identifiable service rasters. Dates are discovered per footprint. County projects can overlap. The newest acquisition takes priority in overlaps and partial selections leave gaps. Older ZIP archives require optional geospatial wheels and can be large even for previews. An over-budget selection fails before transferring pixels. Keep **Pack imagery into .blend** enabled to reopen offline. The local M1 demonstration and development ZIP are in `dist/m1-060`.

### Local georeferenced imagery

Supported input is an **8-bit RGB/RGBA, non-interlaced, north-up PNG** with a matching `.pgw`, `.pngw` or `.wld` world file. Choose **WGS84 degrees (EPSG:4326)** or **Web Mercator meters (EPSG:3857)** explicitly. A world file does not identify its CRS. The image must cover the entire selected site and fit the texture pixel limit.

World files contain six lines: pixel width, row rotation, column rotation, negative pixel height, upper-left pixel-center X and upper-left pixel-center Y. BlendLocation converts pixel centers to raster edges, then derives geographic UVs for each terrain vertex. This avoids half-pixel offsets or stretching to a DEM's sample-center footprint.

For example, a 1000 × 1000 PNG spanning longitude -83.01 to -82.99 and latitude 40.99 to 41.01 uses:

```text
0.00002
0
0
-0.00002
-83.00999
41.00999
```

Rotated world files, GeoTIFF, automatic `.prj` interpretation, other CRSs, JPEG and paletted/16-bit PNGs are not supported in this release. Convert such inputs to a supported north-up georeferenced PNG before using the local-imagery workflow. No unverified GeoTIFF dependency is bundled.

### Map previews and offline fixtures

OSM tiles are used **only for visible picker previews**, with the existing identification, attribution, conditional caching and 20-visible-tile cap. They are never a site texture source or a bulk offline download. See [OSM tile policy](https://operations.osmfoundation.org/policies/tiles/). USGS previews remain separate from site imagery and do not cap terrain texture resolution.

The compact picker defaults to **640 × 384 px**. Adjust **Map W / H** in its sidebar. Dimensions are remembered for the current Blender session and clamped around the sidebar and tool shelf. Replacement tiles appear progressively, and revisits reuse a bounded image/texture cache. Map and Aerial have independent workers. **Retry Preview** reacquires corrupt images after Blender reports a decode failure, with version checks protecting newer cache entries. See [preview performance and verification](docs/PREVIEW_PERFORMANCE_0.4.md).

Location search uses **Photon**, subject to its [fair-use terms](https://photon.komoot.io/) ([provider documentation](https://github.com/komoot/photon#demo-server)): moderate project use is allowed; extensive usage may be throttled or banned and availability is not guaranteed. Only clicking **Search** submits a place/address to the service; typing and panning do not send searches. Requests identify BlendLocation, run one at a time at no more than one per second per Blender process, return at most five results, and have a 10-second timeout with no automatic retries. HTTP 429/503 honor `Retry-After`. Responses, including empty results, use the existing atomic cache infrastructure in `Data cache/geocoding/photon`, with server expiry or seven days by default. Results show OpenStreetMap attribution, also available in Aerial preview. For larger deployments, use your own Photon server: set `BLENDLOCATION_PHOTON_URL` to its full API URL (for example, `https://your-server.example/api/`) before starting Blender.

Coordinates resolve locally in latitude, longitude order: `40.7, -74`, `40.7 N, 74 W`, or `40°42'46"N, 74°0'21"W`. A result moves the temporary picker footprint only after validating the entire rectangle against the existing geographic limits. Width/height edits made during a search are preserved. **Confirm**, **Import Site**, and **Cancel / Esc** retain their existing behavior. Searching, empty results, errors and retries leave the current footprint available; background results from cancelled or superseded searches are ignored.

Choose **Offline fixture** terrain and **Offline quadrants** imagery for a network-free test site. The synthetic image has red/green northern quadrants and blue/yellow southern quadrants, making orientation mistakes detectable. No third-party raster is bundled.

## Coordinates, limits and caching

Blender coordinates are X east, Y north, Z source elevation in meters. WGS84 ellipsoid radii at the site center define a reversible local linear metric approximation. The same transform drives terrain, image UVs and geographic tools. This is not a surveyed projected CRS or a vertical-datum conversion. DEM vertical datums and accuracy vary. The UI reports estimated east/west scale variation above 0.1%; curvature, source uncertainty and datum differences still apply. For large/high-latitude sites, use an appropriate external projection workflow when precision matters.

Sites must fit within ±85.0511° latitude, avoid the antimeridian and measure 50–100,000 m along each axis. Mapzen imports include source pixels just outside the selected bounds, then bilinearly resample onto the requested mesh lattice. The mesh respects the exact selected footprint instead of shrinking to interior source pixel centers. Support rasters default to a 4-million-sample limit, separately from output mesh limits. Budget errors do not automatically lower the zoom or mesh density. Source pixels are not a guarantee of underlying DEM resolution.

Texture quality requests 4, 2, 1 or 0.5 m/pixel independently of mesh density. Every online image export is at most 1024 × 1024; a site uses at most 64 exports, at most 8192 pixels along either axis, and 1–32 megapixels (16 MP default). The planner reduces quality to fit these limits and reports the resulting resolution. Each export also needs catalog/metadata/image HTTP requests. ArcGIS pixel acquisition is sequential and retries transient errors at most twice. Imagery responses are bounded to 12 MB and metadata responses to 1 MB. OSIP history uses up to three concurrent metadata reads and charges archive data ranges against the selected image request limit. Memory estimates include raster and Blender-image working space but exclude other scene data. No LOD system is required.

Validated ArcGIS imagery tiles are cached for 30 days; **Bypass imagery cache** forces reacquisition. Cache entries include hashes and source metadata. Truncated/corrupt entries are redownloaded; atomic writes preserve prior valid files and remove failed temporary writes. Completed tiles survive cancellation or a later tile failure. Assembled mosaics have content-addressed names and JSON georeferencing sidecars. Missing coverage fails when the whole site is empty; partial imagery retains transparent gaps over a neutral material and reports the covered pixel fraction.

The configurable cache defaults to `%LOCALAPPDATA%/BlendLocation` on Windows, or `$XDG_CACHE_HOME/BlendLocation` / `~/.cache/BlendLocation` elsewhere. DEM, picker previews and site imagery use separate subdirectories. Network-disabled Blender sessions support local imagery, DEM-only offline fixtures and synthetic imagery. An online source currently requires Blender online access even if some tiles are cached.

## Architecture and validation

- `geo.py`, `terrain.py`, `dem_base.py`, `providers.py`, `terrarium.py`: shared metric conversion, validated raster decoding, bounded DEM acquisition and exact-footprint interpolation.
- `usgs.py`, `dem_http.py`: TNM product discovery, GeoTIFF/COG native windows, CRS and datum validation, bounded cached HTTP ranges. Rasterio and pyproj are optional runtime dependencies.
- `imagery.py`: provider interface, export planning, persistent tile cache, north-to-south PNG assembly, local world-file interpretation and geographic UV mapping. Additional authorized providers implement `SiteImageryProvider.fetch` and return `RasterAsset`.
- `acquisition.py`: cancellable, Blender-independent acquisition. `operators.py`: worker/modal bridge, site management, evaluated-mesh sampling, boundary and contour tools.
- `sites.py`: Blender collection organization, metadata/schema, UUID/revisions, transactional mesh/material preparation and replacement.
- `picker.py`, `map_math.py`, `map_imagery.py`: preserved native map picker and separate visible-map providers. `ui.py`: Location, Terrain, Imagery and Site sections.

Run with Python 3.11+ and Blender 5.2.2 or newer. For an exact Blender version, pass `--blender PATH`. See [Imagery M1](docs/IMAGERY_M1_0.6.0.md) and the [0.5.0 qualification](docs/QUALIFICATION_0.5.0.md).

```sh
python -m unittest discover -s tests -v
python tools/blender.py build
python tools/blender.py test
python tools/blender.py test --geodeps dist/geodeps313
python tools/blender.py test --geodeps dist/geodeps313 --live-usgs-dem
python tools/blender.py test --live-provider OHIO
```

The driver searches a portable Blender under `dist/runtime`, PATH and common install locations. Override with `--blender PATH` or `BLENDER_EXECUTABLE`. All Blender preferences, extension repositories and test data use temporary directories inside this project's `dist`; normal Blender preferences and installed extensions are not changed. `build` validates the source manifest, builds the installable ZIP and validates it. `test` installs/enables the ZIP only in that temporary profile, checks multi-chunk seam continuity, staged cancellation and rollback, Geometry Nodes, and 1/2/5/20 km synthetic textured sites at explicit Regional sampling, a 600 m site at 1 m, source replacement, legacy enum/site compatibility, identity/modifier preservation, rollback, memory rejection, measurements, contours and registration, then opens the saved file in a separate Blender process after deleting fixture cache images.

The opt-in live acceptance test imports a real northern Ohio 5 km site, packs a 2500 × 2500 image onto Mapzen terrain, replaces imagery while preserving an independent development object, renders a preview and saves/reopens the scene. Artifacts remain under `dist/live-validation`. `tools/live_smoke.py` is an additional opt-in provider-only diagnostic.

The separate `--live-usgs-dem` test acquires an authentic project 1 m DEM for a 50 m site and imports it headlessly with synthetic imagery to verify geographic UVs. `tools/usgs_probe.py` runs genuine DEM diagnostics without Blender. See the M2 report for dependency setup and actual results; missing optional libraries skip the offline raster cases explicitly.

See [Terrain M3 architecture, performance, and acceptance](docs/TERRAIN_M3_0.5.0.md), [Terrain M2 workflow and development report](docs/TERRAIN_M2_0.4.0.md), [Terrain M1 version notes](docs/TERRAIN_M1_0.4.0.md), the historical [0.3 implementation report](docs/IMPLEMENTATION_0.3.0.md) and the [0.4.0 manual checklist](docs/MANUAL_TESTING.md).

See [development roadmap](ROADMAP.md) and [geographic provider evaluation](docs/GEOGRAPHIC_PROVIDERS.md) for planned releases and future data sources.

## License

Extension source: [GPL-3.0](LICENSE). Elevation and imagery retain their source attribution and terms. Mapzen data and its regional attribution are documented by the [Terrain Tiles open-data registry](https://registry.opendata.aws/terrain-tiles/) and [Tilezen attribution list](https://github.com/tilezen/joerd/blob/master/docs/attribution.md).
