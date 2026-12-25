"""Transactional Blender site data, ordinary meshes, UVs and materials."""
from array import array
from contextlib import ExitStack
from datetime import datetime, timezone
from fractions import Fraction
from hashlib import blake2b
import json
from time import perf_counter
import uuid

import bpy

from .geo import Area
from .imagery import require_asset
from .terrain import MAX_SINGLE_MESH_VERTICES, mesh_data
from .terrain_buffers import seam_indices, topology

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
    """Legacy single-object accessor. Use terrain_objects for site-wide work."""
    if site is None:
        return None
    candidates = terrain_objects(site)
    if len(candidates) != 1:
        raise ValueError("Site must contain exactly one tagged terrain mesh")
    return candidates[0]


def terrain_objects(site):
    """Active editable surfaces in deterministic north-to-south, west-to-east order."""
    identity = site.get("blendlocation_id")
    candidates = (obj for obj in site.all_objects if obj.type == "MESH" and
                  ((obj.get("blendlocation_role") == "TERRAIN" and
                    obj.get("blendlocation_id") in (identity, None)) or
                   (not obj.get("blendlocation_role") and obj.get("blendlocation_site") == site.name)))
    return tuple(sorted(candidates, key=lambda obj: (obj.get("terrain_chunk", [0, 0])[1],
                                                      obj.get("terrain_chunk", [0, 0])[0], obj.name)))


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
        raise ValueError("Terrain exceeds the single-mesh compatibility limit; use the streamed import")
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
    vertices = array("f", [0]) * (3 * len(mesh.vertices))
    indices = array("i", [0]) * len(mesh.loops)
    mesh.vertices.foreach_get("co", vertices)
    mesh.loops.foreach_get("vertex_index", indices)
    east, north = vertices[0::3], vertices[1::3]
    u = {coordinate: asset.uv(area, coordinate, 0)[0] for coordinate in set(east)}
    v = {coordinate: asset.uv(area, 0, coordinate)[1] for coordinate in set(north)}
    values = array("f")
    for index in indices:
        values.extend((u[east[index]], v[north[index]]))
    return values


def set_uv(mesh, area, asset):
    values = uv_coordinates(mesh, area, asset)
    layer = mesh.uv_layers.get(UV_NAME) or mesh.uv_layers.new(name=UV_NAME, do_init=False)
    layer.uv.foreach_set("vector", values)
    mesh.uv_layers.active = layer


def prepare_imagery(asset, pack=True):
    if pack:
        require_asset(asset, "pack")
    image, material = None, None
    try:
        image = bpy.data.images.load(str(asset.path), check_existing=False)
        dates = sorted({c["acquisition"] for c in asset.metadata.get("contributions", []) if c["pixels"]})
        image.name = "BlendLocation aerial" + (" · " + ", ".join(dates) if dates else "")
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


def _source_metadata(provider, zoom, source, resampled, notices, requested, columns, rows, spacing, low, high):
    return {"dem_provider": provider, "dem_zoom": zoom if zoom is not None else -1,
            "source_crs": "EPSG:3857 (Terrarium tile grid)" if provider == "mapzen_terrarium" else
                          "EPSG:4326 (synthetic grid)" if source.synthetic else
                          source.horizontal_crs or "Provider WGS84 sampling axes",
            "dem_dataset": "https://registry.opendata.aws/terrain-tiles/" if provider == "mapzen_terrarium" else source.description,
            "dem_columns": columns, "dem_rows": rows, "requested_sampling_m": requested if requested is not None else -1.0,
            "mesh_spacing_xy_m": list(spacing),
            "native_source_resolution_m": source.native_resolution_m if source.native_resolution_m is not None else -1.0,
            "source_tile_spacing_m": source.tile_spacing_m if source.tile_spacing_m is not None else -1.0,
            "delivered_raster_spacing_m": source.raster_spacing_m if source.raster_spacing_m is not None else -1.0,
            "dem_upstream_detail": source.upstream_detail,
            "elevation_resampled": resampled, "elevation_synthetic": source.synthetic,
            "elevation_sampling_method": "Bilinear resampling" if resampled else "Provider grid values",
            "dem_notices": json.dumps(notices), "vertical_datum": source.vertical_datum,
            "dem_products": json.dumps(source.products), "elevation_unit": source.elevation_unit,
            "elevation_min_m": low, "elevation_max_m": high,
            "dem_attribution": "https://github.com/tilezen/joerd/blob/master/docs/attribution.md" if provider == "mapzen_terrarium" else source.description,
            "dem_accessed_utc": datetime.now(timezone.utc).isoformat()}


