"""Native location, terrain, imagery and site sidebar controls."""
import bpy

from . import operators, picker, sites
from .geo import Area
from .geocoding import ATTRIBUTION
from .imagery import QUALITY, plan_imagery
from .site_tools import ACRE_M2
from .terrain import TerrainLimits, plan_terrain
from .providers import provider_from_options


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
            layout.label(text=f"Texture {plan.width:,} × {plan.height:,} · {len(plan.tiles)} requests")
            layout.label(text=f"Effective {plan.meters_per_pixel:.2f} m/px · ~{plan.estimated_memory_mb} MB working memory")
        if area.scale_error > .001:
            layout.label(text=f"Local scale variation estimate: {area.scale_error:.2%}", icon="ERROR")
    except ValueError as exc:
        layout.label(text=str(exc)[:70], icon="ERROR")


class SidebarPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "BlendLocation"


class BLENDLOCATION_PT_main(SidebarPanel, bpy.types.Panel):
    bl_label = "BlendLocation 0.4"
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
            import textwrap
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
            plan = plan_terrain(area, float(settings.sampling_m),
                                TerrainLimits(settings.max_terrain_vertices, settings.terrain_memory_mb))
            layout.label(text=f"Requested mesh: {plan.columns:,} × {plan.rows:,} · {plan.vertex_count:,} vertices")
            sx, sy = plan.spacing
            layout.label(text=f"Generated mesh spacing: {sx:.3f} × {sy:.3f} m")
            options = operators.options_from_settings(settings)
            if settings.provider == "USGS":
                import textwrap
                layout.label(text=f"Check footprint: {site.name}" if site else "Check footprint: Location")
                layout.label(text=f"{area.latitude:.5f}°, {area.longitude:.5f}° · {area.width_m:g} × {area.height_m:g} m")
                acquisition_button(layout, "Check Native DEM Availability", "DEM_COVERAGE", "WORLD")
                message = (settings.dem_coverage_status if settings.dem_coverage_key == operators.dem_coverage_key(area, options)
                           else "Elevation coverage not checked for this footprint/product/settings")
                for line in textwrap.wrap(message, width=48):
                    layout.label(text=line)
            source = provider_from_options(options)
            dem_plan = source.plan(area)
            source_samples = dem_plan.support_samples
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
            layout.label(text=f"Terrain estimate: ~{plan.estimated_memory_mb(source_samples):,} MB")
            if settings.provider in {"USGS", "LOCAL_DEM"}:
                layout.label(text="Native raster windows refine budget before import")
            layout.label(text="Excludes existing scene, undo and imagery")
            plan.enforce(source_samples, single_mesh=True)
        except ValueError as exc:
            box = layout.box()
            box.alert = True
            # Keep warnings readable in the normal narrow sidebar.
            import textwrap
            for line in textwrap.wrap(str(exc), width=48):
                box.label(text=line)
        budgets = layout.column()
        budgets.prop(settings, "max_terrain_vertices")
        budgets.prop(settings, "terrain_memory_mb")
        if settings.provider == "MAPZEN":
            budgets.prop(settings, "max_dem_tiles")
        layout.label(text="Single mesh: 1,100,000 vertex safety ceiling")
        if site:
            acquisition_button(layout, "Replace Source Terrain…", "TERRAIN")
            layout.label(text="Replaces terrain edits; keeps object and modifiers", icon="INFO")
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
                import textwrap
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
        layout.prop(settings, "imagery_provider")
        if settings.imagery_provider == "LOCAL":
            layout.prop(settings, "local_image")
            layout.prop(settings, "local_crs")
            layout.label(text="North-up RGB/RGBA PNG + .pgw or .wld")
        elif settings.imagery_provider in {"USGS", "OHIO"}:
            layout.prop(settings, "imagery_quality")
            layout.prop(settings, "max_megapixels")
            layout.prop(settings, "max_requests")
            acquisition_button(layout, "Check Selection Coverage", "COVERAGE", "WORLD")
        layout.label(text=settings.coverage_status[:76])
        layout.prop(settings, "pack_imagery")
        layout.prop(settings, "refresh_imagery")
        layout.prop(settings, "cache_dir")
        if sites.active_site(context):
            acquisition_button(layout, "Import / Replace Site Imagery", "IMAGERY", "IMAGE_DATA")
            site = sites.active_site(context)
            if site.get("imagery_asset"):
                manage_button(layout, "Toggle Imagery", "IMAGERY")
                manage_button(layout, "Pack Site Imagery Now", "PACK")
                asset = sites.stored_asset(site)
                layout.label(text=asset.metadata.get("attribution", "Local imagery")[:85])
                layout.label(text=f"{asset.width:,} × {asset.height:,} pixels · {asset.crs}")
        layout.label(text="Use Material Preview or Rendered viewport", icon="INFO")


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
