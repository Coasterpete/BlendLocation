"""M1 discovery, provenance, resource limits and mixed-vintage composition."""
from dataclasses import replace
import importlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from test_core import PACKAGE, geo
from test_sites import imagery

catalog = importlib.import_module(PACKAGE + ".imagery_catalog")
history = importlib.import_module(PACKAGE + ".imagery_history")
mosaic = importlib.import_module(PACKAGE + ".imagery_mosaic")
raster = importlib.import_module(PACKAGE + ".imagery_raster")
sources = importlib.import_module(PACKAGE + ".imagery_sources")
archives = importlib.import_module(PACKAGE + ".osip_archive")
http = importlib.import_module(PACKAGE + ".dem_http")

AREA = geo.Area(40.9074583333, -82.1340583333, 3000, 3000)
WEST, SOUTH, EAST, NORTH = AREA.bounds
SELECT = catalog.Selection


def ring(w=WEST, s=SOUTH, e=EAST, n=NORTH):
    return ((w, s), (w, n), (e, n), (e, s), (w, s))


def item(stamp, ident=1, rings=(ring(),)):
    return catalog.Item(str(ident), (stamp,), rings, .1524, "Ohio", "test", ident, f"raster_{ident}")


OLD = item("2019-04-03")
NEW = item("2025-09-04", 2, (ring(w=AREA.longitude),))
CAT = catalog.Catalog("OHIO", AREA.bounds, (OLD, NEW))