def dem_metadata(grid, area):
    west, south = area.geo_to_local(grid.latitudes[-1], grid.longitudes[0])
    east, north = area.geo_to_local(grid.latitudes[0], grid.longitudes[-1])
    columns, rows = len(grid.longitudes), len(grid.latitudes)
    return _source_metadata(grid.provider, grid.zoom, grid.source, grid.resampled, grid.notices,
                            grid.requested_spacing_m, columns, rows, ((east-west)/(columns-1), (north-south)/(rows-1)),
                            min(min(row) for row in grid.elevations), max(max(row) for row in grid.elevations))


def _site_values(area, asset):
    values = {"blendlocation_schema": SCHEMA, "origin_latitude_deg": area.latitude,
              "origin_longitude_deg": area.longitude, "horizontal_crs": "EPSG:4326 (WGS84)",
              "local_coordinates": "WGS84 local linear metric approximation; X east, Y north, Z source meters",
              "origin_elevation_m": 0.0, "width_m": area.width_m, "height_m": area.height_m,
              "geographic_bounds": list(area.bounds), "scale_error_estimate": area.scale_error}
    if asset is not None:
        values.update(imagery_asset=imagery_metadata(asset), imagery_visible=True)
    return values


def _make_origin(site, area):
    reference = role_collection(site, "REFERENCES", "Geographic references")
    role_collection(site, "BOUNDARIES", "Site boundaries")
    role_collection(site, "DEVELOPMENT", "Development")
    origin = bpy.data.objects.new("Geographic origin · X east / Y north", None)
    origin.empty_display_type = "ARROWS"
    origin.empty_display_size = min(area.width_m, area.height_m) / 10
    tagged_object(origin, site, "ORIGIN")
    origin["latitude_deg"], origin["longitude_deg"] = area.latitude, area.longitude
    reference.objects.link(origin)


def _set_properties(owner, values, journal=None):
    for key, value in values.items():
        if journal is not None:
            if key in owner:
                previous = owner[key]
                if hasattr(previous, "to_list"):
                    previous = previous.to_list()
                owner[key] = value
                journal.callback(owner.__setitem__, key, previous)
            else:
                owner[key] = value
                journal.callback(owner.__delitem__, key)
        else:
            owner[key] = value


def _select_terrain(context, objects):
    for selected in context.selected_objects:
        selected.select_set(False)
    for obj in objects:
        obj.select_set(True)
    context.view_layer.objects.active = objects[0]


def _restore_selection(context, selected, active):
    for obj in context.selected_objects:
        obj.select_set(False)
    for obj in selected:
        obj.select_set(True)
    context.view_layer.objects.active = active


def _site_name(area, name):
    return name.strip() or f"BlendLocation Site ({area.latitude:.5f}, {area.longitude:.5f})"


def _set_imagery_mesh(mesh, area, asset, material):
    set_uv(mesh, area, asset)
    slots = [index for index, candidate in enumerate(mesh.materials) if candidate and candidate.get("blendlocation_imagery")]
    if slots:
        mesh.materials[slots[0]] = material
    else:
        mesh.materials.append(material)
        if len(mesh.materials) == 1:
            mesh.polygons.foreach_set("material_index", array("i", [0]) * len(mesh.polygons))


