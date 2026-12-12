"""Preview imagery providers. No elevation data is sourced here."""
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


USER_AGENT = "BlendLocation/0.4.0 (+https://github.com/Coasterpete/BlendLocation)"
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
NAIP_URL = "https://imagery.nationalmap.gov/arcgis/rest/services/USGSNAIPPlus/ImageServer"
MAX_BYTES = 4_000_000
REQUEST_TIMEOUT = 6
PREVIEW_TIMEOUT = 15
_CACHE_WRITE_LOCK = threading.Lock()


def file_identity(path):
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino


class PreviewCancelled(RuntimeError):
    pass


@dataclass
class PreviewMetrics:
    started: float = field(default_factory=time.monotonic)
    cache_hits: int = 0
    cache_misses: int = 0
    requests: int = 0
    network_s: float = 0
    cache_s: float = 0
    bytes_received: int = 0
    total_s: float = 0
    stages: list = field(default_factory=list)


def _check(stop, metrics=None):
    if stop is not None and stop.is_set():
        raise PreviewCancelled("Preview cancelled")
    if metrics and time.monotonic() - metrics.started >= PREVIEW_TIMEOUT:
        raise TimeoutError("Preview timed out; retry or switch imagery provider")


def _read(opener, request, limit, stop, metrics, stage):
    _check(stop, metrics)
    timeout = min(REQUEST_TIMEOUT, max(.1, PREVIEW_TIMEOUT - (time.monotonic() - metrics.started)))
    started = time.monotonic()
    metrics.requests += 1
    try:
        with opener(request, timeout=timeout) as response:
            # Read in chunks so obsolete downloads stop between reads; retain a
            # socket timeout as well as the overall preview deadline.
            if hasattr(response, "read1"):
                chunks, size = [], 0
                while size <= limit:
                    _check(stop, metrics)
                    chunk = response.read1(min(65536, limit + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                data = b"".join(chunks)
            else:
                data = response.read(limit + 1)
            _check(stop, metrics)
            metrics.bytes_received += len(data)
            if len(data) > limit:
                raise RuntimeError("Response exceeds preview limit")
            return data, response.headers
    finally:
        elapsed = time.monotonic() - started
        metrics.network_s += elapsed
        metrics.stages.append((stage, elapsed))


def cache_root():
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) if os.name == "nt" else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "BlendLocation" / "map"


def _write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
            temporary = Path(temp.name)
            temp.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _expiry(headers):
    now = datetime.now(timezone.utc)
    directive = headers.get("Cache-Control", "")
    for part in directive.split(","):
        part = part.strip().lower()
        if part.startswith("max-age="):
            try:
                return (now + timedelta(seconds=max(0, int(part[8:])))).timestamp()
            except ValueError:
                pass
    if headers.get("Expires"):
        try:
            return parsedate_to_datetime(headers["Expires"]).timestamp()
        except (ValueError, TypeError):
            pass
    return (now + timedelta(days=7)).timestamp()


class ImageryUnavailable(RuntimeError):
    pass


class PreviewProvider(ABC):
    id = ""
    attribution = ""
    cache_has_metadata = False

    def invalidate(self, path, identity):
        """Remove only the cache file that failed Blender's decode."""
        path = Path(path)
        with _CACHE_WRITE_LOCK:
            try:
                if file_identity(path) != identity:
                    return False
                path.unlink()
                if self.cache_has_metadata:
                    path.with_suffix(".json").unlink(missing_ok=True)
                return True
            except OSError:
                return False

    @abstractmethod
    def fetch(self, view, stop=None, metrics=None):
        """Yield (cache key, path) for only the currently viewed map extent."""


class OpenStreetMapProvider(PreviewProvider):
    id = "MAP"
    attribution = "© OpenStreetMap contributors · openstreetmap.org/copyright"
    cache_has_metadata = True

    def __init__(self, root=None, opener=urlopen):
        self.root = Path(root) if root else cache_root() / "osm"
        self.opener = opener

    def _cached(self, key):
        z, x, y = key
        path = self.root / str(z) / str(x) / f"{y}.png"
        meta_path = path.with_suffix(".json")
        meta = {}
        if path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf8"))
                if not isinstance(meta, dict) or not isinstance(meta.get("expires", 0), (int, float)):
                    meta = {}
            except (OSError, ValueError):
                pass
            if meta.get("expires", 0) > datetime.now(timezone.utc).timestamp():
                return path, meta, True
        return path, meta, False

    def _tile(self, z, x, y, stop=None, metrics=None):
        metrics = metrics or PreviewMetrics()
        _check(stop, metrics)
        started = time.monotonic()
        with _CACHE_WRITE_LOCK:
            path, meta, fresh = self._cached((z, x, y))
            try:
                cached_identity = file_identity(path)
            except FileNotFoundError:
                cached_identity = None
        meta_path = path.with_suffix(".json")
        metrics.cache_s += time.monotonic() - started
        if fresh:
            metrics.cache_hits += 1
            return path
        metrics.cache_misses += 1
        headers = {"User-Agent": USER_AGENT}
        if cached_identity is not None:
            if meta.get("etag"):
                headers["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = meta["last_modified"]
        try:
            data, response_headers = _read(self.opener, Request(OSM_URL.format(z=z, x=x, y=y), headers=headers),
                                           MAX_BYTES, stop, metrics, "osm_tile")
            if len(data) > MAX_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise RuntimeError("Invalid or oversized OpenStreetMap tile")
            with _CACHE_WRITE_LOCK:
                _check(stop, metrics)
                _write_atomic(path, data)
                _write_atomic(meta_path, json.dumps({"expires": _expiry(response_headers),
                    "etag": response_headers.get("ETag"), "last_modified": response_headers.get("Last-Modified")}).encode("utf8"))
            return path
        except HTTPError as exc:
            if exc.code == 304 and cached_identity is not None:
                with _CACHE_WRITE_LOCK:
                    _check(stop, metrics)
                    try:
                        if file_identity(path) == cached_identity:
                            meta["expires"] = _expiry(exc.headers)
                            _write_atomic(meta_path, json.dumps(meta).encode("utf8"))
                        return path
                    except FileNotFoundError:
                        raise RuntimeError("OpenStreetMap cached tile changed during validation; retry preview") from exc
            raise RuntimeError(f"OpenStreetMap tile request failed: HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            raise RuntimeError(f"OpenStreetMap tile request failed: {exc}") from exc

    def fetch(self, view, stop=None, metrics=None):
        metrics = metrics or PreviewMetrics()
        keys = view.tiles()
        if len(keys) > 20:
            raise RuntimeError("Map viewport exceeds the tile request limit")
        # Cached tiles appear before the first network wait. Prioritize the
        # center for missing tiles; never prefetch outside the visible extent.
        def center_distance(key):
            x, y = view.tile_origin(key[1], key[2])
            return (x + 128 - view.width / 2) ** 2 + (y + 128 - view.height / 2) ** 2
        keys.sort(key=center_distance)
        missing = []
        for key in keys:
            _check(stop, metrics)
            started = time.monotonic()
            path, _, fresh = self._cached(key)
            metrics.cache_s += time.monotonic() - started
            if fresh:
                metrics.cache_hits += 1
                yield key, path
            else:
                missing.append(key)
        for key in missing:
            _check(stop, metrics)
            yield key, self._tile(*key, stop=stop, metrics=metrics)


class USGSNAIPProvider(PreviewProvider):
    id = "AERIAL"
    attribution = "USGS, USDA, The National Map · NAIP Plus orthoimagery (acquisition dates vary)"

    def __init__(self, root=None, opener=urlopen):
        self.root = Path(root) if root else cache_root() / "naip"
        self.opener = opener

    def _get(self, url, limit=MAX_BYTES, stop=None, metrics=None, stage="usgs_export"):
        metrics = metrics or PreviewMetrics()
        try:
            data, _ = _read(self.opener, Request(url, headers={"User-Agent": USER_AGENT}), limit, stop, metrics, stage)
            return data
        except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as exc:
            raise RuntimeError(f"USGS imagery request failed: {exc}") from exc

    def fetch(self, view, stop=None, metrics=None):
        metrics = metrics or PreviewMetrics()
        _check(stop, metrics)
        west, south, east, north = view.bounds()
        if not (west >= -180 and east <= 180 and -85 < south < north < 85):
            raise ImageryUnavailable("Aerial preview is unavailable at this map extent; switch to Map")
        from .geo import lat_to_pixel, lon_to_pixel
        from math import pi
        scale = 2 * pi * 6378137 / (256 * 2 ** view.zoom)
        cx = (lon_to_pixel(view.longitude, view.zoom) - 128 * 2 ** view.zoom) * scale
        cy = (128 * 2 ** view.zoom - lat_to_pixel(view.latitude, view.zoom)) * scale
        bbox = f"{cx-view.width*scale/2:.2f},{cy-view.height*scale/2:.2f},{cx+view.width*scale/2:.2f},{cy+view.height*scale/2:.2f}"
        params = urlencode({"bbox": bbox, "bboxSR": 3857, "imageSR": 3857,
            "size": f"{view.width},{view.height}", "format": "png32", "transparent": "true",
            "renderingRule": json.dumps({"rasterFunction": "NaturalColor"}), "f": "image"})
        key = hashlib.sha256(params.encode("utf8")).hexdigest()
        path = self.root / f"{key}.png"
        started = time.monotonic()
        if path.is_file() and datetime.now(timezone.utc).timestamp() - path.stat().st_mtime <= 7 * 86400:
            metrics.cache_s += time.monotonic() - started
            metrics.cache_hits += 1
            yield key, path
            return
        metrics.cache_s += time.monotonic() - started
        metrics.cache_misses += 1
        # A catalog query checks actual raster coverage, rather than the broad service extent.
        coverage = urlencode({"where": "Category=1", "geometry": f"{view.longitude:.7f},{view.latitude:.7f}",
            "geometryType": "esriGeometryPoint", "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
            "returnCountOnly": "true", "f": "json"})
        try:
            payload = json.loads(self._get(f"{NAIP_URL}/query?{coverage}", 100_000, stop, metrics, "usgs_coverage"))
            count = payload["count"]
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError("USGS coverage check returned invalid data") from exc
        if not isinstance(count, int):
            raise RuntimeError("USGS coverage check returned invalid data")
        if count < 1:
            raise ImageryUnavailable("No USGS NAIP Plus aerial coverage at the view center; switch to Map")
        _check(stop, metrics)
        data = self._get(f"{NAIP_URL}/exportImage?{params}", stop=stop, metrics=metrics)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("USGS aerial export returned an invalid image")
        with _CACHE_WRITE_LOCK:
            _check(stop, metrics)
            _write_atomic(path, data)
        yield key, path


PROVIDERS = {"MAP": OpenStreetMapProvider, "AERIAL": USGSNAIPProvider}
