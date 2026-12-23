"""Headless chunk seams, transactional publication, Geometry Nodes and reopening."""
from array import array
import importlib
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bpy

MODULE = "bl_ext.blendlocation_test.blendlocation"
sites = importlib.import_module(f"{MODULE}.sites")
operators = importlib.import_module(f"{MODULE}.operators")
access = importlib.import_module(f"{MODULE}.terrain_access")
acquisition = importlib.import_module(f"{MODULE}.acquisition")

context = bpy.context
settings = context.scene.blendlocation
output = Path(os.environ["BLENDLOCATION_TEST_DIR"])
settings.cache_dir = str(output / "m3-cache")
settings.unit, settings.width, settings.height = "M", 268, 270
settings.sampling_m, settings.terrain_chunk_cells = "1", "128"
settings.provider, settings.imagery_provider = "FIXTURE", "FIXTURE"
settings.latitude, settings.longitude = 40, -80
area = operators.settings_area(settings)
options = operators.options_from_settings(settings)


def counts():
    return tuple(len(ids) for ids in (bpy.data.collections, bpy.data.objects, bpy.data.meshes,
                                    bpy.data.images, bpy.data.materials))


def prepare(job, steps):
    for _ in range(steps):
        assert job.step(context)


def verify_seams(terrains):
    seams = {}
    duplicates, angle_error = 0, 0
    for obj in terrains:
        mesh = obj.data
        coords = array("f", [0]) * (3 * len(mesh.vertices))
        uv = array("f", [0]) * (2 * len(mesh.loops))
        normals = array("f", [0]) * (3 * len(mesh.loops))
        indices = array("i", [0]) * len(mesh.loops)
        mesh.vertices.foreach_get("co", coords)
        mesh.loops.foreach_get("vertex_index", indices)
        mesh.uv_layers[sites.UV_NAME].uv.foreach_get("vector", uv)
        mesh.corner_normals.foreach_get("vector", normals)
        _, _, cells_x, cells_y = obj["terrain_chunk"]
        columns = cells_x + 1
        assert all(polygon.normal.z > 0 for polygon in mesh.polygons)
        for loop, index in enumerate(indices):
            row, col = divmod(index, columns)
            if row not in (0, cells_y) and col not in (0, cells_x):
                continue
            x, y, z = coords[index*3:index*3+3]
            u, v = uv[loop*2:loop*2+2]
            normal = tuple(normals[loop*3:loop*3+3])
            if (x, y) in seams:
                other_z, other_u, other_v, other_normal, other_obj = seams[x, y]
                assert (z, u, v) == (other_z, other_u, other_v)
                if other_obj != obj:
                    duplicates += 1
                    angle_error = max(angle_error, sum((a-b)**2 for a, b in zip(normal, other_normal)) ** .5)
            else:
                seams[x, y] = (z, u, v, normal, obj)
    # Blender encodes custom normals in a per-corner quantized basis.
    assert duplicates > 100 and angle_error < .001, (duplicates, angle_error)
    print("BLENDLOCATION_M3_SEAMS", duplicates, angle_error)


before = counts()
spool, asset = acquisition.acquire(area, options, streaming=True)
assert spool.plan.chunk_count == 9
job = sites.SiteTransaction(area, "IMPORT", spool=spool, asset=asset)
prepare(job, 3)
assert sites.all_sites(context.scene) == [] and settings.active_site is None
assert len(list(spool.path.iterdir())) == spool.plan.chunk_count - 2
stop = Event()
stop.set()
fake = SimpleNamespace(scene=context.scene, transaction=job, stop=stop, report=Mock())
assert operators.BLENDLOCATION_OT_import_terrain._consume(fake, context) == {"CANCELLED"}
job.close()
job.close()
assert counts() == before and not spool.path.exists()

# Closing a job must release either side of the worker-to-main handoff.
for arrives_late in (False, True):
    queue = operators.AcquisitionResults("IMPORT")
    abandoned = Mock()
    if arrives_late:
        queue.close()
    queue.send("done", (abandoned, None))
    queue.close()
    abandoned.close.assert_called_once_with()
    assert queue.empty()

