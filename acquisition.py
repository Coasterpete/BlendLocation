"""Worker-side acquisition without any Blender API dependency."""
from pathlib import Path
import time

from .imagery import QUALITY, SITE_PROVIDERS, check_cancel, local_raster, plan_imagery
from .providers import provider_from_options
from .terrain import TerrainLimits, plan_terrain, resample_grid


def terrain_preflight(area, options):
    """Same allocation-free plan for operator validation, worker and sidebar."""
    limits = TerrainLimits(options.get("max_terrain_vertices", 1_100_000),
                           options.get("terrain_memory_mb", 1024))
    plan = plan_terrain(area, options["sampling_m"], limits)
    plan.enforce(single_mesh=True)
    provider = provider_from_options(options)
    plan.enforce(provider.plan(area).support_samples, single_mesh=True)
    return plan, provider


def acquire(area, options, mode="IMPORT", progress=lambda fraction, message: None, stop=None):
    grid, asset = None, None
    cache = Path(options["cache_dir"])
    wants_terrain = mode in {"IMPORT", "TERRAIN"}
    wants_imagery = mode in {"IMPORT", "IMAGERY"} and options["imagery_provider"] != "NONE"
    if mode == "IMAGERY" and not wants_imagery:
        raise ValueError("Choose an imagery provider before updating imagery")
    stages, completed = int(wants_terrain) + int(wants_imagery), 0

    def stage_progress(label, offset=0, weight=1):
        last_report = 0.0
        def update(done, total):
            nonlocal last_report
            check_cancel(stop)
            now = time.monotonic()
            # Row-level cancellation stays responsive without filling the modal
            # queue on long, narrow sites with tens of thousands of rows.
            if done not in {0, total} and now - last_report < .05:
                return
            last_report = now
            progress((completed + offset + weight * done / max(total, 1)) / max(stages, 1), f"{label} {done}/{total}")
        return update

    check_cancel(stop)
    if wants_terrain:
        plan, provider = terrain_preflight(area, options)
        for attempt in range(3):
            try:
                grid = provider.fetch(area, stage_progress("Terrain acquisition", weight=.5), stop=stop)
                break
            except RuntimeError:
                check_cancel(stop)
                if attempt == 2:
                    raise
                if stop is not None:
                    stop.wait(2 ** attempt)
                else:
                    time.sleep(2 ** attempt)
        grid = resample_grid(grid, plan, stage_progress("Terrain rows", offset=.5, weight=.5), stop)
        completed += 1
    check_cancel(stop)
    if wants_imagery:
        if options["imagery_provider"] == "LOCAL":
            asset = local_raster(options["local_image"], options["local_crs"], max_megapixels=options["max_megapixels"])
            if not asset.covers(area):
                raise ValueError("Local imagery does not cover the complete site footprint")
        else:
            plan = plan_imagery(area, QUALITY[options["imagery_quality"]], options["max_megapixels"], options["max_requests"])
            provider = SITE_PROVIDERS[options["imagery_provider"]](cache / "site_imagery" / options["imagery_provider"].lower())
            try:
                asset = provider.fetch(area, plan, stage_progress("Imagery tiles"), stop, options["refresh_imagery"])
            except (RuntimeError, ValueError, OSError) as exc:
                check_cancel(stop)
                raise ValueError(f"{options['imagery_provider']} imagery acquisition failed: {exc}. "
                                 "Retry or explicitly select a different imagery source or DEM only.") from exc
    check_cancel(stop)
    progress(1.0, "Acquisition complete; preparing Blender data")
    return grid, asset
