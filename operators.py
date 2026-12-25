"""Integrated acquisition, site management and terrain analysis operators."""
import json
from pathlib import Path
import queue
import threading
from time import monotonic
from urllib.parse import urlencode

import bpy
import bpy.utils.previews
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from .acquisition import acquire, terrain_preflight
from .geo import Area
from .imagery import Cancelled, SITE_PROVIDERS, check_cancel, require_asset
from .imagery_catalog import Selection
from .map_imagery import cache_root
from . import sites
from .site_tools import FEET_PER_METER, distance_measurements, polygon_measurements
from .terrain_access import SiteSurface
from .terrain import (SAMPLING_ITEMS, DEFAULT_SAMPLING_M, DEFAULT_SITE_VERTICES,
                      MAX_SITE_VERTICES, DEFAULT_SITE_MEMORY_MB)
from .providers import provider_from_options

ACTIVE_JOB = None
CATALOG = PREVIEWS = PREVIEW_KEY = None
PREVIEW_STATUS = ""


def imagery_area(context):
    from . import picker
    if picker.ACTIVE_PICKER is not None:
        return picker.ACTIVE_PICKER._area()
    settings = context.scene.blendlocation
    site = sites.active_site(context)
    if site and settings.imagery_target == "SITE":
        return sites.area_for_site(site)
    return settings_area(settings)


def current_catalog(settings, area):
    if CATALOG and CATALOG.provider == settings.imagery_provider and CATALOG.bounds == area.bounds:
        return CATALOG


def selection(settings):
    if settings.imagery_provider in {"USGS", "OHIO"} and settings.acquisition_mode != "CURRENT":
        return Selection(settings.acquisition_mode, settings.acquisition_year, settings.acquisition_date,
                         settings.acquisition_from, settings.acquisition_to)


def _available(settings, context, text, years):
    try:
        catalog = current_catalog(settings, imagery_area(context))
        if catalog:
            values = catalog.years if years else catalog.days
            return values if text in values else [d for d in values if text in d]
    except (AttributeError, ValueError):
        pass
    return []


def _clear_imagery():
    global PREVIEWS, CATALOG, PREVIEW_KEY
    if PREVIEWS is not None:
        bpy.utils.previews.remove(PREVIEWS)
    PREVIEWS = CATALOG = PREVIEW_KEY = None


def site_poll(self, collection):
    return bool(collection.get("blendlocation_schema"))


