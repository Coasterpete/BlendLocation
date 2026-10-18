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


def contour_segments(vertices, triangles, interval, max_segments=200000):
    if not isfinite(interval) or interval <= 0:
        raise ValueError("Contour interval must be positive")
    minimum = min(vertex[2] for vertex in vertices)
    maximum = max(vertex[2] for vertex in vertices)
    if (maximum - minimum) / interval > 200:
        raise ValueError("Contour request exceeds 200 elevation levels; increase interval")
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
                if (start[2] <= level < end[2]) or (end[2] <= level < start[2]):
                    fraction = (level - start[2]) / (end[2] - start[2])
                    intersections.append(tuple(start[axis] + fraction * (end[axis] - start[axis]) for axis in range(3)))
            if len(intersections) == 2:
                segments.append(tuple(intersections))
                if len(segments) > max_segments:
                    raise ValueError("Contour request exceeds 200,000 segments; increase interval")
            level += interval
    return segments
