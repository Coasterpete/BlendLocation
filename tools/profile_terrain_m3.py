"""Measure the real M3 worker and commit path with offline local raster fixtures."""
import argparse
import importlib
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from profile_terrain import process_working_set_mb


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--spacing", type=int, default=1)
    parser.add_argument("--chunk", type=int, choices=(128, 256, 512), default=256)
    parser.add_argument("--geodeps", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--create-only", action="store_true", help="Compare chunk sizes without site management")
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(args.geodeps.resolve()), str(root.parent)]
    extension = importlib.import_module(root.name)
    extension.register()
    operators, sites = extension.operators, extension.operators.sites
    usgs = importlib.import_module(f"{root.name}.usgs")
    access = importlib.import_module(f"{root.name}.terrain_access")
    np, rasterio, pyproj = usgs.dependencies()
    seconds, memory = {}, {}

    def measure(label, fn, *pos, **kwargs):
        started = perf_counter()
        result = fn(*pos, **kwargs)
        seconds[label] = perf_counter() - started
        return result

    with TemporaryDirectory(prefix="blendlocation-terrain-profile-") as directory:
        folder = Path(directory)
        settings = bpy.context.scene.blendlocation
        settings.latitude, settings.longitude, settings.unit = 40, -80, "M"
        settings.width = settings.height = args.size
        settings.sampling_m, settings.terrain_chunk_cells = str(args.spacing), str(args.chunk)
        settings.provider, settings.imagery_provider = "LOCAL_DEM", "FIXTURE"
        settings.cache_dir = str(folder)
        area = operators.settings_area(settings)
        x, y = pyproj.Transformer.from_crs(4326, 26917, always_xy=True).transform(-80, 40)
        side = (args.size + args.spacing - 1) // args.spacing + 32
        sample = np.arange(side, dtype="float32")
        elevations = 250 + .01 * sample[:, None] + .02 * sample[None, :]
        path = folder / "fixture.tif"
        spacing = args.spacing
        with rasterio.open(path, "w", driver="GTiff", crs=26917, count=1, width=side, height=side,
                           dtype="float32", transform=rasterio.Affine(spacing, 0, x-side*spacing/2,
                                                                       0, -spacing, y+side*spacing/2),
                           tiled=True, blockxsize=128, blockysize=128) as src:
            src.write(elevations, 1)
            src.set_band_unit(1, "meters")
            src.update_tags(VERTICAL_DATUM="NAVD88")
        del elevations
        settings.local_dem = str(path)
        options = operators.options_from_settings(settings)
        acquire = operators.acquire
        memory["before_acquisition"] = process_working_set_mb()
        spool, asset = measure("acquisition", acquire, area, options, streaming=True)
        plan = spool.plan
        disk_mb = sum(path.stat().st_size for path in spool.path.iterdir()) / 1_000_000
        memory["after_acquisition"] = process_working_set_mb()
        job = sites.SiteTransaction(area, "IMPORT", spool=spool, asset=asset)

        def commit(transaction):
            durations = []
            try:
                more = True
                while more:
                    started = perf_counter()
                    more = transaction.step(bpy.context)
                    durations.append(perf_counter() - started)
            finally:
                transaction.close()
            transaction.metrics["median_step"] = median(durations)
            transaction.metrics["steps_over_50_ms"] = sum(duration > .05 for duration in durations)

        measure("commit", commit, job)
        site = job.site
        seconds["create"] = seconds["acquisition"] + seconds["commit"]
        memory["after_create"] = process_working_set_mb()
        stages = dict(job.metrics)
        replacement, segments = {}, None
        if not args.create_only:
            options["terrain_asset"] = sites.stored_asset(site)
            spool, _ = measure("replacement_acquisition", acquire, area, options, "TERRAIN", streaming=True)
            replace = sites.SiteTransaction(area, "TERRAIN", site, spool)
            measure("replacement_commit", commit, replace)
            seconds["replace"] = seconds["replacement_acquisition"] + seconds["replacement_commit"]
            memory["after_replace"] = process_working_set_mb()
            replacement = dict(replace.metrics)
            surface = measure("evaluated_surface", access.SiteSurface, bpy.context, site)
            measure("first_elevation_query", surface.sample, 0, 0)
            measure("100_cached_elevation_queries", lambda: [surface.sample(0, 0) for _ in range(100)])

            segments = measure("contour_intersections", lambda: sum(1 for _ in surface.contour_segments(10)))
            path = folder / "site.blend"
            measure("save", bpy.ops.wm.save_as_mainfile, filepath=str(path))
            measure("reopen", bpy.ops.wm.open_mainfile, filepath=str(path))
            if args.size <= 1000:
                # Cancel through the real consumer after one detached mesh step.
                spool, asset = acquire(area, options, streaming=True)
                cancel = sites.SiteTransaction(area, "IMPORT", spool=spool, asset=asset)
                cancel.step(bpy.context)
                cancel.step(bpy.context)
                stop = Event()
                fake = SimpleNamespace(transaction=cancel, scene=bpy.context.scene, stop=stop)

                def cancel_now():
                    stop.set()
                    assert operators.BLENDLOCATION_OT_import_terrain._consume(fake, bpy.context) == {"CANCELLED"}
                    cancel.close()
                    assert not spool.path.exists()

                measure("cancel_observed_and_rolled_back", cancel_now)
        memory["end"] = process_working_set_mb()
        if not args.create_only:
            settings = bpy.context.scene.blendlocation
            settings.contour_interval = 10
            assert measure("contour_operator_after_reopen", bpy.ops.blendlocation.contours) == {"FINISHED"}
    result = {"blender": bpy.app.version_string, "size_m": args.size, "spacing_m": args.spacing,
              "chunk_cells": args.chunk, "chunks": plan.chunk_count, "lattice_vertices": plan.vertex_count,
              "stored_vertices": plan.stored_vertices, "spool_disk_mb": disk_mb, "seconds": seconds,
              "creation_stages": stages, "replacement_stages": replacement, "contour_segments": segments,
              "working_set_mb_current_and_peak": memory}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print("BLENDLOCATION_M3_PROFILE", json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