def _mesh_signature(mesh, *, legacy=False):
    digest = blake2b(digest_size=16)
    if legacy:
        fields = [
            (mesh.vertices, "co", "f", 3), (mesh.edges, "vertices", "i", 2),
            (mesh.loops, "vertex_index", "i", 1), (mesh.polygons, "loop_start", "i", 1),
            (mesh.polygons, "use_smooth", "b", 1), (mesh.polygons, "material_index", "i", 1),
        ]
        if mesh.has_custom_normals:
            fields.append((mesh.corner_normals, "vector", "f", 3))
        sharp = mesh.attributes.get("sharp_edge")
        if sharp:
            fields.append((sharp.data, "value", "b", 1))
    else:
        # These attributes expose contiguous native buffers. Reading through
        # MeshLoop and MeshEdge properties boxes indices one element at a time.
        fields = [(mesh.polygons, "loop_start", "i", 1)]
        for name, prop, code, width in (
            ("position", "vector", "f", 3), (".edge_verts", "value", "i", 2),
            (".corner_vert", "value", "i", 1), (".corner_edge", "value", "i", 1),
            ("material_index", "value", "i", 1), ("sharp_face", "value", "?", 1),
            ("custom_normal", "value", "h", 2), ("sharp_edge", "value", "?", 1),
        ):
            attribute = mesh.attributes.get(name)
            digest.update(bytes((attribute is not None,)))
            if attribute is not None:
                fields.append((attribute.data, prop, code, width))
    for seq, name, code, width in fields:
        count = len(seq) * width
        values = memoryview(bytearray(count)).cast("?") if code == "?" else array(code, [0]) * count
        seq.foreach_get(name, values)
        digest.update(memoryview(values))
    return ("" if legacy else "v2:") + digest.hexdigest()


def _has_mesh_edits(obj):
    mesh = obj.data
    source = mesh.get("blendlocation_source_signature")
    return (not source or obj.vertex_groups or mesh.shape_keys or
            any(key != "blendlocation_source_signature" for key in mesh.keys()) or
            any(layer.name != UV_NAME for layer in mesh.uv_layers) or
            any(not attr.is_internal and attr.name not in {"position", "material_index", UV_NAME,
                                                           "custom_normal", "sharp_face", "sharp_edge"}
                for attr in mesh.attributes) or _mesh_signature(mesh, legacy=not source.startswith("v2:")) != source)


def _stage_time(metrics, name, started):
    elapsed = perf_counter() - started
    metrics[name] = metrics.get(name, 0) + elapsed
    peak = "max_" + name
    metrics[peak] = max(metrics.get(peak, 0), elapsed)


