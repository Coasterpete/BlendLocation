"""Evaluated site terrain access in Blender world coordinates (meters)."""
from array import array
from math import ceil

from mathutils import Matrix, Vector

from .site_tools import buffered_contour_segments, validate_contour_interval
from .sites import terrain_objects


class SiteSurface:
    """Snapshot for a batch of queries. Recreate after scene or modifier edits."""
    def __init__(self, context, site):
        context.view_layer.update()
        self.depsgraph = context.evaluated_depsgraph_get()
        self.parts = []
        for obj in terrain_objects(site):
            evaluated = obj.evaluated_get(self.depsgraph)
            if not evaluated.data.polygons:
                continue
            matrix = evaluated.matrix_world.copy()
            try:
                inverse = matrix.inverted()
            except ValueError:
                continue
            points = [matrix @ Vector(co) for co in evaluated.bound_box]
            low = tuple(min(point[axis] for point in points) for axis in range(3))
            high = tuple(max(point[axis] for point in points) for axis in range(3))
            self.parts.append((evaluated, matrix, inverse, low, high))
        if not self.parts:
            raise ValueError("Terrain has no sampleable surface")

    def sample(self, east, north):
        """Highest evaluated hit in world space, or ValueError outside the surface."""
        tolerance = max(.001, abs(east) * 1.2e-7, abs(north) * 1.2e-7)
        candidates = [part for part in self.parts if
                      part[3][0] - tolerance <= east <= part[4][0] + tolerance and
                      part[3][1] - tolerance <= north <= part[4][1] + tolerance]
        hits, missed = [], []
        for part in candidates:
            elevation = self._ray(part, east, north)
            if elevation is None:
                missed.append(part)
            else:
                hits.append(elevation)
        exact_hit = bool(hits)
        for part in missed:
            low, high = part[3:5]
            # A ray grazing a shared vertex can hit one chunk and miss its
            # neighbor. Probe the missing border even if another chunk hit.
            if exact_hit and min(abs(east-low[0]), abs(east-high[0]),
                                 abs(north-low[1]), abs(north-high[1])) > tolerance:
                continue
            for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1), (-1, 0), (1, 0), (0, -1), (0, 1)):
                elevation = self._ray(part, east + dx*tolerance, north + dy*tolerance)
                if elevation is not None:
                    hits.append(elevation)
                    break
        if not hits:
            raise ValueError("Measurement point falls outside the actual terrain surface")
        return east, north, max(hits)

    def _ray(self, part, east, north):
        obj, matrix, inverse, low, high = part
        origin = inverse @ Vector((east, north, high[2] + 1))
        end = inverse @ Vector((east, north, low[2] - 1))
        direction = end - origin
        found, position, _, _ = obj.ray_cast(origin, direction, distance=direction.length, depsgraph=self.depsgraph)
        return (matrix @ position).z if found else None

    def elevation_range(self):
        minimum, maximum = float("inf"), float("-inf")
        for obj, matrix, _, low, high in self.parts:
            if matrix[2][0] == matrix[2][1] == 0:
                # With no X/Y contribution to height, bbox extrema are exact.
                lower, upper = low[2], high[2]
            else:
                co = array("f", [0]) * (3 * len(obj.data.vertices))
                obj.data.vertices.foreach_get("co", co)
                x, y, z, offset = matrix[2]
                heights = [a*x + b*y + c*z + offset for a, b, c in zip(co[0::3], co[1::3], co[2::3])]
                lower, upper = min(heights), max(heights)
            minimum, maximum = min(minimum, lower), max(maximum, upper)
        return minimum, maximum

    def triangles(self):
        """Yield one evaluated mesh at a time as world vertices and triangle indices."""
        for obj, matrix, _, _, _ in self.parts:
            mesh = obj.data
            mesh.calc_loop_triangles()
            raw = array("i", [0]) * (3 * len(mesh.loop_triangles))
            mesh.loop_triangles.foreach_get("vertices", raw)
            vertices = [tuple(matrix @ vertex.co) for vertex in mesh.vertices]
            yield vertices, zip(raw[0::3], raw[1::3], raw[2::3])

    def contour_segments(self, interval, *, use_numpy=True):
        """Yield raw intersections from the current evaluated scene snapshot."""
        validate_contour_interval(interval)
        low, high = min(part[3][2] for part in self.parts), max(part[4][2] for part in self.parts)
        # Rotated bounding boxes can overestimate the actual elevation range.
        if (high - low) / interval > 200:
            validate_contour_interval(interval, self.elevation_range())
        numpy = None
        if use_numpy:
            try:
                import numpy
            except (ImportError, OSError):
                pass
        identity = Matrix.Identity(4)
        for obj, matrix, _, bottom, top in self.parts:
            if ceil(bottom[2] / interval) * interval >= top[2]:
                continue
            mesh = obj.data
            mesh.calc_loop_triangles()
            triangles = array("i", [0]) * (3 * len(mesh.loop_triangles))
            mesh.loop_triangles.foreach_get("vertices", triangles)
            coordinates = array("f", [0]) * (3 * len(mesh.vertices))
            if matrix == identity:
                mesh.vertices.foreach_get("co", coordinates)
            else:
                for index, vertex in enumerate(mesh.vertices):
                    x, y, z = matrix @ vertex.co
                    offset = index * 3
                    coordinates[offset], coordinates[offset+1], coordinates[offset+2] = x, y, z
            yield from buffered_contour_segments(coordinates, triangles, interval, numpy)
