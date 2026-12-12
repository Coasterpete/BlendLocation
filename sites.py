"""Transactional Blender site data, ordinary meshes, UVs and materials."""
from datetime import datetime, timezone
import json
import uuid

import bpy

from .geo import Area
from .terrain import MAX_SINGLE_MESH_VERTICES, mesh_data

SCHEMA = 2
UV_NAME = "BlendLocation Geographic"


def all_sites(scene):
    return [collection for collection in scene.collection.children_recursive if collection.get("blendlocation_schema")]


def active_site(context):
    selected = context.scene.blendlocation.active_site
    return selected if selected is not None and selected in all_sites(context.scene) else None


def area_for_site(site):
    return Area(site["origin_latitude_deg"], site["origin_longitude_deg"], site["width_m"], site["height_m"])


def terrain_for_site(site):
    if site is None:
        return None
    candidates = [obj for obj in site.all_objects if obj.type == "MESH" and
                  (obj.get("blendlocation_role") == "TERRAIN" or
                   (not obj.get("blendlocation_role") and obj.get("blendlocation_site") == site.name))]
    if len(candidates) != 1:
        raise ValueError("Site must contain exactly one tagged terrain mesh")
    return candidates[0]


def site_identity(site):
    if not site.get("blendlocation_id"):
        site["blendlocation_id"] = str(uuid.uuid4())
    return site["blendlocation_id"]


def role_collection(site, role, name):
    for child in site.children:
        if child.get("blendlocation_role") == role:
            return child
    child = bpy.data.collections.new(name)
    child["blendlocation_role"] = role
    child["blendlocation_id"] = site_identity(site)
    site.children.link(child)
    return child


def tagged_object(obj, site, role):
    obj["blendlocation_id"] = site_identity(site)
    obj["blendlocation_role"] = role
    obj["blendlocation_site"] = site.name


def upgrade_site(site, terrain):
    area = area_for_site(site)
    site["blendlocation_schema"] = SCHEMA
    site["geographic_bounds"] = list(area.bounds)
    site["scale_error_estimate"] = area.scale_error
    if not site.get("terrain_revision"):
        site["terrain_revision"] = 1
    tagged_object(terrain, site, "TERRAIN")


def new_mesh(grid, area):
    if len(grid.longitudes) * len(grid.latitudes) > MAX_SINGLE_MESH_VERTICES:
        raise ValueError("Terrain exceeds M1 single-mesh safety limit; multi-object chunk import is not yet available")
    vertices, faces = mesh_data(grid, area)
    mesh = bpy.data.meshes.new("BlendLocation terrain")
    try:
        mesh.from_pydata(vertices, [], faces)
        mesh.update()
        for polygon in mesh.polygons:
            polygon.use_smooth = True
        return mesh
    except Exception:
        bpy.data.meshes.remove(mesh)
        raise


def uv_coordinates(mesh, area, asset):
    coordinates = [asset.uv(area, vertex.co.x, vertex.co.y) for vertex in mesh.vertices]
    return [component for loop in mesh.loops for component in coordinates[loop.vertex_index]]


def set_uv(mesh, area, asset):
    values = uv_coordinates(mesh, area, asset)
    layer = mesh.uv_layers.get(UV_NAME) or mesh.uv_layers.new(name=UV_NAME)
    layer.data.foreach_set("uv", values)
    mesh.uv_layers.active = layer


def prepare_imagery(asset, pack=True):
    image, material = None, None
    try:
        image = bpy.data.images.load(str(asset.path), check_existing=False)
        image.name = "BlendLocation aerial"
        image.colorspace_settings.name = "sRGB"
        if pack:
            image.pack()
        material = bpy.data.materials.new("BlendLocation imagery")
        material["blendlocation_imagery"] = True
        material.use_nodes = True
        nodes, links = material.node_tree.nodes, material.node_tree.links
        shader = nodes.get("Principled BSDF")
        shader.inputs["Roughness"].default_value = .9
        texture = nodes.new("ShaderNodeTexImage")
        texture.name = "BlendLocation imagery"
        texture.image = image
        texture.extension = "CLIP"
        coordinates = nodes.new("ShaderNodeUVMap")
        coordinates.uv_map = UV_NAME
        links.new(coordinates.outputs["UV"], texture.inputs["Vector"])
        neutral = nodes.new("ShaderNodeRGB")
        neutral.outputs[0].default_value = (.18, .22, .16, 1)
        blend = nodes.new("ShaderNodeMixRGB")
        blend.name = "BlendLocation imagery visibility"
        links.new(texture.outputs["Alpha"], blend.inputs[0])
        links.new(neutral.outputs[0], blend.inputs[1])
        links.new(texture.outputs["Color"], blend.inputs[2])
        visibility = nodes.new("ShaderNodeMixRGB")
        visibility.name = "BlendLocation display"
        visibility.inputs[0].default_value = 1
        links.new(neutral.outputs[0], visibility.inputs[1])
        links.new(blend.outputs[0], visibility.inputs[2])
        links.new(visibility.outputs[0], shader.inputs["Base Color"])
        material["imagery_metadata"] = json.dumps(asset.metadata)
        return material, image
    except Exception:
        discard_imagery(material, image)
        raise


