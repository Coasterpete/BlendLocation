"""Offline provider-window and chunk budget regressions."""
from collections import Counter
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from test_core import PACKAGE, geo, providers, terrain
from test_terrain_m2 import HAS_RASTER, write_plane

acquisition = importlib.import_module(f"{PACKAGE}.acquisition")
imagery = importlib.import_module(f"{PACKAGE}.imagery")
usgs = importlib.import_module(f"{PACKAGE}.usgs")


class StreamingTests(unittest.TestCase):
    def test_counts_exact_footprint_and_halo(self):
        area = geo.Area(40, -80, 519.25, 269.75)
        plan = terrain.plan_terrain(area, 2, terrain.TerrainLimits(chunk_cells=128))
        chunks = tuple(plan.chunks())
        self.assertEqual(chunks, tuple(terrain.plan_terrain(area, 2, plan.limits).chunks()))
        self.assertEqual(sum((c.cells_x+1)*(c.cells_y+1) for c in chunks), plan.stored_vertices)
        self.assertEqual(sum(c.cells_x*c.cells_y for c in chunks), plan.cells_x*plan.cells_y)
        west, south, east, north = area.bounds
        self.assertEqual(plan.coordinates(chunks[0])[0][0], west)
        self.assertEqual(plan.coordinates(chunks[0])[1][0], north)
        self.assertEqual(plan.coordinates(chunks[-1])[0][-1], east)
        self.assertEqual(plan.coordinates(chunks[-1])[1][-1], south)
        self.assertEqual(plan.coordinates(chunks[0])[0][-1], plan.coordinates(chunks[1])[0][0])
        self.assertEqual(plan.halo(chunks[1]).column, chunks[1].column-1)
        limited = terrain.plan_terrain(area, 2, terrain.TerrainLimits(plan.vertex_count, chunk_cells=128))
        with self.assertRaisesRegex(ValueError, "including shared edges"):
            limited.enforce_streaming()

    def test_mapzen_window_reuse_and_missing_coverage(self):
        area = geo.Area(0, 0, 600, 600)
        plan = terrain.plan_terrain(area, 2, terrain.TerrainLimits(chunk_cells=64))
        provider = providers.MapzenTerrariumProvider(sampling_m=2)
        reads = Counter()

        def tile(zoom, x, y):
            reads[x, y] += 1
            return [[x + y + .01 * column + .02 * row for column in range(256)] for row in range(256)]

        with patch.object(provider, "_tile", side_effect=tile):
            self.assert_shared_samples(plan, provider.iter_windows(plan))
        self.assertEqual(len(reads), 4)
        self.assertEqual(max(reads.values()), 1)
        with patch.object(provider, "_tile", side_effect=ValueError("missing tile")):
            with self.assertRaisesRegex(ValueError, "missing tile"):
                list(provider.iter_windows(plan))

    def assert_shared_samples(self, plan, windows):
        shared = {}
        duplicates = 0
        for chunk, grid in windows:
            halo = plan.halo(chunk)
            for row, values in enumerate(grid.elevations):
                for column, value in enumerate(values):
                    key = halo.column + column, halo.row + row
                    sample = (grid.longitudes[column], grid.latitudes[row], value)
                    if key in shared:
                        self.assertEqual(sample, shared[key])
                        duplicates += 1
                    elif (column in {0, 1, 2, len(values)-1, len(values)-2, len(values)-3} or
                          row in {0, 1, 2, len(grid.latitudes)-1, len(grid.latitudes)-2, len(grid.latitudes)-3}):
                        shared[key] = sample
        self.assertGreater(duplicates, 0)

    def test_cancel_removes_spooled_chunks(self):
        stop = Event()
        with TemporaryDirectory() as folder:
            options = {"provider": "FIXTURE", "imagery_provider": "NONE", "sampling_m": 1,
                       "chunk_cells": 32, "cache_dir": folder}
            created = []
            spool = acquisition.TerrainSpool

            def capture(*args):
                instance = spool(*args)
                created.append(instance.path)
                return instance

            with patch.object(acquisition, "TerrainSpool", side_effect=capture):
                with self.assertRaises(imagery.Cancelled):
                    acquisition.acquire(geo.Area(40, -80, 100, 100), options, stop=stop, streaming=True,
                                        progress=lambda *_: stop.set())
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].exists())

    @unittest.skipUnless(HAS_RASTER, "Optional GeoTIFF dependencies absent")
    def test_geotiff_uses_one_open_with_bounded_windows_and_native_nodata(self):
        _, rasterio, _ = usgs.dependencies()
        area = geo.Area(40, -80, 160, 150)
        plan = terrain.plan_terrain(area, 2, terrain.TerrainLimits(chunk_cells=16))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "plane.tif"
            transform = write_plane(path, area, width=240, height=240)
            with (patch.object(rasterio, "open", wraps=rasterio.open) as opened,
                  patch.object(usgs, "_read_window", wraps=usgs._read_window) as read):
                provider = usgs.LocalGeoTIFFProvider(str(path), 2)
                self.assert_shared_samples(plan, provider.iter_windows(plan))
                self.assertEqual(opened.call_count, 1)
                self.assertEqual(read.call_count, plan.chunk_count)
                for args, _ in read.call_args_list:
                    left, top, right, bottom = args[2]
                    self.assertLess(max(right-left, bottom-top), 45)
            metrics = {}
            with patch.object(usgs, "MAX_SOURCE_PIXELS", 1200):
                # Keep the on-disk 32 × 32 blocks valid while forcing subwindows.
                self.assert_shared_samples(plan, provider.iter_windows(plan, metrics=metrics))
            self.assertGreater(metrics["native_support_pixel_visits"], 0)
            with rasterio.open(path, "r+") as src:
                data = src.read(1)
                data[119, 119] = -999999
                src.write(data, 1)
                self.assertEqual(src.transform, transform)
            coarse = terrain.plan_terrain(area, 25, terrain.TerrainLimits(chunk_cells=2))
            with self.assertRaisesRegex(ValueError, "NoData"):
                list(provider.iter_windows(coarse))
