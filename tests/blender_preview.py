"""Real Blender RNA/images and production timer integration; network is offline.

GPU upload is stubbed only in background mode; use the foreground profiler for
actual GPU timings. All image decoding, cache ownership and cleanup are real.
"""
from collections import OrderedDict, deque
from dataclasses import replace
import importlib
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bpy

MODULE = "bl_ext.blendlocation_test.blendlocation"
picker = importlib.import_module(f"{MODULE}.picker")
preview = importlib.import_module(f"{MODULE}.preview")
geocoding = importlib.import_module(f"{MODULE}.geocoding")
MapView = importlib.import_module(f"{MODULE}.map_math").MapView
methods = {name: getattr(picker.BLENDLOCATION_OT_add_location, name) for name in
           ("_tick", "_texture", "_prune_textures", "_visible_view", "_view_key", "_area", "_set_area", "modal")}
Harness = type("Harness", (), methods)
session = Harness()
session.wm, session.scene = bpy.context.window_manager, bpy.context.scene
session.area = SimpleNamespace(tag_redraw=Mock())
session.region = SimpleNamespace(width=1000, height=750, x=0, y=0)
session.view = MapView(40.639, -82.191, 15, 640, 384)
session.display_view, session.display_provider = None, "MAP"
session.textures, session.pending_textures = {}, {}
session.texture_cache, session.preview_timings = OrderedDict(), deque(maxlen=80)
session.images, session.drag = [], None
session._closed = False
session.upload_error = None
session.loading = True
session.search = geocoding.LocationSearch(Mock())
picker.ACTIVE_PICKER = session
state = session.wm.blendlocation_picker
state.imagery, state.command = "MAP", ""
state.preview_width, state.preview_height = 640, 384
session._set_area(geocoding.Area(40.639, -82.191, 1750.5, 950.25))
selected = session._area()
settings = session.scene.blendlocation
saved = tuple(getattr(settings, key) for key in ("latitude", "longitude", "width", "height", "sampling_m", "provider", "imagery_provider"))
initial_images = len(bpy.data.images)
path = Path(__file__).parent / "fixtures/map_tile.png"
release, entered = threading.Event(), threading.Event()
main_thread = threading.get_ident()


class MapProvider:
    def fetch(self, view, **kwargs):
        assert threading.get_ident() != main_thread
        yield (view.zoom, 1, 1), path


class AerialProvider:
    def fetch(self, view, **kwargs):
        assert threading.get_ident() != main_thread
        entered.set()
        release.wait(2)
        raise TimeoutError("Aerial timed out")
        yield  # generator with a controlled failure


session.preview = preview.PreviewLoader({"MAP": MapProvider(), "AERIAL": AerialProvider()}, debounce=0)


def wait_ready():
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        session._tick()
        if not session.loading: return
        time.sleep(.001)
    raise AssertionError(state.status)


try:
    with patch.object(picker.gpu.texture, "from_image", side_effect=lambda image: object()) as upload:
        wait_ready()
        assert state.status == "Map ready" and len(session.images) == 1
        retained = session.textures.copy()
        state.imagery = "AERIAL"
        started = time.perf_counter()
        session._tick()
        assert time.perf_counter() - started < .1
        assert entered.wait(1)
        assert session.textures == retained and len(session.images) == 1
        assert session.display_provider == "MAP"  # attribution matches visible imagery
        state.imagery = "MAP"
        wait_ready()
        assert not release.is_set() and state.status == "Map ready"
        assert upload.call_count == 1 and session.preview_timings[-1]["texture_hit"]
        assert len(session.images) == 1
        session.area.tag_redraw.reset_mock()
        session._tick()
        session.area.tag_redraw.assert_not_called()  # idle does not redraw the viewport
        # A failed replacement must keep the original usable preview and bounds.
        state.imagery = "AERIAL"
        release.set()
        wait_ready()
        assert "timed out" in state.status and "Retry" in state.status
        assert session.textures == retained
        assert session._area() == selected
        assert tuple(getattr(settings, key) for key in ("latitude", "longitude", "width", "height", "sampling_m", "provider", "imagery_provider")) == saved
        # Distant old imagery keeps its real coordinates; small pan tracks view.
        session.view = replace(session.view, latitude=48.85, longitude=2.35)
        assert session._visible_view().latitude == 40.639
        session.view = replace(session.display_view)
        session.view.pan(20, 10)
        assert session._visible_view() is session.view
        # A decode failure cannot be overwritten by a subsequent 'done' event.
        state.imagery = "MAP"
        with patch.object(session, "_texture", side_effect=RuntimeError("decode failed")):
            wait_ready()
        assert "decode failed" in state.status
        assert session.textures == retained
        with tempfile.TemporaryDirectory() as directory:
            corrupt = Path(directory) / "corrupt.png"
            corrupt.write_bytes(b"invalid PNG")
            version = preview.file_identity(corrupt)
            with patch.object(session.preview, "invalidate_image") as reject:
                try:
                    session._texture("MAP", ((15, 0, 0), str(corrupt), version))
                except (RuntimeError, ValueError):
                    pass
                else:
                    raise AssertionError("Blender accepted a corrupt preview file")
                reject.assert_called_once_with("MAP", str(corrupt), version)
        # Viewport dimensions clamp without maximizing or mutating preferences.
        for width, height in ((1000, 750), (400, 320), (230, 240)):
            rect = picker._rect(state, SimpleNamespace(width=width, height=height))
            assert 0 < rect[2] <= width and 0 < rect[3] <= height
        assert (state.preview_width, state.preview_height) == (640, 384)
        sidebar = SimpleNamespace(regions=[SimpleNamespace(type="UI", x=700, width=300),
                                           SimpleNamespace(type="TOOLS", x=0, width=50)])
        bounds = picker._rect(state, session.region, sidebar)
        assert bounds[0] >= 50 and bounds[0] + bounds[2] < 700
        # Clicks outside the map continue to Blender's normal tools.
        context = SimpleNamespace()
        event = SimpleNamespace(type="LEFTMOUSE", value="PRESS", mouse_x=1, mouse_y=1)
        assert session.modal(context, event) == {"PASS_THROUGH"}
        # Repeated revisits cannot grow Blender images without bound, and the
        # displayed texture remains pinned through LRU eviction.
        with patch.object(picker.gpu.texture, "from_image", side_effect=lambda image: object()):
            version = preview.file_identity(path)
            for index in range(60):
                session._texture("MAP", ((15, index, 2), str(path), version))
                session._prune_textures()
        assert len(session.texture_cache) <= 48
        assert session.textures == retained
finally:
    release.set()
    session.preview.close()
    session.search.close()
    session.textures.clear()
    session.pending_textures.clear()
    session.texture_cache.clear()
    for image in session.images: bpy.data.images.remove(image)
    picker.ACTIVE_PICKER = None

assert len(bpy.data.images) == initial_images
print("BLENDLOCATION_PREVIEW_OK: real RNA/images, nonblocking timer, retention, GPU reuse, stale/failure states, selection, compact sizing, cleanup")