class CatalogTests(unittest.TestCase):
    def test_latest_partial_and_range(self):
        self.assertEqual(CAT.years, ["2025", "2019"])
        self.assertEqual(CAT.days, ["2025-09-04", "2019-04-03"])
        self.assertEqual(CAT.select(SELECT()), (NEW, OLD))
        self.assertEqual(list(CAT.coverage((NEW, OLD)).values()), [.5, .5])
        self.assertEqual([catalog.orientation(v) for v in CAT.regions((NEW, OLD)).values()], ["E", "W"])
        self.assertEqual(CAT.select(SELECT("YEAR", year="2025")), (NEW,))
        self.assertEqual(CAT.select(SELECT("DATE", day="2019-04-03")), (OLD,))
        self.assertEqual(CAT.select(SELECT("RANGE", start="2019-04-03", end="2025-09-03")), (OLD,))
        for s in (SELECT("YEAR", year="2021"), SELECT("DATE", day="2019-04-04"),
                  SELECT("RANGE", start="2023", end="2024")):
            with self.assertRaises(imagery.ImageryUnavailable):
                CAT.select(s)
        for s in (SELECT("RANGE", start="2025", end="2020"), SELECT("DATE", day="2025-02-30")):
            with self.assertRaises(ValueError):
                CAT.select(s)

    def test_uncertain_dates_never_become_exact(self):
        mixed = replace(OLD, dates=("2006-04-09", "2006-04-10"))
        month = item("2020-03")
        c = replace(CAT, items=(mixed, month))
        self.assertEqual(c.days, [])
        self.assertEqual(c.select(SELECT("YEAR", year="2006")), (mixed,))
        self.assertEqual(c.select(SELECT("RANGE", start="2020-03", end="2020-03")), (month,))
        for day in ("2006-04-09", "2020-03-26"):
            with self.assertRaises(imagery.ImageryUnavailable):
                c.select(SELECT("DATE", day=day))

    def test_holes_overlaps_and_cancellation(self):
        hole = ring(e=AREA.longitude)
        half = replace(OLD, rings=(ring(), hole))
        self.assertEqual(CAT.select(SELECT()), (NEW, OLD))
        self.assertEqual(list(CAT.coverage([half]).values()), [.5])
        self.assertEqual(replace(CAT, items=(half, NEW)).select(SELECT()), (NEW,))
        stop = threading.Event()
        stop.set()
        with self.assertRaises(imagery.Cancelled):
            CAT.select(SELECT(), stop)

    def test_acquisition_only_not_processing_publication_or_updates(self):
        archive = io.BytesIO()
        with ZipFile(archive, "w") as z:
            z.writestr("a.tif", bytes(70000))
            z.writestr("a.tif.xml", """<metadata><idinfo>
                <timeperd><current>ground condition</current><timeinfo><sngdate>
                <caldate>202003</caldate></sngdate></timeinfo></timeperd>
                <accconst>public domain</accconst><useconst>Planning</useconst>
                <citation><citeinfo><pubdate>20200902</pubdate></citeinfo></citation>
                </idinfo><procdate>20200326</procdate><metd>20200902</metd></metadata>""")
        buf = archive.getvalue()
        with patch.object(archives, "_range", return_value=(buf[-65536:], len(buf), "v1")):
            record = archives.inspect("test")
        self.assertEqual(record.dates, ("202003",))
        self.assertEqual(record.publication, "20200902")

    def test_failure_does_not_publish_partial_zip(self):
        archive = archives.Archive("test", 13000000, "v1", ("20060329",), "", "", "")
        with tempfile.TemporaryDirectory() as root, patch.object(archives, "_range", side_effect=[
                (b"data", archive.size, "v1"), imagery.Cancelled()]):
            with self.assertRaises(imagery.Cancelled):
                archives.download(archive, root, None)
            self.assertFalse(list(Path(root).iterdir()))
        with self.assertRaises(ValueError):
            archives.inspect("https://untrusted.test/example.zip")

    def test_permissions_deny_before_network(self):
        with patch.object(http, "request") as network:
            for url, rights in (("https://test/a.tif", imagery.Permissions()),
                                ("https://test/a.tif?sig=private", imagery.Permissions(cache=True)),
                                ("https://wrong/a.tif", imagery.Permissions(cache=True))):
                with self.assertRaises(ValueError):
                    raster.cog_source(url, {"test"}, rights, "cache", None, None)
            network.assert_not_called()
        with self.assertRaisesRegex(ValueError, "export"):
            imagery.OhioSiteImagery.permissions.require("export")
        with self.assertRaisesRegex(ValueError, "pack"):
            imagery.require_asset(imagery.RasterAsset(Path("."), 2, 2, AREA.bounds,
                metadata={"permissions": {"pack": False}}), "pack")

    def test_changed_extent_and_budget_rejected_before_io(self):
        provider = imagery.OhioSiteImagery()
        plan = imagery.plan_imagery(AREA, 1)
        for c, message in ((CAT, "requests"), (replace(CAT, bounds=(0, 0, 1, 1)), "changed")):
            with patch.object(provider, "_tile") as export, self.assertRaisesRegex(ValueError, message):
                mosaic.fetch_selected(provider, c, SELECT(), AREA, plan, 1, None, None)
            export.assert_not_called()

    def test_stac_metadata_cloud_and_partial_page(self):
        feature = dict(collection="sentinel-2-l2a", id="scene", geometry=dict(type="Polygon", coordinates=[ring()]),
                       properties={"datetime": "2025-05-03T23:00:00Z", "gsd": 10, "eo:cloud_cover": 7,
                                   "published": "2026-01-01", "updated": "2026-01-02"},
                       assets={"private": {"href": "https://example.com/?sig=secret"}})
        result = sources.search("S2_L2A", AREA, lambda url, stop: dict(features=[feature], links=[{"rel": "next"}]))
        self.assertEqual(result.days, ["2025-05-03"])
        self.assertEqual(result.items[0].cloud_percent, 7)
        self.assertEqual(result.items[0].publication, "2026-01-01")
        self.assertTrue(result.warnings)
        self.assertNotIn("secret", str(result))
        with self.assertRaises(ValueError):
            sources.stac_item(sources.SOURCES["MPC_NAIP"], feature)

    def test_state_index_join_requires_capture_and_matching_resolution(self):
        provider = imagery.OhioSiteImagery()
        index = {"name": "N2070450", "primary_capture_date": "2025-09-04",
                 "zippath": archives.ARCHIVE + "_IV/IMAGERY/0_5INGEOTIFF/WAY/N2070450.zip",
                 "pixelresolution": "0.5", "pubdate": "20251106"}
        current = {"OBJECTID": 904, "Name": "way_2025", "LowPS": .5}

        def query(p, endpoint, *args):
            if endpoint == provider.endpoint:
                return [(current, (ring(),))]
            if endpoint == history.OSIP_4:
                return [(index, NEW.rings)]
            return []

        with patch.object(history, "query", query), patch.object(history, "inspect", return_value=None) as read:
            result = provider.discover(AREA)
            self.assertEqual(result.days, ["2025-09-04"])
            self.assertEqual(result.items[0].raster_id, 904)
            self.assertEqual(result.items[0].native_m, .1524)
            self.assertEqual(result.items[0].publication, "20251106")
            read.assert_not_called()
            current["LowPS"] = 1
            self.assertFalse(provider.discover(AREA).items)
            read.assert_called_once()
            index["primary_capture_date"] = None
            self.assertFalse(provider.discover(AREA).items)

    def test_coverage_query_refuses_truncation(self):
        provider = imagery.OhioSiteImagery()
        with patch.object(provider, "_json", return_value=dict(exceededTransferLimit=True, features=[])):
            with self.assertRaisesRegex(ValueError, "truncated"):
                provider.discover(AREA)

    def test_open_aerial_interval_and_unknown_ground_scale(self):
        feature = dict(_id="oam", provider="author", geojson=dict(type="Polygon", coordinates=[ring()]),
                       acquisition_start="2019-01-01T00:00:00Z", acquisition_end="2019-02-01T00:00:00Z")
        result = sources.search("OAM", AREA, lambda url, stop: dict(results=[feature]))
        self.assertEqual(result.days, [])
        self.assertIsNone(result.items[0].native_m)
        self.assertEqual(result.items[0].end, "2019-02-01")


