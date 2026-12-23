"""Bounded numeric mesh preparation. No Blender or optional imports."""
from array import array
from dataclasses import dataclass
from functools import lru_cache
from math import sqrt
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryDirectory
from time import perf_counter

from .imagery import check_cancel


@lru_cache(maxsize=4)
def topology(cells_x, cells_y):
    columns = cells_x + 1
    vertices = array("i")
    corner_edges = array("i")
    horizontal = (cells_y + 1) * cells_x
    vertical = cells_y * columns
    edges = array("i", [0]) * (2 * (horizontal + vertical))
    edges[0:2*horizontal:2] = array("i", (row * columns + column for row in range(cells_y + 1)
                                         for column in range(cells_x)))
    edges[1:2*horizontal:2] = array("i", (vertex + 1 for vertex in edges[0:2*horizontal:2]))
    edges[2*horizontal::2] = array("i", range(vertical))
    edges[2*horizontal+1::2] = array("i", range(columns, vertical + columns))
    for row in range(cells_y):
        for column in range(cells_x):
            index = row * columns + column
            vertices.extend((index, index + columns, index + columns + 1, index + 1))
            top = row * cells_x + column
            left = horizontal + index
            corner_edges.extend((left, top + cells_x, left + 1, top))
    faces = cells_x * cells_y
    return vertices, array("i", range(0, faces * 4, 4)), array("b", [1]) * faces, edges, corner_edges


def seam_indices(plan, chunk):
    columns = chunk.cells_x + 1
    for row in range(chunk.cells_y + 1):
        if (row == 0 and chunk.row > 0 or
                row == chunk.cells_y and chunk.row + row < plan.cells_y):
            for column in range(columns):
                yield row, column, row * columns + column
        else:
            if chunk.column > 0:
                yield row, 0, row * columns
            if chunk.column + chunk.cells_x < plan.cells_x:
                yield row, chunk.cells_x, row * columns + chunk.cells_x


@dataclass
class MeshBuffers:
    coordinates: array
    uv: array
    normals: array


def prepare_buffers(plan, chunk, grid, asset, stop, metrics):
    started = perf_counter()
    halo = plan.halo(chunk)
    if (grid.longitudes, grid.latitudes) != plan.coordinates(halo):
        raise ValueError("Provider returned elevations outside the requested terrain lattice")
    grid.validate()
    area = plan.area
    east = array("f", (area.geo_to_local(area.latitude, value)[0] for value in grid.longitudes))
    north = array("f", (area.geo_to_local(value, area.longitude)[1] for value in grid.latitudes))
    left, top = chunk.column - halo.column, chunk.row - halo.row
    right, bottom = left + chunk.cells_x + 1, top + chunk.cells_y + 1
    coordinates = array("f")
    row_buffer = array("f", [0]) * (3 * (right - left))
    row_buffer[0::3] = east[left:right]
    for row in range(top, bottom):
        check_cancel(stop)
        row_buffer[1::3] = array("f", [north[row]]) * (right - left)
        row_buffer[2::3] = array("f", grid.elevations[row][left:right])
        coordinates.extend(row_buffer)
    topology(chunk.cells_x, chunk.cells_y)
    metrics["geometry"] = metrics.get("geometry", 0) + perf_counter() - started

    started = perf_counter()
    uv = array("f")
    if asset:
        u = array("f", (asset.uv(area, x, 0)[0] for x in east[left:right]))
        v = [asset.uv(area, 0, y)[1] for y in north[top:bottom]]
        columns = chunk.cells_x
        # The same U coordinates repeat along each row of quads. Reuse the
        # interleaved loop buffer and assign the two V values in bulk.
        uv_row = array("f", [0]) * (columns * 8)
        uv_row[0::8] = uv_row[2::8] = u[:-1]
        uv_row[4::8] = uv_row[6::8] = u[1:]
        for upper, lower in zip(v, v[1:]):
            check_cancel(stop)
            uv_row[1::8] = uv_row[7::8] = array("f", [upper]) * columns
            uv_row[3::8] = uv_row[5::8] = array("f", [lower]) * columns
            uv.extend(uv_row)
    metrics["uv_preparation"] = metrics.get("uv_preparation", 0) + perf_counter() - started

    started = perf_counter()
    normals = array("f")
    for row, column, _ in seam_indices(plan, chunk):
        j, i = top + row, left + column
        a, b = max(0, i - 1), min(len(east) - 1, i + 1)
        c, d = max(0, j - 1), min(len(north) - 1, j + 1)
        x = (grid.elevations[j][a] - grid.elevations[j][b]) / (east[b] - east[a])
        y = (grid.elevations[c][i] - grid.elevations[d][i]) / (north[d] - north[c])
        length = sqrt(x*x + y*y + 1)
        normals.extend((x / length, y / length, 1 / length))
    metrics["normal_preparation"] = metrics.get("normal_preparation", 0) + perf_counter() - started
    return MeshBuffers(coordinates, uv, normals)


class TerrainSpool:
    """Transfer prepared chunks to the main thread without a site-wide RAM queue."""
    def __init__(self, plan, has_uv):
        self.plan, self.has_uv = plan, has_uv
        self.temporary = TemporaryDirectory(prefix="blendlocation-terrain-")
        self.path = Path(self.temporary.name)
        self.metrics = {}
        self.minimum, self.maximum = float("inf"), float("-inf")
        self.info = None
        # 12 bytes per stored vertex, up to 32 bytes for UV loops and
        # 12 bytes per vertex in the worst case for sparse seam normals.
        try:
            if disk_usage(self.path).free < plan.stored_vertices * (56 if has_uv else 24) + 16_000_000:
                raise ValueError("Insufficient free temporary disk space to stage terrain")
        except BaseException:
            self.close()
            raise

    def append(self, index, chunk, grid, asset, stop):
        buffers = prepare_buffers(self.plan, chunk, grid, asset, stop, self.metrics)
        heights = buffers.coordinates[2::3]
        self.minimum = min(self.minimum, min(heights))
        self.maximum = max(self.maximum, max(heights))
        started = perf_counter()
        with (self.path / str(index)).open("wb") as output:
            for values in (buffers.coordinates, buffers.uv, buffers.normals):
                values.tofile(output)
        self.metrics["spool_write"] = self.metrics.get("spool_write", 0) + perf_counter() - started
        info = (grid.provider, grid.zoom, grid.source, grid.resampled, grid.notices)
        if self.info is not None and info != self.info:
            raise ValueError("DEM windows returned inconsistent site metadata")
        self.info = info

    def read(self, index, chunk):
        """Transfer one prepared chunk and remove its spool file after reading."""
        vertex_count = (chunk.cells_x + 1) * (chunk.cells_y + 1)
        coordinates, uv, normals = array("f"), array("f"), array("f")
        path = self.path / str(index)
        with path.open("rb") as source:
            coordinates.fromfile(source, vertex_count * 3)
            if self.has_uv:
                uv.fromfile(source, chunk.cells_x * chunk.cells_y * 8)
            normals.fromfile(source, 3 * sum(1 for _ in seam_indices(self.plan, chunk)))
        # Chunks are read once by the transaction. Release disk as the
        # corresponding mesh moves to Blender's detached staging data.
        path.unlink()
        return MeshBuffers(coordinates, uv, normals)

    def close(self):
        self.temporary.cleanup()
