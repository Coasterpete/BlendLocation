"""Native location, terrain, imagery and site sidebar controls."""
import textwrap

import bpy

from . import operators, picker, sites
from .geo import Area
from .geocoding import ATTRIBUTION
from .imagery import QUALITY, plan_imagery
from .imagery_history import estimate
from .imagery_catalog import orientation
from .site_tools import ACRE_M2
from .acquisition import terrain_preflight


def acquisition_button(layout, text, mode="IMPORT", icon="MESH_GRID"):
    layout.operator_context = "INVOKE_DEFAULT"
    layout.operator("blendlocation.import_terrain", text=text, icon=icon).mode = mode


def manage_button(layout, text, action):
    layout.operator("blendlocation.manage_site", text=text).action = action


def estimates(layout, area, settings):
    try:
        area.validate()
        layout.label(text=f"{area.width_m:,.0f} × {area.height_m:,.0f} m · {area.width_m * area.height_m / ACRE_M2:,.1f} acres")
        if settings.imagery_provider in {"USGS", "OHIO"}:
            plan = plan_imagery(area, QUALITY[settings.imagery_quality], settings.max_megapixels, settings.max_requests)
            layout.label(text=f"Texture {plan.width:,} × {plan.height:,} · {len(plan.tiles)} output tiles")
            layout.label(text=f"Delivered {plan.meters_per_pixel:.3f} m/px")
        if area.scale_error > .001:
            layout.label(text=f"Local scale variation estimate: {area.scale_error:.2%}", icon="ERROR")
    except ValueError as exc:
        layout.label(text=str(exc)[:70], icon="ERROR")


def imagery_controls(layout, context, area):
    settings = context.scene.blendlocation
    layout.prop(settings, "imagery_provider", text="Provider")
    provider = settings.imagery_provider
    if provider == "NONE":
        return
    if provider == "LOCAL":
        layout.prop(settings, "local_image")
        layout.prop(settings, "local_crs")
        layout.label(text="North-up RGB/RGBA PNG + world file")
    if provider in {"OHIO", "USGS"}:
        acquisition_button(layout, "Refresh Available Imagery", "DISCOVER", "FILE_REFRESH")
        catalog = operators.current_catalog(settings, area)
        if catalog is not None:
            for line in textwrap.wrap(" · ".join(catalog.years) or "No dated coverage", 36):
                layout.label(text=line)
            for warning in catalog.warnings:
                for line in textwrap.wrap(warning, 33):
                    layout.label(text=line, icon="ERROR")
        layout.prop(settings, "acquisition_mode", text="Capture")
        choice = operators.selection(settings)
        if choice and choice.mode == "YEAR":
            layout.prop(settings, "acquisition_year", text="Year")
        elif choice and choice.mode == "DATE":
            layout.prop(settings, "acquisition_date", text="Date")
        elif choice and choice.mode == "RANGE":
            layout.prop(settings, "acquisition_from")
            layout.prop(settings, "acquisition_to")
            layout.label(text="YYYY, YYYY-MM or YYYY-MM-DD")
        layout.prop(settings, "imagery_quality", text="Quality")
        plan = plan_imagery(area, QUALITY[settings.imagery_quality], settings.max_megapixels, settings.max_requests)
        panel = layout.box()
        size = plan.width * plan.height * 3
        peak = plan.estimated_memory_mb
        if not choice:
            panel.label(text="Service mosaic · dates and detail vary")
            if not picker.ACTIVE_PICKER and (settings.imagery_target == "LOCATION" or not sites.active_site(context)):
                acquisition_button(panel, "Check Selection Coverage", "COVERAGE", "WORLD")
        elif catalog is None:
            panel.label(text="Refresh for dates and native detail")
            size = None
        else:
            try:
                items = catalog.select(choice)
                parts = catalog.coverage(items)
                panel.label(text=f"Available · ~{sum(parts.values()):.2%} of site")
                regions = catalog.regions(items)
                for (day, region), share in parts.items():
                    side = orientation(regions[day, region])
                    if len(day) > 12:
                        panel.label(text=day)
                        day = "Mixed"
                    panel.label(text=f"{day} · {region}{' ' + side if side else ''} · {share:.3%}")
                native = sorted({item.native_m for item in items if item.native_m})
                panel.label(text="Native · " + (", ".join(f"{v:g} m" for v in native) or "Unknown"))
                requests, size = estimate(items, plan)
                if any(i.archive for i in items):
                    peak += 48
                    panel.label(text="ZIP source · Rasterio required")
                    panel.label(text="Preview also downloads source tiles")
                panel.label(text=f"Image requests · {requests} / {settings.max_requests}")
                if requests > settings.max_requests:
                    panel.label(text="Over limit · reduce area", icon="ERROR")
            except (RuntimeError, ValueError) as error:
                for line in textwrap.wrap(str(error), 32):
                    panel.label(text=line, icon="INFO")
                size = None
        panel.label(text=f"Delivered · {plan.meters_per_pixel:.3f} m/px · {plan.width} × {plan.height}")
        cost = f"~{size / 1e6:.1f} MB" if size is not None else "Unknown"
        panel.label(text=f"Download {cost} · RAM ~{peak} MB" if size is not None else "Refresh for cost estimates")
        acquisition_button(layout, "Preview Selected Imagery", "PREVIEW", "IMAGE_DATA")
        if operators.PREVIEWS and operators.PREVIEW_KEY == (area.bounds, provider, choice):
            layout.template_icon(icon_value=operators.PREVIEWS["selection"].icon_id, scale=9)
            layout.label(text=operators.PREVIEW_STATUS)
        layout.label(text="Ohio · OGRIP / OSIP" if provider == "OHIO" else "USGS / USDA · NAIP Plus")
    layout.prop(settings, "pack_imagery")
    layout.prop(settings, "imagery_advanced", emboss=False,
                icon="TRIA_DOWN" if settings.imagery_advanced else "TRIA_RIGHT")
    if settings.imagery_advanced:
        advanced = layout.column()
        advanced.prop(settings, "max_megapixels")
        advanced.prop(settings, "max_requests")
        advanced.prop(settings, "refresh_imagery")
        advanced.prop(settings, "cache_dir")


class SidebarPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "BlendLocation"


class BLENDLOCATION_PT_main(SidebarPanel, bpy.types.Panel):
    bl_label = "BlendLocation 0.6"
    bl_idname = "BLENDLOCATION_PT_main"

    def draw(self, context):
        layout, settings = self.layout, context.scene.blendlocation
        layout.prop(settings, "active_site")
        layout.label(text=settings.status[:75])
        if operators.ACTIVE_JOB is not None:
            layout.prop(settings, "progress", slider=True)
            layout.operator("blendlocation.cancel_job", icon="CANCEL")


class BLENDLOCATION_PT_location(SidebarPanel, bpy.types.Panel):
    bl_label = "Location"
    bl_idname = "BLENDLOCATION_PT_location"
    bl_parent_id = "BLENDLOCATION_PT_main"

    def draw(self, context):
        layout, settings = self.layout, context.scene.blendlocation
        layout.enabled = operators.ACTIVE_JOB is None
        layout.operator("blendlocation.add_location", icon="WORLD")
        if picker.ACTIVE_PICKER is not None:
            state = context.window_manager.blendlocation_picker
            box = layout.box()
            row = box.row(align=True)
            row.prop(state, "search_query", text="")
            row.operator("blendlocation.picker_search", text="Search", icon="VIEWZOOM")
            search = picker.ACTIVE_PICKER.search
            for line in textwrap.wrap(state.search_status, width=48):
                box.label(text=line)
            for index, place in enumerate(search.places):
                result = box.operator("blendlocation.picker_result", text=place.label, icon="LINENUMBERS_ON")
                result.index, result.generation = index, search.generation
            box.label(text="Search by Photon")
            box.operator("wm.url_open", text=ATTRIBUTION).url = "https://www.openstreetmap.org/copyright"
            box.prop(state, "imagery", expand=True)
            row = box.row(align=True)
            row.prop(state, "preview_width", text="Map W")
            row.prop(state, "preview_height", text="H")
            for key in ("latitude", "longitude", "width_m", "height_m"):
                box.prop(state, key)
            box.operator("blendlocation.picker_action", text="Center Map Here").action = "CENTER"
            estimates(box, Area(state.latitude, state.longitude, state.width_m, state.height_m), settings)
            for line in textwrap.wrap(state.status, width=48):
                box.label(text=line)
            if not picker.ACTIVE_PICKER.loading:
                box.operator("blendlocation.picker_action", text="Retry Preview", icon="FILE_REFRESH").action = "RETRY"
            try:
                imagery_controls(box.box(), context, picker.ACTIVE_PICKER._area())
            except ValueError as error:
                box.label(text=str(error), icon="ERROR")
            row = box.row(align=True)
            row.operator("blendlocation.picker_action", text="Confirm", icon="CHECKMARK").action = "CONFIRM"
            row.operator("blendlocation.picker_action", text="Import Site", icon="MESH_GRID").action = "IMPORT"
            box.operator("blendlocation.picker_action", text="Cancel", icon="CANCEL").action = "CANCEL"
        else:
            layout.prop(settings, "latitude")
            layout.prop(settings, "longitude")
            row = layout.row(align=True)
            row.prop(settings, "width")
            row.prop(settings, "height")
            layout.prop(settings, "unit")
            try:
                estimates(layout, operators.settings_area(settings), settings)
            except ValueError as exc:
                layout.label(text=str(exc)[:68], icon="ERROR")
            acquisition_button(layout, "Create Geographic Site")


