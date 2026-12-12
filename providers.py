"""Provider-neutral elevation grids with explicit source provenance and budgets."""
from math import ceil, cos, floor, isfinite, pi, radians
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .geo import lat_to_pixel, lon_to_pixel, pixel_to_lat, pixel_to_lon
from .terrain import DEFAULT_SAMPLING_M, ElevationGrid, SourceInfo, clip_grid
from .imagery import check_cancel
from .terrarium import decode_terrarium
from .map_imagery import _write_atomic
from .dem_base import DEMPlan, DEMProvider

TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
MAX_PIXELS = 4_000_000  # support raster, independent of output mesh sampling
MAX_TILES = 64
MAX_ZOOM = 15  # Tilezen's documented maximum for 256-pixel Terrarium tiles


def default_cache_dir():
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "BlendLocation" / "terrarium"


class MapzenTerrariumProvider(DEMProvider):
    id = "mapzen_terrarium"

    @classmethod
    def from_options(cls, options):
        return cls(Path(options["cache_dir"]) / "terrarium", options["sampling_m"],
                   max_tiles=options.get("max_dem_tiles", MAX_TILES))

    def __init__(self, cache_dir=None, sampling_m=DEFAULT_SAMPLING_M,
                 max_pixels=MAX_PIXELS, max_tiles=MAX_TILES):
        self.cache_dir = Path(cache_dir) if cache_dir else default_cache_dir()
        self.sampling_m = sampling_m
        if not isfinite(sampling_m) or sampling_m <= 0 or max_pixels < 4 or max_tiles < 1:
            raise ValueError("Invalid DEM sampling or source resource limits")
        self.max_pixels, self.max_tiles = max_pixels, max_tiles

    @staticmethod
    def pixel_spacing(area, zoom):
        return 2 * pi * 6378137 * cos(radians(area.latitude)) / (256 * 2 ** zoom)

    def source_info(self, area, zoom):
        return SourceInfo(tile_spacing_m=self.pixel_spacing(area, zoom),
                          description="Mapzen mixed DEM sources; native resolution varies / unknown")

    def plan(self, area):
        zoom, extent = self._choose_zoom(area)
        x0, x1, y0, y1 = extent
        notices = ("Bilinear resampling; native DEM resolution varies / unknown; no new elevation detail",)
        if self.pixel_spacing(area, zoom) > self.sampling_m:
            notices += (f"Mapzen maximum zoom {MAX_ZOOM}: tile spacing ~{self.pixel_spacing(area, zoom):.2f} m; "
                        f"{self.sampling_m:g} m mesh spacing requires interpolation",)
        return DEMPlan((x1 - x0 + 3) * (y1 - y0 + 3), self.source_info(area, zoom), zoom, extent,
                       (x1 // 256 - x0 // 256 + 1) * (y1 // 256 - y0 // 256 + 1), notices)

    @staticmethod
    def _extent(area, zoom):
        west, south, east, north = area.bounds
        x0 = max(0, floor(lon_to_pixel(west, zoom) - 0.5))
        x1 = min(256 * 2 ** zoom - 1, ceil(lon_to_pixel(east, zoom) - 0.5))
        y0 = max(0, floor(lat_to_pixel(north, zoom) - 0.5))
        y1 = min(256 * 2 ** zoom - 1, ceil(lat_to_pixel(south, zoom) - 0.5))
        return x0, x1, y0, y1

    def _choose_zoom(self, area):
        area.validate()
        for zoom in range(MAX_ZOOM + 1):
            if self.pixel_spacing(area, zoom) <= self.sampling_m:
                break
        extent = x0, x1, y0, y1 = self._extent(area, zoom)
        cols, rows = x1 - x0 + 1, y1 - y0 + 1
        tiles = (x1 // 256 - x0 // 256 + 1) * (y1 // 256 - y0 // 256 + 1)
        if cols < 2 or rows < 2:
            raise ValueError("Area contains fewer than two available source pixels per axis")
        if cols * rows > self.max_pixels or tiles > self.max_tiles:
            raise ValueError(f"DEM needs {cols * rows:,} support samples / {tiles} tiles; limits are "
                             f"{self.max_pixels:,} / {self.max_tiles}. Reduce the area, raise the DEM tile budget, "
                             "or explicitly choose coarser sampling; zoom was not lowered")
        return zoom, extent

    def _tile(self, zoom, x, y):
        path = self.cache_dir / str(zoom) / str(x) / f"{y}.png"
        if path.exists():
            try:
                if path.stat().st_size > 2_000_000:
                    raise ValueError("Cached terrain tile exceeds 2 MB")
                samples = decode_terrarium(path.read_bytes())
                if len(samples) != 256 or any(len(row) != 256 for row in samples):
                    raise ValueError("Invalid cached tile dimensions")
                return samples
            except (ValueError, OSError):
                # A damaged cache entry is replaced by a fresh download.
                path.unlink(missing_ok=True)
        url = TILE_URL.format(z=zoom, x=x, y=y)
        try:
            with urlopen(Request(url, headers={"User-Agent": "BlendLocation/0.4.0 (https://github.com/Coasterpete/BlendLocation)"}), timeout=20) as response:
                data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Terrain tile exceeds 2 MB limit")
            samples = decode_terrarium(data)
            if len(samples) != 256 or any(len(row) != 256 for row in samples):
                raise ValueError("Expected a 256 × 256 Terrarium tile")
            _write_atomic(path, data)
            return samples
        except HTTPError as exc:
            if exc.code == 404:
                raise ValueError(f"Mapzen terrain unavailable at {zoom}/{x}/{y}. No elevation was substituted; "
                                 "choose another area or explicitly select a coarser sampling setting") from exc
            raise RuntimeError(f"Could not download terrain tile {zoom}/{x}/{y}: {exc}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Could not download terrain tile {zoom}/{x}/{y}: {exc}") from exc

    def fetch(self, area, progress=lambda done, total: None, stop=None):
        check_cancel(stop)
        area.validate()
        plan = self.plan(area)
        zoom, (x0, x1, y0, y1) = plan.zoom, plan.extent
        tiles = [(x, y) for y in range(y0 // 256, y1 // 256 + 1)
                 for x in range(x0 // 256, x1 // 256 + 1)]
        # Hold only one decoded tile alongside the bounded support grid. Disk
        # caching remains unchanged and completed tiles survive cancellation.
        elevations = [[0.0] * (x1 - x0 + 1) for _ in range(y1 - y0 + 1)]
        progress(0, len(tiles))
        for index, (x, y) in enumerate(tiles, 1):
            check_cancel(stop)
            decoded = self._tile(zoom, x, y)
            check_cancel(stop)
            left, right = max(x0, x * 256), min(x1 + 1, (x + 1) * 256)
            for row in range(max(y0, y * 256), min(y1 + 1, (y + 1) * 256)):
                elevations[row - y0][left - x0:right - x0] = decoded[row % 256][left % 256:left % 256 + right - left]
            progress(index, len(tiles))
        check_cancel(stop)
        return clip_grid(ElevationGrid(
            [pixel_to_lon(x + 0.5, zoom) for x in range(x0, x1 + 1)],
            [pixel_to_lat(y + 0.5, zoom) for y in range(y0, y1 + 1)],
            elevations, self.id, zoom, plan.source, notices=plan.notices), area, stop=stop)


class FixtureProvider(DEMProvider):
    id = "offline_fixture"

    def plan(self, area):
        area.validate()
        return DEMPlan(16, SourceInfo(synthetic=True, description="Synthetic offline fixture; no real-world accuracy"),
                       notices=("Synthetic offline fixture; not measured elevation",))

    def fetch(self, area, progress=lambda done, total: None, stop=None):
        check_cancel(stop)
        plan = self.plan(area)
        data = (Path(__file__).parent / "fixtures" / "hill.png").read_bytes()
        elevations = decode_terrarium(data)
        rows, cols = len(elevations), len(elevations[0])
        west, south, east, north = area.bounds
        progress(1, 1)
        return ElevationGrid(
            [west + (east - west) * i / (cols - 1) for i in range(cols)],
            [north - (north - south) * j / (rows - 1) for j in range(rows)],
            elevations, self.id, source=plan.source, notices=plan.notices)


# Lazy geospatial imports inside the adapter keep Mapzen dependency-free.
from .usgs import USGS3DEPProvider, LocalGeoTIFFProvider

PROVIDERS = {"MAPZEN": MapzenTerrariumProvider, "FIXTURE": FixtureProvider,
             "USGS": USGS3DEPProvider, "LOCAL_DEM": LocalGeoTIFFProvider}


def provider_from_options(options):
    try:
        provider_type = PROVIDERS[options["provider"]]
    except KeyError as exc:
        raise ValueError("Unknown elevation provider; no fallback was substituted") from exc
    return provider_type.from_options(options)