assert bpy.ops.blendlocation.import_terrain() == {"FINISHED"}
site = settings.active_site
identity = site["blendlocation_id"]
terrains = sites.terrain_objects(site)
assert len(terrains) == 9 and site["terrain_chunk_count"] == 9
assert sum(len(obj.data.vertices) for obj in terrains) == site["terrain_stored_vertices"]
assert sum(len(obj.data.polygons) for obj in terrains) == 268*270
assert all(not obj.data.validate(clean_customdata=False) for obj in terrains)
verify_seams(terrains)

surface = access.SiteSurface(context, site)
x, y, z = terrains[0].data.vertices[-1].co
assert abs(surface.sample(x, y)[2] - z) < .001
assert surface.elevation_range() == (site["elevation_min_m"], site["elevation_max_m"])
terrains[0].location.z = 7
assert abs(access.SiteSurface(context, site).sample(x, y)[2] - z - 7) < .001
terrains[0].location.z = 0
original = list(access.SiteSurface(context, site).contour_segments(2))
modifier = terrains[0].modifiers.new("Contour test displacement", "DISPLACE")
modifier.direction, modifier.mid_level, modifier.strength = "Z", 0, 7
modified = access.SiteSurface(context, site)
accelerated = list(modified.contour_segments(2))
assert accelerated != original
assert accelerated == list(modified.contour_segments(2, use_numpy=False))
terrains[0].modifiers.remove(modifier)
assert list(access.SiteSurface(context, site).contour_segments(2)) == original
context.scene.cursor.location = (x, y, 0)
assert bpy.ops.blendlocation.measure(action="CURSOR") == {"FINISHED"}
assert abs(site["last_cursor_elevation_m"] - z) < .001
settings.contour_interval = 1
assert bpy.ops.blendlocation.contours() == {"FINISHED"}
contours = next(obj for obj in site.all_objects if obj.get("blendlocation_role") == "CONTOURS")
degree = [0] * len(contours.data.vertices)
for edge in contours.data.edges:
    for index in edge.vertices:
        degree[index] += 1
crossings = [vertex.index for vertex in contours.data.vertices
             if abs(vertex.co.x-x) < 1e-6 and abs(vertex.co.y) < area.height_m / 2 - .01]
assert crossings and all(degree[index] == 2 for index in crossings)
assert bpy.ops.blendlocation.boundary() == {"FINISHED"}

# A standard Collection Info node can consume and realize all active terrain.
collection = next(child for child in site.children if child.get("blendlocation_role") == "TERRAIN")
obj = bpy.data.objects.new("M3 Geometry Nodes probe", bpy.data.meshes.new("M3 probe mesh"))
sites.role_collection(site, "DEVELOPMENT", "Development").objects.link(obj)
group = bpy.data.node_groups.new("M3 terrain collection", "GeometryNodeTree")
group.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
info, realize, output_node = [group.nodes.new(node_type) for node_type in
                              ("GeometryNodeCollectionInfo", "GeometryNodeRealizeInstances", "NodeGroupOutput")]
info.inputs["Collection"].default_value = collection
group.links.new(info.outputs[0], realize.inputs[0])
group.links.new(realize.outputs[0], output_node.inputs["Geometry"])
obj.modifiers.new("Consume terrain collection", "NODES").node_group = group
context.view_layer.update()
assert len(obj.evaluated_get(context.evaluated_depsgraph_get()).data.polygons) == 268*270

assert bpy.ops.blendlocation.manage_site(action="TERRAIN") == {"FINISHED"}
assert all(obj.hide_render and obj.hide_get() for obj in terrains)
assert bpy.ops.blendlocation.manage_site(action="TERRAIN") == {"FINISHED"}
assert all(not obj.hide_render and not obj.hide_get() for obj in terrains)
assert bpy.ops.blendlocation.manage_site(action="IMAGERY") == {"FINISHED"}
assert not site["imagery_visible"]
before = counts()
original_meshes = tuple(obj.data for obj in terrains)
replace_options = {**options, "terrain_asset": sites.stored_asset(site)}
spool, _ = acquisition.acquire(area, replace_options, mode="TERRAIN", streaming=True)
job = sites.SiteTransaction(area, "TERRAIN", site, spool)
prepare(job, 3)
with patch.object(sites, "_bulk_mesh", side_effect=RuntimeError("injected preparation failure")):
    try:
        job.step(context)
    except RuntimeError as exc:
        assert "injected" in str(exc)
    else:
        raise AssertionError("Expected preparation failure")