class BlendLocationSettings(bpy.types.PropertyGroup):
    latitude: FloatProperty(name="Latitude", default=40.7128, min=-85.0511, max=85.0511, precision=6)
    longitude: FloatProperty(name="Longitude", default=-74.0060, min=-180, max=180, precision=6)
    width: FloatProperty(name="Width", default=1.0, min=0.05, max=100000)
    height: FloatProperty(name="Height", default=1.0, min=0.05, max=100000)
    unit: EnumProperty(name="Units", items=[("KM", "Kilometers", ""), ("M", "Meters", "")], default="KM")
    provider: EnumProperty(name="Elevation", items=[
        ("MAPZEN", "Mapzen Terrain Tiles", "Public Terrarium tiles from AWS"),
        ("FIXTURE", "Offline fixture", "Synthetic terrain for offline validation"),
        ("USGS", "USGS 3DEP", "Native DEM GeoTIFFs discovered through TNM Access"),
        ("LOCAL_DEM", "Local DEM GeoTIFF", "Import downloaded DEMs with their actual CRS and metadata")], default="MAPZEN")
    usgs_dataset: EnumProperty(name="USGS product", items=[
        ("PROJECT", "Project-based 1 meter", "Native project DEMs; coverage varies"),
        ("S1M", "Seamless 1 meter (S1M)", "Limited availability; coverage is still growing"),
        ("10M", "1/3 arc-second (~10 m)", "Explicit lower-resolution choice; 1 m output remains resampled")], default="PROJECT")
    local_dem: StringProperty(name="DEM GeoTIFF(s)", description="Absolute paths; separate adjacent files with |")
    dem_vertical_datum: StringProperty(name="Documented vertical datum", description="Required only if missing in the local raster metadata")
    dem_elevation_unit: EnumProperty(name="Documented elevation units", items=[
        ("AUTO", "Read metadata", "Reject missing units"), ("meters", "Meters", ""),
        ("feet", "International feet", ""), ("US survey feet", "US survey feet", "")], default="AUTO")
    dem_coverage_status: StringProperty(default="Elevation coverage not checked")
    dem_coverage_key: StringProperty()
    # Keep the original numeric enum identifiers/order for saved .blend RNA
    # values; Blender persists static enums as integers. New values append.
    sampling_m: EnumProperty(name="Requested sampling", items=[
        (*item, {"10": 0, "25": 1, "90": 2, "1": 3, "2": 4, "5": 5}[item[0]])
        for item in SAMPLING_ITEMS], default=str(DEFAULT_SAMPLING_M))
    max_terrain_vertices: IntProperty(name="Terrain vertex budget", default=DEFAULT_SITE_VERTICES,
        min=4, max=MAX_SITE_VERTICES, description="Includes duplicate vertices at shared chunk edges")
    terrain_memory_mb: IntProperty(name="Terrain memory budget (MB)", default=DEFAULT_SITE_MEMORY_MB, min=64, max=16384,
        description="Planning estimate; excludes existing scene, undo and imagery")
    terrain_chunk_cells: EnumProperty(name="Chunk size", items=[(str(size), f"{size} × {size} cells", "")
        for size in (128, 256, 512)], default="256")
    max_dem_tiles: IntProperty(name="DEM tile budget", default=64, min=1, max=256)
    imagery_provider: EnumProperty(name="Site imagery", items=[
        ("NONE", "DEM only", "Terrain without imagery, anywhere DEM is available", 0),
        ("USGS", "USGS NAIP Plus", "Optional online imagery; coverage and availability vary", 1),
        ("OHIO", "Ohio OSIP", "Public State of Ohio orthophotography", 2),
        ("LOCAL", "Local georeferenced PNG", "North-up PNG and world file", 3),
        ("FIXTURE", "Offline quadrants", "Synthetic alignment test", 4)], default="NONE")
    imagery_target: EnumProperty(name="Footprint", items=[
        ("SITE", "Active Site", "Stored site bounds for replacement"),
        ("LOCATION", "Location", "Current location for a new site")])
    acquisition_mode: EnumProperty(name="Acquisition", items=[
        ("CURRENT", "Service mosaic", "Provider default composite. Dates may vary"),
        ("LATEST", "Latest available", "Newest indexed acquisitions first within this footprint"),
        ("YEAR", "Year", "Use only imagery acquired in the chosen year"),
        ("DATE", "Exact date", "Only single-day acquisitions with an authoritative day"),
        ("RANGE", "Date range", "Use only acquisitions fully within these inclusive dates")])
    acquisition_year: StringProperty(name="Acquisition year", maxlen=4,
        search=lambda self, context, text: _available(self, context, text, True), search_options=set())
    acquisition_date: StringProperty(name="Acquisition date", maxlen=10,
        search=lambda self, context, text: _available(self, context, text, False), search_options=set())
    acquisition_from: StringProperty(name="From", maxlen=10, description="Inclusive YYYY, YYYY-MM or YYYY-MM-DD")
    acquisition_to: StringProperty(name="Through", maxlen=10, description="Inclusive YYYY, YYYY-MM or YYYY-MM-DD")
    imagery_advanced: BoolProperty(name="Advanced imagery settings")
    imagery_quality: EnumProperty(name="Texture quality", items=[
        ("DRAFT", "Draft · 4 m/px", ""), ("STANDARD", "Standard · 2 m/px", ""),
        ("HIGH", "High · 1 m/px", ""), ("VERY_HIGH", "Very high · 0.5 m/px", "Source and resource limits apply")], default="STANDARD")
    max_megapixels: IntProperty(name="Texture limit (MP)", default=16, min=1, max=32)
    max_requests: IntProperty(name="Imagery tile limit", default=64, min=1, max=64)
    pack_imagery: BoolProperty(name="Pack imagery into .blend", default=True)
    refresh_imagery: BoolProperty(name="Bypass imagery cache", default=False)
    cache_dir: StringProperty(name="Data cache", subtype="DIR_PATH", default=str(cache_root().parent))
    local_image: StringProperty(name="Georeferenced PNG", subtype="FILE_PATH")
    local_crs: EnumProperty(name="World file CRS", items=[("EPSG:4326", "WGS84 degrees", "EPSG:4326"),
        ("EPSG:3857", "Web Mercator meters", "EPSG:3857")], default="EPSG:4326")
    active_site: PointerProperty(name="Active site", type=bpy.types.Collection, poll=site_poll)
    site_name: StringProperty(name="Site name")
    status: StringProperty(name="Status", default="Ready")
    coverage_status: StringProperty(name="Coverage", default="Coverage not checked")
    progress: FloatProperty(name="Progress", default=0, min=0, max=1, subtype="FACTOR", options={"SKIP_SAVE"})
    boundary_coordinates: StringProperty(name="Boundary points", description="Optional JSON pairs; blank uses site footprint")
    boundary_space: EnumProperty(name="Boundary coordinates", items=[("LOCAL", "Local meters", "X east / Y north"),
        ("GEO", "Latitude / longitude", "WGS84 decimal degrees")], default="LOCAL")
    measurement_units: EnumProperty(name="Display units", items=[("M", "Meters", ""), ("FT", "Feet", "")], default="M")
    point_space: EnumProperty(name="Point coordinates", items=[("LOCAL", "Local meters", ""), ("GEO", "Latitude / longitude", "")], default="LOCAL")
    point_a_x: FloatProperty(name="A east / latitude", precision=6)
    point_a_y: FloatProperty(name="A north / longitude", precision=6)
    point_b_x: FloatProperty(name="B east / latitude", default=100, precision=6)
    point_b_y: FloatProperty(name="B north / longitude", precision=6)
    contour_interval: FloatProperty(name="Contour interval (m)", default=5, min=.1, max=1000)
    reference_offset: FloatProperty(name="Reference lift (m)", default=.2, min=0, max=10)


