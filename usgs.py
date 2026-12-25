"""TNM product discovery and native GeoTIFF DEM providers (optional dependencies)."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
from time import perf_counter
from math import ceil, floor, fsum, hypot, isfinite, ulp
from pathlib import Path
import platform
import struct
import sys
from urllib.parse import urlencode, urlsplit

from .dem_http import RangeBudget, RangeFS, request
from .imagery import check_cancel
from .dem_base import DEMPlan, DEMProvider
from .terrain import DEFAULT_CHUNK_CELLS, ElevationGrid, SourceInfo, TerrainLimits, plan_terrain

API = "https://tnmaccess.nationalmap.gov/api/v1/products"
DATASETS = {"PROJECT": "Digital Elevation Model (DEM) 1 meter",
            "S1M": "Seamless 1-m DEM (S1M)",
            "10M": "National Elevation Dataset (NED) 1/3 arc-second"}
MAX_PRODUCTS = 32
MAX_SOURCE_PIXELS = 4_000_000
MAX_STREAM_SOURCE_PIXELS = 64_000_000
RASTER_CACHE_BYTES = 16_000_000


def dependencies():
    try:
        import numpy as np
        import rasterio
        import pyproj
        for package, minimum in ((rasterio, (1, 4)), (pyproj, (3, 5))):
            version = tuple(int(part) for part in package.__version__.split(".")[:2])
            if version < minimum:
                raise ValueError(f"{package.__name__} {package.__version__} lacks required GeoTIFF/CRS features")
    except (ImportError, OSError, ValueError) as exc:
        abi = f"CPython {sys.version_info.major}.{sys.version_info.minor}, {platform.machine()}, {struct.calcsize('P') * 8}-bit"
        raise ValueError(f"Cannot load GeoTIFF dependencies for Blender's Python ({abi}): {exc}. "
                         "Use matching NumPy, Rasterio 1.4.4 and pyproj 3.7.2 binary wheels; "
                         "see docs/TERRAIN_M2_0.4.0.md. Mapzen remains available.") from exc
    pyproj.network.set_network_enabled(False)
    return np, rasterio, pyproj


@dataclass(frozen=True)
class Product:
    id: str
    title: str
    url: str
    bounds: tuple
    dataset: str
    metadata_url: str = ""
    body: str = ""
    updated: str = ""


@dataclass(frozen=True)
class Coverage:
    status: str
    message: str
    products: tuple = ()


class CoverageError(ValueError):
    def __init__(self, coverage):
        super().__init__(coverage.message)
        self.coverage = coverage


def intersects(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def covers(bounds, rectangles):
    """Exact rectangle union sweep, including interior gaps (catalog precheck)."""
    west, south, east, north = bounds
    rectangles = [r for r in rectangles if intersects(bounds, r)]
    xs = sorted({west, east, *(max(west, min(east, x)) for r in rectangles for x in (r[0], r[2]))})
    for left, right in zip(xs, xs[1:]):
        x = (left + right) / 2
        top = south
        for bottom, end in sorted((r[1], r[3]) for r in rectangles if r[0] <= x <= r[2]):
            if bottom > top + 1e-12:
                break
            top = max(top, end)
        if top < north - 1e-12:
            return False
    return bool(rectangles)


def product_from_item(item, dataset):
    try:
        box = item["boundingBox"]
        bounds = tuple(float(box[k]) for k in ("minX", "minY", "maxX", "maxY"))
        url = item.get("downloadURLRaster") or (item.get("urls") or {}).get("TIFF") or item["downloadURL"]
        parsed = urlsplit(url)
        # Catalog URLs are data, never arbitrary local GDAL/VSI paths.
        if (parsed.scheme != "https" or parsed.hostname not in {"prd-tnm.s3.amazonaws.com", "prd-tnm.s3.us-west-2.amazonaws.com"}
                or not parsed.path.lower().endswith((".tif", ".tiff"))):
            return None
        if (not all(isfinite(v) for v in bounds) or not -180 <= bounds[0] < bounds[2] <= 180
                or not -90 <= bounds[1] < bounds[3] <= 90):
            raise ValueError("Invalid product bounds")
        return Product(str(item["sourceId"]), str(item["title"]), url, bounds, dataset,
                       item.get("metaUrl", ""), item.get("body", ""),
                       item.get("publicationDate", "") + " " + item.get("lastUpdated", ""))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("TNM returned malformed elevation product metadata") from exc


def query_products(area, dataset, stop=None):
    products, offset = [], 0
    for page in range(8):
        check_cancel(stop)
        query = urlencode({"datasets": DATASETS[dataset], "bbox": ",".join(map(str, area.bounds)),
                           "prodFormats": "GeoTIFF", "max": 100, "offset": offset, "outputFormat": "JSON"})
        raw, _, _ = request(f"{API}?{query}", stop)
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict) or obj.get("errors") or not isinstance(obj.get("items"), list):
                raise ValueError("TNM response contains errors or lacks items")
            total = obj["total"]
            if not isinstance(total, int) or total < 0 or total > 800:
                raise ValueError("TNM search is too large; reduce the site")
            for item in obj["items"]:
                product = product_from_item(item, dataset)
                if product and intersects(area.bounds, product.bounds):
                    products.append(product)
            offset += len(obj["items"])
            if offset >= total:
                return tuple({p.url: p for p in products}.values())
            if not obj["items"]:
                raise ValueError("TNM pagination ended before all products were received")
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid TNM Access API response") from exc
    raise ValueError("TNM pagination limit reached; reduce the site")


def discover(area, dataset="PROJECT", stop=None):
    area.validate()
    try:
        products = query_products(area, dataset, stop)
        if products:
            complete = covers(area.bounds, [p.bounds for p in products])
            return Coverage("CANDIDATE" if complete else "PARTIAL",
                            ("Catalog footprint covered; native raster validation required" if complete else
                             "Partial catalog coverage: selected USGS product footprints do not cover the site"), products)
        if dataset != "10M":
            lower = query_products(area, "10M", stop)
            if lower and covers(area.bounds, [p.bounds for p in lower]):
                return Coverage("LOWER", "Lower-resolution 1/3 arc-second catalog footprints cover the site; "
                                "select that product explicitly to verify raster coverage", lower)
            if lower:
                return Coverage("LOWER_PARTIAL", "No selected product covers this site. Lower-resolution "
                                "1/3 arc-second catalog footprints intersect only part of it", lower)
        return Coverage("NONE", "No supported catalog coverage for this product; check another USGS product or choose Mapzen explicitly")
    except ValueError as exc:
        check_cancel(stop)
        return Coverage("FAILED", f"Catalog lookup unavailable or inconclusive: {exc}")


def _unit(unit):
    unit = (unit or "").lower().strip().replace("_", " ")
    if unit in {"m", "meter", "meters", "metre", "metres"}:
        return 1.0, "meters"
    if unit in {"ft", "foot", "feet", "international foot"}:
        return .3048, "international feet"
    if unit in {"us survey foot", "us survey feet", "foot us", "ftus"}:
        return 1200 / 3937, "US survey feet"
    raise ValueError("DEM elevation units are missing or unsupported; select the documented units for a local GeoTIFF")


def _datum(text):
    upper = text.upper()
    for tokens, name in ((('NAVD88', 'NAVD 88', 'NORTH AMERICAN VERTICAL DATUM OF 1988'), 'NAVD88'),
                         (('NGVD29', 'NGVD 29', 'NATIONAL GEODETIC VERTICAL DATUM OF 1929'), 'NGVD29'),
                         (('PRVD02',), 'PRVD02'), (('GUVD04',), 'GUVD04')):
        if any(token in upper for token in tokens):
            return name
    return text.strip()


def inspect_raster(src, product, area, datum_override="", unit_override=""):
    np, _, pyproj = dependencies()
    if src.driver != "GTiff" or src.count != 1 or not src.crs or src.width < 2 or src.height < 2:
        raise ValueError("DEM must be a single-band georeferenced GeoTIFF with a horizontal CRS")
    if src.gcps[0] or src.rpcs:
        raise ValueError("DEM needs an affine GeoTIFF transform; GCP/RPC rasters are unsupported")
    crs = pyproj.CRS.from_wkt(src.crs.to_wkt())
    horizontal = crs.to_2d()
    if not (horizontal.is_projected or horizontal.is_geographic):
        raise ValueError("Unsupported horizontal DEM CRS")
    if horizontal.is_geographic and any(axis.unit_name.lower() != "degree" for axis in horizontal.axis_info[:2]):
        raise ValueError("Geographic DEM angular units must be degrees; reproject this raster externally")
    transform = src.transform
    if not all(isfinite(v) for v in transform) or abs(transform.determinant) < 1e-20:
        raise ValueError("Invalid DEM affine transform")
    # Avoid hidden ballpark datum transformations and network grid downloads.
    to_native = pyproj.Transformer.from_crs(4326, horizontal, always_xy=True, allow_ballpark=False, only_best=True)
    to_geo = pyproj.Transformer.from_crs(horizontal, 4326, always_xy=True, allow_ballpark=False, only_best=True)
    x, y = to_native.transform(area.longitude, area.latitude, errcheck=True)
    try:
        operation = to_native.get_last_used_operation()
    except pyproj.exceptions.ProjError:
        operation = to_native
    if horizontal.is_projected:
        factor = horizontal.axis_info[0].unit_conversion_factor
        resolution = (hypot(transform.a, transform.d) * factor, hypot(transform.b, transform.e) * factor)
    else:
        # Geographic source spacing varies with latitude: retain both measured axes.
        geod = horizontal.get_geod()
        resolution = (abs(geod.inv(x, y, x + transform.a, y + transform.d)[2]),
                      abs(geod.inv(x, y, x + transform.b, y + transform.e)[2]))
    tags = {**src.tags(), **src.tags(1)}
    verticals = [sub for sub in crs.sub_crs_list if sub.is_vertical]
    vertical = verticals[0] if verticals else (crs if crs.is_vertical else None)
    raster_datum = _datum(vertical.name if vertical else tags.get("VERTICAL_DATUM", ""))
    # TNM's per-product description is recorded as the datum/unit evidence,
    # rather than assuming every USGS tile uses CONUS's datum.
    body_datum = _datum(product.body) if product and any(t in product.body.upper() for t in
                    ('NAVD88', 'NAVD 88', 'NORTH AMERICAN VERTICAL DATUM OF 1988', 'PRVD02', 'GUVD04', 'NGVD29')) else ""
    if (product and "over the conterminous" in product.body.lower()
            and not (-125 < area.longitude < -66 and 24 < area.latitude < 50)):
        body_datum = ""  # A CONUS-specific catalog statement does not establish another region's datum.
    datum = raster_datum or body_datum or _datum(datum_override)
    if not datum:
        raise ValueError("Source vertical datum is missing; use Local GeoTIFF and enter its documented vertical datum")
    if raster_datum and body_datum and raster_datum != body_datum:
        raise ValueError("Raster and TNM vertical datums disagree; import rejected")
    declared_unit = src.units[0] or tags.get("UNITTYPE", "") or (vertical.axis_info[0].unit_name if vertical else "")
    if not declared_unit and product and ("elevation values are in meters" in product.body.lower() or
                                         "vertical units in meters" in product.body.lower()):
        declared_unit = "meters"
    factor, unit = _unit(declared_unit or unit_override)
    if declared_unit and unit_override and _unit(unit_override)[0] != factor:
        raise ValueError("Local elevation-unit override disagrees with raster metadata")
    if datum_override and _datum(datum_override) != datum:
        raise ValueError("Local vertical-datum override disagrees with raster metadata")
    scale, offset = float(src.scales[0]), float(src.offsets[0])
    if not isfinite(scale) or scale <= 0 or not isfinite(offset):
        raise ValueError("Invalid DEM elevation scale/offset")
    record = {"id": product.id if product else Path(src.name).name,
              "title": product.title if product else Path(src.name).name,
              "url": product.url if product else str(Path(src.name).resolve()),
              "metadata_url": product.metadata_url if product else "",
              "dataset": product.dataset if product else "local",
              "catalog_description": product.body if product else "",
              "crs": crs.to_wkt(), "horizontal_crs": horizontal.to_string(),
              "horizontal_operation": operation.description, "horizontal_accuracy_m": operation.accuracy,
              "transform": list(transform)[:6], "width": src.width, "height": src.height,
              "raster_spacing_xy_m": resolution, "vertical_datum": datum, "elevation_unit": unit,
              "datum_evidence": "raster CRS/tags" if raster_datum else "TNM per-product body" if body_datum else "user declaration",
              "unit_evidence": "raster/TNM metadata" if declared_unit else "user declaration",
              "scale": scale, "offset": offset, "nodata": str(src.nodata),
              "layout": src.tags(ns="IMAGE_STRUCTURE").get("LAYOUT", "GeoTIFF"), "blocks": src.block_shapes}
    return record, to_native, to_geo, factor


# A PROJECT header can carry sub-millimeter coordinate quantization well
# beyond binary64 roundoff. Bound it by one projected XY resolution unit
# (0.1 mm), only on the independent 3DEP 10 km tile grid. See Terrain M3.
PROJECT_XY_M = 0.0001
# No raster may spend more of a cell on numerical uncertainty than
# the projected XY precision above spends on a one-meter cell.
MAX_GRID_ERROR_PX = PROJECT_XY_M / 1.0


def _project_grid(src, record):
    """Recognize the projected 10 km index and six-cell collar of a 1 m product."""
    t = src.transform
    if (record["dataset"] != "PROJECT" or (src.width, src.height) != (10012, 10012)
            or (t.a, t.b, t.d, t.e) != (1, 0, 0, -1)
            or not src.crs.is_projected or src.crs.linear_units_factor[1] != 1):
        return False
    return all(abs(v - round(v / 10000) * 10000) <= PROJECT_XY_M
               for v in (t.c + 6, t.f - 6))


def _grid_offset(ref, src, project_grid=False):
    """Return a validated integer translation, or None for a different lattice.

    Solve on relative origins to avoid subtracting large transformed coordinates.
    Bound rounding of the two origins and forward affine evaluation in native
    units. Check both axes in pixels, including accumulated basis error at
    the far edges. Never let poorly conditioned transforms widen the test.
    """
    if ref.crs != src.crs:
        return None
    t, u = ref.transform, src.transform
    dx, dy = u.c - t.c, u.f - t.f
    col = (t.e * dx - t.b * dy) / t.determinant
    row = (t.a * dy - t.d * dx) / t.determinant
    if not isfinite(col) or not isfinite(row):
        return None
    col, row = round(col), round(row)
    errors, bounds = [], []
    for a, b, c, p, q, r in ((t.a, t.b, t.c, u.a, u.b, u.c),
                             (t.d, t.e, t.f, u.d, u.e, u.f)):
        # One ulp per encoded value and rounded product. Different step
        # lengths/shears must agree to storage precision, even on tiny tiles.
        if abs(a - p) > ulp(a) + ulp(p) or abs(b - q) > ulp(b) + ulp(q):
            return None
        x, y = a * col, b * row
        residual = abs(fsum((r, -c, -x, -y)))
        drift = abs(a - p) * src.width + abs(b - q) * src.height
        rounding = ulp(c) + ulp(r) + ulp(x) + ulp(y) + abs(col) * ulp(a) + abs(row) * ulp(b)
        if residual > rounding + (PROJECT_XY_M if project_grid else 0):
            return None
        errors.append(residual + drift)
        bounds.append(rounding + drift)
    # Reject ambiguous input precision as well as actual displacement.
    for ex, ey in (errors, bounds):
        if max(abs(t.e)*ex + abs(t.b)*ey, abs(t.d)*ex + abs(t.a)*ey) > abs(t.determinant) * MAX_GRID_ERROR_PX:
            return None
    return col, row


def _raster_windows(plan, paths, regions, stop, progress, datum_override, unit_override, provider,
                    streaming, verify_only=False, metadata=None, metrics=None):
    """Open each selected raster once. Read a fresh mosaic with halo per region."""
    np, rasterio, _ = dependencies()
    area = plan.area
    records, groups = [], []
    metrics = metrics if metrics is not None else {}
    with ExitStack() as stack:
        stack.enter_context(rasterio.Env(GDAL_CACHEMAX=RASTER_CACHE_BYTES, GDAL_NUM_THREADS="1"))
        started = perf_counter()
        for path, product, opener in paths:
            check_cancel(stop)
            kwargs = {"opener": opener} if opener else {}
            try:
                src = stack.enter_context(rasterio.open(str(path), **kwargs))
            except rasterio.errors.RasterioIOError as exc:
                check_cancel(stop)
                raise ValueError(f"Could not open DEM as GeoTIFF/COG: {exc}") from exc
            record, forward, reverse, unit = inspect_raster(src, product, area, datum_override, unit_override)
            records.append(record)
            project_grid = _project_grid(src, record)
            for candidate in groups:
                ref = candidate["src"]
                offset = _grid_offset(ref, src, project_grid and candidate["project_grid"])
                if offset is not None:
                    group = candidate
                    break
                if ref.crs == src.crs and record["dataset"] == "PROJECT":
                    raise ValueError("Incompatible USGS project grids: check resolution, rotation and tile origins")
            else:
                offset = (0, 0)
                group = {"src": src, "forward": forward, "reverse": reverse, "members": [],
                         "project_grid": project_grid}
                groups.append(group)
            record["grid_offset_px"] = offset
            group["members"].append((src, record, unit))
        if not records:
            raise ValueError("No supported GeoTIFF DEM selected")
        if len({r["vertical_datum"] for r in records}) != 1:
            raise ValueError("Incompatible vertical datums; no verified datum conversion is available")
        resolution = max(max(r["raster_spacing_xy_m"]) for r in records)
        project = provider == "usgs_3dep" and all(r["dataset"] == "PROJECT" for r in records)
        source = SourceInfo(native_resolution_m=resolution if project else None, vertical_datum=records[0]["vertical_datum"],
                            description="USGS 3DEP DEM" if provider=="usgs_3dep" else "Local GeoTIFF DEM (user-supplied provenance)",
                            horizontal_crs="; ".join(sorted({r["horizontal_crs"] for r in records})), products=tuple(records),
                            raster_spacing_m=resolution,
                            upstream_detail="USGS project 1 m product" if project else "Upstream detail unverified")
        sx, sy = plan.spacing
        notices = (f"Delivered raster spacing up to {resolution:.3f} m; mesh {sx:.3f} × {sy:.3f} m "
                   f"(requested {plan.requested_spacing_m:g} m); bilinear resampling",
                   f"Vertical datum: {source.vertical_datum}; elevations converted to meters; no vertical datum transformation",
                   "Project seams and WGS84 local-coordinate approximation are not survey-grade alignment")
        if metadata:
            source, notices = metadata(source, notices)
        metrics["raster_headers"] = perf_counter() - started
        for index, (chunk, region) in enumerate(regions, 1):
            check_cancel(stop)
            longitudes, latitudes = plan.coordinates(region)
            elevations = None if verify_only else np.empty((len(latitudes), len(longitudes)), dtype="float64")
            _read_region(np, groups, longitudes, latitudes, elevations, plan, streaming, stop,
                         None if streaming else progress, metrics)
            if streaming:
                progress(index, plan.chunk_count)
            if verify_only:
                yield chunk, source
            else:
                yield chunk, ElevationGrid(longitudes, latitudes, elevations, provider, source=source,
                                           requested_spacing_m=plan.requested_spacing_m, resampled=True,
                                           notices=notices)
            del elevations


def _read_region(np, groups, longitudes, latitudes, output, plan, streaming, stop, progress, metrics):
    check_cancel(stop)
    started = perf_counter()
    bounds = (longitudes[0], latitudes[-1], longitudes[-1], latitudes[0])
    windows = [_native_window(group, bounds) for group in groups]
    samples = sum((right-left)*(bottom-top) for left, top, right, bottom in windows)
    workspace = RASTER_CACHE_BYTES + samples * 58
    metrics["source_window_planning"] = metrics.get("source_window_planning", 0) + perf_counter() - started
    if streaming and (samples > MAX_SOURCE_PIXELS or plan.streaming_memory_mb(workspace) > plan.limits.max_memory_mb):
        # Fine rasters under coarse meshes can need more support than one mesh
        # chunk's nominal window. Split I/O, keeping the same global vertices.
        columns, rows = len(longitudes), len(latitudes)
        if columns > 2 and (columns * plan.spacing[0] >= rows * plan.spacing[1] or rows <= 2):
            middle = columns // 2
            _read_region(np, groups, longitudes[:middle+1], latitudes,
                         None if output is None else output[:, :middle+1], plan, streaming, stop, progress, metrics)
            _read_region(np, groups, longitudes[middle:], latitudes,
                         None if output is None else output[:, middle:], plan, streaming, stop, progress, metrics)
            return
        if rows > 2:
            middle = rows // 2
            _read_region(np, groups, longitudes, latitudes[:middle+1],
                         None if output is None else output[:middle+1], plan, streaming, stop, progress, metrics)
            _read_region(np, groups, longitudes, latitudes[middle:],
                         None if output is None else output[middle:], plan, streaming, stop, progress, metrics)
            return
    if samples > MAX_SOURCE_PIXELS:
        raise ValueError("Native DEM windows exceed 4,000,000 support pixels; reduce the footprint or use a coarser source")
    if streaming:
        plan.enforce_streaming(workspace)
        total = metrics.get("native_support_pixel_visits", 0) + samples
        if total > MAX_STREAM_SOURCE_PIXELS:
            raise ValueError("DEM exceeds the 64,000,000 native pixel visit budget; reduce the footprint")
        metrics["native_support_pixel_visits"] = total
        metrics["peak_provider_workspace_mb"] = max(metrics.get("peak_provider_workspace_mb", 0), workspace / 1_000_000)
    else:
        plan.enforce(samples, single_mesh=True)
    started = perf_counter()
    mosaics = [_read_window(np, group, window, stop) for group, window in zip(groups, windows)]
    metrics["raster_decode"] = metrics.get("raster_decode", 0) + perf_counter() - started
    _interpolate_window(np, groups, windows, mosaics, longitudes, latitudes, stop, progress, output, metrics)
    started = perf_counter()
    _validate_native(np, groups, windows, mosaics, bounds, stop)
    metrics["native_validation"] = metrics.get("native_validation", 0) + perf_counter() - started


def _native_window(group, bounds):
    w, s, e, n = bounds
    steps = [i / 64 for i in range(65)]
    horizontal = [w + (e-w)*step for step in steps]
    vertical = [s + (n-s)*step for step in steps]
    x, y = group["forward"].transform(horizontal * 2 + [w]*65 + [e]*65,
                                      [s]*65 + [n]*65 + vertical * 2, errcheck=True)
    inv = ~group["src"].transform
    columns = [inv.a*a + inv.b*b + inv.c for a, b in zip(x, y)]
    rows = [inv.d*a + inv.e*b + inv.f for a, b in zip(x, y)]
    return floor(min(columns))-2, floor(min(rows))-2, ceil(max(columns))+2, ceil(max(rows))+2


def _read_window(np, group, window, stop):
    from rasterio.windows import Window
    left, top, right, bottom = window
    mosaic = np.full((bottom-top, right-left), np.nan, dtype="float64")
    for src, record, unit in group["members"]:
        check_cancel(stop)
        dx, dy = record["grid_offset_px"]
        x0, y0, x1, y1 = max(left,dx), max(top,dy), min(right,dx+src.width), min(bottom,dy+src.height)
        if x1 <= x0 or y1 <= y0:
            continue
        if max(h*w for h,w in src.block_shapes) > MAX_SOURCE_PIXELS:
            raise ValueError("DEM storage block exceeds decode budget; retile locally as a COG")
        data = src.read(1, window=Window(x0-dx,y0-dy,x1-x0,y1-y0), masked=True, out_dtype="float64")
        values = (data.filled(np.nan) * record["scale"] + record["offset"]) * unit
        target = mosaic[y0-top:y1-top,x0-left:x1-left]
        # Newest product first; valid older neighbors may fill NoData.
        use = ~np.isfinite(target) & np.isfinite(values)
        target[use] = values[use]
    return mosaic


def _interpolate_window(np, groups, windows, mosaics, longitudes, latitudes, stop, progress,
                        elevations, metrics):
    # Fixed-size row batches limit CRS scratch data and give cancellation points.
    for start in range(0, len(latitudes), 16):
        check_cancel(stop)
        batch = latitudes[start:start+16]
        lon = np.tile(longitudes, len(batch))
        lat = np.repeat(batch, len(longitudes))
        result = np.full(len(lon), np.nan)
        for group, (left, top, _, _), data in zip(groups, windows, mosaics):
            started = perf_counter()
            x, y = group["forward"].transform(lon, lat, errcheck=True)
            metrics["crs"] = metrics.get("crs", 0) + perf_counter() - started
            started = perf_counter()
            inv = ~group["src"].transform
            # Work in global pixel indices to keep weights invariant across windows.
            c = inv.a*x + inv.b*y + inv.c - .5
            r = inv.d*x + inv.e*y + inv.f - .5
            ci, ri = np.floor(c).astype(int), np.floor(r).astype(int)
            inside = (ci>=left)&(ri>=top)&(ci+1<left+data.shape[1])&(ri+1<top+data.shape[0])
            indices = np.flatnonzero(inside & ~np.isfinite(result))
            a, b = ci[indices]-left, ri[indices]-top
            fx, fy = c[indices]-ci[indices], r[indices]-ri[indices]
            samples = np.stack((data[b,a],data[b,a+1],data[b+1,a],data[b+1,a+1]))
            weights = np.stack(((1-fx)*(1-fy),fx*(1-fy),(1-fx)*fy,fx*fy))
            # No normalization around NoData, including across mosaic seams.
            valid = np.all(np.isfinite(samples) | (weights<1e-9),axis=0)
            values = np.sum(np.where(weights<1e-9,0,samples)*weights,axis=0)
            result[indices[valid]] = values[valid]
            metrics["interpolation"] = metrics.get("interpolation", 0) + perf_counter() - started
        if not np.all(np.isfinite(result)):
            raise CoverageError(Coverage("RASTER_GAP", "Raster coverage or NoData "
                                         "prevents complete interpolation; reduce/move the footprint or select other DEMs"))
        if elevations is not None:
            elevations[start:start+len(batch)] = result.reshape(len(batch), len(longitudes))
        if progress is not None:
            progress(start + len(batch), len(latitudes))


def _validate_native(np, groups, windows, mosaics, bounds, stop):
    # Coarse output must not conceal source holes. Incompatible lattices
    # retain the established conservative native-coverage rule.
    w, s, e, n = bounds
    for group, (left, top, _, _), data in zip(groups, windows, mosaics):
        t = group["src"].transform
        for row in range(data.shape[0]):
            check_cancel(stop)
            bad = np.flatnonzero(~np.isfinite(data[row]))
            if not len(bad):
                continue
            cols, rr = bad + left + .5, row + top + .5
            lon, lat = group["reverse"].transform(t.a*cols+t.b*rr+t.c,t.d*cols+t.e*rr+t.f,errcheck=True)
            if np.any((lon>=w)&(lon<=e)&(lat>=s)&(lat<=n)):
                raise CoverageError(Coverage("NODATA", "Raster samples cover the output lattice, but native NoData "
                                             "inside the footprint prevents a complete import"))


def raster_grid(area, paths, sampling_m=10, limits=None, stop=None, progress=lambda done, total: None,
                datum_override="", unit_override="", provider="local_geotiff", verify_only=False):
    """Compatibility API for consumers of a single, bounded elevation grid."""
    plan = plan_terrain(area, sampling_m, limits)
    plan.enforce(single_mesh=True)
    with ExitStack() as stack:
        windows = _raster_windows(plan, paths, [(None, None)], stop, progress, datum_override,
                                  unit_override, provider, False, verify_only)
        stack.callback(windows.close)
        _, result = next(windows)
        if not verify_only:
            result.elevations = result.elevations.tolist()
            result.validate()
        return result


def _stream_raster(plan, paths, progress, stop, datum="", unit="", provider="local_geotiff",
                   metadata=None, verify_only=False, metrics=None):
    plan.enforce_streaming(RASTER_CACHE_BYTES)
    regions = ((chunk, plan.halo(chunk)) for chunk in plan.chunks())
    yield from _raster_windows(plan, paths, regions, stop, progress, datum, unit,
                               provider, True, verify_only, metadata, metrics)


class USGS3DEPProvider(DEMProvider):
    id = "usgs_3dep"

    def __init__(self, cache_dir, sampling_m=10, dataset="PROJECT", limits=None):
        self.cache_dir,self.sampling_m,self.dataset = Path(cache_dir),sampling_m,dataset
        self.limits = limits or TerrainLimits()
        if dataset not in DATASETS:
            raise ValueError("Choose project 1 m, S1M, or 1/3 arc-second USGS DEM")

    @classmethod
    def from_options(cls, options):
        return cls(Path(options["cache_dir"])/"usgs_3dep",options["sampling_m"],options.get("usgs_dataset","PROJECT"),
                   TerrainLimits(options.get("max_terrain_vertices",1_100_000), options.get("terrain_memory_mb",1024),
                                 options.get("chunk_cells", DEFAULT_CHUNK_CELLS)))

    def plan(self, area):
        area.validate()
        return DEMPlan(0,SourceInfo(description="USGS catalog/raster validation pending"))

    def _paths(self, area, stop):
        coverage = discover(area,self.dataset,stop)
        if coverage.status != "CANDIDATE":
            raise CoverageError(coverage)
        products = sorted(coverage.products,key=lambda p:(p.updated,p.id),reverse=True)
        # Identical URLs describe the same bytes. Identical bounding boxes may
        # describe different grids, masks or revisions and must reach inspection.
        selected = {}
        for product in products:
            selected.setdefault(product.url, product)
        if len(selected)>MAX_PRODUCTS:
            raise ValueError("USGS product count exceeds 32; reduce the site")
        budget = RangeBudget()
        return [(p.url,p,RangeFS(p.url,self.cache_dir,stop,budget)) for p in selected.values()]

    def _metadata(self, source, notices):
        if self.dataset != "10M" and not all(.99 <= axis <= 1.01 for product in source.products
                                             for axis in product["raster_spacing_xy_m"]):
            raise ValueError("Selected 1 m catalog product does not have verified 1 m delivered raster spacing")
        if self.dataset == "S1M":
            lineage = "S1M may contain lower-resolution backfill and blending; spatial lineage unverified"
            source = replace(source, native_resolution_m=None, tile_spacing_m=source.raster_spacing_m,
                             description="USGS S1M 1 m delivered raster grid", upstream_detail=lineage)
            notices += (lineage,)
        elif self.dataset == "10M":
            lineage = "Seamless 1/3 arc-second product; upstream source detail varies"
            source = replace(source, upstream_detail=lineage)
            notices += (lineage,)
        return source, notices

    def _read(self, area, progress, stop, verify_only):
        self.plan(area)
        plan_terrain(area, self.sampling_m, self.limits).enforce(single_mesh=True)
        _, rasterio, pyproj = dependencies()
        check_cancel(stop)
        progress(0, 1)
        try:
            result = raster_grid(area, self._paths(area, stop), self.sampling_m, self.limits, stop, progress,
                                 provider=self.id, verify_only=verify_only)
            if verify_only:
                return self._metadata(result, ())[0]
            source, notices = self._metadata(result.source, result.notices)
            return replace(result, source=source, notices=notices)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            check_cancel(stop)
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc
        except Exception:
            check_cancel(stop)
            raise

    def stream_workspace(self, plan):
        return RASTER_CACHE_BYTES

    def iter_windows(self, plan, progress=lambda done, total: None, stop=None, *, metrics=None, verify_only=False):
        _, rasterio, pyproj = dependencies()
        check_cancel(stop)
        progress(0, plan.chunk_count)
        started = perf_counter()
        paths = self._paths(plan.area, stop)
        if metrics is not None:
            metrics["discovery"] = perf_counter() - started
        try:
            yield from _stream_raster(plan, paths, progress, stop, provider=self.id, metadata=self._metadata,
                                      verify_only=verify_only, metrics=metrics)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            check_cancel(stop)
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc
        except Exception:
            check_cancel(stop)
            raise

    def fetch(self, area, progress=lambda done,total:None, stop=None):
        return self._read(area, progress, stop, verify_only=False)

    def check_coverage(self, area, stop=None):
        try:
            # Validate native coverage and all output kernels without storing a
            # second mesh-sized grid. Import revalidates and can reuse the bytes.
            plan = plan_terrain(area, self.sampling_m, self.limits)
            source = None
            for _, source in self.iter_windows(plan, stop=stop, verify_only=True):
                pass
            label = {"PROJECT": ("NATIVE_1M", "Native 1-meter DEM available"),
                     "S1M": ("GRID", "S1M delivered raster coverage verified; native input detail unverified"),
                     "10M": ("VERIFIED_LOWER", "Lower-resolution 1/3 arc-second raster coverage verified")}
            status, message = label[self.dataset]
            return Coverage(status, f"{message} · delivered cells up to {source.raster_spacing_m:.3f} m · "
                                    f"{source.vertical_datum}")
        except CoverageError as exc:
            check_cancel(stop)
            return exc.coverage
        except Exception as exc:
            check_cancel(stop)
            return Coverage("INCONCLUSIVE", f"Raster coverage unverified: {exc}")


class LocalGeoTIFFProvider(DEMProvider):
    id = "local_geotiff"

    @classmethod
    def from_options(cls, options):
        return cls(options.get("local_dem",""),options["sampling_m"],options.get("dem_vertical_datum",""),
                   options.get("dem_elevation_unit",""),
                   TerrainLimits(options.get("max_terrain_vertices",1_100_000), options.get("terrain_memory_mb",1024),
                                 options.get("chunk_cells", DEFAULT_CHUNK_CELLS)))

    def __init__(self, paths, sampling_m=10, vertical_datum="", elevation_unit="", limits=None):
        self.paths = [Path(p.strip()) for p in paths.split("|") if p.strip()]
        self.sampling_m,self.datum,self.unit,self.limits = sampling_m,vertical_datum,elevation_unit,limits

    def plan(self, area):
        area.validate()
        if not self.paths or len(self.paths)>MAX_PRODUCTS or any(not p.is_file() for p in self.paths):
            raise ValueError("Choose up to 32 existing local GeoTIFFs (separate adjacent paths with |)")
        return DEMPlan(0,SourceInfo(description="Local GeoTIFF metadata pending inspection"))

    def fetch(self, area, progress=lambda done,total:None, stop=None):
        self.plan(area)
        _, rasterio, pyproj = dependencies()
        try:
            return raster_grid(area,[(p,None,None) for p in self.paths],self.sampling_m,self.limits,stop,progress,
                               self.datum,self.unit,self.id)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc

    def stream_workspace(self, plan):
        self.plan(plan.area)
        return RASTER_CACHE_BYTES

    def iter_windows(self, plan, progress=lambda done, total: None, stop=None, *, metrics=None):
        self.plan(plan.area)
        _, rasterio, pyproj = dependencies()
        try:
            yield from _stream_raster(plan, [(p, None, None) for p in self.paths], progress, stop,
                                      self.datum, self.unit, self.id, metrics=metrics)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc
