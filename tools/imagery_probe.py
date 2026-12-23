"""Opt-in live inventory of a site. Pixel acquisition requires --fetch."""
import argparse
import importlib
import json
from pathlib import Path
import sys
import types


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latitude", type=float, default=40.9074583333)
    parser.add_argument("--longitude", type=float, default=-82.1340583333)
    parser.add_argument("--width", type=float, default=3000)
    parser.add_argument("--height", type=float, default=3000)
    parser.add_argument("--provider", choices=("OHIO", "USGS"), default="OHIO")
    parser.add_argument("--output", type=Path, default=Path("dist/imagery-m1-live"))
    parser.add_argument("--fetch", help="latest, YYYY or YYYY-MM-DD. ZIP selections can transfer up to 768 MB")
    args = parser.parse_args()
    package = types.ModuleType("blendlocation_probe")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    sys.modules[package.__name__] = package
    imagery = importlib.import_module(package.__name__ + ".imagery")
    geo = importlib.import_module(package.__name__ + ".geo")
    catalog = importlib.import_module(package.__name__ + ".imagery_catalog")
    history = importlib.import_module(package.__name__ + ".imagery_history")
    mosaic = importlib.import_module(package.__name__ + ".imagery_mosaic")
    area = geo.Area(args.latitude, args.longitude, args.width, args.height)
    plan = imagery.plan_imagery(area, 1)
    provider = imagery.SITE_PROVIDERS[args.provider](args.output / args.provider.lower())
    inventory = provider.discover(area)
    report = {"bounds": area.bounds, "provider": args.provider, "attribution": provider.attribution,
              "warnings": inventory.warnings, "years": {}, "days": inventory.days,
              "datasets": [i.provenance() for i in inventory.items]}
    for year in inventory.years:
        try:
            items = inventory.select(catalog.Selection("YEAR", year=year))
        except imagery.ImageryUnavailable:
            continue
        parts = inventory.coverage(items)
        reads, size = history.estimate(items, plan)
        print(f"{year}  {sum(parts.values()):.3%}  {reads} image reads  ~{size/1e6:.1f} MB")
        report["years"][year] = {"contributions": [[*key, part] for key, part in parts.items()],
                                "approximate_fraction": sum(parts.values()), "reads": reads, "bytes": size}
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / (provider.id.lower() + "-inventory.json")
    path.write_text(json.dumps(report, indent=2), encoding="utf8")
    print(path.resolve())
    if args.fetch:
        value = args.fetch
        selection = (catalog.Selection() if value == "latest" else
                     catalog.Selection("YEAR", year=value) if len(value) == 4 else
                     catalog.Selection("DATE", day=value))
        asset = mosaic.fetch_selected(provider, inventory, selection, area, plan, 64,
                                      lambda i, n: print(f"{i}/{n}", flush=True), None)
        print(f"Valid pixels {asset.metadata['coverage_fraction']:.6%} · {asset.path}")


if __name__ == "__main__":
    main()
