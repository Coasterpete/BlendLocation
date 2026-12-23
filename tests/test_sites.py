"""Offline regression tests for integrated imagery and geographic site tools."""
from array import array
import importlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from test_core import PACKAGE, geo, providers, terrain, terrarium

imagery = importlib.import_module(f"{PACKAGE}.imagery")
acquisition = importlib.import_module(f"{PACKAGE}.acquisition")
site_tools = importlib.import_module(f"{PACKAGE}.site_tools")


class Response:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, limit):
        return self.data[:limit]


class Service:
    def __init__(self, covered=True, transparent=False, change_extent=False, bad_crs=False):
        self.calls = []
        self.covered, self.transparent = covered, transparent
        self.change_extent, self.bad_crs = change_extent, bad_crs

    def __call__(self, request, timeout):
        self.calls.append(request.full_url)
        query = parse_qs(urlsplit(request.full_url).query)
        if "/query?" in request.full_url:
            return Response(json.dumps({"features": [{"attributes": {"acquisition_date": 1650000000000}}] if self.covered else []}).encode())
        if "/exportImage?" in request.full_url:
            west, south, east, north = map(float, query["bbox"][0].split(","))
            extent = {"xmin": west + (.001 if self.change_extent else 0), "ymin": south, "xmax": east, "ymax": north,
                      "spatialReference": {"wkid": 3857 if self.bad_crs else 4326}}
            return Response(json.dumps({"extent": extent, "href": f"https://imagery.nationalmap.gov/test.png?{urlencode({'size': query['size'][0]})}"}).encode())
        width, height = map(int, query["size"][0].split(","))
        return Response(imagery.encode_rgba(width, height, bytes((120, 80, 30, 0 if self.transparent else 255)) * (width * height)))


class AlignmentTests(unittest.TestCase):
    def test_bounds_validation_uses_longitude_and_latitude_correctly(self):
        geo.Area(70, 120, 5000, 5000).validate()
        with self.assertRaises(ValueError):
            geo.Area(0, 179.999, 5000, 5000).validate()
        with self.assertRaises(ValueError):
            geo.Area(float("nan"), 0, 1000, 1000).validate()

    def test_mercator_world_coordinates_round_trip(self):
        for latitude, longitude in ((41.2, -82.7), (-30, 110), (75, 0)):
            actual = geo.mercator_to_geographic(*geo.geographic_to_mercator(latitude, longitude))
            self.assertAlmostEqual(actual[0], latitude, places=8)
            self.assertAlmostEqual(actual[1], longitude, places=8)

    def test_dem_border_interpolation_and_uvs_respect_selected_extent(self):
        area = geo.Area(41, -83, 5000, 5000)
        west, south, east, north = area.bounds
        dx, dy = (east - west) / 2, (north - south) / 2
        grid = terrain.ElevationGrid([west - dx, west + dx, east + dx], [north + dy, north - dy, south - dy],
                                     [[0, 10, 20], [10, 20, 30], [20, 30, 40]], "test")
        clipped = terrain.clip_grid(grid, area)
        vertices, _ = terrain.mesh_data(clipped, area)
        self.assertAlmostEqual(vertices[0][0], -2500, places=6)
        self.assertAlmostEqual(vertices[0][1], 2500, places=6)
        self.assertAlmostEqual(vertices[-1][0], 2500, places=6)
        self.assertAlmostEqual(vertices[-1][1], -2500, places=6)
        self.assertAlmostEqual(vertices[0][2], 10)
        asset = imagery.RasterAsset(Path("unused"), 2500, 2500, area.bounds)
        for vertex, expected in ((vertices[0], (0, 1)), (vertices[-1], (1, 0))):
            actual = asset.uv(area, *vertex[:2])
            self.assertAlmostEqual(actual[0], expected[0])
            self.assertAlmostEqual(actual[1], expected[1])

    def test_missing_dem_border_support_is_rejected(self):
        area = geo.Area(40, -80, 1000, 1000)
        grid = terrain.ElevationGrid([-80.001, -79.999], [40.001, 39.999], [[1, 2], [3, 4]], "test")
        with self.assertRaisesRegex(ValueError, "boundaries"):
            terrain.clip_grid(grid, area)

    def test_mapzen_fetch_interpolates_edges_and_uses_bounded_tiles(self):
        area = geo.Area(41, -83, 1000, 1000)
        provider = providers.MapzenTerrariumProvider()
        with patch.object(provider, "_tile", return_value=[[123] * 256 for _ in range(256)]):
            grid = provider.fetch(area)
        vertices, _ = terrain.mesh_data(grid, area)
        self.assertAlmostEqual(vertices[0][0], -500, places=6)
        self.assertAlmostEqual(vertices[-1][1], -500, places=6)
        self.assertTrue(all(abs(vertex[2] - 123) < 1e-9 for vertex in vertices))

    def test_scale_diagnostic_increases_for_large_sites(self):
        small = geo.Area(41, -83, 1000, 1000)
        large = geo.Area(41, -83, 100000, 100000)
        self.assertGreater(large.scale_error, small.scale_error)
        self.assertLess(small.scale_error, .001)


