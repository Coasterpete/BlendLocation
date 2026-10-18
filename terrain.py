"""Provider-neutral terrain sample container and mesh coordinates."""
from dataclasses import dataclass
from bisect import bisect_right
from math import isfinite


@dataclass
class ElevationGrid:
    longitudes: list
    latitudes: list  # north to south
    elevations: list  # rows north to south
    provider: str
    zoom: int | None = None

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


def clip_grid(grid, area):
    grid.validate()
    west, south, east, north = area.bounds
    epsilon = 1e-9
    if (grid.longitudes[0] > west + epsilon or grid.longitudes[-1] < east - epsilon
            or grid.latitudes[0] < north - epsilon or grid.latitudes[-1] > south + epsilon):
        raise ValueError("DEM samples do not cover the requested site boundaries")
    longitudes = [west] + [value for value in grid.longitudes if west < value < east] + [east]
    latitudes = [north] + [value for value in grid.latitudes if south < value < north] + [south]
    negative_latitudes = [-value for value in grid.latitudes]
    elevations = []
    for latitude in latitudes:
        row_index = max(0, min(len(grid.latitudes) - 2, bisect_right(negative_latitudes, -latitude) - 1))
        fraction_y = (grid.latitudes[row_index] - latitude) / (grid.latitudes[row_index] - grid.latitudes[row_index + 1])
        row = []
        for longitude in longitudes:
            column = max(0, min(len(grid.longitudes) - 2, bisect_right(grid.longitudes, longitude) - 1))
            fraction_x = (longitude - grid.longitudes[column]) / (grid.longitudes[column + 1] - grid.longitudes[column])
            top = grid.elevations[row_index][column] * (1 - fraction_x) + grid.elevations[row_index][column + 1] * fraction_x
            bottom = grid.elevations[row_index + 1][column] * (1 - fraction_x) + grid.elevations[row_index + 1][column + 1] * fraction_x
            row.append(top * (1 - fraction_y) + bottom * fraction_y)
        elevations.append(row)
    return ElevationGrid(longitudes, latitudes, elevations, grid.provider, grid.zoom)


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
