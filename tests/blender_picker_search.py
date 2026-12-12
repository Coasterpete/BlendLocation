"""Exercise registered search operators and picker commit/cancel in Blender.

Run through tools/blender.py test, in its isolated extension profile. Preview
downloads and GUI interaction are excluded; all searches here are offline.
"""
import importlib
from collections import OrderedDict, deque
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bpy

MODULE = "bl_ext.blendlocation_test.blendlocation"
picker = importlib.import_module(f"{MODULE}.picker")
geocoding = importlib.import_module(f"{MODULE}.geocoding")
map_math = importlib.import_module(f"{MODULE}.map_math")
preview = importlib.import_module(f"{MODULE}.preview")


class PickerHarness:
    # Use production methods with real registered Blender properties. A native
    # draw handler and timer also exercise cleanup without needing a GUI region.
    _area = picker.BLENDLOCATION_OT_add_location._area
    _set_area = picker.BLENDLOCATION_OT_add_location._set_area
    _select_search_result = picker.BLENDLOCATION_OT_add_location._select_search_result
    _finish = picker.BLENDLOCATION_OT_add_location._finish

    def __init__(self):
        self.wm, self.scene = bpy.context.window_manager, bpy.context.scene
        self.area = SimpleNamespace(tag_redraw=Mock())
        self._closed = False
        self.search = geocoding.LocationSearch(Mock())
        self.view = map_math.MapView(41, -83, 12, 768, 512)
        self.preview = preview.PreviewLoader({})
        self.pending_textures = {}
        self.texture_cache = OrderedDict()
        self.preview_timings = deque(maxlen=80)
        self.textures, self.images = {}, []
        self.drag = None
        self._handler = bpy.types.SpaceView3D.draw_handler_add(lambda: None, (), "WINDOW", "POST_PIXEL")
        self._timer = self.wm.event_timer_add(.12, window=bpy.context.window)
        self._set_area(geocoding.Area(41, -83, 1750.5, 950.25))
        picker.ACTIVE_PICKER = self


settings = bpy.context.scene.blendlocation
settings.latitude, settings.longitude = 41, -83
settings.width, settings.height, settings.unit = 1.7505, .95025, "KM"
settings.provider, settings.imagery_provider = "FIXTURE", "NONE"
settings.cache_dir = str(Path(os.environ["BLENDLOCATION_TEST_DIR"]) / "picker-cache")
original = tuple(getattr(settings, key) for key in ("latitude", "longitude", "width", "height", "unit", "provider", "imagery_provider"))
state = bpy.context.window_manager.blendlocation_picker
initial_collections, initial_objects = len(bpy.data.collections), len(bpy.data.objects)

session = PickerHarness()
try:
    state.search_query = "48.85, 2.35"
    assert bpy.ops.blendlocation.picker_search() == {"FINISHED"}
    assert len(session.search.places) == 1
    # Simulate dimension edits after the result was displayed.
    state.width_m, state.height_m = 2300.75, 875.5
    assert bpy.ops.blendlocation.picker_result(index=0, generation=session.search.generation) == {"FINISHED"}
    assert abs(state.latitude - 48.85) < 1e-5 and abs(state.longitude - 2.35) < 1e-5
    assert (state.width_m, state.height_m) == (2300.75, 875.5)
    assert session.view.latitude == state.latitude and session.view.longitude == state.longitude
    assert tuple(getattr(settings, key) for key in ("latitude", "longitude", "width", "height", "unit", "provider", "imagery_provider")) == original
    assert (len(bpy.data.collections), len(bpy.data.objects)) == (initial_collections, initial_objects)

    # Invalid targets must leave both the current footprint and map unchanged.
    selected, view = session._area(), (session.view.latitude, session.view.longitude, session.view.zoom)
    state.search_query = "0, 180"
    bpy.ops.blendlocation.picker_search()
    assert bpy.ops.blendlocation.picker_result(index=0, generation=session.search.generation) == {"CANCELLED"}
    assert session._area() == selected
    assert (session.view.latitude, session.view.longitude, session.view.zoom) == view
    assert "antimeridian" in state.search_status
    session._finish(bpy.context, "CANCEL")
    assert session.search.closed and picker.ACTIVE_PICKER is None
    assert tuple(getattr(settings, key) for key in ("latitude", "longitude", "width", "height", "unit", "provider", "imagery_provider")) == original
finally:
    if not session._closed:
        session._finish(bpy.context, "CANCEL")

for command in ("CONFIRM", "IMPORT"):
    session = PickerHarness()
    try:
        state.search_query = "40.7, -74"
        bpy.ops.blendlocation.picker_search()
        assert bpy.ops.blendlocation.picker_result(index=0, generation=session.search.generation) == {"FINISHED"}
        import_site = Mock()
        proxy = SimpleNamespace(types=bpy.types, data=bpy.data,
                                ops=SimpleNamespace(blendlocation=SimpleNamespace(import_terrain=import_site)))
        with patch.object(picker, "bpy", proxy):
            assert session._finish(bpy.context, command) == {"FINISHED"}
        assert abs(settings.latitude - 40.7) < 1e-5 and abs(settings.longitude + 74) < 1e-5
        assert abs(settings.width - 1.7505) < 1e-6 and abs(settings.height - .95025) < 1e-6
        assert settings.unit == "KM" and settings.provider == "FIXTURE" and settings.imagery_provider == "NONE"
        if command == "IMPORT":
            import_site.assert_called_once_with("INVOKE_DEFAULT")
        else:
            import_site.assert_not_called()
        assert session.search.closed and picker.ACTIVE_PICKER is None
    finally:
        if not session._closed:
            session._finish(bpy.context, "CANCEL")

assert bpy.ops.blendlocation.picker_search() == {"CANCELLED"}
assert bpy.ops.blendlocation.picker_result(index=0, generation=0) == {"CANCELLED"}
print("BLENDLOCATION_PICKER_SEARCH_OK: registered operators, recenter, dimensions, invalid target, cancel, confirm, import dispatch")
