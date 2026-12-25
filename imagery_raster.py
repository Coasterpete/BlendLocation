"""Shared RGB GeoTIFF/COG windows for authorized imagery, north-up in site UV space."""
from contextlib import contextmanager
from urllib.parse import urlsplit

from .dem_http import RangeFS
from .imagery import check_cancel
from .usgs import dependencies


def cog_source(url, hosts, permissions, cache, stop, budget):
    """Only public, stable HTTPS assets. Signed assets need a host-specific resolver."""
    permissions.require("cache")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.netloc != parsed.hostname or
            parsed.query or parsed.fragment or not parsed.path.lower().endswith((".tif", ".tiff"))):
        raise ValueError("COG source must be a permitted, unsigned HTTPS GeoTIFF")
    return RangeFS(url, cache, stop, budget)


def _source_crs(crs):
    # Early OSIP GeoTIFFs store the projection in a LOCAL_CS citation.
    # Only resolve the two explicit HARN zone + unit declarations.
    wkt = crs.to_wkt()
    if wkt.startswith("LOCAL_CS[") and 'UNIT["US survey foot",0.3048006096' in wkt:
        for name, epsg in (("North_FIPS_3401", 3753), ("South_FIPS_3402", 3754)):
            if f"NAD_1983_HARN_StatePlane_Ohio_{name} Units = us_survey_feet" in wkt:
                from rasterio.crs import CRS
                return CRS.from_epsg(epsg)
    return crs


@contextmanager
def raster_windows(path, area, plan, stop, *, opener=None, rgb=(1, 2, 3), expected_m=None, record=None, rings=None):
    np, rio, _ = dependencies()
    from rasterio.enums import ColorInterp, Resampling
    from rasterio.transform import from_bounds
    from rasterio.vrt import WarpedVRT
    from rasterio.windows import Window

    check_cancel(stop)
    if "://" in str(path) and (not isinstance(opener, RangeFS) or not opener.isfile(str(path))):
        raise ValueError("Remote imagery requires a bounded range reader")
    kwargs = {"opener": opener} if opener else {}
    transform = from_bounds(*area.bounds, plan.width, plan.height)
    with rio.Env(GDAL_CACHEMAX=16_000_000, GDAL_NUM_THREADS="1", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"), \
            rio.open(str(path), driver="GTiff", **kwargs) as src:
        if (not src.crs or src.gcps[0] or src.rpcs or len(rgb) != 3 or len(set(rgb)) != 3
                or not set(rgb).issubset(src.indexes) or src.count > 16
                or any(src.dtypes[i-1] != "uint8" for i in rgb)
                or any(h*w*src.count > 16_000_000 for h, w in src.block_shapes)):
            raise ValueError("Expected a bounded, georeferenced 8-bit RGB GeoTIFF")
        crs = _source_crs(src.crs)
        if rings:
            from rasterio.warp import transform as project
            xs, ys = project("EPSG:4326", crs, *zip(*rings[0]))
            footprint_bounds = (min(xs), min(ys), max(xs), max(ys))
            # State indexes and imagery can use different NAD83 realizations.
            # Check tile identity within 3 m. Sampling uses the original affine.
            if any(abs(a - b) * crs.linear_units_factor[1] > 3 for a, b in zip(footprint_bounds, src.bounds)):
                raise ValueError("OSIP archive footprint differs from the indexed tile")
        if record is not None:
            record.update(crs=str(crs), header_crs=str(src.crs), transform=tuple(src.transform),
                          bands=rgb, shape=src.shape)
        if expected_m is not None:
            if (not crs.is_projected or
                    any(abs(r * crs.linear_units_factor[1] - expected_m) > .001 for r in src.res)):
                raise ValueError("GeoTIFF native resolution disagrees with the catalog")
        alpha = next((i for i, color in enumerate(src.colorinterp, 1) if color == ColorInterp.alpha), None)
        # The fourth band in OSIP II and NAIP can be infrared. Only explicit
        # alpha is opacity. Otherwise GDAL supplies validity from extent/NoData.
        with WarpedVRT(src, src_crs=crs, crs="EPSG:4326", transform=transform, width=plan.width, height=plan.height,
                       add_alpha=alpha is None, resampling=Resampling.bilinear, warp_mem_limit=16) as dst:
            def windows():
                for tile in plan.tiles:
                    check_cancel(stop)
                    window = Window(tile.column, tile.row, tile.width, tile.height)
                    bands = dst.read((*rgb, alpha or dst.count), window=window)
                    check_cancel(stop)
                    yield tile, np.moveaxis(bands, 0, -1)
            yield windows()