def _bulk_mesh(plan, chunk, buffers, metrics):
    started = perf_counter()
    mesh = bpy.data.meshes.new("BlendLocation terrain")
    try:
        loops, starts, smooth, edges, corner_edges = topology(chunk.cells_x, chunk.cells_y)
        mesh.vertices.add(len(buffers.coordinates) // 3)
        mesh.edges.add(len(edges) // 2)
        mesh.loops.add(len(loops))
        mesh.polygons.add(len(starts))
        mesh.attributes["position"].data.foreach_set("vector", buffers.coordinates)
        mesh.attributes[".edge_verts"].data.foreach_set("value", edges)
        mesh.attributes[".corner_vert"].data.foreach_set("value", loops)
        mesh.attributes[".corner_edge"].data.foreach_set("value", corner_edges)
        mesh.polygons.foreach_set("loop_start", starts)
        mesh.polygons.foreach_set("use_smooth", smooth)
        mesh.update()
        _stage_time(metrics, "mesh_creation", started)
        started = perf_counter()
        if buffers.uv:
            mesh.uv_layers.new(name=UV_NAME, do_init=False).uv.foreach_set("vector", buffers.uv)
        _stage_time(metrics, "uv_commit", started)
        started = perf_counter()
        if buffers.normals:
            normals = [(0.0, 0.0, 0.0)] * len(mesh.vertices)
            for offset, (_, _, index) in enumerate(seam_indices(plan, chunk)):
                normals[index] = tuple(buffers.normals[offset*3:offset*3+3])
            mesh.normals_split_custom_set_from_vertices(normals)
        _stage_time(metrics, "normal_commit", started)
        return mesh
    except BaseException:
        bpy.data.meshes.remove(mesh)
        raise


def _chunk_footprint(chunk, columns, rows):
    x, y, width, height = chunk
    return (Fraction(x, columns), Fraction(y, rows),
            Fraction(x + width, columns), Fraction(y + height, rows))

def create_site(context, area, grid, asset=None, pack=True, name=""):
    mesh, site, obj, material, image = None, None, None, None, None
    try:
        mesh = new_mesh(grid, area)
        if asset is not None:
            material, image = prepare_imagery(asset, pack)
            set_uv(mesh, area, asset)
            mesh.materials.append(material)
        mesh["blendlocation_source_signature"] = _mesh_signature(mesh)
        site = bpy.data.collections.new(_site_name(area, name))
        site_identity(site)
        _set_properties(site, {**_site_values(area, asset), "imagery_visible": True, "references_visible": True,
                               "terrain_revision": 1, "imagery_revision": int(asset is not None), **dem_metadata(grid, area)})
        terrain_collection = role_collection(site, "TERRAIN", "Terrain")
        obj = bpy.data.objects.new("DEM Terrain", mesh)
        tagged_object(obj, site, "TERRAIN")
        obj["elevations_m"] = "Source meters; " + ("bilinearly resampled mesh" if grid.resampled else "provider grid values")
        obj["terrain_revision"] = 1
        terrain_collection.objects.link(obj)
        _make_origin(site, area)
        context.scene.collection.children.link(site)
        context.scene.blendlocation.active_site = site
        _select_terrain(context, [obj])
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
    """Synchronous scripting wrapper around the same staged imagery update."""
    transaction = SiteTransaction(area_for_site(site), "IMAGERY", site, asset=asset, pack=pack)
    try:
        while transaction.step(None):
            pass
    finally:
        transaction.close()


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
        replacement["blendlocation_source_signature"] = _mesh_signature(replacement)
        values = {**_site_values(area, None), **dem_metadata(grid, area),
                  "terrain_revision": site.get("terrain_revision", 1) + 1,
                  "blendlocation_id": site.get("blendlocation_id") or str(uuid.uuid4()),
                  "terrain_chunk_count": 1, "terrain_stored_vertices": len(replacement.vertices)}
        with ExitStack() as journal:
            if _has_mesh_edits(obj):
                archive = _new_archive(site.get("terrain_revision", 1))
                journal.callback(bpy.data.collections.remove, archive)
                copy = obj.copy()
                journal.callback(bpy.data.objects.remove, copy, do_unlink=True)
                copy["blendlocation_role"] = "TERRAIN_ARCHIVE"
                archive.objects.link(copy)
                site.children.link(archive)
            _set_properties(site, values, journal)
            journal.callback(setattr, obj, "data", original)
            obj.data = replacement
            _set_properties(obj, {"terrain_revision": site["terrain_revision"], "blendlocation_role": "TERRAIN",
                                  "blendlocation_id": site["blendlocation_id"], "blendlocation_site": site.name,
                                  "terrain_chunk": [0, 0, len(grid.longitudes)-1, len(grid.latitudes)-1],
                                  "elevations_m": "Source meters; " + ("bilinearly resampled mesh" if grid.resampled
                                                                       else "provider grid values")}, journal)
            obj.update_tag()
            journal.pop_all()
    except Exception:
        obj.data = original
        if replacement.users == 0:
            bpy.data.meshes.remove(replacement)
        raise
    if original.users == 0:
        bpy.data.meshes.remove(original)


def _new_archive(revision):
    collection = bpy.data.collections.new(f"Previous terrain · revision {revision}")
    collection["blendlocation_role"] = "TERRAIN_ARCHIVE"
    collection.hide_viewport = collection.hide_render = True
    return collection


class SiteTransaction:
    """Stage one mesh per step, then publish links, mesh pointers and metadata."""
    def __init__(self, area, mode, target=None, spool=None, asset=None, pack=True, name=""):
        self.area, self.mode, self.site = area, mode, target
        self.spool, self.asset, self.pack, self.name = spool, asset, pack, name
        self.originals = terrain_objects(target) if target is not None else ()
        if target is not None and not self.originals:
            raise ValueError("Site has no tagged terrain mesh")
        if any(obj.mode != "OBJECT" for obj in self.originals):
            raise ValueError("Leave Edit Mode before updating site data")
        self.snapshot = {obj: obj.data for obj in self.originals}
        self.swaps = {}
        self.same_mapping = False
        if mode == "IMAGERY" and asset and asset.metadata.get("datasets") and target.get("imagery_asset"):
            prior = stored_asset(target)
            self.same_mapping = prior.crs == asset.crs and prior.bounds == asset.bounds
        self.revisions = self._revisions()
        self.chunks = list(spool.plan.chunks()) if spool is not None else [None] * len(self.originals)
        self.matches = self._match() if spool is not None else dict(enumerate(self.originals))
        self.retiled = [obj for obj in self.originals if obj not in self.matches.values()]
        self.index = -1
        self.metrics = spool.metrics if spool is not None else {}
        self.meshes, self.new_objects, self.archived = [], [], []
        self.collection = self.archive = self.material = self.image = None
        self.finished = self.closed = False
        self.watching = self.changed = False

    def _revisions(self):
        return (self.site.get("terrain_revision", 1), self.site.get("imagery_revision", 0)) if self.site else (0, 0)

    @property
    def steps(self):
        return len(self.chunks) + 2

    @property
    def completed(self):
        return self.steps if self.finished else self.index + 1

    def _match(self):
        if not self.originals:
            return {}
        if len(self.originals) == len(self.chunks) == 1:
            return {0: self.originals[0]}
        old_x, old_y = self.site.get("dem_columns", 0) - 1, self.site.get("dem_rows", 0) - 1
        originals = {
            _chunk_footprint(obj["terrain_chunk"], old_x, old_y): obj for obj in self.originals
            if "terrain_chunk" in obj and old_x > 0 and old_y > 0
        }
        plan = self.spool.plan
        return {index: originals[bounds] for index, chunk in enumerate(self.chunks)
                if (bounds := _chunk_footprint((chunk.column, chunk.row, chunk.cells_x, chunk.cells_y),
                                              plan.cells_x, plan.cells_y)) in originals}

    def _validate_snapshot(self, context):
        if self.mode == "IMPORT":
            return
        if context is not None and self.site not in all_sites(context.scene):
            raise ValueError("Target site changed during import")
        if (self.changed or self.revisions != self._revisions() or self.originals != terrain_objects(self.site) or
                any(obj.mode != "OBJECT" or obj.data != mesh for obj, mesh in self.snapshot.items())):
            raise ValueError("Site changed during preparation. Retry the update in Object Mode")

    def _watch(self, _scene, depsgraph):
        for update in depsgraph.updates:
            if update.is_updated_geometry:
                original = update.id.original
                if original in self.snapshot or original in self.snapshot.values():
                    self.changed = True
                    break

    def _initialize(self):
        started = perf_counter()
        if self.asset is not None:
            image_started = perf_counter()
            self.material, self.image = prepare_imagery(self.asset, self.pack)
            _stage_time(self.metrics, "image_prepare", image_started)
        if self.mode == "IMPORT":
            self.site = bpy.data.collections.new(_site_name(self.area, self.name))
            site_identity(self.site)
            _set_properties(self.site, _site_values(self.area, self.asset))
            self.collection = role_collection(self.site, "TERRAIN", "Terrain")
            _make_origin(self.site, self.area)
        elif self.mode == "TERRAIN" and len(self.matches) != len(self.chunks):
            self.collection = next((child for child in self.site.children
                                    if child.get("blendlocation_role") == "TERRAIN"), None)
            if self.collection is None:
                # Link the new collection on publication.
                self.collection = bpy.data.collections.new("Terrain")
                self.collection["blendlocation_role"] = "TERRAIN"
        _stage_time(self.metrics, "initialize", started)

    def _archive_collection(self):
        if self.archive is None:
            self.archive = _new_archive(self.revisions[0])
        return self.archive

    def _stage_mesh(self, index):
        original = self.matches.get(index)
        if self.mode == "IMAGERY":
            source = self.snapshot[original]
            # Only replace a generated material on a private, already mapped
            # mesh. Journal the slot at publication so cancellation needs no UV edits.
            if self.same_mapping and source.users == 1 and source.uv_layers.get(UV_NAME):
                for slot, material in enumerate(source.materials):
                    if material and material.get("blendlocation_imagery"):
                        self.swaps[index] = (slot, material)
                        self.meshes.append(None)
                        return
            mesh = source.copy()
            self.meshes.append(mesh)
            _set_imagery_mesh(mesh, self.area, self.asset, self.material)
            return
        chunk = self.chunks[index]
        started = perf_counter()
        buffers = self.spool.read(index, chunk)
        _stage_time(self.metrics, "spool_read", started)
        mesh = _bulk_mesh(self.spool.plan, chunk, buffers, self.metrics)
        self.meshes.append(mesh)
        if original is not None:
            started = perf_counter()
            edited = _has_mesh_edits(original)
            _stage_time(self.metrics, "edit_check", started)
            if edited:
                archived = original.copy()
                self.archived.append(archived)
                archived["blendlocation_role"] = "TERRAIN_ARCHIVE"
                self._archive_collection().objects.link(archived)
            for material in original.data.materials:
                mesh.materials.append(material)
        elif self.material is not None:
            mesh.materials.append(self.material)
        elif self.mode == "TERRAIN" and self.site.get("imagery_asset"):
            # Retile standard site imagery. Per-object materials remain on the archived surfaces.
            material = next((material for obj in self.originals for material in obj.data.materials
                             if material and material.get("blendlocation_imagery")), None)
            if material is not None:
                mesh.materials.append(material)
        if original is None:
            started = perf_counter()
            name = "DEM Terrain" if len(self.chunks) == 1 else f"Terrain {index + 1:03d}"
            obj = bpy.data.objects.new(name, mesh)
            self.new_objects.append(obj)
            if self.mode == "IMPORT":
                self.collection.objects.link(obj)
            _stage_time(self.metrics, "object_link", started)
        started = perf_counter()
        mesh["blendlocation_source_signature"] = _mesh_signature(mesh)
        _stage_time(self.metrics, "source_signature", started)

    def _publish(self, context):
        if context is not None and context.mode != "OBJECT":
            raise ValueError("Leave Edit Mode before publishing site data")
        self._validate_snapshot(context)
        started = perf_counter()
        site = self.site
        metadata = _site_values(self.area, self.asset)
        metadata["blendlocation_id"] = site.get("blendlocation_id") or str(uuid.uuid4())
        if self.mode == "IMPORT":
            metadata.update(imagery_revision=int(self.asset is not None), references_visible=True, imagery_visible=True)
        if self.mode == "IMAGERY":
            metadata["imagery_revision"] = self.revisions[1] + 1
            metadata["terrain_revision"] = self.revisions[0]
        else:
            plan = self.spool.plan
            metadata.update(_source_metadata(*self.spool.info, plan.requested_spacing_m, plan.columns, plan.rows,
                                             plan.spacing, self.spool.minimum, self.spool.maximum),
                            terrain_revision=self.revisions[0] + 1,
                            terrain_chunk_count=len(self.chunks), terrain_stored_vertices=plan.stored_vertices)
        with ExitStack() as journal:
            _set_properties(site, metadata, journal)
            if self.retiled:
                self._archive_collection()
            if self.archive is not None:
                site.children.link(self.archive)
                journal.callback(site.children.unlink, self.archive)
            if self.collection is not None and self.collection.name not in site.children:
                self.collection["blendlocation_id"] = metadata["blendlocation_id"]
                site.children.link(self.collection)
                journal.callback(site.children.unlink, self.collection)
            if self.retiled:
                owned = {site, *site.children_recursive}
                for obj in self.retiled:
                    self.archive.objects.link(obj)
                    journal.callback(self.archive.objects.unlink, obj)
                    for collection in tuple(obj.users_collection):
                        if collection in owned and collection != self.archive:
                            collection.objects.unlink(obj)
                            journal.callback(collection.objects.link, obj)
                    _set_properties(obj, {"blendlocation_role": "TERRAIN_ARCHIVE"}, journal)
            new_objects = iter(self.new_objects)
            for index, mesh in enumerate(self.meshes):
                obj = self.matches.get(index)
                if index in self.swaps:
                    slot, previous = self.swaps[index]
                    materials = obj.data.materials
                    if materials[slot] != previous:
                        raise ValueError("Imagery material changed while preparing the update")
                    journal.callback(materials.__setitem__, slot, previous)
                    materials[slot] = self.material
                elif obj is not None:
                    journal.callback(setattr, obj, "data", obj.data)
                    obj.data = mesh
                else:
                    obj = next(new_objects)
                    if self.mode == "TERRAIN":
                        self.collection.objects.link(obj)
                        journal.callback(self.collection.objects.unlink, obj)
                        visible = site.get("terrain_visible", not self.originals[0].hide_render)
                        obj.hide_render = not visible
                        obj.hide_viewport = not visible
                obj_values = {"blendlocation_id": metadata["blendlocation_id"], "blendlocation_role": "TERRAIN",
                              "blendlocation_site": site.name, "terrain_revision": metadata["terrain_revision"]}
                if self.mode != "IMAGERY":
                    chunk = self.chunks[index]
                    obj_values["terrain_chunk"] = [chunk.column, chunk.row, chunk.cells_x, chunk.cells_y]
                    obj_values["elevations_m"] = "Source meters; bilinearly resampled mesh"
                _set_properties(obj, obj_values, journal)
            if self.mode == "IMPORT":
                context.scene.collection.children.link(site)
                journal.callback(context.scene.collection.children.unlink, site)
                previous_site = context.scene.blendlocation.active_site
                journal.callback(setattr, context.scene.blendlocation, "active_site", previous_site)
                context.scene.blendlocation.active_site = site
                journal.callback(_restore_selection, context, tuple(context.selected_objects),
                                 context.view_layer.objects.active)
                _select_terrain(context, self.new_objects)
            journal.pop_all()
        _stage_time(self.metrics, "publish", started)
        started = perf_counter()
        self.finished = True
        retired = {mesh for mesh in self.snapshot.values() if mesh.users == 0}
        if retired or self.swaps:
            materials = {material for mesh in retired for material in mesh.materials}
            materials.update(previous for slot, previous in self.swaps.values())
            retired_imagery = {material: material.node_tree.nodes["BlendLocation imagery"].image
                               for material in materials
                               if material and material.get("blendlocation_imagery") and material.node_tree
                               and "BlendLocation imagery" in material.node_tree.nodes}
            if retired:
                bpy.data.batch_remove(ids=retired)
            for material, image in retired_imagery.items():
                discard_imagery(material, image)
        _stage_time(self.metrics, "retire", started)

    def step(self, context):
        """Return true while preparation remains. Publication runs as its own step."""
        started = perf_counter()
        try:
            if self.index == -1:
                self._validate_snapshot(context)
                if self.originals and context is not None:
                    context.view_layer.update()
                    bpy.app.handlers.depsgraph_update_post.append(self._watch)
                    self.watching = True
                self._initialize()
            elif self.index < len(self.chunks):
                self._stage_mesh(self.index)
            else:
                self._publish(context)
                return False
            self.index += 1
            return True
        finally:
            elapsed = perf_counter() - started
            self.metrics["max_step"] = max(self.metrics.get("max_step", 0), elapsed)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.watching:
                bpy.app.handlers.depsgraph_update_post.remove(self._watch)
                self.watching = False
            if self.finished:
                return
            ids = set(self.new_objects + self.archived + self.meshes) - {None}
            if self.mode == "IMPORT" and self.site is not None:
                ids.update(self.site.all_objects)
                ids.update(self.site.children_recursive)
                ids.add(self.site)
            elif self.collection is not None and self.collection.users == 0:
                ids.add(self.collection)
            if self.archive is not None:
                ids.add(self.archive)
            if ids:
                bpy.data.batch_remove(ids=ids)
            discard_imagery(self.material, self.image)
        finally:
            if self.spool is not None:
                self.spool.close()
