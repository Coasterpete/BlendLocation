"""Opt-in live provider validation; all generated data stays in dist/live-validation."""
import argparse
import importlib
import json
from pathlib import Path
import sys
import time
import types

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "blendlocation_live"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
geo = importlib.import_module(f"{PACKAGE}.geo")
imagery = importlib.import_module(f"{PACKAGE}.imagery")
providers = importlib.import_module(f"{PACKAGE}.providers")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=("USGS", "OHIO"), default="USGS")
    parser.add_argument("--latitude", type=float, default=41.2)
    parser.add_argument("--longitude", type=float, default=-82.7)
    parser.add_argument("--size", type=float, default=5000)
    parser.add_argument("--meters-per-pixel", type=float, default=4)
    parser.add_argument("--terrain", action="store_true")
    args = parser.parse_args()
    area = geo.Area(args.latitude, args.longitude, args.size, args.size)
    output = ROOT / "dist" / "live-validation"
    output.mkdir(parents=True, exist_ok=True)
    plan = imagery.plan_imagery(area, args.meters_per_pixel)
    started = time.monotonic()
    provider = imagery.SITE_PROVIDERS[args.provider](output / args.provider.lower())
    asset = provider.fetch(area, plan, lambda done, total: print(f"Imagery tiles {done}/{total}", flush=True))
    result = {"provider": args.provider, "size_m": args.size, "bounds": area.bounds, "image": str(asset.path),
              "width": asset.width, "height": asset.height, "metadata": asset.metadata,
              "seconds": round(time.monotonic() - started, 2)}
    if args.terrain:
        grid = providers.MapzenTerrariumProvider(output / "terrarium").fetch(area, lambda done, total: print(f"DEM tiles {done}/{total}", flush=True))
        result["terrain"] = {"columns": len(grid.longitudes), "rows": len(grid.latitudes),
                             "minimum_m": min(min(row) for row in grid.elevations),
                             "maximum_m": max(max(row) for row in grid.elevations), "zoom": grid.zoom}
    report = output / f"{args.provider.lower()}-report.json"
    report.write_text(json.dumps(result, indent=2), encoding="utf8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
