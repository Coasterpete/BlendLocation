"""Opt-in real 5 km site acquisition, render, save/reopen and imagery update."""
import importlib
import json
import os
from pathlib import Path
import time

import bpy
from mathutils import Vector

MODULE = "bl_ext.blendlocation_test.blendlocation"
sites = importlib.import_module(f"{MODULE}.sites")
output = Path(os.environ["BLENDLOCATION_LIVE_DIR"])
output.mkdir(parents=True, exist_ok=True)
settings = bpy.context.scene.blendlocation
settings.latitude, settings.longitude = 41.2, -82.7
settings.unit, settings.width, settings.height = "M", 5000, 5000
settings.provider = "MAPZEN"
settings.imagery_provider = os.environ["BLENDLOCATION_LIVE_PROVIDER"]
settings.imagery_quality, settings.pack_imagery = "STANDARD", True
settings.cache_dir = str(output / "blender-cache")
started = time.monotonic()
assert bpy.ops.blendlocation.import_terrain() == {"FINISHED"}
site = settings.active_site
terrain = sites.terrain_for_site(site)
assert terrain.type == "MESH" and len(terrain.data.vertices) > 1000
assert len(terrain.data.uv_layers) >= 1
asset = sites.stored_asset(site)
assert asset.width == 2500 and asset.height == 2500
assert asset.metadata["coverage_fraction"] > .95
image = terrain.data.materials[0].node_tree.nodes["BlendLocation imagery"].image
assert image.packed_file is not None
identity, object_pointer = site["blendlocation_id"], terrain.as_pointer()
bpy.ops.mesh.primitive_cube_add(size=30, location=(100, 100, site["elevation_max_m"] + 30))
development = bpy.context.object
development.name = "Independent live development"
development["preserve_me"] = True
assert bpy.ops.blendlocation.import_terrain(mode="IMAGERY") == {"FINISHED"}
assert terrain.as_pointer() == object_pointer and site["blendlocation_id"] == identity
assert bpy.data.objects[development.name] == development
assert bpy.ops.blendlocation.boundary() == {"FINISHED"}
assert bpy.ops.blendlocation.measure(action="POINTS") == {"FINISHED"}
scene = bpy.context.scene
camera_data = bpy.data.cameras.new("Site preview camera")
camera = bpy.data.objects.new("Site preview camera", camera_data)
scene.collection.objects.link(camera)
target = Vector((0, 0, site["elevation_min_m"]))
camera.location = (-4200, -5400, 6500)
camera.rotation_euler = (target - camera.location).to_track_quat("-Z", "Y").to_euler()
camera_data.type, camera_data.ortho_scale = "ORTHO", 8000
camera_data.clip_end = 100000
scene.camera = camera
sun_data = bpy.data.lights.new("Site preview sun", "SUN")
sun = bpy.data.objects.new("Site preview sun", sun_data)
scene.collection.objects.link(sun)
sun.rotation_euler = (.4, -.3, -.4)
sun_data.energy = 3
scene.render.engine = "CYCLES"
scene.cycles.device, scene.cycles.samples = "CPU", 8
scene.render.resolution_x = scene.render.resolution_y = 800
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = str(output / "site-preview.png")
scene.world.color = (.3, .3, .3)
bpy.ops.render.render(write_still=True)
preview = bpy.data.images.load(scene.render.filepath, check_existing=False)
preview_pixels = list(preview.pixels)
assert max(preview_pixels[0::4]) - min(preview_pixels[0::4]) > .15, "Rendered preview contains no visible site detail"
bpy.data.images.remove(preview)
filepath = output / "live-site.blend"
report = {"blender": bpy.app.version_string, "provider": asset.metadata["provider"],
          "site_size_m": 5000, "vertices": len(terrain.data.vertices), "faces": len(terrain.data.polygons),
          "image_size": [asset.width, asset.height], "coverage": asset.metadata["coverage_fraction"],
          "elevation_range_m": [site["elevation_min_m"], site["elevation_max_m"]],
          "imagery_update_preserved_object": True, "site_id": identity,
          "seconds": round(time.monotonic() - started, 2)}
bpy.ops.wm.save_as_mainfile(filepath=str(filepath))
bpy.ops.wm.open_mainfile(filepath=str(filepath))
loaded = bpy.context.scene.blendlocation.active_site
assert loaded["blendlocation_id"] == identity
loaded_image = sites.terrain_for_site(loaded).data.materials[0].node_tree.nodes["BlendLocation imagery"].image
assert loaded_image.packed_file is not None and tuple(loaded_image.size) == (2500, 2500)
assert bpy.data.objects["Independent live development"]["preserve_me"]
report["save_reopen_verified"] = True
(output / "blender-live-report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
print("BLENDLOCATION_LIVE_OK " + json.dumps(report))