def settings_area(settings):
    scale = 1000 if settings.unit == "KM" else 1
    area = Area(settings.latitude, settings.longitude, settings.width * scale, settings.height * scale)
    area.validate()
    return area


def options_from_settings(settings):
    if not settings.cache_dir.strip():
        raise ValueError("Choose a cache directory before acquiring geographic data")
    return {"provider": settings.provider, "sampling_m": float(settings.sampling_m),
            "max_terrain_vertices": settings.max_terrain_vertices, "terrain_memory_mb": settings.terrain_memory_mb,
            "chunk_cells": int(settings.terrain_chunk_cells),
            "max_dem_tiles": settings.max_dem_tiles,
            "usgs_dataset": settings.usgs_dataset, "local_dem": "|".join(
                bpy.path.abspath(path.strip()) for path in settings.local_dem.split("|") if path.strip()),
            "dem_vertical_datum": settings.dem_vertical_datum,
            "dem_elevation_unit": "" if settings.dem_elevation_unit == "AUTO" else settings.dem_elevation_unit,
            "selection": selection(settings),
            "imagery_provider": settings.imagery_provider, "imagery_quality": settings.imagery_quality,
            "max_megapixels": settings.max_megapixels, "max_requests": settings.max_requests,
            "refresh_imagery": settings.refresh_imagery, "pack_imagery": settings.pack_imagery,
            "local_image": bpy.path.abspath(settings.local_image), "local_crs": settings.local_crs,
            "cache_dir": bpy.path.abspath(settings.cache_dir), "site_name": settings.site_name}


def dem_coverage_key(area, options):
    return json.dumps([area.bounds, options.get("usgs_dataset", "PROJECT"), options["sampling_m"],
                       options.get("max_terrain_vertices"), options.get("terrain_memory_mb"), options.get("chunk_cells")])


class AcquisitionResults(queue.Queue):
    """Own queued spools until the main thread consumes them or closes the job."""
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.handoff = threading.Lock()
        self.closed = False

    def release(self, result):
        if self.mode in {"IMPORT", "TERRAIN"} and result[0] is not None:
            result[0].close()

    def send(self, kind, payload):
        with self.handoff:
            if not self.closed:
                self.put((kind, payload))
                return
        if kind == "done":
            self.release(payload)

    def close(self):
        with self.handoff:
            self.closed = True
        while not self.empty():
            kind, payload = self.get_nowait()
            if kind == "done":
                self.release(payload)


def _worker(results, area, options, mode, stop):
    try:
        if mode == "DEM_COVERAGE":
            results.send("progress", (.02, "Checking USGS coverage, native metadata and NoData…"))
            result = provider_from_options(options).check_coverage(area, stop)
        elif mode == "DISCOVER":
            provider = SITE_PROVIDERS[options["imagery_provider"]]()
            result = provider.discover(area, stop, lambda i, n: results.send(
                "progress", (i / max(n, 1), f"Checking acquisitions {i}/{n}")))
        elif mode == "COVERAGE":
            provider = SITE_PROVIDERS[options["imagery_provider"]](Path(options["cache_dir"]) / "site_imagery" / options["imagery_provider"].lower())
            query = urlencode({"where": provider.where, "geometry": ",".join(map(str, area.bounds)), "inSR": 4326,
                "geometryType": "esriGeometryEnvelope", "spatialRel": "esriSpatialRelIntersects", "returnCountOnly": "true", "f": "json"})
            try:
                count = provider._json(f"{provider.endpoint}/query?{query}", stop).get("count")
            except (RuntimeError, ValueError) as exc:
                check_cancel(stop)
                raise ValueError(f"Imagery catalog check failed: {exc}. Retry or select a different imagery source.") from exc
            if not isinstance(count, int):
                raise ValueError("Service returned invalid coverage information")
            result = (f"{count} catalog footprint(s) intersect Location; pixel coverage checked on import" if count
                      else "No catalog coverage; choose DEM only or local imagery")
        else:
            result = acquire(area, options, mode, lambda fraction, message: results.send("progress", (fraction, message)),
                             stop, streaming=True)
        results.send("done", result)
    except Exception as exc:
        results.send("cancelled" if isinstance(exc, Cancelled) else "error", str(exc))


