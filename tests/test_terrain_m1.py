"""Terrain M1 planning, provenance, continuity and resource regressions."""
from dataclasses import replace
import importlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from test_core import PACKAGE, geo, providers, terrain

imagery = importlib.import_module(f"{PACKAGE}.imagery")
acquisition = importlib.import_module(f"{PACKAGE}.acquisition")


def plane(area):
    west, south, east, north = area.bounds
    # Includes negative and fractional meter elevations, with independent slopes.
    return terrain.ElevationGrid([west, east], [north, south],
                                 [[-1.25, 12.5], [100.0, 113.75]], "known_plane",
                                 source=terrain.SourceInfo(native_resolution_m=30))


class SamplingTests(unittest.TestCase):
    def test_all_six_presets_and_default(self):
        self.assertEqual([int(item[0]) for item in terrain.SAMPLING_ITEMS], [1, 2, 5, 10, 25, 90])
        self.assertEqual(terrain.DEFAULT_SAMPLING_M, 10)
        area = geo.Area(40, -80, 105, 97)
        for item in terrain.SAMPLING_ITEMS:
            with self.subTest(preset=item):
                spacing = int(item[0])
                plan = terrain.plan_terrain(area, spacing)
                result = terrain.resample_grid(plane(area), plan)
                self.assertEqual(result.requested_spacing_m, spacing)
                self.assertEqual(len(result.elevations) * len(result.elevations[0]), plan.vertex_count)
                self.assertTrue(all(value <= spacing for value in plan.spacing))
                vertices, faces = terrain.mesh_data(result, area)
                self.assertAlmostEqual(vertices[0][0], -area.width_m / 2)
                self.assertAlmostEqual(vertices[-1][1], -area.height_m / 2)
                self.assertEqual(len(faces), plan.cells_x * plan.cells_y)
                self.assertEqual(result.source.native_resolution_m, 30)
                self.assertTrue(result.resampled)

    def test_invalid_sampling_and_limits(self):
        area = geo.Area(40, -80, 100, 100)
        for spacing in (0, -1, float("nan"), 3, 100):
            with self.assertRaises(ValueError):
                terrain.plan_terrain(area, spacing)
        for limits in (terrain.TerrainLimits(3), terrain.TerrainLimits(max_memory_mb=0),
                       terrain.TerrainLimits(chunk_cells=0)):
            with self.assertRaises(ValueError):
                terrain.plan_terrain(area, 1, limits)
        for resolution in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                terrain.SourceInfo(native_resolution_m=resolution)

    def test_known_fractional_elevation_fixture(self):
        area = geo.Area(40, -80, 90, 90)
        result = terrain.resample_grid(plane(area), terrain.plan_terrain(area, 10))
        self.assertEqual(result.elevations[0][0], -1.25)
        self.assertEqual(result.elevations[-1][-1], 113.75)
        self.assertAlmostEqual(result.elevations[3][6], -1.25 + 13.75 * 2 / 3 + 101.25 / 3)
        fixture = providers.FixtureProvider().fetch(area)
        resampled = terrain.resample_grid(fixture, terrain.plan_terrain(area, 10))
        for j in range(4):
            for i in range(4):
                self.assertAlmostEqual(resampled.elevations[j * 3][i * 3], fixture.elevations[j][i])
        self.assertTrue(resampled.source.synthetic)
        self.assertIsNone(resampled.source.native_resolution_m)

    def test_above_old_512_limit_and_25_million_preflight(self):
        terrain.plan_terrain(geo.Area(40, -80, 600, 600), 1).enforce(single_mesh=True)
        plan = terrain.plan_terrain(geo.Area(40, -80, 5000, 5000), 1)
        self.assertEqual(plan.vertex_count, 25_010_001)
        with self.assertRaisesRegex(ValueError, "25,010,001"):
            plan.enforce(single_mesh=True)

    def test_exact_lattice_reuses_valid_grid_but_checks_interior_and_elevations(self):
        area = geo.Area(40, -80, 105, 97)
        plan = terrain.plan_terrain(area, 10)
        grid = terrain.resample_grid(plane(area), plan)
        with patch.object(terrain, "sample_grid") as sample:
            self.assertIs(terrain.resample_grid(grid, plan), grid)
            sample.assert_not_called()
        shifted = grid.longitudes.copy()
        shifted[1] = (shifted[1] + shifted[2]) / 2
        result = terrain.resample_grid(replace(grid, longitudes=shifted), plan)
        self.assertEqual(result.longitudes, grid.longitudes)
        self.assertIsNot(result.elevations, grid.elevations)
        invalid = [[float("nan")] * plan.columns] * plan.rows
        with self.assertRaisesRegex(ValueError, "non-finite elevations"):
            terrain.resample_grid(replace(grid, elevations=invalid), plan)


