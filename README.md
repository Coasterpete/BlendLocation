# BlendLocation 0.3.0

BlendLocation is a GPL-3.0 extension for Blender **5.2.2+** that creates editable geographic sites: real elevation terrain, geographically aligned aerial materials, persistent site metadata, boundaries, measurements and contour lines. No paid mapping account, external GIS application or additional Python package is required for the online workflow.

## Install and create a site

1. In Blender, use **Preferences → Get Extensions → Install from Disk** and choose `dist/blendlocation-0.3.0.zip`.
2. Open **3D View → N sidebar → BlendLocation**. Use a scene with **Unit Scale = 1**; one Blender unit represents one meter.
3. In **Location**, open **Add Location**. Draw a rectangle, move it by dragging inside, resize its corners, pan with middle/right drag, and zoom with the mouse wheel. OSM street maps and USGS aerial previews remain available. Numerical latitude, longitude, width and height are also supported.
4. In **Terrain**, choose Mapzen and a sampling setting. In **Imagery**, choose USGS NAIP Plus, Ohio OSIP, a local georeferenced PNG, or DEM only. Texture quality and terrain sampling are independent.
5. Use **Check Selection Coverage** for an online catalog check. Selection estimates show texture dimensions, bounded export count, effective pixel size and approximate working memory. Coverage intersection does not guarantee imagery at every pixel; alpha coverage is measured during import.
6. In the picker, **Confirm** copies the footprint into Location; **Import Site** confirms and creates terrain and imagery together. **Cancel / Esc** discards the picker footprint. **Create Geographic Site** also works directly from numerical input.
7. Switch the viewport to **Material Preview** or **Rendered** to see the aerial material on the actual terrain. Solid viewport mode does not show image textures.

GUI acquisition runs in a background worker. The main thread displays tile progress and commits the completed Blender data. Use **Cancel Acquisition** or **Esc** before commit to leave the scene unchanged; an in-flight HTTP request can take up to its timeout to stop. Python `EXEC_DEFAULT` calls run synchronously for scripting and headless tests.

## Manage a site

Select **Active site** at the top of the sidebar. Each site is an ordinary Blender collection containing **Terrain**, **Geographic references**, **Site boundaries** and **Development**. The reference collection contains a geographic-origin axes object. Sites receive a persistent UUID; source terrain and imagery have independent revision counters.

- **Import / Replace Site Imagery** uses the active site's stored origin and footprint. It updates the geographic UV layer and the generated imagery material without rebuilding terrain vertices. Terrain object identity, transforms, modifiers, custom properties, other UV layers and independent objects survive. Existing custom material slots remain available.
- **Replace Source Terrain** replaces source terrain geometry using the active site's footprint and current elevation settings. It preserves the terrain object, transform, modifiers, material slots, site identity, development objects and references. **Edits to terrain vertices, topology and mesh-specific attributes are replaced**; duplicate edited terrain before a source update. Custom polygon material assignments need review after a topology change.
- **Toggle Terrain**, **Toggle Imagery** and **Toggle References / Boundaries** work independently. Imagery visibility changes the generated material, including rendered output.
- **Rename Site** preserves the UUID. **Load Site Footprint into Location** prepares a new import at the same location. **Link Selected Objects to Development** adds collection membership while preserving existing memberships.
- **Pack imagery into .blend** is enabled by default. Packed images survive cache deletion and reopening on another machine. **Pack Site Imagery Now** also packs existing site materials. When packing is disabled, preserve the absolute imagery asset paths or use Blender's normal external-data tools.

New source data is acquired and validated before scene modification. Mesh/material preparation failures roll back the affected data. Existing 0.2.0 terrain collections can be selected and updated; successful updates add stable identity/schema metadata. No RidgePath dependency is introduced. Terrain remains a conventional mesh that supports editing, modifiers, raycasts and downstream terrain tools. `terrain_revision` changes on the site collection and terrain object after a terrain update.

## Boundaries and measurements

