"""Provider-neutral terrain sample container and mesh coordinates."""
from dataclasses import dataclass, field, replace
from bisect import bisect_right
from math import ceil, isfinite


SAMPLING_ITEMS = [(str(spacing), f"{name} · {spacing} m", "Requested mesh spacing; source detail may be coarser")
                  for name, spacing in (("Ultra", 1), ("Very High", 2), ("High", 5),
                                        ("Standard", 10), ("Low", 25), ("Regional", 90))]
DEFAULT_SAMPLING_M = 10
# The original full-grid and single-mesh scripting APIs keep their safety limit.
MAX_SINGLE_MESH_VERTICES = 1_100_000
DEFAULT_CHUNK_CELLS = 256
DEFAULT_SITE_VERTICES = 5_000_000
MAX_SITE_VERTICES = 6_000_000
DEFAULT_SITE_MEMORY_MB = 1536
MAX_CHUNKS = 512


@dataclass(frozen=True)
class TerrainLimits:
    max_vertices: int = MAX_SINGLE_MESH_VERTICES
    max_memory_mb: int = 1024
    chunk_cells: int = DEFAULT_CHUNK_CELLS

    def validate(self):
        if (not isinstance(self.max_vertices, int) or self.max_vertices < 4
                or not isinstance(self.max_memory_mb, int) or not 64 <= self.max_memory_mb <= 16384
                or not isinstance(self.chunk_cells, int) or not 1 <= self.chunk_cells <= 1024):
            raise ValueError("Invalid terrain vertex, memory or chunk budget")


@dataclass(frozen=True)
class TerrainChunk:
    column: int
    row: int
    cells_x: int
    cells_y: int


@dataclass(frozen=True)
class TerrainPlan:
    area: object
    requested_spacing_m: float
    cells_x: int
    cells_y: int
    limits: TerrainLimits

    @property
    def columns(self):
        return self.cells_x + 1

    @property
    def rows(self):
        return self.cells_y + 1

    @property
    def vertex_count(self):
        return self.columns * self.rows

    @property
    def spacing(self):
        return self.area.width_m / self.cells_x, self.area.height_m / self.cells_y

    @property
    def chunk_count(self):
        return ceil(self.cells_x / self.limits.chunk_cells) * ceil(self.cells_y / self.limits.chunk_cells)

    @property
    def stored_vertices(self):
        step = self.limits.chunk_cells
        return (self.cells_x + ceil(self.cells_x / step)) * (self.cells_y + ceil(self.cells_y / step))

    @property
    def largest_chunk_vertices(self):
        step = self.limits.chunk_cells
        return (min(self.cells_x, step) + 1) * (min(self.cells_y, step) + 1)

    def streaming_memory_mb(self, working_bytes=0):
        # Scene mesh/edges, normals, geographic UVs, one preparation/commit
        # buffer set and provider workspace. The previous scene and undo are extra.
        return ceil((self.stored_vertices * 210 + self.largest_chunk_vertices * 240 + working_bytes) / 1_000_000) + 48

    def enforce_streaming(self, working_bytes=0):
        if self.chunk_count > MAX_CHUNKS or self.largest_chunk_vertices > 513 ** 2:
            raise ValueError(f"Terrain exceeds the chunk limits ({MAX_CHUNKS} objects, 263,169 vertices per chunk)")
        if self.stored_vertices > min(self.limits.max_vertices, MAX_SITE_VERTICES):
            raise ValueError(f"Terrain needs {self.stored_vertices:,} vertices including shared edges; "
                             f"budget is {min(self.limits.max_vertices, MAX_SITE_VERTICES):,}. Resolution was not changed")
        memory = self.streaming_memory_mb(working_bytes)
        if memory > self.limits.max_memory_mb:
            raise ValueError(f"Terrain needs approximately {memory:,} MB; budget is {self.limits.max_memory_mb:,} MB. "
                             "Resolution was not changed")

    def halo(self, chunk):
        left, top = max(0, chunk.column - 1), max(0, chunk.row - 1)
        right = min(self.cells_x, chunk.column + chunk.cells_x + 1)
        bottom = min(self.cells_y, chunk.row + chunk.cells_y + 1)
        return TerrainChunk(left, top, right - left, bottom - top)

    def estimated_memory_mb(self, source_samples=0):
        # Conservative planning estimate: Python geometry/topology, Blender mesh,
        # UV working arrays, source doubles and bounded decoded-tile buffers.
        # Excludes existing scene data, undo history and imagery acquisition.
        return ceil((self.vertex_count * 640 + source_samples * 96) / 1_000_000) + 32

    def enforce(self, source_samples=0, single_mesh=False):
        if self.vertex_count > self.limits.max_vertices:
            raise ValueError(f"Terrain needs {self.vertex_count:,} vertices; budget is {self.limits.max_vertices:,}. "
                             "Reduce the area or explicitly choose coarser sampling; resolution was not changed")
        if single_mesh and self.vertex_count > MAX_SINGLE_MESH_VERTICES:
            raise ValueError("Terrain exceeds the single-mesh compatibility limit; use the streamed import")
        memory = self.estimated_memory_mb(source_samples)
        if memory > self.limits.max_memory_mb:
            raise ValueError(f"Terrain needs approximately {memory:,} MB; budget is {self.limits.max_memory_mb:,} MB. "
                             "Reduce the area or raise the memory budget; resolution was not changed")

    def chunks(self):
        step = self.limits.chunk_cells
        for row in range(0, self.cells_y, step):
            for column in range(0, self.cells_x, step):
                yield TerrainChunk(column, row, min(step, self.cells_x - column), min(step, self.cells_y - row))

    def coordinates(self, chunk=None):
        chunk = chunk or TerrainChunk(0, 0, self.cells_x, self.cells_y)
        west, south, east, north = self.area.bounds
        # Global integer indices give shared edges bit-identical coordinates,
        # including partial final chunks. Never round per-chunk footprints.
        return ([east if i == self.cells_x else west + (east - west) * i / self.cells_x
                 for i in range(chunk.column, chunk.column + chunk.cells_x + 1)],
                [south if j == self.cells_y else north - (north - south) * j / self.cells_y
                 for j in range(chunk.row, chunk.row + chunk.cells_y + 1)])


