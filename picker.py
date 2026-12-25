"""Native 3D View map overlay and temporary sidebar selection controls."""
from pathlib import Path
from collections import OrderedDict, deque
import time

import blf
import bpy
import gpu
from bpy.props import EnumProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from gpu_extras.batch import batch_for_shader

from .geo import Area
from .geocoding import LocationSearch, PhotonGeocoder
from .map_math import MapView, area_from_drag, area_rect, choose_zoom, moved_area, resized_area
from .preview import PreviewLoader, view_key


ACTIVE_PICKER = None
TIMER_INTERVAL = .08


class BlendLocationPickerState(bpy.types.PropertyGroup):
    latitude: FloatProperty(name="Center latitude", min=-85.0511, max=85.0511, precision=6)
    longitude: FloatProperty(name="Center longitude", min=-180, max=180, precision=6)
    width_m: FloatProperty(name="Width (m)", min=50, max=100000, precision=1)
    height_m: FloatProperty(name="Height (m)", min=50, max=100000, precision=1)
    imagery: EnumProperty(name="Preview", items=[("MAP", "Map · OSM", "OpenStreetMap street map"),
                                                ("AERIAL", "Aerial · USGS", "USGS NAIP Plus natural color")], default="MAP")
    status: StringProperty(name="Map status", default="Loading map…")
    search_query: StringProperty(name="Search", description="Place name, street address, or latitude, longitude; click Search to submit", maxlen=256)
    search_status: StringProperty(name="Search status")
    command: StringProperty(options={"HIDDEN"})
    preview_width: IntProperty(name="Preview width", default=640, min=256, max=960, description="Preferred map width in pixels; remembered for this Blender session")
    preview_height: IntProperty(name="Preview height", default=384, min=192, max=640, description="Preferred map height in pixels; limited to the available viewport")


def _rect(state, region, area=None):
    left, right = 0, region.width
    for other in getattr(area, "regions", ()):
        if other.width > 1 and other.type in {"UI", "TOOLS"}:
            edge = other.x - region.x
            if edge > 0:
                right = min(right, edge)
            else:
                left = max(left, edge + other.width)
    available = max(1, right - left)
    width = min(getattr(state, "preview_width", 640), max(1, available - 48))
    height = min(getattr(state, "preview_height", 384), max(1, region.height - 140))
    return left + (available - width) / 2, (region.height - height) / 2, width, height


def _box(x0, y0, x1, y1, color, filled=False):
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    vertices = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    batch = batch_for_shader(shader, "TRI_FAN" if filled else "LINE_LOOP", {"pos": vertices})
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _text(x, y, value, size=14, color=(1, 1, 1, 1)):
    blf.position(0, x, y, 0)
    blf.size(0, size)
    blf.color(0, *color)
    blf.draw(0, value)


def _fit_text(x, y, value, width, size=13):
    blf.size(0, size)
    while value and blf.dimensions(0, value)[0] > width:
        value = value[:-2].rstrip("…") + "…" if len(value) > 2 else ""
    _text(x, y, value, size)


