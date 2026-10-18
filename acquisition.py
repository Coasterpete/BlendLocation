"""Worker-side acquisition without any Blender API dependency."""
from pathlib import Path
import time

from .imagery import QUALITY, SITE_PROVIDERS, check_cancel, local_raster, plan_imagery
from .providers import FixtureProvider, MapzenTerrariumProvider


def acquire(area, options, mode="IMPORT", progress=lambda fraction, message: None, stop=None):
    grid, asset = None, None
    cache = Path(options["cache_dir"])
    wants_terrain = mode in {"IMPORT", "TERRAIN"}
    wants_imagery = mode in {"IMPORT", "IMAGERY"} and options["imagery_provider"] != "NONE"
    if mode == "IMAGERY" and not wants_imagery:
        raise ValueError("Choose an imagery provider before updating imagery")
    stages, completed = int(wants_terrain) + int(wants_imagery), 0

    def stage_progress(label):
        def update(done, total):
            check_cancel(stop)
            progress((completed + done / max(total, 1)) / max(stages, 1), f"{label} {done}/{total}")
        return update

    check_cancel(stop)
    if wants_terrain:
        provider = (MapzenTerrariumProvider(cache / "terrarium", options["sampling_m"])
                    if options["provider"] == "MAPZEN" else FixtureProvider())
        for attempt in range(3):
            try:
                grid = provider.fetch(area, stage_progress("Terrain tiles"))
                break
            except RuntimeError:
                check_cancel(stop)
                if attempt == 2:
                    raise
                if stop is not None:
                    stop.wait(2 ** attempt)
                else:
                    time.sleep(2 ** attempt)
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
            asset = provider.fetch(area, plan, stage_progress("Imagery tiles"), stop, options["refresh_imagery"])
    check_cancel(stop)
    progress(1.0, "Acquisition complete; preparing Blender data")
    return grid, asset
