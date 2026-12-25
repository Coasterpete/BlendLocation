"""Offline TNM/range fixtures and real GeoTIFF codec/CRS verification.

All elevation fixtures here are generated synthetic planes, not acquired DEMs.
Install optional geospatial dependencies to run the raster tests (no network).
"""
import hashlib
import importlib
import io
import json
from math import ceil, floor, nextafter
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_core import PACKAGE, geo, providers, terrain

usgs = importlib.import_module(f"{PACKAGE}.usgs")
http = importlib.import_module(f"{PACKAGE}.dem_http")
imagery = importlib.import_module(f"{PACKAGE}.imagery")
acquisition = importlib.import_module(f"{PACKAGE}.acquisition")
try:
    np, rasterio, pyproj = usgs.dependencies()
    HAS_RASTER = True
except ValueError:
    HAS_RASTER = False


def item(bounds=(-81,39,-79,41), id="tile", url=None):
    return {"sourceId":id,"title":"USGS 1 Meter synthetic HTTP fixture", "format":"GeoTIFF",
            "downloadURL":url or f"https://prd-tnm.s3.amazonaws.com/{id}.tif",
            "boundingBox":dict(zip(("minX","minY","maxX","maxY"),bounds)),
            "body":"All bare earth elevation values are in meters and referenced to NAVD88.",
            "lastUpdated":"2026-01-01", "metaUrl":"https://www.sciencebase.gov/test"}


class DiscoveryTests(unittest.TestCase):
    area = geo.Area(40,-80,50,50)

    def test_live_schema_fixture_and_explicit_dataset_parameters(self):
        calls = []
        def service(url,stop):
            calls.append(parse_qs(urlsplit(url).query))
            return json.dumps({"total":1,"items":[item()],"errors":[]}).encode(),{},200
        with patch.object(usgs,"request",service):
            result = usgs.discover(self.area)
        self.assertEqual(result.status,"CANDIDATE")
        self.assertEqual(result.products[0].id,"tile")
        self.assertEqual(calls[0]["datasets"],[usgs.DATASETS["PROJECT"]])
        self.assertEqual(tuple(map(float,calls[0]["bbox"][0].split(","))),self.area.bounds)

    def test_adjacent_bounds_union_and_interior_gap(self):
        self.assertTrue(usgs.covers((0,0,2,2),[(0,0,1,2),(1,0,2,2)]))
        self.assertFalse(usgs.covers((0,0,2,2),[(0,0,.9,2),(1.1,0,2,2)]))
        self.assertFalse(usgs.covers((0,0,2,2),[(0,0,2,.9),(0,1.1,2,2)]))

    def test_distinct_coverage_states_and_no_automatic_fallback(self):
        with patch.object(usgs,"query_products",return_value=()):
            self.assertEqual(usgs.discover(self.area).status,"NONE")
        product = usgs.product_from_item(item((-80,39,-79,41)),"PROJECT")
        with patch.object(usgs,"query_products",return_value=(product,)):
            self.assertEqual(usgs.discover(self.area).status,"PARTIAL")
        with patch.object(usgs,"query_products",side_effect=[(),(product,)]):
            self.assertEqual(usgs.discover(self.area).status,"LOWER_PARTIAL")
        lower = usgs.product_from_item(item(),"10M")
        with patch.object(usgs,"query_products",side_effect=[(),(lower,)]):
            self.assertEqual(usgs.discover(self.area).status,"LOWER")
        with patch.object(usgs,"query_products",side_effect=ValueError("offline")):
            self.assertEqual(usgs.discover(self.area).status,"FAILED")
        p = usgs.USGS3DEPProvider("unused")
        with patch.object(usgs,"discover",return_value=usgs.Coverage("LOWER","Only lower-resolution DEM available")):
            with self.assertRaisesRegex(ValueError,"lower-resolution"):
                p._paths(self.area,None)

    def test_malformed_and_unsupported_catalog_items(self):
        with self.assertRaisesRegex(ValueError,"malformed"):
            usgs.product_from_item({},"PROJECT")
        self.assertIsNone(usgs.product_from_item(item(url="file:///private.tif"),"PROJECT"))
        self.assertIsNone(usgs.product_from_item(item(url="https://prd-tnm.s3.amazonaws.com/tile.zip"),"PROJECT"))
        with patch.object(usgs,"request",return_value=(b'{"total":1,"items":[],"errors":["bad"]}',{},200)):
            self.assertEqual(usgs.discover(self.area).status,"FAILED")

    def test_pagination_and_equal_bounds_preserve_distinct_products(self):
        responses = [(json.dumps({"total":2,"items":[item(id=id, url=f"https://prd-tnm.s3.amazonaws.com/{id}.tif")],
                                 "errors":[]}).encode(),{},200) for id in ("a","b")]
        with patch.object(usgs,"request",side_effect=responses) as call:
            products = usgs.query_products(self.area,"S1M")
        self.assertEqual(len(products),2)
        self.assertIn("offset=1",call.call_args_list[1].args[0])
        with patch.object(usgs,"discover",return_value=usgs.Coverage("CANDIDATE","",products)), patch.object(usgs,"RangeFS") as fs:
            paths = usgs.USGS3DEPProvider("cache")._paths(self.area,None)
            self.assertEqual([product.id for _, product, _ in paths], ["b", "a"])
            self.assertEqual(fs.call_count,2)
        # A tile bbox can contain the site while its rotated real footprint
        # does not. Keep nonredundant intersecting neighbors for raster checks.
        neighbors=tuple(usgs.product_from_item(item(bounds,id),"PROJECT") for bounds,id in
                        (((-81,39,-79,41),"a"),((-80,39,-78,41),"b")))
        with patch.object(usgs,"discover",return_value=usgs.Coverage("CANDIDATE","",neighbors)), patch.object(usgs,"RangeFS"):
            self.assertEqual(len(usgs.USGS3DEPProvider("cache")._paths(self.area,None)),2)

    def test_budget_and_cancel_before_network(self):
        p=usgs.USGS3DEPProvider("unused",1)
        with patch.object(usgs,"request") as network:
            with self.assertRaisesRegex(ValueError,"vertices"):
                p.fetch(geo.Area(40,-80,5000,5000))
            network.assert_not_called()
        stop=threading.Event(); stop.set()
        with self.assertRaises(imagery.Cancelled):
            usgs.query_products(self.area,"PROJECT",stop)

    def test_dependency_error_leaves_mapzen_working(self):
        with patch.dict("sys.modules",{"rasterio":None}):
            with self.assertRaisesRegex(ValueError,"Blender's Python"):
                usgs.dependencies()
            self.assertIsNotNone(providers.MapzenTerrariumProvider(sampling_m=10).plan(self.area))


