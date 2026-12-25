"""Bounded site imagery acquisition, raster georeferencing and PNG mosaics."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from math import ceil, isfinite
from pathlib import Path
import struct
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import zlib

from .geo import geographic_to_mercator
from .map_imagery import NAIP_URL, ImageryUnavailable, _write_atomic, cache_root
from .terrarium import PNG_SIGNATURE, decode_png

USER_AGENT = "BlendLocation/0.6.0 (+https://github.com/Coasterpete/BlendLocation)"
OHIO_URL = "https://maps.ohio.gov/image/rest/services/osip_most_current/ImageServer"
TILE_SIZE = 1024
MAX_BYTES = 12_000_000
MAX_DIMENSION = 8192
QUALITY = {"DRAFT": 4.0, "STANDARD": 2.0, "HIGH": 1.0, "VERY_HIGH": 0.5}


@dataclass(frozen=True)
class Permissions:
    preview: bool = False
    cache: bool = False
    pack: bool = False
    export: bool = False

    def require(self, *actions):
        for action in actions:
            if not getattr(self, action):
                raise ValueError(f"Imagery provider does not permit {action}")


def require_asset(asset, *actions):
    # Legacy saved assets predate per-asset permissions.
    if "permissions" in asset.metadata:
        Permissions(**asset.metadata["permissions"]).require(*actions)


class Cancelled(RuntimeError):
    pass


def check_cancel(stop):
    if stop is not None and stop.is_set():
        raise Cancelled("Operation cancelled; scene data was preserved")


@dataclass(frozen=True)
class ImageTile:
    column: int
    row: int
    width: int
    height: int
    bounds: tuple


@dataclass
class ImagePlan:
    width: int
    height: int
    tiles: list
    meters_per_pixel: float

    @property
    def estimated_memory_mb(self):
        return ceil(self.width * self.height * 24 / 1_000_000)


def plan_imagery(area, meters_per_pixel=2.0, max_megapixels=16, max_requests=64):
    area.validate()
    if not 0.1 <= meters_per_pixel <= 100 or not 1 <= max_megapixels <= 32 or not 1 <= max_requests <= 64:
        raise ValueError("Invalid imagery resolution or resource limits")
    width, height = max(2, ceil(area.width_m / meters_per_pixel)), max(2, ceil(area.height_m / meters_per_pixel))
    factor = max(1.0, width / MAX_DIMENSION, height / MAX_DIMENSION,
                 (width * height / (max_megapixels * 1_000_000)) ** 0.5)
    width, height = max(2, int(width / factor)), max(2, int(height / factor))
    while ceil(width / TILE_SIZE) * ceil(height / TILE_SIZE) > max_requests:
        width, height = max(2, int(width * .95)), max(2, int(height * .95))
    west, south, east, north = area.bounds
    tiles = []
    for row in range(0, height, TILE_SIZE):
        for column in range(0, width, TILE_SIZE):
            tile_width, tile_height = min(TILE_SIZE, width - column), min(TILE_SIZE, height - row)
            bounds = (west + (east - west) * column / width,
                      north - (north - south) * (row + tile_height) / height,
                      west + (east - west) * (column + tile_width) / width,
                      north - (north - south) * row / height)
            tiles.append(ImageTile(column, row, tile_width, tile_height, bounds))
    return ImagePlan(width, height, tiles, max(area.width_m / width, area.height_m / height))


@dataclass
class RasterAsset:
    path: Path
    width: int
    height: int
    bounds: tuple
    crs: str = "EPSG:4326"
    metadata: dict = field(default_factory=dict)

    def uv(self, area, east_m, north_m):
        latitude, longitude = area.local_to_geo(east_m, north_m)
        projected_x, projected_y = (longitude, latitude) if self.crs == "EPSG:4326" else geographic_to_mercator(latitude, longitude)
        west, south, east, north = self.bounds
        return (projected_x - west) / (east - west), (projected_y - south) / (north - south)

    def covers(self, area):
        return all(-1e-7 <= coordinate <= 1 + 1e-7
                   for east_m, north_m in ((-area.width_m / 2, -area.height_m / 2), (area.width_m / 2, area.height_m / 2))
                   for coordinate in self.uv(area, east_m, north_m))


def _chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff)


def encode_rgba(width, height, pixels):
    if len(pixels) != width * height * 4:
        raise ValueError("RGBA dimensions do not match pixels")
    compressor = zlib.compressobj(6)
    pieces = []
    for row in range(height):
        pieces.append(compressor.compress(b"\0" + pixels[row * width * 4:(row + 1) * width * 4]))
    pieces.append(compressor.flush())
    return (PNG_SIGNATURE + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + _chunk(b"IDAT", b"".join(pieces)) + _chunk(b"IEND", b""))


def place_tile(pixels, mosaic_width, tile, data):
    width, height, channels, rows = decode_png(data)
    if (width, height) != (tile.width, tile.height):
        raise ValueError("Imagery tile dimensions differ from the geographic request")
    covered = 0
    for row_index, source in enumerate(rows):
        if channels == 3:
            target = bytearray(width * 4)
            target[0::4], target[1::4], target[2::4] = source[0::3], source[1::3], source[2::3]
            target[3::4] = b"\xff" * width
        else:
            target = source
        covered += sum(alpha > 0 for alpha in target[3::4])
        offset = ((tile.row + row_index) * mosaic_width + tile.column) * 4
        pixels[offset:offset + width * 4] = target
    return covered


class SiteImageryProvider(ABC):
    permissions = Permissions()

    def discover(self, area, stop=None, progress=lambda done, total: None):
        raise ImageryUnavailable("Provider does not expose acquisition discovery")

    id = ""
    attribution = ""

    @abstractmethod
    def fetch(self, area, plan, progress, stop, refresh=False):
        """Return RasterAsset without calling Blender APIs."""


class ArcGISImageryProvider(SiteImageryProvider):
    permissions = Permissions(preview=True, cache=True, pack=True)
    mosaic_rule = None

    def discover(self, area, stop=None, progress=lambda done, total: None):
        from .imagery_history import discover
        return discover(self, area, stop, progress)

    endpoint = ""
    rendering_rule = None
    where = "1=1"
    catalog_fields = "Name"

    def __init__(self, root=None, opener=urlopen, retries=2, timeout=20):
        self.root = Path(root) if root else cache_root().parent / "site_imagery" / self.id.lower()
        self.opener, self.retries, self.timeout = opener, retries, timeout

    def _get(self, url, stop, limit=MAX_BYTES):
        for attempt in range(self.retries + 1):
            check_cancel(stop)
            try:
                with self.opener(Request(url, headers={"User-Agent": USER_AGENT}), timeout=self.timeout) as response:
                    chunks, received = [], 0
                    started = time.monotonic()
                    while received <= limit:
                        check_cancel(stop)
                        requested = min(65536, limit + 1 - received)
                        chunk = response.read(requested)
                        chunks.append(chunk)
                        received += len(chunk)
                        if time.monotonic() - started > self.timeout * 2:
                            raise TimeoutError("Imagery response exceeded its transfer time budget")
                        if len(chunk) < requested:
                            break
                    data = b"".join(chunks)
                check_cancel(stop)
                if len(data) > limit:
                    raise ValueError("Imagery response exceeded the bounded download limit")
                return data
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                if isinstance(exc, HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                    raise RuntimeError(f"{self.id} request failed: HTTP {exc.code}") from exc
                if attempt == self.retries:
                    raise RuntimeError(f"{self.id} request failed after {attempt + 1} attempts: {exc}") from exc
                if stop is not None:
                    stop.wait(min(2 ** attempt, 4))
                else:
                    time.sleep(min(2 ** attempt, 4))

    def _json(self, url, stop):
        try:
            payload = json.loads(self._get(url, stop, 1_000_000))
            if not isinstance(payload, dict) or "error" in payload:
                raise ValueError(str(payload.get("error", payload)) if isinstance(payload, dict) else "Expected an object")
            return payload
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"{self.id} returned invalid service metadata: {exc}") from exc

    def _tile(self, tile, stop, refresh):
        params = {"bbox": ",".join(f"{value:.12f}" for value in tile.bounds), "bboxSR": 4326, "imageSR": 4326,
                  "size": f"{tile.width},{tile.height}", "format": "png32", "transparent": "true",
                  "adjustAspectRatio": "false", "interpolation": "RSP_BilinearInterpolation", "f": "json"}
        if self.mosaic_rule:
            params["mosaicRule"] = json.dumps(self.mosaic_rule, sort_keys=True)
        if self.rendering_rule:
            params["renderingRule"] = json.dumps(self.rendering_rule)
        key = hashlib.sha256((self.endpoint + urlencode(params)).encode()).hexdigest()
        path = self.root / "tiles" / f"{key}.png"
        metadata_path = path.with_suffix(".json")
        if not refresh:
            try:
                if path.stat().st_size > MAX_BYTES or metadata_path.stat().st_size > 1_000_000:
                    raise ValueError("Cached imagery entry exceeds the resource limit")
                metadata = json.loads(metadata_path.read_text(encoding="utf8"))
                data = path.read_bytes()
                if (time.time() - metadata["accessed_timestamp"] < 30 * 86400
                        and hashlib.sha256(data).hexdigest() == metadata["sha256"]):
                    width, height, _, _ = decode_png(data)
                    if (width, height) == (tile.width, tile.height):
                        return data, metadata
            except (OSError, ValueError, KeyError, TypeError):
                pass
        query = urlencode({"where": self.where, "geometry": params["bbox"], "geometryType": "esriGeometryEnvelope",
                           "inSR": 4326, "spatialRel": "esriSpatialRelIntersects", "outFields": self.catalog_fields,
                           "returnGeometry": "false", "resultRecordCount": 20, "f": "json"})
        coverage = self._json(f"{self.endpoint}/query?{query}", stop)
        if "features" not in coverage or not isinstance(coverage["features"], list):
            raise RuntimeError(f"{self.id} coverage query returned no feature catalog")
        if not coverage["features"]:
            return None, {}
        export = self._json(f"{self.endpoint}/exportImage?{urlencode(params)}", stop)
        try:
            extent = export["extent"]
            actual = tuple(float(extent[key]) for key in ("xmin", "ymin", "xmax", "ymax"))
            if any(abs(actual[index] - tile.bounds[index]) > 1e-8 for index in range(4)):
                raise ValueError("Service changed the requested geographic extent")
            if extent.get("spatialReference", {}).get("wkid") != 4326:
                raise ValueError("Service returned imagery in an unexpected CRS")
            href = export["href"]
            parsed = urlsplit(href)
            if parsed.scheme != "https" or parsed.hostname != urlsplit(self.endpoint).hostname:
                raise ValueError("Service returned an unexpected image download host")
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"{self.id} cannot georeference exported imagery: {exc}") from exc
        data = self._get(href, stop)
        width, height, _, _ = decode_png(data)
        if (width, height) != (tile.width, tile.height):
            raise RuntimeError("Service returned imagery with unexpected dimensions")
        dates = {}
        for feature in coverage["features"]:
            for key_name, value in feature.get("attributes", {}).items():
                if value is not None and any(term in key_name.lower() for term in ("acqui", "srcdate", "year", "flight")):
                    dates.setdefault(key_name, [])
                    if value not in dates[key_name]:
                        dates[key_name].append(value)
        metadata = {"accessed_timestamp": time.time(), "acquisition_fields": dates,
                    "catalog_items": [feature.get("attributes", {}).get("Name", "") for feature in coverage["features"]],
                    "sha256": hashlib.sha256(data).hexdigest()}
        check_cancel(stop)
        _write_atomic(path, data)
        _write_atomic(metadata_path, json.dumps(metadata).encode())
        return data, metadata

    def fetch(self, area, plan, progress=lambda done, total: None, stop=None, refresh=False):
        self.permissions.require("cache")
        pixels = bytearray(plan.width * plan.height * 4)
        covered, acquisitions, catalog_items = 0, [], []
        progress(0, len(plan.tiles))
        for index, tile in enumerate(plan.tiles, 1):
            check_cancel(stop)
            data, tile_metadata = self._tile(tile, stop, refresh)
            if data is not None:
                covered += place_tile(pixels, plan.width, tile, data)
                acquisitions.append(tile_metadata.get("acquisition_fields", {}))
                catalog_items.extend(tile_metadata.get("catalog_items", []))
            progress(index, len(plan.tiles))
        check_cancel(stop)
        if not covered:
            raise ImageryUnavailable(f"No {self.id} imagery coverage for this site; use DEM only or local imagery")
        data = encode_rgba(plan.width, plan.height, pixels)
        check_cancel(stop)
        digest = hashlib.sha256(data).hexdigest()
        path = self.root / "mosaics" / f"{digest}.png"
        _write_atomic(path, data)
        metadata = {"provider": self.id, "attribution": self.attribution, "source_url": self.endpoint,
                    "permissions": vars(self.permissions),
                    "acquisition_fields": acquisitions, "catalog_items": sorted(set(catalog_items)),
                    "accessed_utc": datetime.now(timezone.utc).isoformat(),
                    "coverage_fraction": covered / (plan.width * plan.height), "meters_per_pixel": plan.meters_per_pixel,
                    "sha256": digest}
        asset = RasterAsset(path, plan.width, plan.height, area.bounds, metadata=metadata)
        _write_atomic(path.with_suffix(".json"), json.dumps({**metadata, "bounds": area.bounds, "crs": asset.crs,
                                                          "width": plan.width, "height": plan.height}).encode())
        return asset


class USGSSiteImagery(ArcGISImageryProvider):
    id = "USGS"
    endpoint = NAIP_URL
    where = "Category=1"
    catalog_fields = "Name,Year,acquisition_date"
    attribution = "USGS / USDA / The National Map · NAIP Plus; acquisition dates vary"
    rendering_rule = {"rasterFunction": "NaturalColor"}


class OhioSiteImagery(ArcGISImageryProvider):
    id = "OHIO"
    endpoint = OHIO_URL
    where = "Category=1"
    attribution = "State of Ohio / OGRIP · Ohio Statewide Imagery Program; public use, provided as is"


class FixtureImagery(SiteImageryProvider):
    permissions = Permissions(True, True, True, True)
    id = "FIXTURE"
    attribution = "Synthetic geographic quadrants; north red/green, south blue/yellow"

    def __init__(self, root=None):
        self.root = Path(root) if root else cache_root().parent / "site_imagery" / "fixture"

    def fetch(self, area, plan, progress=lambda done, total: None, stop=None, refresh=False):
        check_cancel(stop)
        width, height = 32, 32
        pixels = bytearray()
        colors = ((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255), (255, 255, 0, 255))
        for row in range(height):
            for column in range(width):
                pixels.extend(colors[(2 if row >= height // 2 else 0) + (1 if column >= width // 2 else 0)])
        path = self.root / "quadrants.png"
        _write_atomic(path, encode_rgba(width, height, pixels))
        progress(1, 1)
        return RasterAsset(path, width, height, area.bounds,
                           metadata={"provider": self.id, "permissions": vars(self.permissions),
                                     "attribution": self.attribution, "coverage_fraction": 1.0})


def local_raster(path, crs="EPSG:4326", world_path=None, max_megapixels=16):
    path = Path(path)
    if path.suffix.lower() != ".png":
        raise ValueError("Local imagery requires an 8-bit RGB/RGBA PNG with .pgw or .wld world file")
    if crs not in ("EPSG:4326", "EPSG:3857"):
        raise ValueError("Local raster CRS must be EPSG:4326 or EPSG:3857")
    if path.stat().st_size > 128_000_000:
        raise ValueError("Local PNG exceeds 128 MB")
    width, height, _, _ = decode_png(path.read_bytes(), MAX_DIMENSION, max_megapixels * 1_000_000)
    candidates = [Path(world_path)] if world_path else [path.with_suffix(suffix) for suffix in (".pgw", ".pngw", ".wld", ".PGW", ".WLD")]
    world = next((candidate for candidate in candidates if candidate.is_file()), None)
    if world is None:
        raise ValueError("Local PNG needs a matching .pgw/.wld file; choose its CRS explicitly")
    try:
        pixel_x, rotation_y, rotation_x, pixel_y, center_x, center_y = map(float, world.read_text(encoding="utf-8-sig").split())
    except (ValueError, OSError) as exc:
        raise ValueError("World file must contain six numeric values") from exc
    if not all(isfinite(value) for value in (pixel_x, rotation_y, rotation_x, pixel_y, center_x, center_y)):
        raise ValueError("World file values must be finite")
    if pixel_x <= 0 or pixel_y >= 0 or rotation_x != 0 or rotation_y != 0:
        raise ValueError("Local imagery must be north-up without rotation; reproject externally to WGS84 or Web Mercator")
    west, north = center_x - pixel_x / 2, center_y - pixel_y / 2
    bounds = (west, north + height * pixel_y, west + width * pixel_x, north)
    return RasterAsset(path.resolve(), width, height, bounds, crs,
                       {"provider": "LOCAL", "permissions": vars(Permissions(True, False, True, False)),
                        "attribution": "User-supplied georeferenced PNG",
                        "world_file": str(world.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})


SITE_PROVIDERS = {"USGS": USGSSiteImagery, "OHIO": OhioSiteImagery, "FIXTURE": FixtureImagery}
