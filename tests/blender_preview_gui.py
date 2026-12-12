"""Opt-in foreground visual check with offline tiles; does not use user files.

blender --factory-startup --online-mode --python tests/blender_preview_gui.py
Close the disposable test window after checking the overlay/sidebar.
"""
import importlib
from pathlib import Path
import sys
import time

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
addon = importlib.import_module(ROOT.name)
addon.register()
picker = importlib.import_module(f"{ROOT.name}.picker")
preview = importlib.import_module(f"{ROOT.name}.preview")
sys.path.insert(0, str(ROOT / "tools"))
from profile_preview import fixture_png

path = ROOT / "dist/preview-gui-tile.png"
path.write_bytes(fixture_png())


class OfflineMap:
    def fetch(self, view, **kwargs):
        for key in view.tiles(): yield key, path


class OfflineAerial:
    def fetch(self, view, **kwargs):
        time.sleep(2)
        raise TimeoutError("Offline test: aerial timed out")
        yield


preview.PROVIDERS = {"MAP": OfflineMap, "AERIAL": OfflineAerial}


def start():
    area = next(a for a in bpy.context.screen.areas if a.type == "VIEW_3D")
    region = next(r for r in area.regions if r.type == "WINDOW")
    area.spaces.active.show_region_ui = True
    settings = bpy.context.scene.blendlocation
    settings.latitude, settings.longitude = 40.639, -82.191
    settings.provider, settings.imagery_provider = "FIXTURE", "NONE"
    settings.unit = "M"
    settings.width, settings.height = 1750, 950
    bpy.ops.wm.save_as_mainfile(filepath=str(ROOT / "dist/BlendLocation Preview QA.blend"))
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.blendlocation.add_location("INVOKE_DEFAULT") == {"RUNNING_MODAL"}
    print("BLENDLOCATION_PREVIEW_GUI_READY: offline, compact, no user profile or scene changes", flush=True)


bpy.app.timers.register(start, first_interval=1)