def plan_terrain(area, sampling_m=DEFAULT_SAMPLING_M, limits=None):
    area.validate()
    limits = limits or TerrainLimits()
    limits.validate()
    if not isfinite(sampling_m) or sampling_m not in {1, 2, 5, 10, 25, 90}:
        raise ValueError("Choose terrain sampling of 1, 2, 5, 10, 25 or 90 meters")
    return TerrainPlan(area, sampling_m, ceil(area.width_m / sampling_m), ceil(area.height_m / sampling_m), limits)


@dataclass(frozen=True)
class SourceInfo:
    # Dataset resolution must come from dataset metadata, never a requested
    # output pixel size or a Web Mercator zoom level.
    native_resolution_m: float | None = None
    tile_spacing_m: float | None = None
    vertical_datum: str = "Unknown / varies; no vertical datum conversion"
    synthetic: bool = False
    description: str = "Native source resolution unknown"
    horizontal_crs: str = ""
    elevation_unit: str = "meters"
    products: tuple = ()  # per-raster metadata/lineage; serialized with the site
    raster_spacing_m: float | None = None  # largest delivered cell axis, independent of lineage
    upstream_detail: str = "Unknown / varies"

    def __post_init__(self):
        for value in (self.native_resolution_m, self.tile_spacing_m, self.raster_spacing_m):
            if value is not None and (not isfinite(value) or value <= 0):
                raise ValueError("Known source spacing must be finite and positive")


@dataclass
class ElevationGrid:
    longitudes: list
    latitudes: list  # north to south
    elevations: list  # rows north to south
    provider: str
    zoom: int | None = None
    source: SourceInfo = field(default_factory=SourceInfo)
    requested_spacing_m: float | None = None
    resampled: bool = False
    notices: tuple = ()

    def validate(self):
        if len(self.longitudes) < 2 or len(self.latitudes) < 2:
            raise ValueError("Requested area contains fewer than two source pixels per axis")
        if len(self.elevations) != len(self.latitudes) or any(
                len(row) != len(self.longitudes) for row in self.elevations):
            raise ValueError("DEM grid dimensions do not match")
        if not all(isfinite(value) for row in self.elevations for value in row):
            raise ValueError("DEM contains non-finite elevations")
        if not all(isfinite(value) for value in self.longitudes + self.latitudes):
            raise ValueError("DEM contains non-finite coordinates")
        if any(right <= left for left, right in zip(self.longitudes, self.longitudes[1:])):
            raise ValueError("DEM longitudes must increase")
        if any(south >= north for north, south in zip(self.latitudes, self.latitudes[1:])):
            raise ValueError("DEM latitudes must decrease")


