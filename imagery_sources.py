"""Metadata-only adapters. Discovery never confers rights to retrieve pixels."""
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode

from .imagery import Permissions, check_cancel
from .imagery_catalog import Catalog, Item, footprint

NAIP = "https://planetarycomputer.microsoft.com/api/stac/v1"
SENTINEL = "https://stac.dataspace.copernicus.eu/v1"
OAM = "https://api.openaerialmap.org/meta"


@dataclass(frozen=True)
class Source:
    endpoint: str
    collection: str
    credit: str
    permissions: Permissions = Permissions()


SOURCES = {
    "MPC_NAIP": Source(NAIP, "naip", "USDA Farm Service Agency / Planetary Computer"),
    "S2_L2A": Source(SENTINEL, "sentinel-2-l2a", "Copernicus Sentinel data"),
    "OAM": Source(OAM, "", "Open Imagery Network / OpenAerialMap contributors"),
}


def _day(stamp):
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError("Missing acquisition timezone")
    return value.astimezone(timezone.utc).date().isoformat()


def _rings(geometry):
    if geometry["type"] == "Polygon":
        return footprint(geometry["coordinates"])
    if geometry["type"] == "MultiPolygon":
        return footprint(r for polygon in geometry["coordinates"] for r in polygon)
    raise ValueError("Imagery discovery requires polygon footprints")


def stac_item(source, feature):
    if feature.get("collection") != source.collection:
        raise ValueError("Unexpected STAC collection")
    p = feature["properties"]
    start = _day(p.get("start_datetime") or p["datetime"])
    end = _day(p["end_datetime"]) if p.get("end_datetime") else start
    return Item(feature["id"], (start,), _rings(feature["geometry"]), p.get("gsd"),
                source.credit, source.endpoint + "/collections/" + source.collection,
                cloud_percent=p.get("eo:cloud_cover"), publication=p.get("published") or "",
                date_field="STAC acquisition UTC", end=end if start != end else "")


def open_aerial_item(feature):
    start, end = _day(feature["acquisition_start"]), _day(feature["acquisition_end"])
    # OAM gsd can be in source CRS units. Require a verified raster for metric spacing.
    return Item(feature["_id"], (start,), _rings(feature["geojson"]), None,
                feature["provider"], OAM, date_field="OAM acquisition_start/end UTC",
                end=end if end != start else "")


def search(provider, area, read_json, stop=None, *, limit=10, period=None):
    """One bounded page. Report incomplete results without following remote links."""
    area.validate()
    check_cancel(stop)
    if not 1 <= limit <= 50:
        raise ValueError("Expected 1–50 items")
    source = SOURCES[provider]
    params = dict(limit=limit, bbox=",".join(map(str, area.bounds)))
    endpoint = source.endpoint
    if source.collection:
        endpoint += "/search"
        params["collections"] = source.collection
        if period:
            low, high = period.bounds()
            params["datetime"] = f"{low}T00:00:00Z/{high}T23:59:59Z"
    elif period:
        raise ValueError("OAM adapter supports footprint discovery only")
    data = read_json(endpoint + "?" + urlencode(params), stop)
    rows = data["features" if source.collection else "results"]
    if len(rows) > limit:
        raise ValueError("Provider exceeded catalog page limit")
    truncated = (any(link["rel"] == "next" for link in data.get("links", ())) or
                 data.get("meta", {}).get("found", 0) > len(rows) or len(rows) == limit)
    items = []
    for row in rows:
        check_cancel(stop)
        items.append(stac_item(source, row) if source.collection else open_aerial_item(row))
    return Catalog(provider, area.bounds, tuple(items), ("Limited discovery page",) if truncated else ())