class RangeTests(unittest.TestCase):
    def test_combined_range_failure_cannot_publish_partial_blocks(self):
        size = http.RangeFS.block_size * 3
        head = b"", {"Content-Length": str(size), "ETag": "v1"}, 200
        replies = [(bytes(size), {"Content-Range": f"bytes 0-{size-1}/{size}", "ETag": "v2"}, 206),
                   (bytes(size-1), {"Content-Range": f"bytes 0-{size-2}/{size}", "ETag": "v1"}, 206)]
        for reply in replies:
            with tempfile.TemporaryDirectory() as tmp, patch.object(http, "request", side_effect=[head, reply]):
                fs = http.RangeFS("https://test/t.tif", tmp)
                with self.assertRaisesRegex(ValueError, "invalid byte ranges"):
                    fs.open(fs.url).read()
                self.assertFalse(fs.cache.exists())
                self.assertEqual(fs.budget.bytes, size * 3)

    def test_coalesce_only_requested_misses_and_charge_retries(self):
        block = http.RangeFS.block_size
        payload = bytes(range(251)) * 1100
        ranges = []

        def service(url, stop=None, headers=None, method=None, limit=0):
            if method == "HEAD":
                return b"", {"Content-Length": str(len(payload)), "ETag": "v"}, 200
            self.assertEqual(headers["If-Match"], "v")
            a, b = map(int, headers["Range"][6:].split("-"))
            ranges.append((a, b))
            self.assertEqual(limit, b - a + 1)
            return payload[a:b+1], {"Content-Range": f"bytes {a}-{b}/{len(payload)}", "ETag": "v"}, 206

        with tempfile.TemporaryDirectory() as tmp, patch.object(http, "request", service):
            fs = http.RangeFS("https://test/t.tif", tmp)
            fs.block(2)
            with fs.open(fs.url) as stream:
                stream.seek(17)
                self.assertEqual(stream.read(3 * block), payload[17:17 + 3 * block])
                self.assertFalse((fs.cache / "4").exists())
                self.assertEqual(stream.read(), payload[17 + 3 * block:])
            self.assertEqual(ranges, [(2*block, 3*block-1), (0, 2*block-1),
                                      (3*block, 4*block-1), (4*block, len(payload)-1)])
            self.assertEqual((fs.budget.requests, fs.budget.bytes), (15, 3 * len(payload)))
            self.assertEqual(fs.open(fs.url).read(), payload)
            self.assertEqual(len(ranges), 4)

    def test_ranges_cache_validation_corruption_and_version_key(self):
        payload=bytes(range(256))*500
        def service(url,stop=None,headers=None,method=None,limit=0):
            if method=="HEAD":
                return b"",{"Content-Length":str(len(payload)),"ETag":'"v1"'},200
            a,b=map(int,headers["Range"][6:].split("-"))
            return payload[a:b+1],{"Content-Range":f"bytes {a}-{b}/{len(payload)}","ETag":'"v1"'},206
        with tempfile.TemporaryDirectory() as tmp, patch.object(http,"request",side_effect=service) as call:
            fs=http.RangeFS("https://test/t.tif",tmp)
            with fs.open(fs.url) as file:
                file.seek(65530)
                self.assertEqual(file.read(20),payload[65530:65550])
                file.seek(-8,2)
                self.assertEqual(file.read(),payload[-8:])
            count=call.call_count
            fs.block(0)
            self.assertEqual(call.call_count,count)
            (fs.cache/"0").write_bytes(b"corrupt")
            self.assertEqual(fs.block(0),payload[:65536])
            self.assertEqual(call.call_count,count+1)
            self.assertFalse(list(Path(tmp).rglob("*.part")))

    def test_range_failures_are_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(http,"request",side_effect=[(b"",{"Content-Length":"100","ETag":"v"},200),
                                                           (b"x"*100,{},200)]):
                fs=http.RangeFS("https://test/t.tif",tmp)
                with self.assertRaisesRegex(ValueError,"invalid byte ranges"):
                    fs.block(0)
                self.assertFalse(list(Path(tmp).rglob("*.part")))
                self.assertFalse(fs.cache.exists())

    def test_transfer_budget_cancellation_and_unbounded_reads(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(http,"request",return_value=(b"",{"Content-Length":"10000000","ETag":"v"},200)):
            stop=threading.Event()
            fs=http.RangeFS("https://test/t.tif",tmp,stop,http.RangeBudget(max_bytes=1))
            with self.assertRaisesRegex(ValueError,"budget"):
                fs.block(0)
            with self.assertRaisesRegex(ValueError,"Unbounded"):
                fs.open(fs.url).read()
            stop.set()
            with self.assertRaises(imagery.Cancelled):
                fs.block(0)

    def test_transient_retries_are_bounded_and_cancel_waits(self):
        from urllib.error import URLError, HTTPError
        stop=threading.Event()
        with patch.object(http,"urlopen",side_effect=URLError("offline")) as network, patch.object(stop,"wait") as wait:
            with self.assertRaisesRegex(ValueError,"3 attempts"):
                http.request("https://test",stop)
            self.assertEqual(network.call_count,3)
            self.assertEqual(wait.call_count,2)
        with patch.object(http,"urlopen",side_effect=HTTPError("https://test",404,"missing",{},None)) as network:
            with self.assertRaisesRegex(ValueError,"HTTP request failed"):
                http.request("https://test")
            self.assertEqual(network.call_count,1)


def write_plane(path, area, *, transform=None, crs="EPSG:26917", width=100, height=100,
                datum="NAVD88", unit="meters", nodata=False, value_offset=0, scale=1, offset=0):
    """UTM plane z=-2.25+.1*(E-Ecenter)+.2*(N-Ncenter), stored Float32."""
    forward=pyproj.Transformer.from_crs(4326,crs,always_xy=True)
    x,y=forward.transform(area.longitude,area.latitude)
    transform=transform or rasterio.Affine(1,0,floor(x)-width//2,0,-1,ceil(y)+height//2)
    cols,rows=np.meshgrid(np.arange(width)+.5,np.arange(height)+.5)
    xx=transform.a*cols+transform.b*rows+transform.c
    yy=transform.d*cols+transform.e*rows+transform.f
    values=(-2.25+.1*(xx-x)+.2*(yy-y)+value_offset).astype("float32")
    if nodata:
        values[height//2,width//2]=-999999
    with rasterio.open(path,"w",driver="GTiff",width=width,height=height,count=1,dtype="float32",
                       transform=transform,crs=crs,nodata=-999999,tiled=True,blockxsize=32,blockysize=32) as dst:
        dst.write(values,1)
        dst.scales=[scale]; dst.offsets=[offset]
        if datum:
            dst.update_tags(VERTICAL_DATUM=datum)
        if unit:
            dst.set_band_unit(1,unit)
    return transform


@unittest.skipUnless(HAS_RASTER,"Rasterio/pyproj optional dependencies not installed")
class RasterTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"dem.tif"
        self.area=geo.Area(40,-80,50,50)

    def fetch(self, paths=None, sampling=1, **kwargs):
        return usgs.LocalGeoTIFFProvider(str(paths or self.path),sampling,**kwargs).fetch(self.area)

    def test_3dep_north_south_header_precision_and_native_seam(self):
        # Actual Thunder Ridge transforms. Sparse synthetic blocks straddle
        # the 12-row overlap, sharing one analytical native elevation plane.
        x, south, north = 399993.9999740046, 4530006.000046933, 4540006.000053378
        lon, lat = pyproj.Transformer.from_crs(26917, 4326, always_xy=True).transform(x + 4500, south - 6)
        area = geo.Area(lat, lon, 50, 50)
        inputs = []
        for i, origin in enumerate((south, north)):
            path = self.path.with_name(f"{i}.tif")
            t = rasterio.Affine(1, 0, x, 0, -1, origin)
            row = 0 if i == 0 else 10012 - 64
            samples = np.arange(row, row + 64) - i * 10000
            data = np.broadcast_to((320 + samples[:, None] / 8), (64, 128)).astype("float32")
            with rasterio.open(path, "w", driver="GTiff", width=10012, height=10012, count=1,
                               crs=26917, transform=t, dtype="float32", nodata=-999999,
                               sparse_ok=True, tiled=True, blockxsize=128, blockysize=128) as dst:
                dst.write(data, 1, window=rasterio.windows.Window(4440, row, 128, 64))
            inputs.append((path, usgs.product_from_item(item(id=str(i)), "PROJECT"), None))
        provider = usgs.USGS3DEPProvider(self.tmp.name, 2)
        with patch.object(provider, "_paths", return_value=inputs):
            coverage = provider.check_coverage(area)
            self.assertEqual(coverage.status, "NATIVE_1M", coverage.message)
            grid = provider.fetch(area)
            _, streamed = next(provider.iter_windows(terrain.plan_terrain(area, 2, provider.limits)))
        np.testing.assert_array_equal(streamed.elevations, grid.elevations)
        self.assertEqual(grid.source.vertical_datum, "NAVD88")
        self.assertEqual(grid.source.horizontal_crs, "EPSG:26917")
        self.assertEqual(grid.source.products[1]["transform"][5], north)
        self.assertEqual(grid.source.products[1]["grid_offset_px"], (0, -10000))
        forward = pyproj.Transformer.from_crs(4326, 26917, always_xy=True)
        for y, values in zip(grid.latitudes, grid.elevations):
            for longitude, z in zip(grid.longitudes, values):
                _, northing = forward.transform(longitude, y)
                self.assertAlmostEqual(z, 320 + (south - northing - .5) / 8, places=8)

    def test_grid_precision_both_axes_fractional_origins_and_incompatible_grids(self):
        affine = rasterio.Affine
        crs = rasterio.crs.CRS.from_epsg(26917)
        def tile(t, crs=crs):
            return SimpleNamespace(transform=t, width=10012, height=10012, crs=crs)

        ref = tile(affine(1, 0, 399994, 0, -1, 4530006))
        for dx, dy in ((10000, 0), (-10000, 0), (0, -10000), (0, 10000)):
            t = ref.transform * affine.translation(dx, dy)
            near = tile(affine(1, 0, t.c + .00000645, 0, -1, t.f - .00000645))
            self.assertTrue(usgs._project_grid(near, {"dataset": "PROJECT"}))
            self.assertFalse(usgs._project_grid(near, {"dataset": "local"}))
            self.assertEqual(usgs._grid_offset(ref, near, True), (dx, dy))
            self.assertEqual(usgs._grid_offset(near, ref, True), (-dx, -dy))
            self.assertIsNone(usgs._grid_offset(ref, near))
        for delta in (.0002, -.001, .125, .5):
            other = tile(ref.transform * affine.translation(10000, delta))
            self.assertFalse(usgs._project_grid(other, {"dataset": "PROJECT"}))
            self.assertIsNone(usgs._grid_offset(ref, other, True))
        for change in (affine.scale(2), affine.scale(1 + 1e-10, 1), affine.rotation(.001)):
            self.assertIsNone(usgs._grid_offset(ref, tile(ref.transform * change)))
        self.assertIsNone(usgs._grid_offset(ref, tile(ref.transform, rasterio.crs.CRS.from_epsg(26918))))
        for step in (1., .25, .00001):
            t = affine(step, 0, -82.125, 0, -step, 40.375)
            u = t * affine.translation(-32, 64)
            neighbor = tile(affine(step, 0, nextafter(u.c, 0), 0, -step, nextafter(u.f, 0)))
            self.assertEqual(usgs._grid_offset(tile(t), neighbor), (-32, 64))
            self.assertIsNone(usgs._grid_offset(tile(t), tile(u * affine.translation(.01, 0))))

    def test_project_misalignment_rejected_even_if_one_tile_covers_site(self):
        t = write_plane(self.path, self.area)
        other = self.path.with_name("bad.tif")
        paths = [(p, usgs.product_from_item(item(id=p.stem), "PROJECT"), None) for p in (self.path, other)]
        provider = usgs.USGS3DEPProvider(self.tmp.name, 2)
        for change in (rasterio.Affine.translation(.25, 0), rasterio.Affine.scale(1.001)):
            write_plane(other, self.area, transform=t * change)
            with patch.object(provider, "_paths", return_value=paths):
                with self.assertRaisesRegex(ValueError, "Incompatible USGS project grids"):
                    provider.fetch(self.area)

    def test_rotated_lattice_and_coordinate_precision_limits(self):
        affine = rasterio.Affine
        crs = rasterio.crs.CRS.from_epsg(26917)

        def tile(t):
            return SimpleNamespace(transform=t, width=10012, height=10012, crs=crs)

        t = affine(.8, .6, 399994.125, .6, -.8, 4530006.25)
        other = t * affine.translation(10000, -10000)
        self.assertEqual(usgs._grid_offset(tile(t), tile(other)), (10000, -10000))
        self.assertFalse(usgs._project_grid(tile(t), {"dataset": "PROJECT"}))
        # At this magnitude a binary64 ULP is already multiple pixels.
        huge = affine(1, 0, 2.**54, 0, -1, 4530006)
        self.assertIsNone(usgs._grid_offset(tile(huge), tile(huge * affine.translation(100, 0))))
        # Both headers individually fit the collar. Their relative offset
        # exceeds one XY resolution unit, so they still cannot share a grid.
        a = tile(affine(1, 0, 399994.00008, 0, -1, 4530006))
        b = tile(affine(1, 0, 409993.99992, 0, -1, 4530006))
        for src in (a, b):
            self.assertTrue(usgs._project_grid(src, {"dataset": "PROJECT"}))
        self.assertIsNone(usgs._grid_offset(a, b, True))

    def test_codec_metadata_plane_values_orientation_position_and_uv(self):
        write_plane(self.path,self.area)
        grid=self.fetch()
        self.assertIsNone(grid.source.native_resolution_m)
        self.assertEqual(grid.source.raster_spacing_m,1)
        self.assertEqual(grid.source.vertical_datum,"NAVD88")
        self.assertEqual(grid.source.horizontal_crs,"EPSG:26917")
        fwd=pyproj.Transformer.from_crs(4326,26917,always_xy=True)
        center=fwd.transform(-80,40)
        for row in (0,25,50):
            for col in (0,25,50):
                x,y=fwd.transform(grid.longitudes[col],grid.latitudes[row])
                self.assertAlmostEqual(grid.elevations[row][col],-2.25+.1*(x-center[0])+.2*(y-center[1]),places=5)
        vertices,_=terrain.mesh_data(grid,self.area)
        self.assertAlmostEqual(vertices[0][0],-25)
        self.assertAlmostEqual(vertices[0][1],25)
        self.assertAlmostEqual(vertices[-1][0],25)
        self.assertAlmostEqual(vertices[-1][1],-25)
        self.assertLess(grid.elevations[25][0],grid.elevations[25][-1])
        self.assertGreater(grid.elevations[0][25],grid.elevations[-1][25])
        for spacing in (1,2,5,10,25,90):
            result=self.fetch(sampling=spacing)
            self.assertEqual(len(result.elevations),ceil(50/spacing)+1)

    def test_native_resolution_independent_of_mesh_and_geographic_crs(self):
        transform=rasterio.Affine(.0001,0,-80.005,0,-.0001,40.005)
        write_plane(self.path,self.area,transform=transform,crs="EPSG:4326")
        grid=self.fetch()
        self.assertGreater(grid.source.raster_spacing_m,8)
        self.assertIsNone(grid.source.native_resolution_m)
        self.assertEqual(len(grid.longitudes),51)
        self.assertTrue(grid.resampled)

    def test_nodata_rejected_even_between_coarse_output_points(self):
        write_plane(self.path,self.area,nodata=True)
        for spacing in (1,90):
            with self.assertRaisesRegex(ValueError,"NoData|nodata"):
                self.fetch(sampling=spacing)

    def test_equal_catalog_bounds_can_recover_native_nodata_from_older_product(self):
        transform = write_plane(self.path, self.area, nodata=True, value_offset=100)
        older = Path(self.tmp.name) / "older.tif"
        write_plane(older, self.area, transform=transform)
        new_product = usgs.product_from_item(item(id="new"), "PROJECT")
        old_product = usgs.product_from_item(item(id="old"), "PROJECT")
        provider = usgs.USGS3DEPProvider(self.tmp.name, 90)
        with patch.object(provider, "_paths", return_value=[(self.path, new_product, None)]):
            self.assertEqual(provider.check_coverage(self.area).status, "NODATA")
        with patch.object(provider, "_paths", return_value=[(self.path, new_product, None), (older, old_product, None)]):
            with patch.object(usgs, "ElevationGrid", side_effect=AssertionError("availability built an elevation grid")):
                self.assertEqual(provider.check_coverage(self.area).status, "NATIVE_1M")
            grid = provider.fetch(self.area)
        self.assertEqual([record["id"] for record in grid.source.products], ["new", "old"])
        self.assertGreater(grid.elevations[0][0], 90)

    def test_missing_coverage_rejected(self):
        write_plane(self.path,self.area,width=30,height=30)
        with self.assertRaisesRegex(ValueError,"coverage|NoData"):
            self.fetch()

    def test_adjacent_and_overlapping_rasters_preserve_seam(self):
        transform=write_plane(self.path,self.area)
        other=Path(self.tmp.name)/"east.tif"
        # Crop each original into two exact adjacent rasters on the same lattice.
        with rasterio.open(self.path) as src:
            data=src.read(1)
        for path,start in ((self.path,0),(other,50)):
            with rasterio.open(path,"w",driver="GTiff",width=50,height=100,count=1,dtype="float32",crs=26917,
                               transform=transform*rasterio.Affine.translation(start,0),nodata=-999999) as dst:
                dst.write(data[:,start:start+50],1); dst.set_band_unit(1,"meters"); dst.update_tags(VERTICAL_DATUM="NAVD88")
        grid=self.fetch(f"{self.path}|{other}")
        self.assertAlmostEqual(grid.elevations[25][25],-2.25,places=5)
        overlap=Path(self.tmp.name)/"overlap.tif"
        write_plane(overlap,self.area,value_offset=100)
        result=self.fetch(f"{overlap}|{self.path}|{other}")
        self.assertAlmostEqual(result.elevations[25][25],97.75,places=5)

    def test_vertical_units_scale_offset_and_incompatible_datums(self):
        write_plane(self.path,self.area,unit="US survey feet",scale=2,offset=3)
        grid=self.fetch()
        self.assertAlmostEqual(grid.elevations[25][25],(-2.25*2+3)*1200/3937,places=5)
        other=Path(self.tmp.name)/"bad.tif"
        write_plane(other,self.area,datum="NGVD29")
        with self.assertRaisesRegex(ValueError,"Incompatible vertical"):
            self.fetch(f"{self.path}|{other}")

    def test_metadata_required_and_explicit_local_declarations(self):
        write_plane(self.path,self.area,datum="",unit="")
        with self.assertRaisesRegex(ValueError,"datum is missing"):
            self.fetch()
        with self.assertRaisesRegex(ValueError,"units are missing"):
            self.fetch(vertical_datum="NAVD88")
        grid=self.fetch(vertical_datum="NAVD88",elevation_unit="meters")
        self.assertEqual(grid.source.products[0]["datum_evidence"],"user declaration")

    def test_cog_codec_matches_geotiff(self):
        from rasterio.shutil import copy
        write_plane(self.path,self.area)
        original=self.fetch()
        cog=Path(self.tmp.name)/"dem-cog.tif"
        copy(self.path,cog,driver="COG",compress="DEFLATE",blocksize=128)
        actual=self.fetch(cog)
        self.assertEqual(actual.source.products[0]["layout"],"COG")
        self.assertEqual(actual.elevations,original.elevations)

    def test_rotated_affine_and_projected_horizontal_feet(self):
        transform=write_plane(self.path,self.area)
        rotated=transform*rasterio.Affine.translation(50,50)*rasterio.Affine.rotation(12)*rasterio.Affine.translation(-50,-50)
        write_plane(self.path,self.area,transform=rotated)
        grid=self.fetch()
        self.assertAlmostEqual(grid.elevations[25][25],-2.25,places=5)
        # NAD83 New York Long Island US-survey-foot coordinates.
        fwd=pyproj.Transformer.from_crs(4326,2263,always_xy=True)
        x,y=fwd.transform(-80,40)
        write_plane(self.path,self.area,crs="EPSG:2263",transform=rasterio.Affine(3,0,x-150,0,-3,y+150))
        self.assertAlmostEqual(self.fetch().source.raster_spacing_m,3*1200/3937,places=6)

    def test_cancel_during_sampling_and_native_window_budget(self):
        write_plane(self.path,self.area)
        stop=threading.Event()
        def progress(done,total):
            stop.set()
        with self.assertRaises(imagery.Cancelled):
            usgs.LocalGeoTIFFProvider(str(self.path),1).fetch(self.area,progress,stop)
        with patch.object(usgs,"MAX_SOURCE_PIXELS",10):
            with self.assertRaisesRegex(ValueError,"support pixels"):
                self.fetch()
        with self.assertRaisesRegex(ValueError,"MB"):
            usgs.LocalGeoTIFFProvider(
                str(self.path),1,limits=terrain.TerrainLimits(max_memory_mb=64)).fetch(geo.Area(40,-80,300,300))

    def test_mocked_tnm_and_real_geotiff_bytes_end_to_end(self):
        write_plane(self.path,self.area)
        data=self.path.read_bytes()
        def request(url,stop=None,headers=None,method=None,limit=0):
            if method=="HEAD":
                return b"",{"Content-Length":str(len(data)),"ETag":"v"},200
            a,b=map(int,headers["Range"][6:].split("-"))
            return data[a:b+1],{"Content-Range":f"bytes {a}-{b}/{len(data)}","ETag":"v"},206
        product=usgs.product_from_item(item(),"PROJECT")
        with patch.object(usgs,"discover",return_value=usgs.Coverage("CANDIDATE","",(product,))), patch.object(http,"request",side_effect=request):
            options={"provider":"USGS","sampling_m":1,"cache_dir":self.tmp.name,"imagery_provider":"NONE"}
            grid,asset=acquisition.acquire(self.area,options)
            self.assertIsNone(asset)
            self.assertEqual(grid.provider,"usgs_3dep")
            self.assertEqual(grid.source.native_resolution_m,1)
            self.assertEqual(grid.source.products[0]["id"],"tile")
            self.assertAlmostEqual(grid.elevations[25][25],-2.25,places=5)

    def test_s1m_grid_does_not_claim_native_input_detail(self):
        write_plane(self.path,self.area)
        p=usgs.USGS3DEPProvider(self.tmp.name,1,"S1M")
        with patch.object(p,"_paths",return_value=[(self.path,None,None)]):
            grid=p.fetch(self.area)
            self.assertIsNone(grid.source.native_resolution_m)
            self.assertEqual(grid.source.tile_spacing_m,1)
            self.assertIn("backfill",grid.notices[-1])
            self.assertEqual(p.check_coverage(self.area).status,"GRID")


if __name__=="__main__":
    unittest.main()
