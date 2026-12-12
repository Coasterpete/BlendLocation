"""Opt-in real USGS acquisition diagnostic, independent of bpy.

Run in an interpreter with Rasterio/pyproj installed. Results are actual acquired
DEM samples, not a fixture or an independent survey-accuracy verification.
"""
import argparse
from dataclasses import asdict
import importlib
import json
from pathlib import Path
import sys
import types


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latitude",type=float,default=40)
    parser.add_argument("--longitude",type=float,default=-80)
    parser.add_argument("--width",type=float,default=50)
    parser.add_argument("--height",type=float,default=50)
    parser.add_argument("--sampling",type=int,default=1,choices=(1,2,5,10,25,90))
    parser.add_argument("--dataset",default="PROJECT",choices=("PROJECT","S1M","10M"))
    parser.add_argument("--output",type=Path,default=Path("dist/terrain-m2-live-report.json"))
    parser.add_argument("--cache",type=Path,default=Path("dist/usgs-cache"))
    args=parser.parse_args()
    package=types.ModuleType("blendlocation_probe")
    package.__path__=[str(Path(__file__).resolve().parents[1])]
    sys.modules[package.__name__]=package
    usgs=importlib.import_module(f"{package.__name__}.usgs")
    geo=importlib.import_module(f"{package.__name__}.geo")
    area=geo.Area(args.latitude,args.longitude,args.width,args.height)
    grid=usgs.USGS3DEPProvider(args.cache,args.sampling,args.dataset).fetch(area)
    _,rasterio,pyproj=usgs.dependencies()
    result={"status":"genuine acquisition", "area":asdict(area), "bounds":area.bounds,
            "columns":len(grid.longitudes),"rows":len(grid.latitudes),"source":asdict(grid.source),
            "notices":grid.notices,"elevation_min_m":min(map(min,grid.elevations)),
            "elevation_max_m":max(map(max,grid.elevations)),
            "center_elevation_m":grid.elevations[len(grid.latitudes)//2][len(grid.longitudes)//2],
            "python":sys.version,"rasterio":rasterio.__version__,"gdal":rasterio.__gdal_version__,"pyproj":pyproj.__version__}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,indent=2),encoding="utf8")
    print(f"Acquired {result['columns']} x {result['rows']} samples; native resolution {grid.source.native_resolution_m}; "
          f"{grid.source.vertical_datum}; report {args.output.resolve()}")


if __name__=="__main__":
    main()
