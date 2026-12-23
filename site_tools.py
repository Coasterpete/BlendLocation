"""Metric boundary, distance, grade and contour calculations."""
from math import ceil, hypot, isfinite, sqrt

ACRE_M2 = 4046.8564224
FEET_PER_METER = 3.280839895


def polygon_measurements(points):
    if len(points) < 3 or not all(isfinite(value) for point in points for value in point[:2]):
        raise ValueError("A boundary requires at least three finite points")
    edges = list(zip(points, points[1:] + points[:1]))
    area = abs(sum(start[0] * end[1] - end[0] * start[1] for start, end in edges)) / 2
    perimeter = sum(hypot(end[0] - start[0], end[1] - start[1]) for start, end in edges)
    return {"area_m2": area, "area_acres": area / ACRE_M2, "perimeter_m": perimeter}


def distance_measurements(start, end):
    horizontal = hypot(end[0] - start[0], end[1] - start[1])
    rise = end[2] - start[2]
    return {"horizontal_m": horizontal, "spatial_m": sqrt(horizontal ** 2 + rise ** 2),
            "rise_m": rise, "grade_percent": rise / horizontal * 100 if horizontal > 1e-9 else None,
            "start_elevation_m": start[2], "end_elevation_m": end[2]}


def validate_contour_interval(interval, elevation_range=None):
    if not isfinite(interval) or interval <= 0:
        raise ValueError("Contour interval must be positive")
    if elevation_range is not None and (elevation_range[1] - elevation_range[0]) / interval > 200:
        raise ValueError("Contour request exceeds 200 elevation levels; increase interval")


def contour_segments(vertices, triangles, interval, max_segments=200000, elevation_range=None):
    validate_contour_interval(interval)
    minimum, maximum = elevation_range or (min(vertex[2] for vertex in vertices),
                                           max(vertex[2] for vertex in vertices))
    validate_contour_interval(interval, (minimum, maximum))
    segments = []
    for triangle in triangles:
        points = [vertices[index] for index in triangle]
        low, high = min(point[2] for point in points), max(point[2] for point in points)
        if high - low < 1e-9:
            continue
        level = ceil(low / interval) * interval
        while level <= high:
            intersections = []
            for start, end in zip(points, points[1:] + points[:1]):
                if end[2] < start[2]:
                    start, end = end, start
                if start[2] <= level < end[2]:
                    fraction = (level - start[2]) / (end[2] - start[2])
                    intersections.append(tuple(start[axis] + fraction * (end[axis] - start[axis]) for axis in range(3)))
            if len(intersections) == 2 and intersections[0] != intersections[1]:
                segments.append(tuple(intersections))
                if len(segments) > max_segments:
                    raise ValueError("Contour request exceeds 200,000 segments; increase interval")
            level += interval
    return segments


def _contour_candidates(heights, triangles, interval, numpy):
    if numpy is None:
        indices = memoryview(triangles)
        for a, b, c in zip(indices[0::3], indices[1::3], indices[2::3]):
            za, zb, zc = heights[a], heights[b], heights[c]
            low, high = min(za, zb, zc), max(za, zb, zc)
            if high - low >= 1e-9 and ceil(low / interval) * interval < high:
                yield a, b, c
        return

    # Gather only heights first. The expensive edge math and Python objects
    # are limited to triangles that actually have a level in [low, high).
    indices = numpy.frombuffer(triangles, dtype=numpy.int32).reshape(-1, 3)
    z = numpy.frombuffer(heights, dtype=numpy.float32)
    a, b, c = z[indices[:, 0]], z[indices[:, 1]], z[indices[:, 2]]
    low = numpy.minimum(numpy.minimum(a, b), c).astype(numpy.float64)
    high = numpy.maximum(numpy.maximum(a, b), c).astype(numpy.float64)
    crosses = (high - low >= 1e-9) & (numpy.ceil(low / interval) * interval < high)
    yield from indices[crosses].tolist()


def _at_level(coordinates, start, end, level):
    i, j = 3 * start, 3 * end
    z = coordinates[i + 2]
    fraction = (level - z) / (coordinates[j + 2] - z)
    return (coordinates[i] + fraction * (coordinates[j] - coordinates[i]),
            coordinates[i + 1] + fraction * (coordinates[j + 1] - coordinates[i + 1]),
            level)


def buffered_contour_segments(coordinates, triangles, interval, numpy=None):
    """Intersect world-space float32 positions with a shared set of contour levels."""
    heights = coordinates[2::3]
    for triangle in _contour_candidates(heights, triangles, interval, numpy):
        a, b, c = sorted(triangle, key=heights.__getitem__)
        first = ceil(heights[a] / interval)
        level = first * interval
        if level < heights[a]:  # Roundoff at an exact step.
            first += 1
            level = first * interval
        while level < heights[c]:
            # Always interpolate from the lower endpoint. Neighbors then
            # agree bit for bit, even when their triangles have other levels.
            start = _at_level(coordinates, a, c, level)
            end = (_at_level(coordinates, a, b, level) if level < heights[b]
                   else _at_level(coordinates, b, c, level))
            if start != end:
                yield start, end
            first += 1
            level = first * interval