class BLENDLOCATION_OT_add_location(bpy.types.Operator):
    bl_idname = "blendlocation.add_location"
    bl_label = "Add Location"
    bl_description = "Choose a geographic rectangle on a native viewport map"

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"

    def invoke(self, context, event):
        global ACTIVE_PICKER
        if ACTIVE_PICKER is not None:
            self.report({"WARNING"}, "Add Location is already open")
            return {"CANCELLED"}
        if not bpy.app.online_access:
            self.report({"ERROR"}, "Blender online access is disabled; enable it for map imagery")
            return {"CANCELLED"}
        region = next((r for r in context.area.regions if r.type == "WINDOW"), None)
        if region is None:
            return {"CANCELLED"}
        settings = context.scene.blendlocation
        scale = 1000 if settings.unit == "KM" else 1
        area = Area(settings.latitude, settings.longitude, settings.width * scale, settings.height * scale)
        try:
            area.validate()
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        self.initial_imagery = {key: getattr(settings, key) for key in (
            "imagery_provider", "imagery_quality", "acquisition_mode", "acquisition_year", "acquisition_date",
            "acquisition_from", "acquisition_to", "max_megapixels", "max_requests", "pack_imagery",
            "refresh_imagery", "local_image", "local_crs", "cache_dir", "imagery_target")}
        state = context.window_manager.blendlocation_picker
        state.latitude, state.longitude = area.latitude, area.longitude
        state.width_m, state.height_m = area.width_m, area.height_m
        state.imagery, state.status, state.command = "MAP", "Loading map…", ""
        state.search_query = ""
        cache = Path(bpy.path.abspath(settings.cache_dir)) if settings.cache_dir.strip() else None
        self.search = LocationSearch(PhotonGeocoder(cache / "geocoding" / "photon" if cache else None))
        state.search_status = self.search.status
        _, _, width, height = _rect(state, region, context.area)
        self.view = MapView(area.latitude, area.longitude, choose_zoom(area, int(width), int(height)), int(width), int(height))
        self.region = region
        self.area = context.area
        self.scene = context.scene
        self.wm = context.window_manager
        self.preview = PreviewLoader()
        self.texture_cache = OrderedDict()
        self.preview_timings = deque(maxlen=80)
        self.pending_textures = {}
        self.display_view = None
        self.display_provider = "MAP"
        self.loading = True
        self.upload_error = None
        self.textures = {}
        self.images = []
        self.drag = None
        self.drag_start = None
        self.drag_area = None
        self.drag_view = None
        self._closed = False
        self._handler = bpy.types.SpaceView3D.draw_handler_add(self._draw, (), "WINDOW", "POST_PIXEL")
        self._timer = self.wm.event_timer_add(TIMER_INTERVAL, window=context.window)
        ACTIVE_PICKER = self
        context.window_manager.modal_handler_add(self)
        self.area.tag_redraw()
        return {"RUNNING_MODAL"}

    def _area(self):
        state = self.wm.blendlocation_picker
        return Area(state.latitude, state.longitude, state.width_m, state.height_m)

    def _set_area(self, area):
        state = self.wm.blendlocation_picker
        state.latitude, state.longitude = area.latitude, area.longitude
        state.width_m, state.height_m = area.width_m, area.height_m

    def _view_key(self):
        state = self.wm.blendlocation_picker
        return view_key(self.view, state.imagery)

    def _select_search_result(self, index, generation):
        state = self.wm.blendlocation_picker
        try:
            # Validate the full footprint before changing coordinates or view.
            selected = self.search.selection(index, generation, self._area())
        except ValueError as exc:
            state.search_status = self.search.status = str(exc)
            self.area.tag_redraw()
            return False
        self._set_area(selected)
        self.view.latitude, self.view.longitude = state.latitude, state.longitude
        self.view.zoom = choose_zoom(selected, self.view.width, self.view.height)
        self.drag = None
        state.search_status = self.search.status
        self.area.tag_redraw()
        return True

    def _texture(self, provider, payload):
        key, path, file_version = payload
        identity = (provider, key, path, file_version)
        if identity in self.texture_cache:
            self.texture_cache.move_to_end(identity)
            self.preview_timings.append({"texture_hit": True, "load_s": 0, "texture_s": 0})
            return self.texture_cache[identity][1]
        start = time.perf_counter()
        image = None
        try:
            image = bpy.data.images.load(path, check_existing=False)
            if not all(image.size):
                raise ValueError("Image contains no decodable pixels")
        except (RuntimeError, OSError, ValueError):
            if image is not None:
                bpy.data.images.remove(image)
            self.preview.invalidate_image(provider, path, file_version)
            raise
        loaded = time.perf_counter()
        try:
            texture = gpu.texture.from_image(image)
        except Exception:
            bpy.data.images.remove(image)
            raise
        self.preview_timings.append({"texture_hit": False, "load_s": loaded - start,
                                     "texture_s": time.perf_counter() - loaded})
        self.images.append(image)
        self.texture_cache[identity] = (image, texture)
        return texture

    def _prune_textures(self):
        pinned = {id(texture) for texture in (*self.textures.values(), *self.pending_textures.values())}
        pixels = sum(image.size[0] * image.size[1] for image, _ in self.texture_cache.values())
        for identity, (image, texture) in list(self.texture_cache.items()):
            if len(self.texture_cache) <= 48 and pixels <= 8_000_000:
                break
            if id(texture) not in pinned:
                del self.texture_cache[identity]
                pixels -= image.size[0] * image.size[1]
                self.images.remove(image)
                bpy.data.images.remove(image)

    def _visible_view(self):
        if self.display_view is None or self.pending_textures:
            return self.view
        west, south, east, north = self.view.bounds()
        dw, ds, de, dn = self.display_view.bounds()
        if west < de and east > dw and south < dn and north > ds:
            return self.view  # reproject the retained preview during pan/zoom
        # A distant search retains the previous view until replacement arrives.
        # Selection input uses this same view, so the old image is never treated
        # as imagery of the newly requested coordinates.
        old = self.display_view
        return MapView(old.latitude, old.longitude, old.zoom, self.view.width, self.view.height)

    def _tick(self):
        state = self.wm.blendlocation_picker
        self.search.poll()
        dirty = state.search_status != self.search.status
        state.search_status = self.search.status
        if state.command:
            dirty = True
            command, state.command = state.command, ""
            if command == "CENTER":
                self.view.latitude, self.view.longitude = state.latitude, state.longitude
            elif command == "RETRY":
                self.preview.request(self.view, state.imagery, force=True)
                self.pending_textures.clear()
                self.upload_error = None
                self.loading = True
                state.status = "Loading preview…"
            elif command in {"CONFIRM", "IMPORT", "CANCEL"}:
                return command
        _, _, width, height = _rect(state, self.region, self.area)
        self.view.width, self.view.height = int(width), int(height)
        if self.preview.request(self.view, state.imagery):
            dirty = True
            self.pending_textures.clear()
            self.upload_error = None
            self.loading = True
            state.status = "Loading preview…"
        started = time.perf_counter()
        # A single Blender decode/upload is indivisible; bound each timer batch.
        for _ in range(21):
            events = self.preview.poll(limit=1)
            if not events:
                break
            kind, payload = events[0]
            dirty = True
            if kind == "image":
                try:
                    self.pending_textures[payload[0]] = self._texture(state.imagery, payload)
                    state.status = f"Loading preview… {len(self.pending_textures)} image(s)"
                except (RuntimeError, OSError, ValueError) as exc:
                    self.upload_error = f"Preview image failed: {exc}; Retry Preview"
            elif kind == "done":
                self.loading = False
                if self.pending_textures and not self.upload_error:
                    self.textures = self.pending_textures.copy()
                    self.display_view = MapView(self.view.latitude, self.view.longitude, self.view.zoom, self.view.width, self.view.height)
                    self.display_provider = state.imagery
                state.status = self.upload_error or (("Map ready" if state.imagery == "MAP" else "Aerial ready · dates vary")
                                                     if self.pending_textures else "No preview images; Retry Preview")
                if not self.upload_error:
                    self.pending_textures.clear()
            elif kind == "error":
                self.loading = False
                state.status = f"{payload[0]} · Retry Preview or switch provider"
            if time.perf_counter() - started >= .008:
                break
        self._prune_textures()
        if dirty:
            self.area.tag_redraw()
        return None

    def _finish(self, context, command):
        global ACTIVE_PICKER
        if self._closed:
            return {"CANCELLED"}
        state = self.wm.blendlocation_picker
        if command != "CANCEL":
            try:
                selected = self._area()
                selected.validate()
            except ValueError as exc:
                state.status = str(exc)
                self.area.tag_redraw()
                return {"RUNNING_MODAL"}
            settings = self.scene.blendlocation
            settings.latitude, settings.longitude = selected.latitude, selected.longitude
            scale = 1000 if settings.unit == "KM" else 1
            settings.width, settings.height = selected.width_m / scale, selected.height_m / scale
            settings.imagery_target = "LOCATION"
        elif hasattr(self, "initial_imagery"):
            for key, value in self.initial_imagery.items():
                setattr(self.scene.blendlocation, key, value)
        self.preview.close()
        self.search.close()
        self._closed = True
        self.wm.event_timer_remove(self._timer)
        bpy.types.SpaceView3D.draw_handler_remove(self._handler, "WINDOW")
        self.textures.clear()
        self.pending_textures.clear()
        self.texture_cache.clear()
        for image in self.images:
            if image.name in bpy.data.images:
                bpy.data.images.remove(image)
        self.images.clear()
        ACTIVE_PICKER = None
        self.area.tag_redraw()
        if command == "IMPORT":
            bpy.ops.blendlocation.import_terrain("INVOKE_DEFAULT")
        return {"CANCELLED"} if command == "CANCEL" else {"FINISHED"}

    def modal(self, context, event):
        if self._closed:
            return {"CANCELLED"}
        if ACTIVE_PICKER is not self or not hasattr(self.wm, "blendlocation_picker"):
            return self._finish(context, "CANCEL")
        if event.type == "TIMER":
            command = self._tick()
            return self._finish(context, command) if command else {"PASS_THROUGH"}
        if event.type == "ESC" and event.value == "PRESS":
            return self._finish(context, "CANCEL")
        ox, oy, width, height = _rect(self.wm.blendlocation_picker, self.region, self.area)
        x, y = event.mouse_x - self.region.x - ox, event.mouse_y - self.region.y - oy
        inside = 0 <= x <= width and 0 <= y <= height
        if event.type in {"WHEELUPMOUSE", "WHEELDOWNMOUSE"} and inside:
            self.view.zoom_at(1 if event.type == "WHEELUPMOUSE" else -1, x, y)
            self.area.tag_redraw()
            return {"RUNNING_MODAL"}
        if event.type in {"MIDDLEMOUSE", "RIGHTMOUSE", "LEFTMOUSE"} and event.value == "PRESS" and inside:
            visible = self._visible_view()
            rect = area_rect(visible, self._area())
            near = lambda a, b: abs(x - a) <= 12 and abs(y - b) <= 12
            if event.type != "LEFTMOUSE":
                self.drag = "PAN"
            elif not event.shift and near(rect[0], rect[1]):
                self.drag = "RESIZE_SW"
            elif not event.shift and near(rect[2], rect[1]):
                self.drag = "RESIZE_SE"
            elif not event.shift and near(rect[0], rect[3]):
                self.drag = "RESIZE_NW"
            elif not event.shift and near(rect[2], rect[3]):
                self.drag = "RESIZE_NE"
            elif not event.shift and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]:
                self.drag = "MOVE"
            else:
                self.drag = "DRAW"
            self.drag_start = (x, y)
            self.drag_area = self._area()
            self.drag_view = (self.view.latitude, self.view.longitude)
            self.drag_map = MapView(visible.latitude, visible.longitude, visible.zoom, visible.width, visible.height)
            return {"RUNNING_MODAL"}
        if self.drag and event.type == "MOUSEMOVE":
            dx, dy = x - self.drag_start[0], y - self.drag_start[1]
            try:
                if self.drag == "PAN":
                    self.view.latitude, self.view.longitude = self.drag_view
                    self.view.pan(dx, dy)
                elif self.drag == "MOVE":
                    self._set_area(moved_area(self.drag_map, self.drag_area, dx, dy))
                else:
                    x = max(0, min(width, x))
                    y = max(0, min(height, y))
                    if self.drag == "DRAW":
                        self._set_area(area_from_drag(self.drag_map, *self.drag_start, x, y))
                    else:
                        self._set_area(resized_area(self.drag_map, self.drag_area, self.drag.rsplit("_", 1)[1], x, y))
            except ValueError:
                pass
            self.area.tag_redraw()
            return {"RUNNING_MODAL"}
        if self.drag and event.type in {"LEFTMOUSE", "MIDDLEMOUSE", "RIGHTMOUSE"} and event.value == "RELEASE":
            self.drag = None
            return {"RUNNING_MODAL"}
        return {"PASS_THROUGH"}

    def _draw(self):
        if ACTIVE_PICKER is not self or bpy.context.area != self.area or bpy.context.region != self.region:
            return
        state = self.wm.blendlocation_picker
        ox, oy, width, height = _rect(state, self.region, self.area)
        visible = self._visible_view()
        gpu.state.blend_set("ALPHA")
        _box(ox - 8, oy - 52, ox + width + 8, oy + height + 40, (.045, .055, .07, .94), True)
        _box(ox, oy, ox + width, oy + height, (.12, .16, .18, 1), True)
        gpu.state.scissor_test_set(True)
        gpu.state.scissor_set(int(ox), int(oy), int(width), int(height))
        shader = gpu.shader.from_builtin("IMAGE")
        layers = [(self.display_provider, self.display_view, self.textures),
                  (state.imagery, self.view, self.pending_textures)]
        for provider, layer_view, textures in layers:
            for key, texture in textures.items():
                if provider == "MAP":
                    z, tx, ty = key
                    scale = 2 ** (visible.zoom - z)
                    left, bottom = visible.tile_origin(tx * scale, (ty + 1) * scale - 1)
                    right, top = left + 256 * scale, bottom + 256 * scale
                else:
                    west, south, east, north = layer_view.bounds()
                    left, bottom = visible.geo_to_screen(south, west)
                    right, top = visible.geo_to_screen(north, east)
                batch = batch_for_shader(shader, "TRI_FAN", {"pos": [(ox + left, oy + bottom), (ox + right, oy + bottom), (ox + right, oy + top), (ox + left, oy + top)],
                    "texCoord": [(0, 0), (1, 0), (1, 1), (0, 1)]})
                shader.bind()
                shader.uniform_sampler("image", texture)
                batch.draw(shader)
        gpu.state.scissor_test_set(False)
        gpu.state.blend_set("ALPHA")
        gpu.state.depth_test_set("NONE")
        original_rect = area_rect(visible, self._area())
        left, bottom, right, top = original_rect
        left, right = max(0, left), min(width, right)
        bottom, top = max(0, bottom), min(height, top)
        if right > left and top > bottom:
            _box(ox + left, oy + bottom, ox + right, oy + top, (.99, .66, .05, .22), True)
            gpu.state.line_width_set(5)
            _box(ox + left, oy + bottom, ox + right, oy + top, (.05, .06, .07, 1))
            gpu.state.line_width_set(3)
            _box(ox + left, oy + bottom, ox + right, oy + top, (1, .72, .08, 1))
            gpu.state.line_width_set(1)
            for x in (original_rect[0], original_rect[2]):
                for y in (original_rect[1], original_rect[3]):
                    if 0 <= x <= width and 0 <= y <= height:
                        _box(ox + x - 5, oy + y - 5, ox + x + 5, oy + y + 5, (1, .8, .14, 1), True)
        _box(ox, oy, ox + width, oy + height, (.7, .76, .8, 1))
        _fit_text(ox + 8, oy + height + 23, "Add Location · drag selection / corners · Shift-drag to draw", width - 16)
        _fit_text(ox + 8, oy + height + 7, "Middle/right drag: pan · wheel: zoom · controls in sidebar", width - 16, 12)
        area = self._area()
        _fit_text(ox + 8, oy - 17, f"{area.latitude:.6f}°, {area.longitude:.6f}° · {area.width_m:,.0f} × {area.height_m:,.0f} m", width - 16)
        sources = {provider for provider, _, textures in layers if textures} or {state.imagery}
        for index, provider in enumerate(sorted(sources)):
            attribution = "© OpenStreetMap contributors" if provider == "MAP" else "USGS · USDA · The National Map"
            _text(ox + 8, oy - 33 - index * 14, attribution, 11)
        if self.textures and view_key(self.display_view, self.display_provider) != self._view_key():
            _fit_text(ox + 8, oy + height - 18, "Previous / partial preview · updating" if self.loading else "Previous / partial preview · Retry Preview", width - 16, 12)
        if state.status != "Map ready":
            _box(ox + 8, oy + 8, ox + min(width - 8, 550), oy + 35, (.03, .04, .05, .78), True)
            _fit_text(ox + 16, oy + 16, state.status, width - 32)
        gpu.state.blend_set("NONE")


