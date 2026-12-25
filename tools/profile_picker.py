"""Compare saved/current production picker timers in Blender, entirely offline.

blender --factory-startup --background --python tools/profile_picker.py -- \
  --baseline dist/preview-baseline --output dist/preview-picker-comparison.json
Omit --background to measure actual GPU texture creation too.
"""
import argparse
from collections import OrderedDict, deque
from dataclasses import replace
import importlib
import json
from pathlib import Path
import queue
import sys
import threading
import time
import types
from unittest.mock import patch

import bpy
import gpu

sys.path.insert(0, str(Path(__file__).resolve().parent))
from profile_preview import fixture_png


def measure(source, name, fixture):
    root = Path(__file__).resolve().parents[1]
    package = types.ModuleType(name)
    package.__path__ = [str(source.resolve()), str(root)]
    sys.modules[name] = package
    picker = importlib.import_module(f"{name}.picker")
    MapView = importlib.import_module(f"{name}.map_math").MapView
    cls = picker.BLENDLOCATION_OT_add_location
    Harness = type("ProfileHarness", (), {key: getattr(cls, key) for key in
                   ("_tick", "_view_key", "_area", "_set_area", "_fetch", "_texture", "_prune_textures") if hasattr(cls, key)})
    session = Harness()
    state = types.SimpleNamespace(latitude=40.639, longitude=-82.191, width_m=1750, height_m=950,
                                  imagery="MAP", command="", status="", search_status="",
                                  preview_width=768, preview_height=512)
    session.wm = types.SimpleNamespace(blendlocation_picker=state)
    session.region = types.SimpleNamespace(width=816, height=652)
    session.area = types.SimpleNamespace(tag_redraw=lambda: None)
    session.search = types.SimpleNamespace(poll=lambda: None, status="")
    session.view = MapView(state.latitude, state.longitude, 15, 768, 512)
    session.images, session.textures = [], {}
    entered = threading.Event()
    calls = []
    class Map:
        def fetch(self, view, **kwargs):
            for key in view.tiles():
                calls.append("cached_tile")
                yield key, fixture
    class Aerial:
        def fetch(self, view, **kwargs):
            entered.set()
            time.sleep(1)  # controlled blocked request, independent of network
            yield "aerial", fixture
    if name == "before":
        picker.PROVIDERS = {"MAP": Map, "AERIAL": Aerial}
        session.results = queue.Queue()
        session.worker = session.stop_worker = None
        session.generation = 0
        session.last_view = None
        session.last_change = 0
    else:
        preview = importlib.import_module(f"{name}.preview")
        session.preview = preview.PreviewLoader({"MAP": Map(), "AERIAL": Aerial()})
        session.texture_cache, session.preview_timings = OrderedDict(), deque(maxlen=80)
        session.pending_textures = {}
        session.display_view, session.display_provider = None, "MAP"
        session.upload_error, session.loading = None, True
    ticks, image_loads = [], []
    first_visible = None
    real_load = bpy.data.images.load
    def load(*args, **kwargs):
        start = time.perf_counter()
        result = real_load(*args, **kwargs)
        image_loads.append(time.perf_counter() - start)
        return result
    class Images:
        remove = staticmethod(bpy.data.images.remove)
        def __contains__(self, key): return key in bpy.data.images
    images = Images()
    images.load = load
    proxy = types.SimpleNamespace(data=types.SimpleNamespace(images=images))
    def tick():
        nonlocal first_visible
        start = time.perf_counter()
        session._tick()
        end = time.perf_counter()
        ticks.append(end - start)
        if first_visible is None and (session.textures or getattr(session, "pending_textures", None)):
            first_visible = end
    def wait(predicate, timeout=3):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            tick()
            if predicate(): return
            time.sleep(getattr(picker, "TIMER_INTERVAL", .12))
        raise RuntimeError(f"Picker did not settle: {state.status}")
    try:
        with patch.object(picker, "bpy", proxy):
            initial_start = time.perf_counter()
            wait(lambda: state.status == "Map ready")
            cold = time.perf_counter() - initial_start
            state.imagery = "AERIAL"
            wait(entered.is_set)
            state.imagery = "MAP"
            loads_before = len(image_loads)
            start = time.perf_counter()
            tick()
            retained = bool(session.textures)
            wait(lambda: state.status == "Map ready")
            switch = time.perf_counter() - start
        report = {"initial_cached_map_ready_s": cold, "first_cached_image_s": first_visible - initial_start,
                  "map_after_blocked_aerial_s": switch,
                  "previous_preview_retained": retained, "map_revisit_image_loads": len(image_loads) - loads_before,
                  "total_image_load_s": sum(image_loads), "max_timer_s": max(ticks), "ticks": len(ticks),
                  "gpu_stubbed": bpy.app.background, "tile_count": len(session.view.tiles())}
        if name != "before": report["texture_cache_hits"] = sum(item["texture_hit"] for item in session.preview_timings)
        return report
    finally:
        if name != "before": session.preview.close()
        elif session.stop_worker: session.stop_worker.set()
        session.textures.clear()
        if name != "before": session.pending_textures.clear(); session.texture_cache.clear()
        for image in session.images: bpy.data.images.remove(image)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    fixture = (args.output.parent / "preview-profile-256.png").resolve()
    fixture.parent.mkdir(parents=True, exist_ok=True)
    fixture.write_bytes(fixture_png())
    # Warm shared codec/driver initialization equally for both implementations;
    # report that one-off cost separately from the steady-state timer budget.
    start = time.perf_counter()
    image = bpy.data.images.load(str(fixture), check_existing=False)
    image.pixels[0]
    if not bpy.app.background:
        texture = gpu.texture.from_image(image)
        del texture
    initialization_s = time.perf_counter() - start
    bpy.data.images.remove(image)
    if bpy.app.background:
        with patch.object(gpu.texture, "from_image", side_effect=lambda image: object()):
            result = {"before": measure(args.baseline, "before", fixture),
                      "after": measure(Path(__file__).resolve().parents[1], "after", fixture)}
    else:
        result = {"before": measure(args.baseline, "before", fixture),
                  "after": measure(Path(__file__).resolve().parents[1], "after", fixture)}
    result["codec_gpu_initialization_s"] = initialization_s
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    print(json.dumps(result, indent=2), flush=True)
    bpy.context.preferences.view.use_save_prompt = False
    bpy.ops.wm.quit_blender()


if __name__ == "__main__": main()