def discard_imagery(material, image):
    if material is not None and material.users == 0:
        bpy.data.materials.remove(material)
    if image is not None and image.users == 0:
        bpy.data.images.remove(image)


def imagery_metadata(asset):
    return json.dumps({"path": str(asset.path), "width": asset.width, "height": asset.height,
                       "bounds": asset.bounds, "crs": asset.crs, "metadata": asset.metadata})


def stored_asset(site):
    from pathlib import Path
    from .imagery import RasterAsset
    data = json.loads(site["imagery_asset"])
    return RasterAsset(Path(data["path"]), data["width"], data["height"], tuple(data["bounds"]), data["crs"], data["metadata"])


def dem_metadata(grid, area):
    west, south = area.geo_to_local(grid.latitudes[-1], grid.longitudes[0])
    east, north = area.geo_to_local(grid.latitudes[0], grid.longitudes[-1])
    return {"dem_provider": grid.provider, "dem_zoom": grid.zoom if grid.zoom is not None else -1,
            "source_crs": "EPSG:3857 (Terrarium tile grid)" if grid.provider == "mapzen_terrarium" else
                          "EPSG:4326 (synthetic grid)" if grid.source.synthetic else
                          grid.source.horizontal_crs or "Provider WGS84 sampling axes",
            "dem_dataset": "https://registry.opendata.aws/terrain-tiles/" if grid.provider == "mapzen_terrarium" else grid.source.description,
            "dem_columns": len(grid.longitudes), "dem_rows": len(grid.latitudes),
            "requested_sampling_m": grid.requested_spacing_m if grid.requested_spacing_m is not None else -1.0,
            "mesh_spacing_xy_m": [(east - west) / (len(grid.longitudes) - 1),
                                  (north - south) / (len(grid.latitudes) - 1)],
            "native_source_resolution_m": grid.source.native_resolution_m if grid.source.native_resolution_m is not None else -1.0,
            "source_tile_spacing_m": grid.source.tile_spacing_m if grid.source.tile_spacing_m is not None else -1.0,
            "delivered_raster_spacing_m": grid.source.raster_spacing_m if grid.source.raster_spacing_m is not None else -1.0,
            "dem_upstream_detail": grid.source.upstream_detail,
            "elevation_resampled": grid.resampled, "elevation_synthetic": grid.source.synthetic,
            "elevation_sampling_method": "Bilinear resampling" if grid.resampled else "Provider grid values",
            "dem_notices": json.dumps(grid.notices), "vertical_datum": grid.source.vertical_datum,
            "dem_products": json.dumps(grid.source.products), "elevation_unit": grid.source.elevation_unit,
            "elevation_min_m": min(min(row) for row in grid.elevations),
            "elevation_max_m": max(max(row) for row in grid.elevations),
            "dem_attribution": "https://github.com/tilezen/joerd/blob/master/docs/attribution.md" if grid.provider == "mapzen_terrarium" else grid.source.description,
            "dem_accessed_utc": datetime.now(timezone.utc).isoformat()}