class BLENDLOCATION_OT_picker_action(bpy.types.Operator):
    bl_idname = "blendlocation.picker_action"
    bl_label = "Picker action"
    action: EnumProperty(items=[("CENTER", "Center map on coordinates", ""),
                                ("RETRY", "Retry preview", ""),
                                ("CONFIRM", "Confirm selection", ""),
                                ("IMPORT", "Confirm and create geographic site", ""),
                                ("CANCEL", "Cancel", "")])

    def execute(self, context):
        if ACTIVE_PICKER is None:
            return {"CANCELLED"}
        context.window_manager.blendlocation_picker.command = self.action
        return {"FINISHED"}


class BLENDLOCATION_OT_picker_search(bpy.types.Operator):
    bl_idname = "blendlocation.picker_search"
    bl_label = "Search"
    bl_description = "Search Photon for a place or address; coordinates resolve locally. Only submitted searches are sent"

    def execute(self, context):
        if ACTIVE_PICKER is None:
            return {"CANCELLED"}
        state = context.window_manager.blendlocation_picker
        ACTIVE_PICKER.search.submit(state.search_query, online=bpy.app.online_access)
        state.search_status = ACTIVE_PICKER.search.status
        ACTIVE_PICKER.area.tag_redraw()
        return {"FINISHED"}