try:
    import numpy as np
except ImportError:
    np = None


@unittest.skipIf(np is None, "Optional NumPy")
class RasterTests(unittest.TestCase):
    def test_filtered_mosaic_pixel_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            provider = imagery.OhioSiteImagery(tmp)
            plan = imagery.plan_imagery(AREA, 100)
            def tile(provider, t, stop, refresh):
                self.assertIn("OBJECTID=", provider.mosaic_rule["where"])
                current = "raster_2" in provider.where
                color = (200 if current else 100, 20, 30, 255)
                return (imagery.encode_rgba(t.width, t.height, bytes(color) * (t.width*t.height)),
                        {"catalog_items": ["raster_2" if current else "raster_1"]})
            with patch.object(type(provider), "_tile", tile):
                asset = mosaic.fetch_selected(provider, CAT, SELECT(), AREA, plan, 64, lambda *x: None, None)
            self.assertEqual(asset.metadata["coverage_fraction"], 1)
            self.assertEqual([s["pixels"] for s in asset.metadata["contributions"]], [450, 450])
            self.assertEqual(asset.metadata["native_m"], [.1524])
            self.assertEqual(asset.metadata["meters_per_pixel"], 100)
            self.assertEqual(json.loads(asset.path.with_suffix(".json").read_text())["selection"]["mode"], "LATEST")
            row = imagery.decode_png(asset.path.read_bytes())[3][0]
            self.assertEqual((row[0], row[-4]), (100, 200))

    def test_shared_cog_window_uses_bounded_opener_and_rgb_not_nir(self):
        try:
            _, rio, _ = raster.dependencies()
        except ValueError:
            self.skipTest("Optional geospatial wheels")
        from rasterio.transform import from_bounds
        plan = imagery.plan_imagery(AREA, 100)
        with rio.MemoryFile() as f:
            with f.open(driver="GTiff", width=30, height=30, count=4, dtype="uint8", crs=4326,
                        transform=from_bounds(*AREA.bounds, 30, 30), tiled=True, blockxsize=16, blockysize=16) as ds:
                ds.colorinterp = (rio.enums.ColorInterp.red, rio.enums.ColorInterp.green,
                                  rio.enums.ColorInterp.blue, rio.enums.ColorInterp.undefined)
                ds.write(np.broadcast_to(np.array([51, 52, 53, 0], "uint8")[:, None, None], (4, 30, 30)))
            data = f.read()
        url = "https://test/tile.tif"
        responses = [(b"", {"Content-Length": str(len(data)), "ETag": "test"}, 200),
                     (data, {"Content-Range": f"bytes 0-{len(data)-1}/{len(data)}", "ETag": "test"}, 206)]
        with tempfile.TemporaryDirectory() as root, patch.object(http, "request", side_effect=responses) as request:
            opener = raster.cog_source(url, {"test"}, imagery.Permissions(cache=True), root, None, http.RangeBudget())
            with raster.raster_windows(url, AREA, plan, None, opener=opener) as windows:
                _, pixels = next(windows)
                self.assertEqual(tuple(pixels[12, 20]), (51, 52, 53, 255))
            self.assertEqual(request.call_count, 2)