In **Site**, leave **Boundary points** empty to create the rectangular site footprint. Or enter a simple polygon as JSON coordinate pairs, for example `[[0,0],[100,0],[100,50],[0,50]]`, using **Local meters** (east, north) or **Latitude / longitude** (WGS84 degrees). Boundary vertices are placed on the actual terrain with a configurable reference lift. Points must lie on the terrain; use normal mesh editing to adjust the resulting closed edge loop.

After editing, return to Object Mode, select the boundary and click **Measure Edited Boundary**. Area is horizontal projected area in square meters and acres; perimeter is horizontal distance. Use a simple, non-self-intersecting single loop. Boundary objects retain numeric measurement properties.

Enter points A/B in local meters or geographic coordinates and click **Measure Actual Terrain**. The extension raycasts the evaluated terrain, including modifiers, and reports horizontal distance, 3D straight-line distance, rise and endpoint grade. **Elevation at 3D Cursor** samples the actual terrain beneath the cursor. **Refresh Elevation Information** updates min/max elevations from evaluated geometry. Display units can be meters or feet; stored measurements remain meters. BVH border sampling allows a millimeter-scale numerical tolerance at mesh edges.

**Generate Contour Lines** intersects evaluated terrain triangles with elevations at the selected interval. The result is ordinary editable mesh edges in Geographic references, marked with their source terrain revision. At most 200 elevation levels and 200,000 segments are allowed. Existing contours/boundaries are retained across source updates; regenerate or adjust them when the source revision changes.

## Imagery sources

### USGS NAIP Plus

