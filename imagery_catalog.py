"""Pure footprint and acquisition selection. Catalog coverage is an estimate."""
from calendar import monthrange
from dataclasses import asdict, dataclass
from datetime import date
from functools import lru_cache
from math import ceil

from .imagery import ImageryUnavailable, check_cancel

GRID = 512


def interval(value):
    """A month or year spans the whole period. Never coerce it to one flight day."""
    if len(value) == 4 and value.isdigit():
        return date(int(value), 1, 1), date(int(value), 12, 31)
    if len(value) == 7:
        first = date.fromisoformat(value + "-01")
        return first, first.replace(day=monthrange(first.year, first.month)[1])
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("Use YYYY-MM-DD")
    return day, day


def compact_date(value):
    value = str(value or "").strip().replace("-", "")
    if len(value) not in (4, 6, 8) or not value.isdigit():
        raise ValueError("Unrecognized acquisition date")
    result = "-".join(filter(None, (value[:4], value[4:6], value[6:])))
    interval(result)
    return result


@dataclass(frozen=True)
class Selection:
    mode: str = "LATEST"
    year: str = ""
    day: str = ""
    start: str = ""
    end: str = ""

    def bounds(self):
        if self.mode == "LATEST":
            return date.min, date.max
        if self.mode == "YEAR" and len(self.year) == 4:
            return interval(self.year)
        if self.mode == "DATE" and len(self.day) == 10:
            return interval(self.day)
        if self.mode == "RANGE":
            low, high = interval(self.start)[0], interval(self.end)[1]
            if low <= high:
                return low, high
        raise ValueError("Choose an available year, exact date or ordered acquisition range")


@dataclass(frozen=True)
class Item:
    identity: str
    dates: tuple
    rings: tuple
    native_m: float | None
    region: str
    source: str
    raster_id: int | None = None
    raster_name: str = ""
    archive: object = None
    cloud_percent: float | None = None
    publication: str = ""
    date_field: str = ""
    end: str = ""

    def __post_init__(self):
        if not self.dates or not self.identity:
            raise ValueError("Missing acquisition or dataset identifier")
        for stamp in self.dates:
            interval(stamp)
        if self.end and interval(self.end)[1] < interval(self.dates[0])[0]:
            raise ValueError("Invalid acquisition interval")
        if self.native_m is not None and not 0 < self.native_m < 100000:
            raise ValueError("Invalid ground resolution")
        if self.cloud_percent is not None and not 0 <= self.cloud_percent <= 100:
            raise ValueError("Invalid cloud coverage")

    @property
    def label(self):
        return " / ".join(self.dates) + (f" – {self.end}" if self.end else "")

    def provenance(self):
        fields = asdict(self)
        fields.pop("rings")
        if self.archive:
            fields["archive"].pop("dates")
        fields["footprint"] = self.rings
        return fields


def footprint(rings):
    result = tuple(tuple((float(p[0]), float(p[1])) for p in ring) for ring in rings)
    if (not result or any(len(ring) < 4 or ring[0] != ring[-1] for ring in result)
            or sum(map(len, result)) > 10000
            or any(not (-180 <= x <= 180 and -90 <= y <= 90) for ring in result for x, y in ring)):
        raise ValueError("Expected bounded, closed WGS84 footprint rings")
    return result


def spans(rings, bounds, width, height):
    """Even-odd scan conversion at pixel centers, including holes and disjoint parts."""
    west, south, east, north = bounds
    dx, dy = width / (east - west), height / (north - south)
    edges = [[] for _ in range(height)]
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            a, b = (north - y1) * dy, (north - y2) * dy
            for row in range(max(0, ceil(min(a, b) - .5)), min(height, ceil(max(a, b) - .5))):
                x = x1 + (x2 - x1) * (row + .5 - a) / (b - a)
                edges[row].append(min(width, max(0, ceil((x - west) * dx - .5))))
    for row, points in enumerate(edges):
        points.sort()
        for left, right in zip(points[::2], points[1::2], strict=True):
            if right > left:
                yield row, left, right


@lru_cache(maxsize=256)
def mask(rings, bounds):
    rows = [0] * GRID
    for row, left, right in spans(rings, bounds, GRID, GRID):
        rows[row] |= (1 << right) - (1 << left)
    return int.from_bytes(b"".join(row.to_bytes(GRID // 8, "little") for row in rows), "little")


@dataclass(frozen=True)
class Catalog:
    provider: str
    bounds: tuple
    items: tuple
    warnings: tuple = ()

    @property
    def years(self):
        return sorted({d[:4] for i in self.items for d in i.dates}, reverse=True)

    @property
    def days(self):
        return sorted({i.dates[0] for i in self.items if len(i.dates) == 1 and
                       len(i.dates[0]) == 10 and not i.end}, reverse=True)

    def select(self, selection, stop=None):
        low, high = selection.bounds()
        def eligible(item):
            dates = item.dates + ((item.end,) if item.end else ())
            return all(low <= interval(d)[0] and interval(d)[1] <= high for d in dates)

        choices = sorted(filter(eligible, self.items),
                         key=lambda i: (max(i.dates), -(i.native_m or 1e9), i.identity), reverse=True)
        covered, layers = 0, []
        for item in choices:
            check_cancel(stop)
            pixels = mask(item.rings, self.bounds)
            if pixels & ~covered:
                layers.append(item)
                covered |= pixels
        if not layers:
            raise ImageryUnavailable("No usable coverage for this acquisition and footprint")
        return tuple(layers)

    def regions(self, items):
        """Approximate spatial ownership with newest items winning overlaps."""
        covered, parts = 0, {}
        for item in items:
            pixels = mask(item.rings, self.bounds)
            label = (item.label, item.region)
            parts[label] = parts.get(label, 0) | (pixels & ~covered)
            covered |= pixels
        return parts


    def coverage(self, items):
        return {key: bits.bit_count() / (GRID * GRID) for key, bits in self.regions(items).items()}


WEST_HALF = int.from_bytes((b"\xff" * (GRID // 16) + bytes(GRID // 16)) * GRID, "little")
NORTH_HALF = (1 << (GRID * GRID // 2)) - 1


def orientation(bits):
    """Report the dominant side only when at least 90% of the contribution lies there."""
    total = bits.bit_count()
    if not total:
        return ""
    west = (bits & WEST_HALF).bit_count() / total
    north = (bits & NORTH_HALF).bit_count() / total
    return ("N" if north >= .9 else "S" if north <= .1 else "") + (
            "W" if west >= .9 else "E" if west <= .1 else "")