class BLENDLOCATION_OT_import_terrain(bpy.types.Operator):
    bl_idname = "blendlocation.import_terrain"
    bl_label = "Create Geographic Site"
    bl_description = "Acquire and prepare a complete site. Escape cancels before publication"
    bl_options = {"REGISTER", "UNDO"}
    mode: EnumProperty(items=[("IMPORT", "Create site", ""), ("TERRAIN", "Update terrain", ""),
                              ("IMAGERY", "Update imagery", ""), ("COVERAGE", "Check coverage", ""),
                              ("DEM_COVERAGE", "Check native DEM availability", ""),
                              ("DISCOVER", "Refresh available imagery", ""),
                              ("PREVIEW", "Preview selected imagery", "")], default="IMPORT")

    @classmethod
    def poll(cls, context):
        return ACTIVE_JOB is None and context.mode == "OBJECT"

    def _prepare(self, context):
        settings = context.scene.blendlocation
        self.target = sites.active_site(context) if self.mode in {"TERRAIN", "IMAGERY", "DEM_COVERAGE"} else None
        if self.mode in {"TERRAIN", "IMAGERY"} and self.target is None:
            raise ValueError("Select an existing BlendLocation site")
        if self.mode in {"DISCOVER", "PREVIEW"}:
            self.area = imagery_area(context)
        else:
            self.area = sites.area_for_site(self.target) if self.target else settings_area(settings)
        self.area.validate()
        if abs(context.scene.unit_settings.scale_length - 1) > 1e-6:
            raise ValueError("BlendLocation uses 1 Blender unit = 1 meter; set Scene Units > Unit Scale to 1")
        if self.target and not sites.terrain_objects(self.target):
            raise ValueError("Site has no tagged terrain mesh")
        self.acquisition_options = options_from_settings(settings)
        if self.mode in {"IMAGERY", "IMPORT", "PREVIEW"} and self.acquisition_options["selection"]:
            self.acquisition_options["selection"].bounds()
            self.acquisition_options["catalog"] = current_catalog(settings, self.area)
        if self.mode in {"IMPORT", "TERRAIN"}:
            terrain_preflight(self.area, self.acquisition_options, streaming=True)
        if self.mode == "TERRAIN" and self.target.get("imagery_asset"):
            self.acquisition_options["terrain_asset"] = sites.stored_asset(self.target)
        if self.mode == "DEM_COVERAGE" and settings.provider != "USGS":
            raise ValueError("Native DEM availability checks apply to USGS 3DEP")
        network = ((self.mode in {"IMPORT", "TERRAIN", "DEM_COVERAGE"} and settings.provider in {"MAPZEN", "USGS"}) or
                   (self.mode in {"IMPORT", "IMAGERY", "COVERAGE", "DISCOVER", "PREVIEW"} and settings.imagery_provider in {"USGS", "OHIO"}))
        if self.mode in {"COVERAGE", "DISCOVER"} and settings.imagery_provider not in {"USGS", "OHIO"}:
            raise ValueError("Coverage checks apply to USGS and Ohio imagery")
        if network and not bpy.app.online_access:
            raise ValueError("Blender online access is disabled; enable it or use offline sources")
        self.stop, self.results, self.scene = threading.Event(), AcquisitionResults(self.mode), context.scene
        self.transaction = None
        settings.progress, settings.status = 0, "Starting acquisition…"

    def _commit(self, context, result):
        global CATALOG, PREVIEWS, PREVIEW_KEY, PREVIEW_STATUS
        if self.mode in {"DISCOVER", "PREVIEW"}:
            settings = self.scene.blendlocation
            options = self.acquisition_options
            if (context.scene != self.scene or imagery_area(context).bounds != self.area.bounds or
                    settings.imagery_provider != options["imagery_provider"] or
                    selection(settings) != options["selection"]):
                raise ValueError("Imagery selection changed. Retry for the current footprint")
            if self.mode == "DISCOVER":
                _clear_imagery()
                CATALOG = result
                summary = f"Datasets {len(result.items)} · acquisition years {len(result.years)}"
                settings.coverage_status = summary
                return summary
            asset = result[1]
            require_asset(asset, "preview")
            if PREVIEWS is None:
                PREVIEWS = bpy.utils.previews.new()
            PREVIEWS.clear()
            PREVIEWS.load("selection", str(asset.path), "IMAGE", force_reload=True)
            PREVIEW_KEY = (self.area.bounds, settings.imagery_provider, selection(settings))
            PREVIEW_STATUS = f"Preview · {asset.metadata.get('coverage_fraction', 1):.2%} valid pixels"
            return PREVIEW_STATUS
        if self.mode == "DEM_COVERAGE":
            settings = self.scene.blendlocation
            settings.dem_coverage_status = result.message
            settings.dem_coverage_key = dem_coverage_key(self.area, self.acquisition_options)
            return result.message
        if self.mode == "COVERAGE":
            self.scene.blendlocation.coverage_status = result
            return result
        spool, asset = result
        try:
            if context.scene != self.scene:
                raise ValueError("Scene changed during import; retry in the intended scene")
            self.transaction = sites.SiteTransaction(self.area, self.mode, self.target, spool, asset,
                                                     self.acquisition_options["pack_imagery"], self.acquisition_options["site_name"])
        except BaseException:
            if spool is not None:
                spool.close()
            raise
        return None

    def execute(self, context):
        try:
            self._prepare(context)
            _worker(self.results, self.area, self.acquisition_options, self.mode, self.stop)
            result = self._consume(context)
            while result == {"RUNNING_MODAL"}:
                result = self._consume(context)
            return result
        except Exception as exc:
            context.scene.blendlocation.status = str(exc)
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        finally:
            try:
                if hasattr(self, "results"):
                    self.results.close()
            finally:
                if getattr(self, "transaction", None) is not None:
                    self.transaction.close()

    def invoke(self, context, event):
        global ACTIVE_JOB
        try:
            self._prepare(context)
        except (ValueError, RuntimeError, OSError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.worker = threading.Thread(target=_worker, args=(self.results, self.area, self.acquisition_options, self.mode, self.stop), daemon=True)
        self.worker.start()
        self.wm = context.window_manager
        self.timer = self.wm.event_timer_add(.05, window=context.window)
        self.last_step = 0
        self.wm.progress_begin(0, 100)
        self.closed = False
        ACTIVE_JOB = self
        self.wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def _consume(self, context):
        settings = self.scene.blendlocation
        if self.transaction is not None:
            try:
                check_cancel(self.stop)
                if context.scene != self.scene:
                    raise ValueError("Scene changed during import; retry in the intended scene")
                job = self.transaction
                if job.step(context):
                    settings.progress = job.completed / job.steps
                    settings.status = f"Blender commit {job.completed}/{job.steps}"
                    return {"RUNNING_MODAL"}
                if self.mode == "IMPORT":
                    settings.imagery_target = "SITE"
                if job.asset:
                    settings.coverage_status = f"Imagery covers {job.asset.metadata.get('coverage_fraction', 1):.1%} of pixels"
                notices = job.spool.info[-1] if job.spool else ()
                archive = " · Previous terrain archived" if job.archive else ""
                settings.status = " · ".join((f"{self.mode.title()} complete · {job.site.name}{archive}", *notices))
                settings.progress = 1
                self.report({"INFO"}, settings.status)
                return {"FINISHED"}
            except Cancelled:
                settings.status = "Operation cancelled; scene preserved"
                return {"CANCELLED"}
            except Exception as exc:
                settings.status = str(exc)
                self.report({"ERROR"}, settings.status)
                return {"CANCELLED"}
        while not self.results.empty():
            kind, payload = self.results.get_nowait()
            if kind == "progress":
                settings.progress, settings.status = payload
                continue
            if kind == "done" and not self.stop.is_set():
                try:
                    status = self._commit(context, payload)
                    if self.transaction is not None:
                        settings.progress, settings.status = 0, "Acquisition complete · starting Blender commit"
                        return {"RUNNING_MODAL"}
                    settings.status = status
                    settings.progress = 1
                    self.report({"INFO"}, settings.status)
                    return {"FINISHED"}
                except Exception as exc:
                    kind, payload = "error", str(exc)
            elif kind == "done":
                self.results.release(payload)
            settings.status = "Operation cancelled; scene preserved" if self.stop.is_set() or kind == "cancelled" else payload
            self.report({"WARNING"} if kind == "cancelled" or self.stop.is_set() else {"ERROR"}, settings.status)
            return {"CANCELLED"}
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if self.closed:
            return {"CANCELLED"}
        if event.type == "ESC":
            self.stop.set()
            self.scene.blendlocation.status = "Cancelling…"
            return {"RUNNING_MODAL"}
        if event.type == "TIMER" and monotonic() - self.last_step >= .04:
            self.last_step = monotonic()
            try:
                result = self._consume(context)
            except ReferenceError:
                self.stop.set()
                self._cleanup()
                return {"CANCELLED"}
            self.wm.progress_update(self.scene.blendlocation.progress * 100)
            if context.screen:
                for area in context.screen.areas:
                    area.tag_redraw()
            if result != {"RUNNING_MODAL"}:
                self._cleanup()
                return result
        return {"PASS_THROUGH"}

    def _cleanup(self):
        global ACTIVE_JOB
        if self.closed:
            return
        self.closed = True
        ACTIVE_JOB = None
        self.stop.set()
        try:
            self.wm.event_timer_remove(self.timer)
            self.wm.progress_end()
        finally:
            try:
                self.results.close()
            finally:
                if self.transaction is not None:
                    self.transaction.close()

    def cancel(self, context):
        self.stop.set()
        self._cleanup()


class BLENDLOCATION_OT_cancel_job(bpy.types.Operator):
    bl_idname = "blendlocation.cancel_job"
    bl_label = "Cancel Import"

    def execute(self, context):
        if ACTIVE_JOB:
            ACTIVE_JOB.stop.set()
            context.scene.blendlocation.status = "Cancelling…"
        return {"FINISHED"}


class SiteOperator:
    @classmethod
    def poll(cls, context):
        return ACTIVE_JOB is None and sites.active_site(context) is not None and context.mode == "OBJECT"


class BLENDLOCATION_OT_manage_site(SiteOperator, bpy.types.Operator):
    bl_idname = "blendlocation.manage_site"
    bl_label = "Manage Site"
    bl_options = {"REGISTER", "UNDO"}
    action: EnumProperty(items=[("SELECT", "Select terrain", ""), ("RENAME", "Rename site", ""),
        ("TERRAIN", "Toggle terrain", ""), ("IMAGERY", "Toggle imagery", ""),
        ("REFERENCES", "Toggle references", ""), ("DEVELOPMENT", "Link selected to Development", ""),
        ("PACK", "Pack site imagery", ""), ("SETTINGS", "Load site footprint", "")])

    def execute(self, context):
        try:
            site, settings = sites.active_site(context), context.scene.blendlocation
            terrains = sites.terrain_objects(site)
            if not terrains:
                raise ValueError("Site has no tagged terrain mesh")
            if self.action == "SELECT":
                sites._select_terrain(context, terrains)
            elif self.action == "RENAME":
                if not settings.site_name.strip():
                    raise ValueError("Enter a site name")
                site.name = settings.site_name.strip()
                for terrain in terrains:
                    terrain["blendlocation_site"] = site.name
            elif self.action == "TERRAIN":
                visible = not site.get("terrain_visible", not terrains[0].hide_get())
                for terrain in terrains:
                    terrain.hide_viewport = False
                    terrain.hide_set(not visible)
                    terrain.hide_render = not visible
                site["terrain_visible"] = visible
            elif self.action == "IMAGERY":
                visible = not site.get("imagery_visible", True)
                for material in {material for terrain in terrains for material in terrain.data.materials}:
                    if material and material.get("blendlocation_imagery"):
                        material.node_tree.nodes["BlendLocation display"].inputs[0].default_value = int(visible)
                site["imagery_visible"] = visible
            elif self.action == "REFERENCES":
                visible = not site.get("references_visible", True)
                for child in site.children:
                    if child.get("blendlocation_role") in {"REFERENCES", "BOUNDARIES"}:
                        child.hide_viewport, child.hide_render = not visible, not visible
                site["references_visible"] = visible
            elif self.action == "DEVELOPMENT":
                destination = sites.role_collection(site, "DEVELOPMENT", "Development")
                for selected in context.selected_objects:
                    if not selected.get("blendlocation_role") and selected.name not in destination.objects:
                        destination.objects.link(selected)
            elif self.action == "PACK":
                if site.get("imagery_asset"):
                    require_asset(sites.stored_asset(site), "pack")
                for material in {material for terrain in terrains for material in terrain.data.materials}:
                    if material and material.get("blendlocation_imagery"):
                        for node in material.node_tree.nodes:
                            if node.type == "TEX_IMAGE" and node.image:
                                node.image.pack()
            elif self.action == "SETTINGS":
                area = sites.area_for_site(site)
                settings.latitude, settings.longitude = area.latitude, area.longitude
                settings.unit = "M"
                settings.width, settings.height = area.width_m, area.height_m
            return {"FINISHED"}
        except (ValueError, RuntimeError, KeyError, OSError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


def evaluated_triangles(context, obj):
    evaluated = obj.evaluated_get(context.evaluated_depsgraph_get())
    mesh = evaluated.to_mesh()
    try:
        mesh.calc_loop_triangles()
        return ([tuple(evaluated.matrix_world @ vertex.co) for vertex in mesh.vertices],
                [tuple(triangle.vertices) for triangle in mesh.loop_triangles])
    finally:
        evaluated.to_mesh_clear()


def terrain_sampler(context, terrain):
    context.view_layer.update()
    vertices, triangles = evaluated_triangles(context, terrain)
    if not vertices or not triangles:
        raise ValueError("Terrain has no sampleable surface")
    tree = BVHTree.FromPolygons(vertices, triangles, all_triangles=True)
    top, bottom = max(vertex[2] for vertex in vertices) + 1000, min(vertex[2] for vertex in vertices) - 1000
    tolerance = max(.001, max(max(vertex[axis] for vertex in vertices) - min(vertex[axis] for vertex in vertices)
                              for axis in (0, 1)) * 1e-7)

    def sample(east, north):
        location, _, _, _ = tree.ray_cast(Vector((east, north, top)), Vector((0, 0, -1)), top - bottom)
        if location is None:
            for offset_x, offset_y in ((-1, -1), (1, -1), (-1, 1), (1, 1), (-1, 0), (1, 0), (0, -1), (0, 1)):
                location, _, _, _ = tree.ray_cast(Vector((east + offset_x * tolerance, north + offset_y * tolerance, top)),
                                                Vector((0, 0, -1)), top - bottom)
                if location is not None:
                    return east, north, location.z
        if location is None:
            raise ValueError("Measurement point falls outside the actual terrain surface")
        return tuple(location)
    return sample, vertices, triangles


class BLENDLOCATION_OT_boundary(SiteOperator, bpy.types.Operator):
    bl_idname = "blendlocation.boundary"
    bl_label = "Create Site Boundary"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        try:
            site, settings = sites.active_site(context), context.scene.blendlocation
            area = sites.area_for_site(site)
            if settings.boundary_coordinates.strip():
                points = json.loads(settings.boundary_coordinates)
                if not isinstance(points, list) or not 3 <= len(points) <= 10000:
                    raise ValueError("Enter 3–10,000 boundary coordinate pairs")
                if any(not isinstance(point, list) or len(point) != 2 for point in points):
                    raise ValueError("Boundary coordinates must be pairs")
                points = [tuple(map(float, point)) for point in points]
                if settings.boundary_space == "GEO":
                    points = [area.geo_to_local(*point) for point in points]
            else:
                points = [(-area.width_m / 2, -area.height_m / 2), (area.width_m / 2, -area.height_m / 2),
                          (area.width_m / 2, area.height_m / 2), (-area.width_m / 2, area.height_m / 2)]
            values = polygon_measurements(points)
            sample = SiteSurface(context, site).sample
            vertices = [(east, north, sample(east, north)[2] + settings.reference_offset) for east, north in points]
            mesh = bpy.data.meshes.new("Editable site boundary")
            mesh.from_pydata(vertices, [(index, (index + 1) % len(vertices)) for index in range(len(vertices))], [])
            obj = bpy.data.objects.new("Site Boundary", mesh)
            sites.tagged_object(obj, site, "BOUNDARY")
            sites.role_collection(site, "BOUNDARIES", "Site boundaries").objects.link(obj)
            obj.show_in_front = True
            for key, value in values.items():
                obj[key] = value
            for selected in context.selected_objects:
                selected.select_set(False)
            obj.select_set(True)
            context.view_layer.objects.active = obj
            self.report({"INFO"}, f"Boundary: {values['area_m2']:,.1f} m² · {values['area_acres']:.3f} acres")
            return {"FINISHED"}
        except (ValueError, TypeError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


def boundary_points(obj):
    adjacency = {vertex.index: [] for vertex in obj.data.vertices}
    for edge in obj.data.edges:
        start, end = edge.vertices
        adjacency[start].append(end)
        adjacency[end].append(start)
    if len(adjacency) < 3 or any(len(neighbors) != 2 for neighbors in adjacency.values()):
        raise ValueError("Boundary must be a single closed edge loop")
    sequence, current, previous = [], min(adjacency), None
    while current not in sequence:
        sequence.append(current)
        next_vertex = next(index for index in adjacency[current] if index != previous)
        previous, current = current, next_vertex
    if current != sequence[0] or len(sequence) != len(adjacency):
        raise ValueError("Boundary must contain exactly one closed loop")
    return [tuple(obj.matrix_world @ obj.data.vertices[index].co) for index in sequence]


class BLENDLOCATION_OT_measure(SiteOperator, bpy.types.Operator):
    bl_idname = "blendlocation.measure"
    bl_label = "Measure Actual Terrain"
    bl_options = {"REGISTER", "UNDO"}
    action: EnumProperty(items=[("POINTS", "Measure points A/B", ""), ("CURSOR", "Inspect 3D cursor", ""),
                               ("INFO", "Refresh elevation range", ""), ("BOUNDARY", "Measure edited boundary", "")], default="POINTS")

    def execute(self, context):
        try:
            site, settings = sites.active_site(context), context.scene.blendlocation
            factor = FEET_PER_METER if settings.measurement_units == "FT" else 1
            units = "ft" if settings.measurement_units == "FT" else "m"
            if self.action == "BOUNDARY":
                obj = context.active_object
                if (obj is None or obj.type != "MESH" or obj.get("blendlocation_role") != "BOUNDARY"
                        or obj.name not in site.all_objects):
                    raise ValueError("Select an editable site boundary")
                values = polygon_measurements(boundary_points(obj))
                for key, value in values.items():
                    obj[key] = value
                message = f"Area {values['area_m2']:,.1f} m² / {values['area_acres']:.3f} acres; perimeter {values['perimeter_m'] * factor:,.2f} {units}"
            else:
                surface = SiteSurface(context, site)
                sample = surface.sample
                if self.action == "INFO":
                    minimum, maximum = surface.elevation_range()
                    site["elevation_min_m"], site["elevation_max_m"] = minimum, maximum
                    message = f"Elevation {minimum * factor:.2f}–{maximum * factor:.2f} {units}"
                elif self.action == "CURSOR":
                    location = sample(context.scene.cursor.location.x, context.scene.cursor.location.y)
                    site["last_cursor_elevation_m"] = location[2]
                    message = f"Terrain elevation at cursor: {location[2] * factor:.2f} {units}"
                else:
                    start, end = (settings.point_a_x, settings.point_a_y), (settings.point_b_x, settings.point_b_y)
                    if settings.point_space == "GEO":
                        area = sites.area_for_site(site)
                        start, end = area.geo_to_local(*start), area.geo_to_local(*end)
                    values = distance_measurements(sample(*start), sample(*end))
                    site["last_measurement"] = json.dumps(values)
                    grade = f"{values['grade_percent']:.2f}%" if values["grade_percent"] is not None else "vertical / undefined"
                    message = f"Horizontal {values['horizontal_m'] * factor:.2f} {units}; spatial {values['spatial_m'] * factor:.2f} {units}; grade {grade}"
            site["measurement_display"], settings.status = message, message
            self.report({"INFO"}, message)
            return {"FINISHED"}
        except (ValueError, RuntimeError, TypeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


class BLENDLOCATION_OT_contours(SiteOperator, bpy.types.Operator):
    bl_idname = "blendlocation.contours"
    bl_label = "Generate Contour Lines"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        try:
            site, settings = sites.active_site(context), context.scene.blendlocation
            surface = SiteSurface(context, site)
            points, edges, point_indices = [], set(), {}
            for segment in surface.contour_segments(settings.contour_interval):
                endpoints = []
                for point in segment:
                    index = point_indices.get(point)
                    if index is None:
                        point_indices[point] = index = len(points)
                        points.append((point[0], point[1], point[2] + settings.reference_offset))
                    endpoints.append(index)
                edges.add(tuple(sorted(endpoints)))
                if len(edges) > 200_000:
                    raise ValueError("Contour request exceeds 200,000 segments; increase interval")
            if not edges:
                self.report({"INFO"}, "No contour levels cross this terrain; choose a smaller interval")
                return {"CANCELLED"}
            mesh = bpy.data.meshes.new("Terrain contour lines")
            obj = None
            try:
                mesh.from_pydata(points, sorted(edges), [])
                obj = bpy.data.objects.new(f"Contours · {settings.contour_interval:g} m", mesh)
                sites.tagged_object(obj, site, "CONTOURS")
                obj["terrain_revision"], obj["interval_m"] = site.get("terrain_revision", 1), settings.contour_interval
                obj.show_in_front = True
                sites.role_collection(site, "REFERENCES", "Geographic references").objects.link(obj)
            except BaseException:
                if obj is not None:
                    bpy.data.objects.remove(obj, do_unlink=True)
                bpy.data.meshes.remove(mesh)
                raise
            self.report({"INFO"}, f"Created {len(edges)} editable contour segments")
            return {"FINISHED"}
        except (ValueError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


CLASSES = (BlendLocationSettings, BLENDLOCATION_OT_import_terrain, BLENDLOCATION_OT_cancel_job,
           BLENDLOCATION_OT_manage_site, BLENDLOCATION_OT_boundary, BLENDLOCATION_OT_measure, BLENDLOCATION_OT_contours)


@bpy.app.handlers.persistent
def _cancel_job_before_load(_):
    _clear_imagery()
    if ACTIVE_JOB is not None:
        ACTIVE_JOB.stop.set()
        ACTIVE_JOB._cleanup()


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.blendlocation = PointerProperty(type=BlendLocationSettings)
    bpy.app.handlers.load_pre.append(_cancel_job_before_load)


def unregister():
    _cancel_job_before_load(None)
    bpy.app.handlers.load_pre.remove(_cancel_job_before_load)
    del bpy.types.Scene.blendlocation
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