Uses the existing [USGS NAIP Plus ImageServer](https://imagery.nationalmap.gov/arcgis/rest/services/USGSNAIPPlus/ImageServer?f=pjson) with its NaturalColor rendering rule. Catalog envelopes are checked per tile. WGS84 `exportImage` requests explicitly disable aspect-ratio adjustment; returned extents, CRS and pixel dimensions must match the request. Available acquisition-date/year fields, catalog names, access time and attribution are recorded. Imagery dates and detail vary; higher requested resolution cannot create source detail.

**Validation limitation:** the USGS catalog endpoint returned repeated HTTP 504/read timeouts during this development pass, including a small point query. Its request, coverage, alignment, retry and cache paths pass offline tests, but a live USGS import could not be confirmed. Failed acquisition leaves the scene intact. Ohio OSIP was validated with real 5 × 5 km imagery and terrain; USGS users may need to retry when its service recovers or supply local imagery.

### Ohio Statewide Imagery Program

The additional provider uses the verified public [Ohio OSIP most-current ImageServer](https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer), documented by the [State of Ohio](https://das.ohio.gov/technology-and-strategy/ogrip/projects/osip). The [service's usage information](https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer/info/iteminfo) permits public use at the user's own risk, with imagery provided as is. Coverage is Ohio; source dates/resolutions vary. Catalog source names are retained; this service does not expose a dedicated acquisition-date field used by this implementation. Server-side reprojection supplies WGS84 imagery, so its native Ohio State Plane CRS is not treated as Blender coordinates.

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

Choose **Offline fixture** terrain and **Offline quadrants** imagery for a network-free test site. The synthetic image has red/green northern quadrants and blue/yellow southern quadrants, making orientation mistakes detectable. No third-party raster is bundled.

## Coordinates, limits and caching

Blender coordinates are X east, Y north, Z source elevation in meters. WGS84 ellipsoid radii at the site center define a reversible local linear metric approximation. The same transform drives terrain, image UVs and geographic tools. This is not a surveyed projected CRS or a vertical-datum conversion. DEM vertical datums and accuracy vary. The UI reports estimated east/west scale variation above 0.1%; curvature, source uncertainty and datum differences still apply. For large/high-latitude sites, use an appropriate external projection workflow when precision matters.

Sites must fit within ±85.0511° latitude, avoid the antimeridian and measure 50–100,000 m along each axis. Mapzen imports sample source pixels just outside the selected bounds and bilinearly interpolate boundary elevations. The mesh therefore respects the exact selected footprint instead of shrinking to interior source pixel centers. Interior samples remain source values. Mesh sampling coarsens automatically to stay within 16 DEM tiles and 512 × 512 support samples; clipping may add two boundary rows/columns. Source pixels are not a guarantee of underlying DEM resolution.

Texture quality requests 4, 2, 1 or 0.5 m/pixel independently of mesh density. Every online image export is at most 1024 × 1024; a site uses at most 64 exports, at most 8192 pixels along either axis, and 1–32 megapixels (16 MP default). The planner reduces quality to fit these limits and reports the resulting resolution. Each export also needs catalog/metadata/image HTTP requests. Acquisition is sequential (one request at a time), retries transient errors at most twice, and bounds imagery responses to 12 MB and metadata to 1 MB. Memory estimates include raster and Blender-image working space but exclude other scene data. No LOD system is required.

Validated imagery tiles are cached for 30 days; **Bypass imagery cache** forces reacquisition. Cache entries include hashes and source metadata. Truncated/corrupt entries are redownloaded; atomic writes preserve prior valid files and remove failed temporary writes. Completed tiles survive cancellation or a later tile failure. Assembled mosaics have content-addressed names and JSON georeferencing sidecars. Missing coverage fails when the whole site is empty; partial imagery retains transparent gaps over a neutral material and reports the covered pixel fraction.

The configurable cache defaults to `%LOCALAPPDATA%/BlendLocation` on Windows, or `$XDG_CACHE_HOME/BlendLocation` / `~/.cache/BlendLocation` elsewhere. DEM, picker previews and site imagery use separate subdirectories. Network-disabled Blender sessions support local imagery, DEM-only offline fixtures and synthetic imagery. An online source currently requires Blender online access even if some tiles are cached.

## Architecture and validation

- `geo.py`, `terrain.py`, `providers.py`, `terrarium.py`: shared metric conversion, validated raster decoding, bounded DEM acquisition and exact-footprint interpolation.
- `imagery.py`: provider interface, export planning, persistent tile cache, north-to-south PNG assembly, local world-file interpretation and geographic UV mapping. Additional authorized providers implement `SiteImageryProvider.fetch` and return `RasterAsset`.
- `acquisition.py`: cancellable, Blender-independent acquisition. `operators.py`: worker/modal bridge, site management, evaluated-mesh sampling, boundary and contour tools.
- `sites.py`: Blender collection organization, metadata/schema, UUID/revisions, transactional mesh/material preparation and replacement.
- `picker.py`, `map_math.py`, `map_imagery.py`: preserved native map picker and separate visible-map providers. `ui.py`: Location, Terrain, Imagery and Site sections.

Run with Python 3.11+ and Blender 5.2.2+ in the 5.2.x line:

```sh
python -m unittest discover -s tests -v
python tools/blender.py build
python tools/blender.py test
python tools/blender.py test --live-provider OHIO
```

The driver searches a portable Blender under `dist/runtime`, PATH and common install locations. Override with `--blender PATH` or `BLENDER_EXECUTABLE`. All Blender preferences, extension repositories and test data use temporary directories inside this project's `dist`; normal Blender preferences and installed extensions are not changed. `build` validates the source manifest, builds the installable ZIP and validates it. `test` installs/enables the ZIP only in that temporary profile, checks 1/2/5/20 km synthetic textured sites, source replacement, identity/modifier preservation, rollback, measurements, contours and registration, then opens the saved file in a separate Blender process after deleting fixture cache images.

The opt-in live acceptance test imports a real northern Ohio 5 km site, packs a 2500 × 2500 image onto Mapzen terrain, replaces imagery while preserving an independent development object, renders a preview and saves/reopens the scene. Artifacts remain under `dist/live-validation`. `tools/live_smoke.py` is an additional opt-in provider-only diagnostic.

See [the implementation report](docs/IMPLEMENTATION_0.3.0.md) and [manual GUI acceptance checks](docs/MANUAL_TESTING.md). Automated tests do not claim GUI picker interaction or RidgePath integration was manually verified in this pass.

## License

Extension source: [GPL-3.0](LICENSE). Elevation and imagery retain their source attribution and terms. Mapzen data and its regional attribution are documented by the [Terrain Tiles open-data registry](https://registry.opendata.aws/terrain-tiles/) and [Tilezen attribution list](https://github.com/tilezen/joerd/blob/master/docs/attribution.md).
