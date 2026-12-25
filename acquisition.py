"""Worker-side acquisition without any Blender API dependency."""
from pathlib import Path
from contextlib import closing
import time

from .imagery import QUALITY, SITE_PROVIDERS, check_cancel, local_raster, plan_imagery
from .imagery_mosaic import fetch_selected
from .providers import provider_from_options
from .terrain import DEFAULT_CHUNK_CELLS, DEFAULT_SITE_MEMORY_MB, DEFAULT_SITE_VERTICES, TerrainLimits, plan_terrain, resample_grid
from .terrain_buffers import TerrainSpool


def terrain_preflight(area, options, *, streaming=False):
    """Same allocation-free plan for operator validation, worker and sidebar."""
    limits = TerrainLimits(options.get("max_terrain_vertices", DEFAULT_SITE_VERTICES if streaming else 1_100_000),
                           options.get("terrain_memory_mb", DEFAULT_SITE_MEMORY_MB if streaming else 1024),
                           options.get("chunk_cells", DEFAULT_CHUNK_CELLS))
    plan = plan_terrain(area, options["sampling_m"], limits)
    provider = provider_from_options(options)
    if streaming:
        plan.enforce_streaming()
        plan.enforce_streaming(provider.stream_workspace(plan))
    else:
        plan.enforce(single_mesh=True)
        plan.enforce(provider.plan(area).support_samples, single_mesh=True)
    return plan, provider


def acquire(area, options, mode="IMPORT", progress=lambda fraction, message: None, stop=None, *, streaming=False):
    grid, asset = None, None
    cache = Path(options["cache_dir"])
    wants_terrain = mode in {"IMPORT", "TERRAIN"}
    wants_imagery = mode in {"IMPORT", "IMAGERY", "PREVIEW"} and options["imagery_provider"] != "NONE"
    if mode in {"IMAGERY", "PREVIEW"} and not wants_imagery:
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
    if wants_terrain and not streaming:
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
            scale = QUALITY[options["imagery_quality"]]
            if mode == "PREVIEW":
                scale = min(100, max(scale, max(area.width_m, area.height_m) / 512))
            plan = plan_imagery(area, scale, options["max_megapixels"], options["max_requests"])
            provider = SITE_PROVIDERS[options["imagery_provider"]](cache / "site_imagery" / options["imagery_provider"].lower())
            try:
                if mode == "PREVIEW":
                    provider.permissions.require("preview")
                elif options.get("pack_imagery", True):
                    provider.permissions.require("pack")
                provider.permissions.require("cache")
                selection = options.get("selection")
                if selection:
                    catalog = options.get("catalog")
                    if catalog is None:
                        catalog = provider.discover(area, stop, stage_progress("Discovering acquisitions"))
                    asset = fetch_selected(provider, catalog, selection, area, plan, options["max_requests"],
                                           stage_progress("Imagery"), stop, options["refresh_imagery"])
                else:
                    asset = provider.fetch(area, plan, stage_progress("Imagery tiles"), stop, options["refresh_imagery"])
            except (RuntimeError, ValueError, OSError) as exc:
                check_cancel(stop)
                raise ValueError(f"{options['imagery_provider']} imagery acquisition failed: {exc}. "
                                 "Retry or explicitly select a different imagery source or DEM only.") from exc
        completed += 1
    if wants_terrain and streaming:
        grid = _prepare_terrain(area, options, asset or options.get("terrain_asset"), stage_progress("Terrain windows"), stop)
    try:
        check_cancel(stop)
        progress(1.0, "Acquisition complete; preparing Blender data")
    except BaseException:
        if streaming and grid is not None:
            grid.close()
        raise
    return grid, asset


def _prepare_terrain(area, options, asset, progress, stop):
    started = time.perf_counter()
    plan, provider = terrain_preflight(area, options, streaming=True)
    planning = time.perf_counter() - started
    for attempt in range(3):
        spool = TerrainSpool(plan, asset is not None)
        spool.metrics["planning"] = planning
        started = time.perf_counter()
        try:
            with closing(provider.iter_windows(plan, stop=stop, metrics=spool.metrics)) as windows:
                for index, (expected, (chunk, grid)) in enumerate(zip(plan.chunks(), windows, strict=True)):
                    check_cancel(stop)
                    if chunk != expected:
                        raise ValueError("Provider returned a terrain window out of order")
                    spool.append(index, chunk, grid, asset, stop)
                    progress(index + 1, plan.chunk_count)
                    del grid
            spool.metrics["terrain_acquisition"] = time.perf_counter() - started
            return spool
        except BaseException as exc:
            spool.close()
            check_cancel(stop)
            # Retain the existing bounded retry policy for transient tile I/O.
            if options["provider"] != "MAPZEN" or not isinstance(exc, RuntimeError) or attempt == 2:
                raise
            if stop is not None:
                stop.wait(2 ** attempt)
            else:
                time.sleep(2 ** attempt)