class BLENDLOCATION_PT_terrain(SidebarPanel, bpy.types.Panel):
    bl_label = "Terrain"
    bl_idname = "BLENDLOCATION_PT_terrain"
    bl_parent_id = "BLENDLOCATION_PT_main"

    def draw(self, context):
        layout, settings = self.layout, context.scene.blendlocation
        layout.enabled = operators.ACTIVE_JOB is None
        layout.prop(settings, "provider")
        if settings.provider == "USGS":
            layout.prop(settings, "usgs_dataset")
        elif settings.provider == "LOCAL_DEM":
            layout.prop(settings, "local_dem")
            layout.label(text="Adjacent GeoTIFF paths separated with |")
            layout.prop(settings, "dem_vertical_datum")
            layout.prop(settings, "dem_elevation_unit")
        layout.prop(settings, "sampling_m")
        site = sites.active_site(context)
        try:
            area = sites.area_for_site(site) if site else operators.settings_area(settings)
            options = operators.options_from_settings(settings)
            plan, source = terrain_preflight(area, options, streaming=True)
            layout.label(text=f"{plan.columns:,} × {plan.rows:,} samples · {plan.chunk_count} chunks")
            layout.label(text=f"{plan.stored_vertices:,} mesh vertices incl. shared edges")
            sx, sy = plan.spacing
            layout.label(text=f"Generated mesh spacing: {sx:.3f} × {sy:.3f} m")
            if settings.provider == "USGS":
                layout.label(text=f"Check footprint: {site.name}" if site else "Check footprint: Location")
                layout.label(text=f"{area.latitude:.5f}°, {area.longitude:.5f}° · {area.width_m:g} × {area.height_m:g} m")
                acquisition_button(layout, "Check Native DEM Availability", "DEM_COVERAGE", "WORLD")
                message = (settings.dem_coverage_status if settings.dem_coverage_key == operators.dem_coverage_key(area, options)
                           else "Elevation coverage not checked for this footprint/product/settings")
                for line in textwrap.wrap(message, width=48):
                    layout.label(text=line)
            dem_plan = source.plan(area)
            if dem_plan.source.synthetic:
                layout.label(text="Synthetic fixture; no native ground resolution", icon="INFO")
            else:
                native = dem_plan.source.native_resolution_m
                layout.label(text=f"Native DEM resolution: {native:g} m" if native else
                             "Delivered cells checked during raster inspection" if settings.provider in {"USGS", "LOCAL_DEM"}
                             else "Native DEM resolution: varies / unknown")
                if dem_plan.source.tile_spacing_m:
                    layout.label(text=f"z{dem_plan.zoom} · ~{dem_plan.source.tile_spacing_m:.2f} m tile pixels")
                layout.label(text="Bilinear resampling; no new elevation detail", icon="INFO")
            layout.label(text=f"Terrain estimate: ~{plan.streaming_memory_mb(source.stream_workspace(plan)):,} MB")
            if settings.provider in {"USGS", "LOCAL_DEM"}:
                layout.label(text="Native raster windows refine budget before import")
            layout.label(text="Excludes existing scene, undo and imagery")
        except ValueError as exc:
            box = layout.box()
            box.alert = True
            # Keep warnings readable in the normal narrow sidebar.
            for line in textwrap.wrap(str(exc), width=48):
                box.label(text=line)
        budgets = layout.column()
        budgets.prop(settings, "max_terrain_vertices")
        budgets.prop(settings, "terrain_memory_mb")
        if settings.provider == "MAPZEN":
            budgets.prop(settings, "max_dem_tiles")
        budgets.prop(settings, "terrain_chunk_cells")
        if site:
            acquisition_button(layout, "Replace Source Terrain…", "TERRAIN")
            layout.label(text="Edited meshes and displaced chunks are archived", icon="INFO")
            manage_button(layout, "Select Terrain", "SELECT")
            manage_button(layout, "Toggle Terrain", "TERRAIN")
            layout.label(text=f"Elevation {site.get('elevation_min_m', 0):.1f}–{site.get('elevation_max_m', 0):.1f} m")
            layout.label(text=f"{site.get('dem_columns', 0)} × {site.get('dem_rows', 0)} samples · revision {site.get('terrain_revision', 1)}")
            layout.operator("blendlocation.measure", text="Refresh Elevation Information").action = "INFO"
            layout.label(text=f"Source: {site.get('dem_provider', 'Unknown')}")
            native = site.get("native_source_resolution_m", -1)
            delivered = max(site.get("delivered_raster_spacing_m", -1), site.get("source_tile_spacing_m", -1))
            # Pre-hardening 0.4 sites could store local or 1/3 arc-second
            # delivered cells under the native-resolution key.
            provider = site.get("dem_provider")
            if provider == "local_geotiff" or (provider == "usgs_3dep" and native > 1.01):
                delivered, native = max(delivered, native), -1
            if delivered > 0:
                layout.label(text=f"Delivered source spacing: up to {delivered:.3f} m")
            layout.label(text=f"Stored native source: {native:g} m" if native > 0 else "Stored native source: unknown / varies")
            requested = site.get("requested_sampling_m", -1)
            if requested > 0:
                layout.label(text=f"Stored requested spacing: {requested:g} m")
            spacing = site.get("mesh_spacing_xy_m")
            if spacing is not None:
                layout.label(text=f"Stored mesh spacing: {spacing[0]:.3f} × {spacing[1]:.3f} m")
            upstream = site.get("dem_upstream_detail", "")
            if upstream and provider in {"usgs_3dep", "local_geotiff"}:
                for line in textwrap.wrap(upstream, width=48):
                    layout.label(text=line)
            layout.label(text=f"Datum: {site.get('vertical_datum', 'Unknown')}"[:75])
            layout.label(text="Synthetic elevation" if site.get("elevation_synthetic") else
                         "Resampled elevation" if site.get("elevation_resampled") else "Legacy provider samples / edge interpolation")


