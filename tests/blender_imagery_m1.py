"""Exercise historical import, preview, cancellation and in-place rollback from an installed ZIP."""
import bpy
import importlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

module = "bl_ext.blendlocation_test.blendlocation"
sites = importlib.import_module(module + ".sites")
op = importlib.import_module(module + ".operators")
picker = importlib.import_module(module + ".picker")
catalog = importlib.import_module(module + ".imagery_catalog")
im = importlib.import_module(module + ".imagery")

context = bpy.context
s = context.scene.blendlocation
output = Path(os.environ["BLENDLOCATION_TEST_DIR"])
s.cache_dir = str(output / "m1-cache")
s.unit, s.width, s.height = "M", 300, 300
s.latitude, s.longitude = 41, -82
s.sampling_m, s.terrain_chunk_cells = "1", "128"
s.provider, s.imagery_provider = "FIXTURE", "FIXTURE"
run = bpy.ops.blendlocation.import_terrain
assert run() == {"FINISHED"}
site = s.active_site
area = sites.area_for_site(site)
objects = sites.terrain_objects(site)
originals = [obj.data for obj in objects]
assert len(originals) == 9
s.width = 500
s.imagery_provider, s.acquisition_mode, s.acquisition_year = "OHIO", "YEAR", "2013"
s.imagery_target = "SITE"
assert op.imagery_area(context) == area
picker.ACTIVE_PICKER = SimpleNamespace(_area=lambda: op.settings_area(s))
assert op.imagery_area(context).width_m == 500
picker.ACTIVE_PICKER = None
w, south, e, n = area.bounds
rings = (((w, south), (w, n), (e, n), (e, south), (w, south)),)
item = catalog.Item("fixture", ("2013-04-06",), rings, .3048, "Fixture", "test", 5, "test")
catalogue = catalog.Catalog("OHIO", area.bounds, (item,))


def respond(tile, stop, refresh):
    pixels = bytes([230, 30, 20, 255]) * (tile.width * tile.height)
    return im.encode_rgba(tile.width, tile.height, pixels), {"catalog_items": ["test"]}


with patch.object(im.OhioSiteImagery, "discover", return_value=catalogue), \
        patch.object(im.OhioSiteImagery, "_tile", side_effect=respond) as get:
    assert run(mode="DISCOVER") == {"FINISHED"}
    assert op._available(s, context, "", True) == ["2013"]
    assert op._available(s, context, "", False) == ["2013-04-06"]
    assert run(mode="PREVIEW") == {"FINISHED"} and op.PREVIEW_KEY[0] == area.bounds
    assert site["imagery_revision"] == 1 and get.call_count == 1
    s.acquisition_year = "2014"
    try:
        run(mode="IMAGERY")
        raise AssertionError("Unavailable year was accepted")
    except RuntimeError as exc:
        assert "No usable coverage" in str(exc)
    assert site["imagery_revision"] == 1 and get.call_count == 1
    s.acquisition_year = "2013"
    with patch.object(sites, "set_uv", side_effect=AssertionError("UV rewrite")), \
            patch.object(sites, "_bulk_mesh", side_effect=AssertionError("Terrain rebuild")):
        assert run(mode="IMAGERY") == {"FINISHED"}

assert originals == [obj.data for obj in objects]
assert site["terrain_revision"] == 1 and site["imagery_revision"] == 2
asset = sites.stored_asset(site)
assert asset.metadata["selection"]["year"] == "2013"
before = site["imagery_asset"]
material = originals[0].materials[0]
counts = len(bpy.data.images), len(bpy.data.materials), len(bpy.data.meshes)


def verify():
    assert site["imagery_revision"] == 2 and site["imagery_asset"] == before
    assert all(obj.data == m and m.materials[0] == material for obj, m in zip(objects, originals))
    assert counts == (len(bpy.data.images), len(bpy.data.materials), len(bpy.data.meshes))


job = sites.SiteTransaction(area, "IMAGERY", site, asset=asset)
for _ in range(5):
    assert job.step(context)
job.close()
verify()
write = sites._set_properties


def fail(owner, values, journal=None):
    if owner == objects[2]:
        raise ValueError("injected slot failure")
    write(owner, values, journal)


with patch.object(sites, "_set_properties", side_effect=fail):
    try:
        sites.replace_imagery(site, asset)
        raise AssertionError("Expected rollback")
    except ValueError as exc:
        assert "injected slot failure" in str(exc)
verify()
asset.metadata["permissions"]["pack"] = False
try:
    sites.replace_imagery(site, asset)
    raise AssertionError("Expected denied packing")
except ValueError as exc:
    assert "pack" in str(exc)
verify()

path = output / "m1.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(path))
asset.path.unlink()
bpy.ops.wm.open_mainfile(filepath=str(path))
assert op.CATALOG is None and op.PREVIEWS is None
site = bpy.context.scene.blendlocation.active_site
for obj in sites.terrain_objects(site):
    image = obj.data.materials[0].node_tree.nodes["BlendLocation imagery"].image
    assert image.packed_file and tuple(image.size) == (asset.width, asset.height)
assert sites.stored_asset(site).metadata["datasets"][0]["dates"] == ["2013-04-06"]
print("BLENDLOCATION_IMAGERY_M1_OK")