def clip_grid(grid, area, stop=None):
    grid.validate()
    west, south, east, north = area.bounds
    epsilon = 1e-9
    if (grid.longitudes[0] > west + epsilon or grid.longitudes[-1] < east - epsilon
            or grid.latitudes[0] < north - epsilon or grid.latitudes[-1] > south + epsilon):
        raise ValueError("DEM samples do not cover the requested site boundaries")
    longitudes = [west] + [value for value in grid.longitudes if west < value < east] + [east]
    latitudes = [north] + [value for value in grid.latitudes if south < value < north] + [south]
    return sample_grid(grid, longitudes, latitudes, stop=stop)


def sample_grid(grid, longitudes, latitudes, progress=lambda done, total: None, stop=None):
    """Bilinear sample from one validated source; no extrapolation or nodata fill."""
    from .imagery import check_cancel
    check_cancel(stop)
    if (longitudes[0] < grid.longitudes[0] - 1e-9 or longitudes[-1] > grid.longitudes[-1] + 1e-9
            or latitudes[0] > grid.latitudes[0] + 1e-9 or latitudes[-1] < grid.latitudes[-1] - 1e-9):
        raise ValueError("DEM samples do not cover the requested site boundaries")
    negative_latitudes = [-value for value in grid.latitudes]
    columns = []
    for longitude in longitudes:
        column = max(0, min(len(grid.longitudes) - 2, bisect_right(grid.longitudes, longitude) - 1))
        fx = (longitude - grid.longitudes[column]) / (grid.longitudes[column + 1] - grid.longitudes[column])
        columns.append((column, max(0.0, min(1.0, fx))))
    elevations = []
    for index, latitude in enumerate(latitudes):
        check_cancel(stop)
        j = max(0, min(len(grid.latitudes) - 2, bisect_right(negative_latitudes, -latitude) - 1))
        fy = max(0.0, min(1.0, (grid.latitudes[j] - latitude) / (grid.latitudes[j] - grid.latitudes[j + 1])))
        row = []
        for i, fx in columns:
            top = grid.elevations[j][i] * (1 - fx) + grid.elevations[j][i + 1] * fx
            bottom = grid.elevations[j + 1][i] * (1 - fx) + grid.elevations[j + 1][i + 1] * fx
            row.append(top * (1 - fy) + bottom * fy)
        elevations.append(row)
        progress(index + 1, len(latitudes))
    return replace(grid, longitudes=longitudes, latitudes=latitudes, elevations=elevations, resampled=True)


def resample_grid(grid, plan, progress=lambda done, total: None, stop=None):
    from .imagery import check_cancel
    check_cancel(stop)
    plan.enforce(len(grid.longitudes) * len(grid.latitudes), single_mesh=True)
    grid.validate()
    longitudes, latitudes = plan.coordinates()
    # Match all coordinates, including endpoints and interior intervals. A
    # provider's declared spacing alone is insufficient to reuse its lattice.
    if grid.longitudes == longitudes and grid.latitudes == latitudes:
        progress(plan.rows, plan.rows)
        return grid if grid.requested_spacing_m == plan.requested_spacing_m else replace(
            grid, requested_spacing_m=plan.requested_spacing_m)
    result = sample_grid(grid, longitudes, latitudes, progress, stop)
    return replace(result, requested_spacing_m=plan.requested_spacing_m)


def iter_terrain_chunks(grid, plan, progress=lambda done, total: None, stop=None, *, halo=False):
    """Sample one global lattice rectangle at a time, with optional normal support."""
    if not halo:
        plan.enforce(len(grid.longitudes) * len(grid.latitudes))
    grid.validate()
    for index, chunk in enumerate(plan.chunks()):
        result = sample_grid(grid, *plan.coordinates(plan.halo(chunk) if halo else chunk), stop=stop)
        progress(index + 1, plan.chunk_count)
        yield chunk, replace(result, requested_spacing_m=plan.requested_spacing_m)


def mesh_data(grid, area):
    grid.validate()
    vertices = []
    for latitude, row in zip(grid.latitudes, grid.elevations):
        for longitude, elevation in zip(grid.longitudes, row):
            x, y = area.geo_to_local(latitude, longitude)
            vertices.append((x, y, elevation))
    columns = len(grid.longitudes)
    faces = []
    for j in range(len(grid.latitudes) - 1):
        for i in range(columns - 1):
            a = j * columns + i
            faces.append((a, a + columns, a + columns + 1, a + 1))
    return vertices, faces