class BLENDLOCATION_PT_imagery(SidebarPanel, bpy.types.Panel):
    bl_label = "Imagery"
    bl_idname = "BLENDLOCATION_PT_imagery"
    bl_parent_id = "BLENDLOCATION_PT_main"

    def draw(self, context):
        layout, settings = self.layout, context.scene.blendlocation
        layout.enabled = operators.ACTIVE_JOB is None
        if picker.ACTIVE_PICKER is not None:
            layout.label(text="Use the imagery controls in Add Location")
            return
        site = sites.active_site(context)
        if site:
            layout.prop(settings, "imagery_target", expand=True)
        try:
            imagery_controls(layout, context, operators.imagery_area(context))
        except ValueError as error:
            layout.label(text=str(error), icon="ERROR")
        if settings.imagery_provider != "NONE":
            if site and settings.imagery_target == "SITE":
                acquisition_button(layout, "Import / Replace Site Imagery", "IMAGERY", "IMAGE_DATA")
            else:
                acquisition_button(layout, "Create Site With Imagery")
        if site and site.get("imagery_asset"):
            asset = sites.stored_asset(site)
            info = layout.box()
            info.label(text="Active site imagery", icon="IMAGE_DATA")
            info.label(text=f"{asset.width:,} × {asset.height:,} pixels · {asset.crs}")
            if asset.metadata.get("native_m"):
                scales = sorted({f"{v:g} m" for v in asset.metadata["native_m"]})
                info.label(text="Native · " + ", ".join(scales))
            if "meters_per_pixel" in asset.metadata:
                info.label(text=f"Delivered · {asset.metadata['meters_per_pixel']:.3f} m/px")
            if "coverage_fraction" in asset.metadata:
                info.label(text=f"Valid pixels · {asset.metadata['coverage_fraction']:.4%}")
            parts = {}
            for entry in asset.metadata.get("contributions", []):
                key = (entry["acquisition"], entry["region"])
                parts[key] = parts.get(key, 0) + entry["pixels"]
            for (day, region), pixels in parts.items():
                for line in textwrap.wrap(f"{day} · {region} · {pixels / (asset.width*asset.height):.3%}", 34):
                    info.label(text=line)
            for line in textwrap.wrap(asset.metadata.get("attribution", "Local imagery"), 34):
                info.label(text=line)
            manage_button(info, "Toggle Imagery", "IMAGERY")
            manage_button(info, "Pack Site Imagery Now", "PACK")
        layout.label(text="View in Material Preview or Rendered", icon="INFO")