class ChunkTests(unittest.TestCase):
    def test_shared_edges_elevations_uvs_and_partial_chunks(self):
        area = geo.Area(60, 120, 75, 53)
        plan = terrain.plan_terrain(area, 2, terrain.TerrainLimits(chunk_cells=12))
        source = plane(area)
        full = terrain.resample_grid(source, plan)
        asset = imagery.RasterAsset(Path("unused"), 75, 53, area.bounds)
        samples = {}
        cells = set()
        progress = []
        for chunk, grid in terrain.iter_terrain_chunks(source, plan, lambda done, total: progress.append(done / total)):
            self.assertLessEqual(len(grid.longitudes) * len(grid.latitudes), 13 * 13)
            for j, latitude in enumerate(grid.latitudes):
                for i, longitude in enumerate(grid.longitudes):
                    key = (chunk.column + i, chunk.row + j)
                    sample = (longitude, latitude, grid.elevations[j][i])
                    self.assertEqual(sample, (full.longitudes[key[0]], full.latitudes[key[1]], full.elevations[key[1]][key[0]]))
                    if key in samples:
                        self.assertEqual(sample, samples[key])
                    samples[key] = sample
                    x, y = area.geo_to_local(latitude, longitude)
                    uv = asset.uv(area, x, y)
                    self.assertAlmostEqual(uv[0], key[0] / plan.cells_x)
                    self.assertAlmostEqual(uv[1], 1 - key[1] / plan.cells_y)
            for j in range(chunk.row, chunk.row + chunk.cells_y):
                for i in range(chunk.column, chunk.column + chunk.cells_x):
                    self.assertNotIn((i, j), cells)
                    cells.add((i, j))
        self.assertEqual(len(samples), plan.vertex_count)
        self.assertEqual(len(cells), plan.cells_x * plan.cells_y)
        self.assertEqual(progress[-1], 1)

    def test_row_and_chunk_cancellation(self):
        area = geo.Area(40, -80, 100, 100)
        plan = terrain.plan_terrain(area, 1, terrain.TerrainLimits(chunk_cells=10))
        stop = threading.Event()
        rows = []
        def cancel(done, total):
            rows.append(done)
            stop.set()
        with self.assertRaises(imagery.Cancelled):
            terrain.resample_grid(plane(area), plan, cancel, stop)
        self.assertEqual(rows, [1])
        stop.clear()
        chunks = terrain.iter_terrain_chunks(plane(area), plan, stop=stop)
        next(chunks)
        stop.set()
        with self.assertRaises(imagery.Cancelled):
            next(chunks)

    def test_nodata_and_missing_coverage_are_rejected(self):
        area = geo.Area(40, -80, 100, 100)
        grid = plane(area)
        grid.elevations[0][0] = float("nan")
        with self.assertRaisesRegex(ValueError, "non-finite"):
            terrain.resample_grid(grid, terrain.plan_terrain(area, 1))
        narrow = replace(plane(area), longitudes=[-80.00001, -79.99999])
        with self.assertRaisesRegex(ValueError, "boundaries"):
            terrain.resample_grid(narrow, terrain.plan_terrain(area, 1))


