"""Bounded Ohio archive and ArcGIS discovery, constrained to the requested site."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from itertools import groupby
import re
from urllib.parse import urlencode

from .imagery import check_cancel
from .imagery_catalog import Catalog, Item, compact_date, footprint
from .osip_archive import ARCHIVE, inspect

SERVICES = "https://maps.ohio.gov/arcgis/rest/services/"
OSIP_OLD = SERVICES + "OGRIP/OSIPDownloads/MapServer/"
OSIP_3 = SERVICES + "Hosted/OSIP_3_Tile_Index_from_2017_through_2024/FeatureServer/1"
OSIP_4 = SERVICES + "Hosted/OSIP_4_Tile_Index_from_2024_through_2028/FeatureServer/0"
MAX_FEATURES = 256
MAX_INSPECTIONS = 96


def query(provider, endpoint, area, fields, stop, where="1=1"):
    params = urlencode(dict(f="json", where=where, geometry=",".join(map(str, area.bounds)),
                            geometryType="esriGeometryEnvelope", inSR=4326, outSR=4326,
                            spatialRel="esriSpatialRelIntersects", outFields=fields,
                            returnGeometry="true", resultRecordCount=MAX_FEATURES))
    payload = provider._json(endpoint + "/query?" + params, stop)
    if payload.get("exceededTransferLimit") or len(payload.get("features", ())) > MAX_FEATURES:
        raise ValueError("Imagery catalog truncated. Reduce the footprint")
    if payload.get("spatialReference", {}).get("wkid") != 4326 and payload.get("features"):
        raise ValueError("Unexpected imagery catalog CRS")
    for feature in payload["features"]:
        check_cancel(stop)
        yield feature["attributes"], footprint(feature["geometry"]["rings"])


def _usgs(provider, area, stop):
    fields = "OBJECTID,Name,Year,acquisition_date,resolution_value,resolution_units,State"
    for row, rings in query(provider, provider.endpoint, area, fields, stop, provider.where):
        if row.get("acquisition_date") is not None:
            stamp = datetime.fromtimestamp(row["acquisition_date"] / 1000, timezone.utc).date().isoformat()
            field = "acquisition_date"
        else:
            continue
        scale = {"meters": 1, "meter": 1, "m": 1, "feet": .3048, "foot": .3048,
                 "centimeters": .01, "cm": .01}.get(str(row.get("resolution_units")).lower())
        value = row.get("resolution_value")
        yield Item(str(row["Name"]), (stamp,), rings, float(value) * scale if value and scale else None,
                   row.get("State") or "USGS", provider.endpoint, int(row["OBJECTID"]), row["Name"],
                   date_field=field)


def _index(provider, area, stop, current, pending, warnings):
    for index, fields in ((OSIP_3, "tile,url,resolution,acquisitiondate"),
                          (OSIP_4, "name,zippath,pixelresolution,primary_capture_date,pubdate")):
        for row, rings in query(provider, index, area, fields, stop):
            third = index == OSIP_3
            field = "acquisitiondate" if third else "primary_capture_date"
            url = row.get("url" if third else "zippath")
            if not url or not row.get(field):
                warnings.add("Index entries without a capture or source were excluded")
                continue
            stamp = compact_date(row[field])
            county = url.split("/")[-2]
            tile = row["tile" if third else "name"]
            if third:
                units = str(row["resolution"]).lower()
                number = re.search(r"\d+(?:\.\d+)?", units)
                if not number or not any(key in units for key in ("inch", "foot", "ft")):
                    warnings.add("Unknown OSIP resolution excluded")
                    continue
                native = float(number.group()) * (.0254 if "inch" in units else .3048)
            else:
                native = float(row["pixelresolution"]) * .3048
            # Only join catalog names to an actual dated tile, never infer a date from a name.
            matches = [r for r in current if re.fullmatch(re.escape(county) + "_" + stamp[:4] +
                       r"(?:_\d+(?:_\d+)?in)?", r["Name"], re.I) and
                       abs(r["LowPS"] * .3048 - native) < .0001]
            item = Item(f"OSIP{'3' if third else '4'}/{county}/{tile}/{stamp}", (stamp,), rings,
                        round(native, 8), county, index, publication=row.get("pubdate") or "", date_field=field)
            if len(matches) == 1:
                yield replace(item, raster_id=int(matches[0]["OBJECTID"]), raster_name=matches[0]["Name"])
            else:
                pending.append((url, item.identity, rings, native, county, index))


def _legacy(provider, area, stop, pending):
    for layer in (0, 1, 4, 5):
        index = OSIP_OLD + str(layer)
        for row, rings in query(provider, index, area, "TILE,FOLDER,TIFFS", stop):
            county, tile = row["FOLDER"], row["TILE"]
            if not county or not tile:
                continue
            if layer < 2:
                versions = (1, 2) if row["TIFFS"] == "Y" else (1,)
                product, native = "1FTGEOTIFF", .3048
            else:
                code = str(row.get("TIFFS"))
                if not re.fullmatch(r"0[6-9]|1[0-5]", code):
                    continue
                versions = (1,) if int(code) <= 10 else (2,)
                product, native = "6INGEOTIFF", .1524
                if county == "GRE" and versions == (2,):
                    county = "GRE_2013"
            for generation in versions:
                root = ARCHIVE if generation == 1 else ARCHIVE + "_II"
                suffix = "_TIF.zip" if generation == 1 else ".zip"
                url = f"{root}/IMAGERY/{product}/{county}/{tile}{suffix}"
                pending.append((url, f"OSIP{generation}/{product}/{county}/{tile}", rings, native, county, index))


def discover(provider, area, stop=None, progress=lambda done, total: None):
    area.validate()
    check_cancel(stop)
    if provider.id == "USGS":
        return Catalog(provider.id, area.bounds, tuple(_usgs(provider, area, stop)))
    if provider.id != "OHIO":
        raise ValueError("Unsupported imagery history provider")
    progress(0, 1)
    current = [row for row, _ in query(provider, provider.endpoint, area, "OBJECTID,Name,LowPS",
                                       stop, provider.where)]
    pending, warnings = [], set()
    items = list(_index(provider, area, stop, current, pending, warnings))
    _legacy(provider, area, stop, pending)
    if len(pending) > MAX_INSPECTIONS:
        raise ValueError("Too many archive metadata requests. Reduce the site to browse OSIP history")
    # The older statewide grid describes file locations. Only individual FGDC
    # ground-condition records establish which acquisitions are really there.
    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            for idx, (entry, archive) in enumerate(zip(pending, pool.map(
                    lambda entry: inspect(entry[0], stop), pending), strict=True), 1):
                check_cancel(stop)
                progress(idx, len(pending))
                if archive is None:
                    warnings.add("Some archives lack a usable download, date or rights")
                    continue
                url, key, rings, native, region, index = entry
                dates = tuple(map(compact_date, archive.dates))
                items.append(Item(key, dates, rings, native, region, index, archive=archive,
                                  publication=archive.publication, date_field="FGDC idinfo/timeperd ground condition"))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return Catalog(provider.id, area.bounds, tuple(items), tuple(sorted(warnings)))


def groups(items):
    """One filtered service export per raster, separate reads for archive tiles."""
    for _, members in groupby(items, lambda item: (item.raster_id or item.identity, item.label)):
        yield tuple(members)


def service_tiles(group, plan):
    points = [point for item in group for ring in item.rings for point in ring]
    xs, ys = zip(*points)
    w, s, e, n = min(xs), min(ys), max(xs), max(ys)
    return [t for t in plan.tiles if t.bounds[0] < e and t.bounds[2] > w and t.bounds[1] < n and t.bounds[3] > s]


def estimate(items, plan):
    requests = size = 0
    for group in groups(items):
        archive = group[0].archive
        if archive:
            requests += archive.requests
            size += archive.size
        else:
            tiles = service_tiles(group, plan)
            requests += len(tiles)
            size += sum(t.width * t.height * 3 for t in tiles)
    return requests, size