class BLENDLOCATION_PT_site(SidebarPanel, bpy.types.Panel):
    bl_label = "Site"
    bl_idname = "BLENDLOCATION_PT_site"
    bl_parent_id = "BLENDLOCATION_PT_main"

    def draw(self, context):
        layout, settings = self.layout, context.scene.blendlocation
        layout.enabled = operators.ACTIVE_JOB is None
        layout.prop(settings, "site_name")
        site = sites.active_site(context)
        if not site:
            layout.label(text="Select a site to manage its data")
            return
        manage_button(layout, "Rename Site", "RENAME")
        manage_button(layout, "Load Site Footprint into Location", "SETTINGS")
        manage_button(layout, "Link Selected Objects to Development", "DEVELOPMENT")
        manage_button(layout, "Toggle References / Boundaries", "REFERENCES")
        area = sites.area_for_site(site)
        layout.label(text=f"Origin {area.latitude:.6f}°, {area.longitude:.6f}°")
        layout.label(text=f"{area.width_m:,.0f} × {area.height_m:,.0f} m · X east / Y north")
        box = layout.box()
        box.label(text="Editable boundaries")
        box.prop(settings, "boundary_space")
        box.prop(settings, "boundary_coordinates")
        box.operator("blendlocation.boundary")
        box.operator("blendlocation.measure", text="Measure Edited Boundary").action = "BOUNDARY"
        box = layout.box()
        box.label(text="Actual terrain measurements")
        box.prop(settings, "measurement_units")
        box.prop(settings, "point_space")
        for key in ("point_a_x", "point_a_y", "point_b_x", "point_b_y"):
            box.prop(settings, key)
        box.operator("blendlocation.measure").action = "POINTS"
        box.operator("blendlocation.measure", text="Elevation at 3D Cursor").action = "CURSOR"
        if site.get("measurement_display"):
            box.label(text=site["measurement_display"][:95])
        layout.prop(settings, "contour_interval")
        layout.prop(settings, "reference_offset")
        layout.operator("blendlocation.contours")
        layout.label(text="WGS84 local approximation; not survey grade", icon="INFO")


CLASSES = (BLENDLOCATION_PT_main, BLENDLOCATION_PT_location, BLENDLOCATION_PT_terrain,
           BLENDLOCATION_PT_imagery, BLENDLOCATION_PT_site)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