class MapzenTests(unittest.TestCase):
    def test_zoom_all_levels_and_maximum_zoom_fallback(self):
        area = geo.Area(40, -80, 100, 100)
        for spacing, expected in ((1, 15), (2, 15), (5, 15), (10, 14), (25, 13), (90, 11)):
            source = providers.MapzenTerrariumProvider(sampling_m=spacing)
            zoom, _ = source._choose_zoom(area)
            self.assertEqual(zoom, expected)
        for z in range(providers.MAX_ZOOM + 1):
            source = providers.MapzenTerrariumProvider(sampling_m=providers.MapzenTerrariumProvider.pixel_spacing(area, z) * 1.001)
            self.assertEqual(source._choose_zoom(area)[0], z)
        high_lat = geo.Area(75, 20, 100, 100)
        self.assertLess(providers.MapzenTerrariumProvider.pixel_spacing(high_lat, 15),
                        providers.MapzenTerrariumProvider.pixel_spacing(area, 15))

    def test_source_resolution_is_not_inferred_from_tile_pixels(self):
        area = geo.Area(40, -80, 100, 100)
        source = providers.MapzenTerrariumProvider(sampling_m=1)
        with patch.object(source, "_tile", return_value=[[12.5] * 256 for _ in range(256)]):
            grid = source.fetch(area)
        self.assertEqual(grid.zoom, 15)
        self.assertIsNone(grid.source.native_resolution_m)
        self.assertGreater(grid.source.tile_spacing_m, 1)
        self.assertTrue(any("maximum zoom" in notice for notice in grid.notices))
        self.assertTrue(all(value == 12.5 for row in grid.elevations for value in row))
        clipped = terrain.clip_grid(grid, area)
        self.assertEqual(clipped.source, grid.source)
        self.assertEqual(clipped.notices, grid.notices)

    def test_tile_borders_use_correct_neighbors(self):
        area = geo.Area(40, -80, 1000, 1000)
        source = providers.MapzenTerrariumProvider(sampling_m=1)
        def tile(z, tx, ty):
            return [[(tx * 256 + i) / 256 + (ty * 256 + j) / 128 for i in range(256)] for j in range(256)]
        with patch.object(source, "_tile", side_effect=tile):
            grid = source.fetch(area)
        # Check original interior source samples across tile boundaries.
        for j in range(1, len(grid.latitudes) - 1):
            for i in range(1, len(grid.longitudes) - 1):
                expected = (geo.lon_to_pixel(grid.longitudes[i], grid.zoom) - .5) / 256
                expected += (geo.lat_to_pixel(grid.latitudes[j], grid.zoom) - .5) / 128
                self.assertAlmostEqual(grid.elevations[j][i], expected, places=7)

    def test_tile_and_support_budget_do_not_lower_zoom(self):
        area = geo.Area(40, -80, 5000, 5000)
        for source in (providers.MapzenTerrariumProvider(sampling_m=1, max_tiles=1),
                       providers.MapzenTerrariumProvider(sampling_m=1, max_pixels=4)):
            with patch.object(source, "_tile") as fetch:
                with self.assertRaisesRegex(ValueError, "zoom was not lowered"):
                    source.fetch(area)
                fetch.assert_not_called()

    def test_missing_tile_fails_without_synthetic_or_coarser_substitution(self):
        with tempfile.TemporaryDirectory() as root:
            source = providers.MapzenTerrariumProvider(root)
            with patch.object(providers, "urlopen", side_effect=HTTPError("fixture", 404, "missing", {}, None)):
                with self.assertRaisesRegex(ValueError, "No elevation was substituted"):
                    source._tile(15, 100, 200)

    def test_disk_cache_reused_and_corrupt_cache_replaced(self):
        png = imagery.encode_rgba(256, 256, bytes([128, 12, 128, 255]) * 256 * 256)
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit): return png[:limit]
        with tempfile.TemporaryDirectory() as root:
            source = providers.MapzenTerrariumProvider(root)
            with patch.object(providers, "urlopen", return_value=Response()) as request:
                self.assertEqual(source._tile(15, 100, 200)[0][0], 12.5)
                source._tile(15, 100, 200)
                self.assertEqual(request.call_count, 1)
                (Path(root) / "15/100/200.png").write_bytes(b"corrupt")
                source._tile(15, 100, 200)
                self.assertEqual(request.call_count, 2)

    def test_cancel_between_tiles_preserves_completed_work(self):
        area = geo.Area(40, -80, 1000, 1000)
        source = providers.MapzenTerrariumProvider(sampling_m=1)
        stop = threading.Event()
        def progress(done, total):
            if done == 1:
                stop.set()
        with patch.object(source, "_tile", return_value=[[0] * 256 for _ in range(256)]) as fetch:
            with self.assertRaises(imagery.Cancelled):
                source.fetch(area, progress, stop)
            self.assertEqual(fetch.call_count, 1)


class ResourceTests(unittest.TestCase):
    def test_alternative_provider_uses_shared_acquisition_and_known_resolution(self):
        class AlternateProvider(providers.DEMProvider):
            id = "alternate_test"

            def plan(self, area):
                return providers.DEMPlan(4, terrain.SourceInfo(native_resolution_m=30))

            def fetch(self, area, progress=lambda done, total: None, stop=None):
                grid = plane(area)
                grid.provider = self.id
                progress(1, 1)
                return grid

        with tempfile.TemporaryDirectory() as root, patch.dict(providers.PROVIDERS, {"ALTERNATE": AlternateProvider}):
            grid, asset = acquisition.acquire(geo.Area(40, -80, 100, 100),
                                              {"provider": "ALTERNATE", "sampling_m": 1,
                                               "cache_dir": root, "imagery_provider": "NONE"})
        self.assertEqual(grid.provider, "alternate_test")
        self.assertEqual(grid.source.native_resolution_m, 30)
        self.assertEqual(grid.requested_spacing_m, 1)
        self.assertTrue(grid.resampled)
        self.assertIsNone(asset)

    def test_memory_limits_precede_download_and_resampling(self):
        area = geo.Area(40, -80, 600, 600)
        options = {"provider": "MAPZEN", "sampling_m": 1, "cache_dir": "unused", "terrain_memory_mb": 64}
        with patch.object(providers.MapzenTerrariumProvider, "fetch") as fetch:
            with self.assertRaisesRegex(ValueError, "budget"):
                acquisition.terrain_preflight(area, options)
            fetch.assert_not_called()
        plan = terrain.plan_terrain(area, 1, terrain.TerrainLimits(max_memory_mb=64))
        with patch.object(terrain, "sample_grid") as sample:
            with self.assertRaisesRegex(ValueError, "budget"):
                terrain.resample_grid(plane(area), plan)
            sample.assert_not_called()

    def test_source_memory_is_included(self):
        area = geo.Area(40, -80, 100, 100)
        plan = terrain.plan_terrain(area, 1, terrain.TerrainLimits(max_memory_mb=64))
        plan.enforce()
        with self.assertRaisesRegex(ValueError, "MB"):
            plan.enforce(source_samples=1_000_000)

    def test_unknown_provider_is_not_fixture_fallback(self):
        with self.assertRaisesRegex(ValueError, "Unknown elevation"):
            acquisition.terrain_preflight(geo.Area(40, -80, 100, 100),
                                          {"provider": "UNKNOWN", "sampling_m": 10, "cache_dir": "unused"})
