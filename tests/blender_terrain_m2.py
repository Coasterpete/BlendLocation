"""Headless M2 GeoTIFF workflow; optional genuine TNM acquisition (--live-usgs)."""
import importlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import bpy

deps = os.environ.get("BLENDLOCATION_TEST_GEODEPS")
if deps:
    sys.path.insert(0,deps)
MODULE = "bl_ext.blendlocation_test.blendlocation"
usgs = importlib.import_module(f"{MODULE}.usgs")
sites = importlib.import_module(f"{MODULE}.sites")
providers = importlib.import_module(f"{MODULE}.providers")
operators = importlib.import_module(f"{MODULE}.operators")
settings = bpy.context.scene.blendlocation
assert settings.bl_rna.properties["provider"].enum_items["MAPZEN"].value == 0
assert settings.bl_rna.properties["provider"].enum_items["FIXTURE"].value == 1
if not deps:
    try:
        usgs.dependencies()
    except ValueError as exc:
        assert "Blender's Python" in str(exc)
        print("BLENDLOCATION_M2_DEPENDENCY_ERROR_OK; raster suite requires --geodeps PATH")
        sys.exit(0)

np,rasterio,pyproj = usgs.dependencies()
geo = importlib.import_module(f"{MODULE}.geo")
area = geo.Area(40,-80,50,50)
output = Path(os.environ["BLENDLOCATION_TEST_DIR"])
path = output/"synthetic-m2-dem.tif"
forward = pyproj.Transformer.from_crs(4326,26917,always_xy=True)
x,y = forward.transform(-80,40)
transform = rasterio.Affine(1,0,x-50,0,-1,y+50)
cols,rows = np.meshgrid(np.arange(100)+.5,np.arange(100)+.5)
values = (100+.1*(cols-50)+.2*(50-rows)).astype("float32")
with rasterio.open(path,"w",driver="GTiff",width=100,height=100,count=1,dtype="float32",crs=26917,
                   transform=transform,nodata=-999999,tiled=True,blockxsize=32,blockysize=32) as dst:
    dst.write(values,1)
    dst.update_tags(VERTICAL_DATUM="NAVD88")
    dst.set_band_unit(1,"meters")
settings.latitude,settings.longitude = 40,-80
settings.unit,settings.width,settings.height = "M",50,50
settings.provider,settings.local_dem,settings.sampling_m = "LOCAL_DEM",str(path),"1"
settings.imagery_provider = "FIXTURE"
settings.cache_dir = str(output/"m2-cache")
assert bpy.ops.blendlocation.import_terrain() == {"FINISHED"}
site = settings.active_site
obj = sites.terrain_for_site(site)
identity,pointer = site["blendlocation_id"],obj.as_pointer()
assert len(obj.data.vertices)==2601
assert site["vertical_datum"]=="NAVD88" and site["native_source_resolution_m"]==-1
assert site["delivered_raster_spacing_m"]==1 and "unverified" in site["dem_upstream_detail"]
assert all(abs(value-1)<1e-8 for value in site["mesh_spacing_xy_m"])
assert site["source_crs"]=="EPSG:26917" and site["elevation_unit"]=="meters"
assert json.loads(site["dem_products"])[0]["datum_evidence"]=="raster CRS/tags"
assert not site["elevation_synthetic"]  # provenance is user-supplied; test data is synthetic
assert abs(obj.data.vertices[1300].co.z-100)<1e-4
assert abs(obj.data.vertices[0].co.x+25)<1e-4 and abs(obj.data.vertices[0].co.y-25)<1e-4
for loop in obj.data.loops:
    vertex = obj.data.vertices[loop.vertex_index]
    uv = obj.data.uv_layers[sites.UV_NAME].data[loop.index].uv
    assert abs(uv.x-(vertex.co.x/50+.5))<1e-5
    assert abs(uv.y-(vertex.co.y/50+.5))<1e-5
bpy.ops.mesh.primitive_cube_add(location=(10,10,120))
independent = bpy.context.object
independent["preserve_me"] = "m2"
obj.location=(3,4,5)
obj["custom_property"]="retained"
obj.modifiers.new("Keep modifier","SOLIDIFY")
settings.sampling_m="2"
assert bpy.ops.blendlocation.import_terrain(mode="TERRAIN")=={"FINISHED"}
assert obj.as_pointer()==pointer and site["blendlocation_id"]==identity
assert tuple(obj.location)==(3,4,5) and obj["custom_property"]=="retained"
assert obj.modifiers.get("Keep modifier") and independent["preserve_me"]=="m2"
assert len(obj.data.vertices)==676 and sites.UV_NAME in obj.data.uv_layers
mesh,revision,products = obj.data,site["terrain_revision"],site["dem_products"]
grid=providers.LocalGeoTIFFProvider(str(path),1).fetch(area)
with patch.object(sites,"set_uv",side_effect=ValueError("M2 injected UV failure")):
    try:
        sites.replace_terrain(site,grid)
    except ValueError:
        pass
    else:
        raise AssertionError("M2 rollback failed")
