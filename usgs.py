"""TNM product discovery and native GeoTIFF DEM providers (optional dependencies)."""
from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
from math import ceil, floor, hypot, isfinite
from pathlib import Path
import platform
import struct
import sys
from urllib.parse import urlencode, urlsplit

from .dem_http import RangeBudget, RangeFS, request
from .imagery import check_cancel
from .dem_base import DEMPlan, DEMProvider
from .terrain import ElevationGrid, SourceInfo, TerrainLimits, plan_terrain

API = "https://tnmaccess.nationalmap.gov/api/v1/products"
DATASETS = {"PROJECT": "Digital Elevation Model (DEM) 1 meter",
            "S1M": "Seamless 1-m DEM (S1M)",
            "10M": "National Elevation Dataset (NED) 1/3 arc-second"}
MAX_PRODUCTS = 32
MAX_SOURCE_PIXELS = 4_000_000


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


def _perimeter(area):
    w, s, e, n = area.bounds
    points = []
    for i in range(65):
        f = i / 64
        points.extend(((w + (e-w)*f, s), (w + (e-w)*f, n), (w, s+(n-s)*f), (e, s+(n-s)*f)))
    return zip(*points)


def raster_grid(area, paths, sampling_m=10, limits=None, stop=None, progress=lambda done, total: None,
                datum_override="", unit_override="", provider="local_geotiff", verify_only=False):
    """Inspect all headers first, then read bounded native windows and mosaic.

    Same-lattice neighbors share bilinear kernels. Other CRSs/lattices are sampled
    independently; a seam without a complete kernel is rejected, never filled.
    """
    np, rasterio, _ = dependencies()
    from rasterio.windows import Window
    plan = plan_terrain(area, sampling_m, limits)
    plan.enforce(single_mesh=True)
    records, groups = [], []
    with ExitStack() as stack:
        stack.enter_context(rasterio.Env(GDAL_CACHEMAX=16_000_000, GDAL_NUM_THREADS="1"))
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
            group = None
            for candidate in groups:
                ref = candidate["src"]
                t, u = ref.transform, src.transform
                if ref.crs == src.crs and all(abs(a-b) < 1e-9 for a,b in zip((t.a,t.b,t.d,t.e),(u.a,u.b,u.d,u.e))):
                    dx, dy = ~t * (u.c, u.f)
                    if abs(dx-round(dx)) < 1e-6 and abs(dy-round(dy)) < 1e-6:
                        group = candidate
                        break
            if group is None:
                group = {"src": src, "forward": forward, "reverse": reverse, "members": []}
                groups.append(group)
                px, py = forward.transform(*_perimeter(area), errcheck=True)
                inv = ~src.transform
                coords = [inv * (x,y) for x,y in zip(px,py)]
                group["left"], group["top"] = floor(min(p[0] for p in coords))-2, floor(min(p[1] for p in coords))-2
                group["right"], group["bottom"] = ceil(max(p[0] for p in coords))+2, ceil(max(p[1] for p in coords))+2
            group["members"].append((src, record, unit))
        if not records:
            raise ValueError("No supported GeoTIFF DEM selected")
        if len({r["vertical_datum"] for r in records}) != 1:
            raise ValueError("Incompatible vertical datums; no verified datum conversion is available")
        source_samples = sum((g["right"]-g["left"])*(g["bottom"]-g["top"]) for g in groups)
        if source_samples > MAX_SOURCE_PIXELS:
            raise ValueError("Native DEM windows exceed 4,000,000 support pixels; reduce the footprint")
        plan.enforce(source_samples, single_mesh=True)
        # All validation above is header-only. No raster window allocated yet.
        for group in groups:
            left, top, right, bottom = (group[k] for k in ("left", "top", "right", "bottom"))
            mosaic = np.full((bottom-top, right-left), np.nan, dtype="float64")
            group["data"] = mosaic
            for src, record, unit in group["members"]:
                check_cancel(stop)
                dx, dy = ~group["src"].transform * (src.transform.c, src.transform.f)
                dx, dy = round(dx), round(dy)
                x0, y0, x1, y1 = max(left,dx), max(top,dy), min(right,dx+src.width), min(bottom,dy+src.height)
                if x1 <= x0 or y1 <= y0:
                    continue
                # Reject pathological blocks that would decode an entire giant
                # unchunked raster for one small window.
                if max(h*w for h,w in src.block_shapes) > MAX_SOURCE_PIXELS:
                    raise ValueError("DEM storage block exceeds decode budget; retile locally as a COG")
                data = src.read(1, window=Window(x0-dx,y0-dy,x1-x0,y1-y0), masked=True, out_dtype="float64")
                values = data.filled(np.nan)
                values = (values * record["scale"] + record["offset"]) * unit
                target = mosaic[y0-top:y1-top,x0-left:x1-left]
                # Newest product first; valid older neighbors may fill NoData.
                use = ~np.isfinite(target) & np.isfinite(values)
                target[use] = values[use]
            check_cancel(stop)
        longitudes, latitudes = plan.coordinates()
        elevations = None if verify_only else []
        for j, latitude in enumerate(latitudes):
            check_cancel(stop)
            result = np.full(len(longitudes), np.nan)
            for group in groups:
                x, y = group["forward"].transform(longitudes, [latitude]*len(longitudes), errcheck=True)
                inv = ~group["src"].transform
                # Affine maps corners; bilinear values are at pixel centers.
                c = inv.a*np.asarray(x)+inv.b*np.asarray(y)+inv.c-.5-group["left"]
                r = inv.d*np.asarray(x)+inv.e*np.asarray(y)+inv.f-.5-group["top"]
                ci, ri = np.floor(c).astype(int), np.floor(r).astype(int)
                data = group["data"]
                inside = (ci>=0)&(ri>=0)&(ci+1<data.shape[1])&(ri+1<data.shape[0])
                indices = np.flatnonzero(inside & ~np.isfinite(result))
                if not len(indices):
                    continue
                a,b = ci[indices],ri[indices]
                fx,fy = c[indices]-a,r[indices]-b
                samples = np.stack((data[b,a],data[b,a+1],data[b+1,a],data[b+1,a+1]))
                weights = np.stack(((1-fx)*(1-fy),fx*(1-fy),(1-fx)*fy,fx*fy))
                # Never normalize weights around NoData. Zero-weight pixels
                # need not exist (floating coordinate noise tolerated at 1e-9).
                valid = np.all(np.isfinite(samples) | (weights<1e-9),axis=0)
                values = np.sum(np.where(weights<1e-9,0,samples)*weights,axis=0)
                result[indices[valid]] = values[valid]
            if not np.all(np.isfinite(result)):
                raise CoverageError(Coverage("RASTER_GAP", "Raster coverage or NoData "
                                             "prevents complete interpolation; reduce/move the footprint or select other DEMs"))
            if elevations is not None:
                elevations.append(result.tolist())
            progress(j+1,len(latitudes))
        # Verify native pixel coverage as well as output samples: a coarser mesh
        # must not conceal holes in the source. Single-lattice mosaics cover
        # adjacent rasters exactly; dissimilar-lattice mosaics must each be solid
        # within their intersection (conservative rejection at incompatible seams).
        w,s,e,n = area.bounds
        for group in groups:
            data = group["data"]
            t = group["src"].transform
            cols = np.arange(data.shape[1])+group["left"]+.5
            for row in range(data.shape[0]):
                check_cancel(stop)
                bad = ~np.isfinite(data[row])
                if not bad.any():
                    continue
                rr = row+group["top"]+.5
                lon,lat = group["reverse"].transform(t.a*cols+t.b*rr+t.c,t.d*cols+t.e*rr+t.f,errcheck=True)
                within = (lon>=w)&(lon<=e)&(lat>=s)&(lat<=n)
                if np.any(bad & within):
                    raise CoverageError(Coverage("NODATA", "Raster samples cover the output lattice, but native NoData "
                                                 "inside the footprint prevents a complete import"))
        resolution = max(max(r["raster_spacing_xy_m"]) for r in records)
        project = provider == "usgs_3dep" and all(r["dataset"] == "PROJECT" for r in records)
        source = SourceInfo(native_resolution_m=resolution if project else None, vertical_datum=records[0]["vertical_datum"],
                            description="USGS 3DEP DEM" if provider=="usgs_3dep" else "Local GeoTIFF DEM (user-supplied provenance)",
                            horizontal_crs="; ".join(sorted({r["horizontal_crs"] for r in records})), products=tuple(records),
                            raster_spacing_m=resolution,
                            upstream_detail="USGS project 1 m product" if project else "Upstream detail unverified")
        if verify_only:
            return source
        sx, sy = plan.spacing
        notices = (f"Delivered raster spacing up to {resolution:.3f} m; mesh {sx:.3f} × {sy:.3f} m "
                   f"(requested {sampling_m:g} m); bilinear resampling",
                   f"Vertical datum: {source.vertical_datum}; elevations converted to meters; no vertical datum transformation",
                   "Project seams and WGS84 local-coordinate approximation are not survey-grade alignment")
        grid = ElevationGrid(longitudes,latitudes,elevations,provider,source=source,
                             requested_spacing_m=sampling_m,resampled=True,notices=notices)
        grid.validate()
        return grid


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
                   TerrainLimits(options.get("max_terrain_vertices",1_100_000),options.get("terrain_memory_mb",1024)))

    def plan(self, area):
        plan = plan_terrain(area,self.sampling_m,self.limits)
        plan.enforce(single_mesh=True)
        return DEMPlan(plan.vertex_count,SourceInfo(description="USGS catalog/raster validation pending"))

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

    def _read(self, area, progress, stop, verify_only):
        self.plan(area)
        _, rasterio, pyproj = dependencies()
        check_cancel(stop)
        progress(0,1)
        try:
            result = raster_grid(area,self._paths(area,stop),self.sampling_m,self.limits,stop,progress,
                                 provider=self.id, verify_only=verify_only)
            source = result if verify_only else result.source
            if self.dataset != "10M" and not all(.99 <= axis <= 1.01 for product in source.products
                                                   for axis in product["raster_spacing_xy_m"]):
                raise ValueError("Selected 1 m catalog product does not have verified 1 m delivered raster spacing")
            notices = () if verify_only else result.notices
            if self.dataset == "S1M":
                # USGS explicitly permits 1/9- or 1/3-arc-second backfill in S1M.
                # Without reading its spatial lineage GeoPackage, the 1m grid
                # cannot prove native 1m input detail throughout this site.
                lineage = "S1M may contain lower-resolution backfill and blending; spatial lineage unverified"
                source = replace(source, native_resolution_m=None, tile_spacing_m=source.raster_spacing_m,
                                 description="USGS S1M 1 m delivered raster grid", upstream_detail=lineage)
                notices += (lineage,)
            elif self.dataset == "10M":
                lineage = "Seamless 1/3 arc-second product; upstream source detail varies"
                source = replace(source, upstream_detail=lineage)
                notices += (lineage,)
            return source if verify_only else replace(result, source=source, notices=notices)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            check_cancel(stop)
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc
        except Exception:
            check_cancel(stop)  # GDAL may translate an opener cancellation exception
            raise

    def fetch(self, area, progress=lambda done,total:None, stop=None):
        return self._read(area, progress, stop, verify_only=False)

    def check_coverage(self, area, stop=None):
        try:
            # Validate native coverage and all output kernels without storing a
            # second mesh-sized grid. Import revalidates and can reuse the bytes.
            source = self._read(area, lambda done, total: None, stop, verify_only=True)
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
                   TerrainLimits(options.get("max_terrain_vertices",1_100_000),options.get("terrain_memory_mb",1024)))

    def __init__(self, paths, sampling_m=10, vertical_datum="", elevation_unit="", limits=None):
        self.paths = [Path(p.strip()) for p in paths.split("|") if p.strip()]
        self.sampling_m,self.datum,self.unit,self.limits = sampling_m,vertical_datum,elevation_unit,limits

    def plan(self, area):
        plan = plan_terrain(area,self.sampling_m,self.limits)
        plan.enforce(single_mesh=True)
        if not self.paths or len(self.paths)>MAX_PRODUCTS or any(not p.is_file() for p in self.paths):
            raise ValueError("Choose up to 32 existing local GeoTIFFs (separate adjacent paths with |)")
        return DEMPlan(plan.vertex_count,SourceInfo(description="Local GeoTIFF metadata pending inspection"))

    def fetch(self, area, progress=lambda done,total:None, stop=None):
        self.plan(area)
        _, rasterio, pyproj = dependencies()
        try:
            return raster_grid(area,[(p,None,None) for p in self.paths],self.sampling_m,self.limits,stop,progress,
                               self.datum,self.unit,self.id)
        except (pyproj.exceptions.ProjError, rasterio.errors.CRSError) as exc:
            raise ValueError(f"Could not transform the DEM horizontal CRS: {exc}") from exc
