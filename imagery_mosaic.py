"""First-valid pixel composition of a specific, immutable catalog selection."""
from datetime import datetime, timezone
import hashlib
import json
import re
from copy import copy

from .imagery import ImageryUnavailable, RasterAsset, _write_atomic, check_cancel, encode_rgba, place_tile
from .imagery_catalog import spans
from .imagery_history import estimate, groups, service_tiles
from .imagery_raster import raster_windows
from .osip_archive import download, geotiff
from .usgs import dependencies


def _service_windows(provider, group, plan, refresh, stop):
    import numpy as np
    first = group[0]
    name = first.raster_name
    if not re.fullmatch(r"[-a-zA-Z0-9_. ]+", name):
        raise ValueError("Unrecognized catalog raster name")
    # A filtered query alone does not constrain exportImage. Include both the
    # raster ID and name in the mosaic rule and thus also in the tile cache key.
    where = f"OBJECTID={int(first.raster_id)} AND Name='{name}'"
    provider.where = where
    provider.mosaic_rule = {"where": where, "mosaicMethod": "esriMosaicAttribute",
                            "sortField": "ZOrder", "sortValue": "0"} if provider.id == "OHIO" else {
                            "where": where, "mosaicMethod": "esriMosaicLockRaster",
                            "lockRasterIds": [first.raster_id]}
    for tile in service_tiles(group, plan):
        check_cancel(stop)
        data, metadata = provider._tile(tile, stop, refresh)
        pixels = bytearray(tile.width * tile.height * 4)
        if data:
            if metadata.get("catalog_items") != [name]:
                raise ValueError("Service raster changed. Refresh available imagery")
            place_tile(pixels, tile.width, type(tile)(0, 0, tile.width, tile.height, tile.bounds), data)
        image = np.frombuffer(pixels, dtype="uint8").reshape(tile.height, tile.width, 4)
        valid = np.zeros((tile.height, tile.width), dtype=bool)
        for item in group:
            for row, left, right in spans(item.rings, tile.bounds, tile.width, tile.height):
                valid[row, left:right] = True
        image[~valid, 3] = 0
        yield tile, image


def fetch_selected(provider, catalog, selection, area, plan, limit, progress, stop, refresh=False):
    if catalog.provider != provider.id or catalog.bounds != area.bounds:
        raise ValueError("Footprint or provider changed. Refresh available imagery")
    provider.permissions.require("cache")
    provider = copy(provider)
    items = catalog.select(selection, stop)
    total, estimated = estimate(items, plan)
    if total > min(limit, 64):
        raise ValueError(f"Selection needs {total} image requests. Reduce the footprint or select another acquisition")
    if any(item.archive for item in items):
        dependencies()
    import numpy as np
    mosaic = np.zeros((plan.height, plan.width, 4), dtype="uint8")
    completed = 0
    contributions = []
    progress(0, total)

    def advance():
        nonlocal completed
        completed += 1
        progress(completed, total)

    def add(windows, service=False):
        count = 0
        for tile, image in windows:
            check_cancel(stop)
            target = mosaic[tile.row:tile.row+tile.height, tile.column:tile.column+tile.width]
            fill = (image[:, :, 3] > 0) & (target[:, :, 3] == 0)
            count += int(np.count_nonzero(fill))
            target[fill] = image[fill]
            if service:
                advance()
        return count

    for group in groups(items):
        check_cancel(stop)
        first = group[0]
        raster = {}
        if first.archive:
            path = download(first.archive, provider.root / "archives", stop, refresh, advance)
            with geotiff(path, stop) as tif, raster_windows(
                    tif, area, plan, stop, expected_m=first.native_m, record=raster, rings=first.rings) as windows:
                count = add(windows)
        else:
            count = add(_service_windows(provider, group, plan, refresh, stop), True)
        contributions.append(dict(acquisition=first.label, region=first.region, pixels=count, raster=raster,
                                  datasets=[item.identity for item in group]))
    covered = sum(entry["pixels"] for entry in contributions)
    if not covered:
        raise ImageryUnavailable("Selected acquisition returned no valid pixels")
    check_cancel(stop)
    data = encode_rgba(plan.width, plan.height, memoryview(mosaic).cast("B"))
    check_cancel(stop)
    digest = hashlib.sha256(data).hexdigest()
    metadata = dict(provider=provider.id, attribution=provider.attribution, source_url=provider.endpoint,
                    permissions=vars(provider.permissions), selection=vars(selection),
                    datasets=[item.provenance() for item in items], contributions=contributions,
                    native_m=sorted({round(item.native_m, 8) for item in items if item.native_m}),
                    meters_per_pixel=plan.meters_per_pixel, estimated_download_bytes=estimated,
                    accessed_utc=datetime.now(timezone.utc).isoformat(),
                    coverage_fraction=covered / (plan.width * plan.height), sha256=digest)
    path = provider.root / "mosaics" / (digest + ".png")
    _write_atomic(path, data)
    _write_atomic(path.with_suffix(".json"), json.dumps({**metadata, "bounds": area.bounds, "crs": "EPSG:4326",
                                                       "width": plan.width, "height": plan.height}).encode())
    return RasterAsset(path, plan.width, plan.height, area.bounds, metadata=metadata)