def create_site(context, area, grid, asset=None, pack=True, name=""):
    mesh, site, obj, material, image = None, None, None, None, None
    try:
        mesh = new_mesh(grid, area)
        if asset is not None:
            material, image = prepare_imagery(asset, pack)
            set_uv(mesh, area, asset)
            mesh.materials.append(material)
        site = bpy.data.collections.new(name.strip() or f"BlendLocation Site ({area.latitude:.5f}, {area.longitude:.5f})")
        site["blendlocation_schema"] = SCHEMA
        site_identity(site)
        values = {"origin_latitude_deg": area.latitude, "origin_longitude_deg": area.longitude,
                  "horizontal_crs": "EPSG:4326 (WGS84)", "source_crs": "EPSG:3857 (Terrarium tile grid)",
                  "local_coordinates": "WGS84 local linear metric approximation; X east, Y north, Z source meters",
                  "origin_elevation_m": 0.0, "vertical_datum": "Source DEM datum varies; no vertical datum conversion",
                  "width_m": area.width_m, "height_m": area.height_m, "geographic_bounds": list(area.bounds),
                  "scale_error_estimate": area.scale_error, "terrain_revision": 1, "imagery_revision": 1 if asset else 0,
                  "imagery_visible": True, "references_visible": True, **dem_metadata(grid, area)}
        for key, value in values.items():
            site[key] = value
        if asset:
            site["imagery_asset"] = imagery_metadata(asset)
        terrain_collection = role_collection(site, "TERRAIN", "Terrain")
        reference_collection = role_collection(site, "REFERENCES", "Geographic references")
        role_collection(site, "BOUNDARIES", "Site boundaries")
        role_collection(site, "DEVELOPMENT", "Development")
        obj = bpy.data.objects.new("DEM Terrain", mesh)
        tagged_object(obj, site, "TERRAIN")
        obj["elevations_m"] = "Source meters; " + ("bilinearly resampled mesh" if grid.resampled else "provider grid values")
        obj["terrain_revision"] = 1
        terrain_collection.objects.link(obj)
        origin = bpy.data.objects.new("Geographic origin · X east / Y north", None)
        origin.empty_display_type = "ARROWS"
        origin.empty_display_size = min(area.width_m, area.height_m) / 10
        tagged_object(origin, site, "ORIGIN")
        origin["latitude_deg"], origin["longitude_deg"] = area.latitude, area.longitude
        reference_collection.objects.link(origin)
        context.scene.collection.children.link(site)
        context.scene.blendlocation.active_site = site
        for selected in context.selected_objects:
            selected.select_set(False)
        obj.select_set(True)
        context.view_layer.objects.active = obj
        return site
    except Exception:
        if site is not None:
            for owned in list(site.all_objects):
                if owned != obj:
                    bpy.data.objects.remove(owned, do_unlink=True)
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        if site is not None:
            children = list(site.children)
            bpy.data.collections.remove(site)
            for child in children:
                if child.users == 0:
                    bpy.data.collections.remove(child)
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)
        discard_imagery(material, image)
        raise


def replace_imagery(site, asset, pack=True):
    obj = terrain_for_site(site)
    if obj.mode != "OBJECT":
        raise ValueError("Leave Edit Mode before updating site data")
    area = area_for_site(site)
    material, image = prepare_imagery(asset, pack)
    original_mesh, replacement = obj.data, None
    try:
        replacement = original_mesh.copy()
        set_uv(replacement, area, asset)
        slots = [index for index, candidate in enumerate(replacement.materials) if candidate and candidate.get("blendlocation_imagery")]
        if slots:
            replacement.materials[slots[0]] = material
        else:
            replacement.materials.append(material)
            if len(replacement.materials) == 1:
                for polygon in replacement.polygons:
                    polygon.material_index = 0
        serialized = imagery_metadata(asset)
        obj.data = replacement
        upgrade_site(site, obj)
        site["imagery_asset"] = serialized
        site["imagery_revision"] = site.get("imagery_revision", 0) + 1
        site["imagery_visible"] = True
    except Exception:
        obj.data = original_mesh
        if replacement is not None and replacement.users == 0:
            bpy.data.meshes.remove(replacement)
        discard_imagery(material, image)
        raise
    if original_mesh.users == 0:
        bpy.data.meshes.remove(original_mesh)


def replace_terrain(site, grid):
    obj = terrain_for_site(site)
    if obj.mode != "OBJECT":
        raise ValueError("Leave Edit Mode before updating site data")
    area = area_for_site(site)
    replacement = new_mesh(grid, area)
    original = obj.data
    try:
        for material in original.materials:
            replacement.materials.append(material)
        if site.get("imagery_asset"):
            set_uv(replacement, area, stored_asset(site))
        values = dem_metadata(grid, area)
        obj.data = replacement
        upgrade_site(site, obj)
        for key, value in values.items():
            site[key] = value
        site["terrain_revision"] = site.get("terrain_revision", 0) + 1
        obj["terrain_revision"] = site["terrain_revision"]
        obj["elevations_m"] = "Source meters; " + ("bilinearly resampled mesh" if grid.resampled else "provider grid values")
        obj.update_tag()
    except Exception:
        obj.data = original
        if replacement.users == 0:
            bpy.data.meshes.remove(replacement)
        raise
    if original.users == 0:
        bpy.data.meshes.remove(original)