class BLENDLOCATION_OT_picker_result(bpy.types.Operator):
    bl_idname = "blendlocation.picker_result"
    bl_label = "Select search result"
    bl_description = "Move the map and selection here, preserving width and height"
    index: IntProperty(options={"HIDDEN"}, min=0)
    generation: IntProperty(options={"HIDDEN"})

    @classmethod
    def description(cls, context, properties):
        search = ACTIVE_PICKER.search if ACTIVE_PICKER else None
        if search and properties.generation == search.generation and 0 <= properties.index < len(search.places):
            place = search.places[properties.index]
            return f"{place.label}\n{place.latitude:.6f}, {place.longitude:.6f}\nMove selection here; keep its dimensions"
        return cls.bl_description

    def execute(self, context):
        if ACTIVE_PICKER is None:
            return {"CANCELLED"}
        return {"FINISHED"} if ACTIVE_PICKER._select_search_result(self.index, self.generation) else {"CANCELLED"}


CLASSES = (BlendLocationPickerState, BLENDLOCATION_OT_add_location, BLENDLOCATION_OT_picker_action,
           BLENDLOCATION_OT_picker_search, BLENDLOCATION_OT_picker_result)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.blendlocation_picker = PointerProperty(type=BlendLocationPickerState)


def unregister():
    global ACTIVE_PICKER
    if ACTIVE_PICKER is not None:
        ACTIVE_PICKER._finish(bpy.context, "CANCEL")
    del bpy.types.WindowManager.blendlocation_picker
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
