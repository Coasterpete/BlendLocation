"""Profile offline GeoTIFF and Blender scene work in a disposable background session."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import ctypes
import importlib
import json
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

import bpy


def process_working_set_mb():
    if sys.platform != "win32":
        return None, None
    from ctypes import wintypes

    class ProcessMemory(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak", "working_set", "peak_paged", "paged",
                                               "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")]

    memory = ProcessMemory()
    memory.size = ctypes.sizeof(memory)
    process = ctypes.windll.kernel32.GetCurrentProcess
    process.restype = wintypes.HANDLE
    get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
    get_memory.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessMemory), wintypes.DWORD)
    if get_memory(process(), ctypes.byref(memory), memory.size):
        return memory.working_set / 1_000_000, memory.peak / 1_000_000
    return None, None


def peak_working_set_mb():
    return process_working_set_mb()[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=(250, 1000), required=True)
    parser.add_argument("--geodeps", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(args.geodeps.resolve()), str(root.parent)]
    extension = importlib.import_module(root.name)
    extension.register()
    sites, operators = extension.operators.sites, extension.operators
    terrain = importlib.import_module(f"{root.name}.terrain")
    usgs = importlib.import_module(f"{root.name}.usgs")
    imagery = importlib.import_module(f"{root.name}.imagery")
    site_tools = importlib.import_module(f"{root.name}.site_tools")
    np, rasterio, pyproj = usgs.dependencies()
    times = defaultdict(float)

    def measure(label, function, *pos, **kwargs):
        start = perf_counter()
        try:
            return function(*pos, **kwargs)
        finally:
            times[label] += perf_counter() - start

    def watch(owner, name, label):
        function = getattr(owner, name)
        return patch.object(owner, name, lambda *pos, **kw: measure(label, function, *pos, **kw))

    with tempfile.TemporaryDirectory(prefix="blendlocation-terrain-profile-") as directory:
        folder = Path(directory)
        settings = bpy.context.scene.blendlocation
        settings.latitude, settings.longitude = 40, -80
        settings.unit, settings.width, settings.height = "M", args.size, args.size
        area = operators.settings_area(settings)
        plan = terrain.plan_terrain(area, 1)
        x, y = pyproj.Transformer.from_crs(4326, 26917, always_xy=True).transform(-80, 40)
        side = args.size + 32
        sample = np.arange(side, dtype="float32")
        elevations = 250 + .01 * sample[:, None] + .02 * sample[None, :]
        path = folder / "fixture.tif"
        with rasterio.open(path, "w", driver="GTiff", crs=26917, count=1, width=side, height=side,
                           dtype="float32", transform=rasterio.Affine(1, 0, x - side / 2, 0, -1, y + side / 2),
                           tiled=True, blockxsize=128, blockysize=128) as file:
            file.write(elevations, 1)
            file.set_band_unit(1, "meters")
            file.update_tags(VERTICAL_DATUM="NAVD88")
        provider = usgs.LocalGeoTIFFProvider(str(path), 1)
        raster_open = rasterio.open

        class TimedRaster:
            def __init__(self, dataset):
                self.dataset = dataset

            def __enter__(self):
                self.dataset.__enter__()
                return self

            def __exit__(self, *exc):
                return self.dataset.__exit__(*exc)

            def __getattr__(self, name):
                return getattr(self.dataset, name)

            def read(self, *pos, **kwargs):
                return measure("raster_window_decode", self.dataset.read, *pos, **kwargs)

        with ExitStack() as profile:
            profile.enter_context(watch(usgs, "inspect_raster", "header_inspection"))
            profile.enter_context(watch(pyproj.Transformer, "transform", "crs_transform"))
            profile.enter_context(patch.object(rasterio, "open", lambda *pos, **kw: TimedRaster(
                measure("raster_open", raster_open, *pos, **kw))))
            grid = measure("local_raster_total", provider.fetch, area)
        # Reproduce the prior shared acquisition path for the same grid.
        def previous_resample():
            grid.validate()
            return terrain.sample_grid(grid, *plan.coordinates())
        previous = measure("previous_second_resample", previous_resample)
        current = measure("current_exact_lattice_validation", terrain.resample_grid, grid, plan)
        assert previous.elevations == current.elevations and current is grid
        del previous
        asset = imagery.SITE_PROVIDERS["FIXTURE"](folder).fetch(
            area, imagery.plan_imagery(area, 2), lambda *_: None, None)
        with ExitStack() as profile:
            profile.enter_context(watch(sites, "mesh_data", "geometry_preparation"))
            profile.enter_context(watch(sites, "new_mesh", "mesh_total"))
            profile.enter_context(watch(sites, "set_uv", "uv"))
            profile.enter_context(watch(sites, "prepare_imagery", "material_and_image_load"))
            site = measure("synchronous_create", sites.create_site, bpy.context, area, grid, asset, False)
        obj = sites.terrain_for_site(site)
        image = obj.data.materials[0].node_tree.nodes["BlendLocation imagery"].image
        measure("image_pack", image.pack)
        measure("terrain_replacement", sites.replace_terrain, site, grid)
        obj = sites.terrain_for_site(site)
        with watch(operators, "evaluated_triangles", "evaluated_geometry"):
            sample_at, vertices, triangles = measure("bvh_total", operators.terrain_sampler, bpy.context, obj)
        elevation = measure("one_elevation_query", sample_at, 0, 0)[2]
        segments = measure("contours", site_tools.contour_segments, vertices, triangles, 10)
        del sample_at, vertices, triangles
        filepath = folder / "profile.blend"
        measure("save", bpy.ops.wm.save_as_mainfile, filepath=str(filepath))
        measure("reopen", bpy.ops.wm.open_mainfile, filepath=str(filepath))
        times["blender_mesh_commit"] = times["mesh_total"] - times["geometry_preparation"]
        times["bvh_after_evaluation"] = times["bvh_total"] - times["evaluated_geometry"]
        result = {"blender": bpy.app.version_string, "fixture": "offline synthetic GeoTIFF and imagery",
                  "site_size_m": args.size, "vertices": plan.vertex_count, "seconds": dict(times),
                  "peak_process_working_set_mb": peak_working_set_mb(),
                  "center_elevation_m": elevation, "contour_segments": len(segments)}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
        print("BLENDLOCATION_TERRAIN_PROFILE", json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