class ImageryPlanningTests(unittest.TestCase):
    def test_resource_limits_for_supported_site_sizes(self):
        for size in (1000, 2000, 5000, 20000, 100000):
            for quality in imagery.QUALITY.values():
                with self.subTest(size=size, quality=quality):
                    plan = imagery.plan_imagery(geo.Area(41, -83, size, size), quality, 16, 32)
                    self.assertLessEqual(plan.width * plan.height, 16_000_000)
                    self.assertLessEqual(len(plan.tiles), 32)
                    self.assertLessEqual(max(plan.width, plan.height), imagery.MAX_DIMENSION)
                    self.assertEqual(sum(tile.width * tile.height for tile in plan.tiles), plan.width * plan.height)
                    self.assertTrue(all(tile.width <= 1024 and tile.height <= 1024 for tile in plan.tiles))

    def test_tile_edges_are_contiguous_and_exact(self):
        area = geo.Area(41, -83, 5000, 3000)
        plan = imagery.plan_imagery(area, 2)
        first, second = plan.tiles[:2]
        self.assertAlmostEqual(first.bounds[2], second.bounds[0])
        self.assertEqual(first.bounds[0], area.bounds[0])
        self.assertEqual(first.bounds[3], area.bounds[3])
        self.assertAlmostEqual(plan.tiles[-1].bounds[1], area.bounds[1])
        self.assertAlmostEqual(plan.tiles[-1].bounds[2], area.bounds[2])

    def test_png_tile_assembly_preserves_north_and_east(self):
        pixels = bytearray(4 * 4 * 4)
        colors = ((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255), (255, 255, 0, 255))
        for index, color in enumerate(colors):
            tile = imagery.ImageTile(index % 2 * 2, index // 2 * 2, 2, 2, (0, 0, 1, 1))
            covered = imagery.place_tile(pixels, 4, tile, imagery.encode_rgba(2, 2, bytes(color) * 4))
            self.assertEqual(covered, 4)
        width, height, channels, rows = terrarium.decode_png(imagery.encode_rgba(4, 4, pixels))
        self.assertEqual((width, height, channels), (4, 4, 4))
        self.assertEqual(tuple(rows[0][:4]), colors[0])
        self.assertEqual(tuple(rows[0][-4:]), colors[1])
        self.assertEqual(tuple(rows[-1][:4]), colors[2])
        self.assertEqual(tuple(rows[-1][-4:]), colors[3])

    def test_invalid_limits_and_dimensions_are_rejected(self):
        area = geo.Area(41, -83, 1000, 1000)
        with self.assertRaises(ValueError):
            imagery.plan_imagery(area, 0)
        with self.assertRaises(ValueError):
            imagery.place_tile(bytearray(64), 4, imagery.ImageTile(0, 0, 4, 4, area.bounds), imagery.encode_rgba(2, 2, bytes(16)))

    def test_rgb_tile_gets_opaque_alpha(self):
        source = (Path(__file__).resolve().parents[1] / "fixtures" / "hill.png").read_bytes()
        pixels = bytearray(4 * 4 * 4)
        self.assertEqual(imagery.place_tile(pixels, 4, imagery.ImageTile(0, 0, 4, 4, (0, 0, 1, 1)), source), 16)
        self.assertEqual(pixels[3::4], bytes([255]) * 16)


class ImageryServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.area = geo.Area(41, -83, 50, 50)
        self.plan = imagery.plan_imagery(self.area, 25)

    def test_fetch_georeferenced_mosaic_cache_and_attribution(self):
        service = Service()
        provider = imagery.USGSSiteImagery(self.temp.name, service)
        asset = provider.fetch(self.area, self.plan)
        self.assertTrue(asset.covers(self.area))
        self.assertEqual(asset.metadata["coverage_fraction"], 1)
        self.assertIn("USGS", asset.metadata["attribution"])
        self.assertTrue(asset.metadata["acquisition_fields"][0])
        self.assertEqual(len(service.calls), 3)
        self.assertIn("adjustAspectRatio=false", service.calls[1])
        self.assertIn("imageSR=4326", service.calls[1])
        provider.fetch(self.area, self.plan)
        self.assertEqual(len(service.calls), 3, "Cache reuse must not access the network")
        provider.fetch(self.area, self.plan, refresh=True)
        self.assertEqual(len(service.calls), 6)

    def test_no_catalog_coverage_and_transparent_export(self):
        for service in (Service(covered=False), Service(transparent=True)):
            with self.subTest(service=service):
                provider = imagery.USGSSiteImagery(Path(self.temp.name) / str(id(service)), service)
                with self.assertRaises(imagery.ImageryUnavailable):
                    provider.fetch(self.area, self.plan)

    def test_extent_or_crs_changes_are_not_silently_stretched(self):
        for service in (Service(change_extent=True), Service(bad_crs=True)):
            provider = imagery.USGSSiteImagery(Path(self.temp.name) / str(id(service)), service)
            with self.assertRaisesRegex(RuntimeError, "georeference"):
                provider.fetch(self.area, self.plan)

    def test_corrupt_cached_tile_is_recoverable(self):
        service = Service()
        provider = imagery.USGSSiteImagery(self.temp.name, service)
        provider.fetch(self.area, self.plan)
        next((Path(self.temp.name) / "tiles").glob("*.png")).write_bytes(b"partial")
        recovered = provider.fetch(self.area, self.plan)
        self.assertEqual(len(service.calls), 6)
        self.assertTrue(recovered.path.is_file())
        self.assertFalse(list(Path(self.temp.name).rglob("*.tmp")))

    def test_interrupted_request_is_not_committed_to_cache(self):
        stop = threading.Event()
        service = Service()

        def interrupted(request, timeout):
            response = service(request, timeout)
            stop.set()
            return response

        provider = imagery.USGSSiteImagery(self.temp.name, interrupted)
        with self.assertRaises(imagery.Cancelled):
            provider.fetch(self.area, self.plan, stop=stop)
        self.assertFalse(list(Path(self.temp.name).rglob("*.png")))

    def test_retry_is_bounded_and_cancellation_interrupts_backoff(self):
        calls = []

        def unavailable(*args, **kwargs):
            calls.append(1)
            raise OSError("offline")

        provider = imagery.USGSSiteImagery(self.temp.name, unavailable)
        with patch.object(imagery.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "3 attempts"):
                provider.fetch(self.area, self.plan)
        self.assertEqual(len(calls), 3)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(imagery.Cancelled):
            provider.fetch(self.area, self.plan, stop=stop)
        self.assertEqual(len(calls), 3)

    def test_partial_coverage_is_preserved_and_reported(self):
        service = Service()
        first = imagery.ImageTile(0, 0, 2, 2, self.area.bounds)
        second = imagery.ImageTile(2, 0, 2, 2, self.area.bounds)
        provider = imagery.USGSSiteImagery(self.temp.name, service)
        original = provider._tile

        def partial(tile, stop, refresh):
            return original(tile, stop, refresh) if tile.column == 0 else (None, {})

        with patch.object(provider, "_tile", side_effect=partial):
            asset = provider.fetch(self.area, imagery.ImagePlan(4, 2, [first, second], 25))
        self.assertEqual(asset.metadata["coverage_fraction"], .5)


class LocalImageryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "local.png"
        self.path.write_bytes(imagery.encode_rgba(4, 4, bytes((10, 20, 30, 255)) * 16))

    def test_world_file_uses_pixel_edges_and_local_uv_mapping(self):
        self.path.with_suffix(".pgw").write_text("0.01\n0\n0\n-0.01\n-83.015\n41.015\n")
        asset = imagery.local_raster(self.path)
        self.assertAlmostEqual(asset.bounds[0], -83.02)
        self.assertAlmostEqual(asset.bounds[3], 41.02)
        area = geo.Area(41, -83, 1000, 1000)
        self.assertTrue(asset.covers(area))
        self.assertAlmostEqual(asset.uv(area, 0, 0)[0], .5)
        self.assertAlmostEqual(asset.uv(area, 0, 0)[1], .5)

    def test_mercator_local_image(self):
        center_x, center_y = geo.geographic_to_mercator(41, -83)
        self.path.with_suffix(".wld").write_text(f"1000\n0\n0\n-1000\n{center_x-1500}\n{center_y+1500}\n")
        asset = imagery.local_raster(self.path, "EPSG:3857")
        self.assertTrue(asset.covers(geo.Area(41, -83, 1000, 1000)))
        self.assertAlmostEqual(asset.uv(geo.Area(41, -83, 1000, 1000), 0, 0)[1], .5)

    def test_missing_world_file_rotation_and_invalid_crs_rejected(self):
        with self.assertRaisesRegex(ValueError, "matching"):
            imagery.local_raster(self.path)
        self.path.with_suffix(".pgw").write_text("1\n.1\n0\n-1\n0\n0")
        with self.assertRaisesRegex(ValueError, "rotation"):
            imagery.local_raster(self.path)
        with self.assertRaisesRegex(ValueError, "CRS"):
            imagery.local_raster(self.path, "EPSG:9999")


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.area = geo.Area(41, -83, 5000, 5000)
        self.options = {"cache_dir": self.temp.name, "provider": "FIXTURE", "sampling_m": 25,
                        "imagery_provider": "FIXTURE", "imagery_quality": "HIGH", "max_megapixels": 16,
                        "max_requests": 64, "refresh_imagery": False}

    def test_integrated_fixture_and_independent_imagery_update(self):
        progress = []
        grid, asset = acquisition.acquire(self.area, self.options, progress=lambda fraction, message: progress.append(fraction))
        self.assertEqual(grid.provider, "offline_fixture")
        self.assertEqual(asset.width, 32)
        self.assertTrue(asset.path.is_file())
        self.assertEqual(progress, sorted(progress))
        with patch.object(providers.FixtureProvider, "fetch", side_effect=AssertionError("DEM must not be requested")):
            grid, asset = acquisition.acquire(self.area, self.options, mode="IMAGERY")
        self.assertIsNone(grid)
        self.assertEqual(asset.metadata["provider"], "FIXTURE")

    def test_dem_only_support_and_missing_imagery_update(self):
        self.options["imagery_provider"] = "NONE"
        grid, asset = acquisition.acquire(self.area, self.options)
        self.assertIsNotNone(grid)
        self.assertIsNone(asset)
        with self.assertRaisesRegex(ValueError, "Choose an imagery"):
            acquisition.acquire(self.area, self.options, mode="IMAGERY")

    def test_explicit_imagery_failure_does_not_return_dem_only(self):
        self.options["imagery_provider"] = "USGS"
        provider = imagery.SITE_PROVIDERS["USGS"]
        with patch.object(provider, "fetch", side_effect=RuntimeError("catalog timed out")):
            with self.assertRaisesRegex(ValueError, "USGS imagery acquisition failed: catalog timed out"):
                acquisition.acquire(self.area, self.options)

    def test_cancelled_acquisition_does_not_create_assets(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(imagery.Cancelled):
            acquisition.acquire(self.area, self.options, stop=stop)
        self.assertFalse(list(Path(self.temp.name).rglob("*.png")))

    def test_dem_retry_uses_completed_cache_without_infinite_retries(self):
        with patch.object(providers.FixtureProvider, "fetch", side_effect=RuntimeError("network unavailable")) as fetch:
            with patch.object(acquisition.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "network unavailable"):
                    acquisition.acquire(self.area, self.options)
        self.assertEqual(fetch.call_count, 3)

    def test_atomic_cache_failure_preserves_previous_asset_and_removes_tempfile(self):
        path = Path(self.temp.name) / "tile.png"
        path.write_bytes(b"previous")
        with patch.object(Path, "replace", side_effect=OSError("injected disk failure")):
            with self.assertRaises(OSError):
                imagery._write_atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"previous")
        self.assertFalse(list(Path(self.temp.name).glob("*.tmp")))


class SiteToolsTests(unittest.TestCase):
    def test_boundary_area_acres_and_perimeter(self):
        values = site_tools.polygon_measurements([(0, 0), (100, 0), (100, 50), (0, 50)])
        self.assertEqual(values["area_m2"], 5000)
        self.assertEqual(values["perimeter_m"], 300)
        self.assertAlmostEqual(values["area_acres"], 5000 / 4046.8564224)

    def test_actual_elevation_distance_and_grade(self):
        values = site_tools.distance_measurements((0, 0, 100), (3, 4, 112))
        self.assertEqual(values["horizontal_m"], 5)
        self.assertEqual(values["spatial_m"], 13)
        self.assertEqual(values["grade_percent"], 240)
        self.assertIsNone(site_tools.distance_measurements((0, 0, 0), (0, 0, 1))["grade_percent"])

    def test_contours_intersect_actual_triangle_edges(self):
        segments = site_tools.contour_segments([(0, 0, 0), (10, 0, 10), (0, 10, 10)], [(0, 1, 2)], 5)
        self.assertIn(((5, 0, 5), (0, 5, 5)), segments)
        with self.assertRaisesRegex(ValueError, "200 elevation"):
            site_tools.contour_segments([(0, 0, 0), (10, 0, 1000), (0, 10, 1000)], [(0, 1, 2)], 1)


class BufferedContourTests(unittest.TestCase):
    def test_fractional_levels_weld_across_triangles_with_different_ranges(self):
        coords = array("f", [0, 0, -.45, 1, 0, .65, 0, 1, -.85, 0, -1, .35])
        a = set(point for segment in site_tools.buffered_contour_segments(coords, array("i", [0, 1, 2]), .1)
                for point in segment if point[1] == 0)
        b = set(point for segment in site_tools.buffered_contour_segments(coords, array("i", [1, 0, 3]), .1)
                for point in segment if point[1] == 0)
        self.assertEqual(a, b)
        self.assertEqual(len(a), 11)

    def test_horizontal_low_edge_and_upper_contact(self):
        coords = array("f", [0, 0, 0, 1, 0, 0, 0, 1, 1, 0, -1, -1])
        above = array("i", [0, 1, 2])
        below = array("i", [1, 0, 3])
        self.assertEqual(list(site_tools.buffered_contour_segments(coords, above, 1)),
                         [((0, 0, 0), (1, 0, 0))])
        self.assertEqual(list(site_tools.buffered_contour_segments(coords, below, 1)), [])


if __name__ == "__main__":
    unittest.main()