job.close()
assert counts() == before and site["terrain_revision"] == 1
assert tuple(obj.data for obj in terrains) == original_meshes

job = sites.SiteTransaction(area, "IMAGERY", site, asset=sites.stored_asset(site))
prepare(job, job.steps - 1)
write = sites._set_properties


def fail_second(owner, values, journal=None):
    if owner == terrains[1]:
        raise RuntimeError("injected publication failure")
    write(owner, values, journal)


with patch.object(sites, "_set_properties", side_effect=fail_second):
    try:
        job.step(context)
    except RuntimeError as exc:
        assert "injected" in str(exc)
    else:
        raise AssertionError("Expected publication failure")
job.close()
assert counts() == before and site["imagery_revision"] == 1 and not site["imagery_visible"]
assert tuple(obj.data for obj in terrains) == original_meshes

assert bpy.ops.blendlocation.import_terrain(mode="IMAGERY") == {"FINISHED"}
assert sites.terrain_objects(site) == terrains and site["imagery_revision"] == 2
legacy = terrains[1]
legacy.data["blendlocation_source_signature"] = sites._mesh_signature(legacy.data, legacy=True)
assert not sites._has_mesh_edits(legacy)
normal_edit = terrains[2]
normal_edit.data.normals_split_custom_set_from_vertices([(0.3, 0.4, 0.866)] * len(normal_edit.data.vertices))
assert sites._has_mesh_edits(normal_edit)
saved_normals = normal_edit.data
edited = terrains[0]
edited.data.vertices[10].co.z += 5
edited.data.update()
saved_edit = edited.data.vertices[10].co.z
edited["m3_property"] = "retain"
edited.modifiers.new("M3 preserve modifier", "TRIANGULATE")
assert bpy.ops.blendlocation.import_terrain(mode="TERRAIN") == {"FINISHED"}
assert sites.terrain_objects(site) == terrains and site["terrain_revision"] == 2
assert edited["m3_property"] == "retain" and edited.modifiers.get("M3 preserve modifier")
archived = [candidate for candidate in site.all_objects if candidate.get("blendlocation_role") == "TERRAIN_ARCHIVE"]
assert len(archived) == 2
assert saved_normals in [obj.data for obj in archived]
assert any(obj.data.vertices[10].co.z == saved_edit for obj in archived)
assert legacy.data["blendlocation_source_signature"].startswith("v2:")

settings.sampling_m = "2"
assert bpy.ops.blendlocation.import_terrain(mode="TERRAIN") == {"FINISHED"}
assert site["terrain_revision"] == 3 and len(sites.terrain_objects(site)) == 4
assert edited.get("blendlocation_role") == "TERRAIN_ARCHIVE"
context.view_layer.update()
assert len(obj.evaluated_get(context.evaluated_depsgraph_get()).data.polygons) == 134*135

filename = str(output / "m3-site.blend")
bpy.ops.wm.save_as_mainfile(filepath=filename)
bpy.ops.wm.open_mainfile(filepath=filename)
site = bpy.context.scene.blendlocation.active_site
assert site["blendlocation_id"] == identity and len(sites.terrain_objects(site)) == 4
assert site["terrain_revision"] == 3 and site["imagery_revision"] == 2
assert access.SiteSurface(bpy.context, site).sample(0, 0)[2] > 100
verify_seams(sites.terrain_objects(site))
print("BLENDLOCATION_TERRAIN_M3_OK: seams, staging, cancellation, rollback, archives, replacement, Geometry Nodes, contours, save/reopen")
