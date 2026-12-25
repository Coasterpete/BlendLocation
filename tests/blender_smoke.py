"""Isolated Blender 5.2.2+ integration, save/reopen and rollback checks."""
import importlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import addon_utils
import bpy

assert bpy.app.version >= (5, 2, 2), bpy.app.version_string
MODULE = "bl_ext.blendlocation_test.blendlocation"
assert MODULE in bpy.context.preferences.addons
extension = importlib.import_module(MODULE)
sites = importlib.import_module(f"{MODULE}.sites")
imagery = importlib.import_module(f"{MODULE}.imagery")
providers = importlib.import_module(f"{MODULE}.providers")
operators = importlib.import_module(f"{MODULE}.operators")
terrain_module = importlib.import_module(f"{MODULE}.terrain")
test_dir = Path(os.environ["BLENDLOCATION_TEST_DIR"])
assert hasattr(bpy.types.Scene, "blendlocation")
assert hasattr(bpy.types.WindowManager, "blendlocation_picker")
assert bpy.context.window_manager.blendlocation_picker.imagery == "MAP"
assert not bpy.ops.blendlocation.add_location.poll()
imagery_property = bpy.types.Scene.bl_rna.properties["blendlocation"].fixed_type.properties["imagery_provider"]
assert imagery_property.default == "NONE"
assert {item.identifier: item.value for item in imagery_property.enum_items} == {
    "NONE": 0, "USGS": 1, "OHIO": 2, "LOCAL": 3, "FIXTURE": 4}


def assert_textured(site, expected_location=(0, 0, 0)):
    obj = sites.terrain_for_site(site)
    assert obj.type == "MESH"
    columns, rows = site["dem_columns"], site["dem_rows"]
    assert len(obj.data.vertices) == columns * rows
    assert len(obj.data.polygons) == (columns - 1) * (rows - 1)
    assert 114 < max(vertex.co.z for vertex in obj.data.vertices) <= 115.001
    assert sites.UV_NAME in obj.data.uv_layers
    material = next(material for material in obj.data.materials if material.get("blendlocation_imagery"))
    image = material.node_tree.nodes["BlendLocation imagery"].image
    assert image.packed_file is not None
    assert tuple(image.size) == (32, 32)
    north_west = (31 * 32) * 4
    assert tuple(round(value) for value in image.pixels[north_west:north_west + 4]) == (1, 0, 0, 1)
    assert tuple(round(value) for value in image.pixels[:4]) == (0, 0, 1, 1)
    uv_layer = obj.data.uv_layers[sites.UV_NAME]
    for loop in obj.data.loops:
        vertex = obj.data.vertices[loop.vertex_index]
        expected = (vertex.co.x / site["width_m"] + .5, vertex.co.y / site["height_m"] + .5)
        assert abs(uv_layer.data[loop.index].uv.x - expected[0]) < 1e-5
        assert abs(uv_layer.data[loop.index].uv.y - expected[1]) < 1e-5
    assert site["horizontal_crs"] == "EPSG:4326 (WGS84)"
    assert site["blendlocation_id"]
    assert tuple(obj.location) == expected_location
    return obj, material, image


if "--reopen" in sys.argv:
    assert bpy.context.scene.blendlocation.imagery_provider == "FIXTURE"
    loaded = sites.all_sites(bpy.context.scene)
    assert len(loaded) == 4
    for loaded_site in loaded:
        assert_textured(loaded_site)
    current = bpy.context.scene.blendlocation.active_site
    assert current["terrain_revision"] == 2 and current["imagery_revision"] == 2
    assert bpy.data.objects.get("Independent development") is not None
    assert bpy.data.objects["Independent development"]["preserve_me"] == "unchanged"
    assert any(obj.get("blendlocation_role") == "BOUNDARY" for obj in current.all_objects)
    assert json.loads(current["last_measurement"])["horizontal_m"] == 100
    print("BLENDLOCATION_REOPEN_OK: 4 textured sites, packed pixels, UVs, metadata, independent object")