assert obj.data==mesh and site["terrain_revision"]==revision and site["dem_products"]==products
# Missing raster data must fail in acquisition before terrain replacement.
with rasterio.open(path,"r+") as dst:
    dst.write(np.array([[-999999]],dtype="float32"),1,window=rasterio.windows.Window(50,50,1,1))
try:
    bpy.ops.blendlocation.import_terrain(mode="TERRAIN")
except RuntimeError as exc:
    assert "NoData" in str(exc)
else:
    assert "NoData" in settings.status
assert obj.data==mesh and site["terrain_revision"]==revision
settings.provider="USGS"
checked=usgs.Coverage("NATIVE_1M","Native 1-meter DEM available · 1.000 m · NAVD88")
with patch.object(usgs.USGS3DEPProvider,"check_coverage",return_value=checked):
    assert bpy.ops.blendlocation.import_terrain(mode="DEM_COVERAGE")=={"FINISHED"}
assert "Native 1-meter" in settings.dem_coverage_status
options=operators.options_from_settings(settings)
assert settings.dem_coverage_key==operators.dem_coverage_key(area,options)
settings.usgs_dataset="S1M"
assert settings.dem_coverage_key!=operators.dem_coverage_key(area,operators.options_from_settings(settings))
# Save/reopen the new provenance and source settings in this process; the M1
# smoke suite independently retains its separate-process legacy reopen check.
bpy.ops.wm.save_as_mainfile(filepath=str(output/"m2-site.blend"))
bpy.ops.wm.open_mainfile(filepath=str(output/"m2-site.blend"))
site=next(s for s in sites.all_sites(bpy.context.scene) if s["blendlocation_id"]==identity)
assert json.loads(site["dem_products"])[0]["horizontal_crs"]=="EPSG:26917"
assert site["vertical_datum"]=="NAVD88"
print("BLENDLOCATION_TERRAIN_M2_OK: synthetic GeoTIFF codec, CRS, elevation, UVs, replacement, rollback, coverage UI state, save/reopen")

if "--live-usgs" in sys.argv:
    settings=bpy.context.scene.blendlocation
    settings.provider,settings.usgs_dataset,settings.sampling_m="USGS","PROJECT","1"
    settings.imagery_provider="FIXTURE"  # Synthetic texture isolates DEM alignment testing.
    settings.cache_dir=os.environ.get("BLENDLOCATION_USGS_CACHE_DIR", str(Path(os.environ["BLENDLOCATION_USGS_PROBE_DIR"])/"cache"))
    assert bpy.app.online_access
    assert bpy.ops.blendlocation.import_terrain()=={"FINISHED"}
    site=settings.active_site
    obj=sites.terrain_for_site(site)
    assert site["dem_provider"]=="usgs_3dep" and site["native_source_resolution_m"]==1
    assert site["vertical_datum"]=="NAVD88" and len(obj.data.vertices)==2601
    for loop in obj.data.loops:
        v=obj.data.vertices[loop.vertex_index]
        uv=obj.data.uv_layers[sites.UV_NAME].data[loop.index].uv
        assert abs(uv.x-(v.co.x/50+.5))<1e-5 and abs(uv.y-(v.co.y/50+.5))<1e-5
    output=Path(os.environ["BLENDLOCATION_USGS_PROBE_DIR"])
    report={"provider":site["dem_provider"],"native_resolution_m":site["native_source_resolution_m"],
            "vertices":len(obj.data.vertices),"vertical_datum":site["vertical_datum"],
            "source_crs":site["source_crs"],"products":json.loads(site["dem_products"]),
            "elevation_min_m":site["elevation_min_m"],"elevation_max_m":site["elevation_max_m"],
            "blender":bpy.app.version_string,"python":sys.version,"rasterio":rasterio.__version__,
            "pyproj":pyproj.__version__,"imagery":"synthetic quadrant fixture; no live aerial acquisition"}
    output.mkdir(parents=True,exist_ok=True)
    (output/"blender-report.json").write_text(json.dumps(report,indent=2))
    bpy.ops.wm.save_as_mainfile(filepath=str(output/"usgs-1m-site.blend"))
    print("BLENDLOCATION_USGS_GENUINE_ACQUISITION_OK: live project DEM, verified native 1 m, 2601 vertices, NAVD88, geographic UVs")