else:
    settings = bpy.context.scene.blendlocation
    assert settings.sampling_m == "10"
    assert settings.imagery_provider == "NONE"
    # Static enums preserve the saved 0.3 identifiers' integer encodings.
    sampling = settings.bl_rna.properties["sampling_m"].enum_items
    assert {key: sampling[key].value for key in ("10", "25", "90")} == {"10": 0, "25": 1, "90": 2}
    assert len(sampling) == 6
    settings.latitude, settings.longitude = 41.2, -82.7
    settings.unit, settings.provider, settings.imagery_provider = "M", "FIXTURE", "FIXTURE"
    settings.sampling_m = "90"  # Explicit regional sampling for the 20 km test.
    settings.cache_dir = str(test_dir / "cache")
    for size in (1000, 2000, 5000, 20000):
        settings.width, settings.height = size, size
        assert bpy.ops.blendlocation.import_terrain() == {"FINISHED"}
        current = settings.active_site
        terrain, material, image = assert_textured(current)
        assert abs(min(vertex.co.x for vertex in terrain.data.vertices) + size / 2) < .01
        assert abs(max(vertex.co.y for vertex in terrain.data.vertices) - size / 2) < .01
    assert len(sites.all_sites(bpy.context.scene)) == 4
    stable_id, object_pointer = current["blendlocation_id"], terrain.as_pointer()
    terrain["custom_property"] = "retained"
    terrain.modifiers.new("Downstream modifier", "TRIANGULATE")
    independent = bpy.data.objects.new("Independent development", None)
    independent["preserve_me"] = "unchanged"
    sites.role_collection(current, "DEVELOPMENT", "Development").objects.link(independent)
    original_vertices = [tuple(vertex.co) for vertex in terrain.data.vertices]
    settings.imagery_provider = "FIXTURE"
    assert bpy.ops.blendlocation.import_terrain(mode="IMAGERY") == {"FINISHED"}
    assert terrain.as_pointer() == object_pointer
    assert original_vertices == [tuple(vertex.co) for vertex in terrain.data.vertices]
    assert current["imagery_revision"] == 2 and current["terrain_revision"] == 1
    assert bpy.ops.blendlocation.import_terrain(mode="TERRAIN") == {"FINISHED"}
    assert current["blendlocation_id"] == stable_id
    assert current["terrain_revision"] == 2
    assert terrain.as_pointer() == object_pointer and terrain["custom_property"] == "retained"
    assert terrain.modifiers.get("Downstream modifier") is not None
    assert independent.name in bpy.data.objects
    assert_textured(current)
    asset = imagery.FixtureImagery(test_dir / "failure-fixture").fetch(sites.area_for_site(current), None)
    original_mesh, original_revision = terrain.data, current["imagery_revision"]
    counts = (len(bpy.data.meshes), len(bpy.data.materials), len(bpy.data.images))
    with patch.object(sites, "set_uv", side_effect=ValueError("injected UV failure")):
        try:
            sites.replace_imagery(current, asset)
        except ValueError:
            pass
        else:
            raise AssertionError("Failed imagery replacement unexpectedly succeeded")
    assert terrain.data == original_mesh and current["imagery_revision"] == original_revision
    assert counts == (len(bpy.data.meshes), len(bpy.data.materials), len(bpy.data.images))
    # Terrain replacement failure must retain geometry, UVs and revision too.
    original_mesh, terrain_revision = terrain.data, current["terrain_revision"]
    with patch.object(sites, "set_uv", side_effect=ValueError("injected terrain UV failure")):
        try:
            sites.replace_terrain(current, providers.FixtureProvider().fetch(sites.area_for_site(current)))
        except ValueError:
            pass
        else:
            raise AssertionError("Failed terrain replacement unexpectedly succeeded")
    assert terrain.data == original_mesh and current["terrain_revision"] == terrain_revision
    assert counts == (len(bpy.data.meshes), len(bpy.data.materials), len(bpy.data.images))
    with patch.object(sites, "prepare_imagery", side_effect=ValueError("injected material failure")):
        try:
            sites.create_site(bpy.context, sites.area_for_site(current), providers.FixtureProvider().fetch(sites.area_for_site(current)), asset)
        except ValueError:
            pass
        else:
            raise AssertionError("Failed site creation unexpectedly succeeded")
    assert len(sites.all_sites(bpy.context.scene)) == 4
    assert counts == (len(bpy.data.meshes), len(bpy.data.materials), len(bpy.data.images))
    assert bpy.ops.blendlocation.boundary() == {"FINISHED"}
    boundary = bpy.context.active_object
    assert abs(boundary["area_m2"] - 400_000_000) < 1
    boundary.data.vertices[0].co.x += 100
    assert bpy.ops.blendlocation.measure(action="BOUNDARY") == {"FINISHED"}
    assert boundary["area_m2"] < 400_000_000
    assert bpy.ops.blendlocation.measure(action="POINTS") == {"FINISHED"}
    assert json.loads(current["last_measurement"])["horizontal_m"] == 100
    assert bpy.ops.blendlocation.measure(action="CURSOR") == {"FINISHED"}
    assert bpy.ops.blendlocation.measure(action="INFO") == {"FINISHED"}
    assert bpy.ops.blendlocation.contours() == {"FINISHED"}
    assert any(obj.get("blendlocation_role") == "CONTOURS" and len(obj.data.edges) for obj in current.all_objects)
    assert bpy.ops.blendlocation.manage_site(action="IMAGERY") == {"FINISHED"}
    assert current["imagery_visible"] is False
    assert not terrain.hide_get()
    assert bpy.ops.blendlocation.manage_site(action="IMAGERY") == {"FINISHED"}
    settings.site_name = "Renamed general site"
    assert bpy.ops.blendlocation.manage_site(action="RENAME") == {"FINISHED"}
    assert current.name == "Renamed general site" and current["blendlocation_id"] == stable_id
    # Exercise >512x512 production sampling, UVs, memory rejection and legacy
    # site upgrade in Blender, using explicitly synthetic elevation data.
    settings.width = settings.height = 600
    settings.sampling_m = "1"
    # Seed the original pre-M3 single-mesh representation before testing its
    # upgrade through the new operator. Multi-chunk imports have their own test.
    area = operators.settings_area(settings)
    grid, asset = operators.acquire(area, operators.options_from_settings(settings))
    high_site = sites.create_site(bpy.context, area, grid, asset)
    high_obj, _, _ = assert_textured(high_site)
    assert len(high_obj.data.vertices) == 601 * 601 > 512 * 512
    assert high_site["requested_sampling_m"] == 1
    assert high_site["elevation_resampled"] and high_site["elevation_synthetic"]
    assert high_site["native_source_resolution_m"] == -1
    # Model a schema-1 site with legacy tagging and no stable identity.
    del high_site["blendlocation_id"]
    high_site["blendlocation_schema"] = 1
    del high_obj["blendlocation_role"]
    high_obj.location.x = 12
    high_obj["compatibility_property"] = True
    pointer = high_obj.as_pointer()
    settings.sampling_m = "2"
    settings.terrain_chunk_cells = "512"
    assert bpy.ops.blendlocation.import_terrain(mode="TERRAIN") == {"FINISHED"}
    assert high_obj.as_pointer() == pointer and high_obj.location.x == 12
    assert high_obj["compatibility_property"] and high_site["blendlocation_schema"] == sites.SCHEMA
    assert high_site["blendlocation_id"] and len(high_obj.data.vertices) == 301 * 301
    assert_textured(high_site, (12, 0, 0))
    original_mesh, revision = high_obj.data, high_site["terrain_revision"]
    settings.terrain_memory_mb, settings.sampling_m = 64, "1"
    # _prepare must reject before launching acquisition / altering the site.
    with patch.object(operators, "_worker", side_effect=AssertionError("Budget must fail before acquisition")) as worker:
        try:
            result = bpy.ops.blendlocation.import_terrain(mode="TERRAIN")
        except RuntimeError as exc:
            assert "budget" in str(exc)
        else:
            assert result == {"CANCELLED"}
        worker.assert_not_called()
    assert high_obj.data == original_mesh and high_site["terrain_revision"] == revision
    settings.terrain_memory_mb = 1024
    # Remove only the extra integration site so the reopen fixture stays four sites.
    high_mesh = high_obj.data
    for obj in list(high_site.all_objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    for child in list(high_site.children):
        bpy.data.collections.remove(child)
    bpy.data.collections.remove(high_site)
    if high_mesh.users == 0:
        bpy.data.meshes.remove(high_mesh)
    settings.active_site = current
    print("BLENDLOCATION_TERRAIN_M1_OK: 1m mesh >512 squared, UVs, metadata, legacy replacement, budget rollback")
    bpy.ops.wm.save_as_mainfile(filepath=str(test_dir / "site.blend"))
    for cached_image in (test_dir / "cache").rglob("*.png"):
        cached_image.unlink()
    print("BLENDLOCATION_SMOKE_OK: import, updates, rollback, identity, boundaries, measurements, contours, visibility, save")

addon_utils.disable(MODULE, default_set=False)
assert not hasattr(bpy.types.Scene, "blendlocation")
assert not hasattr(bpy.types.WindowManager, "blendlocation_picker")
try:
    bpy.ops.blendlocation.import_terrain.get_rna_type()
except (AttributeError, KeyError):
    pass
else:
    raise AssertionError("Terrain operator remained registered")
extension.register()
extension.unregister()
print("BLENDLOCATION_REGISTRATION_OK")
