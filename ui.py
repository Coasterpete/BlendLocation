"""Native location, terrain, imagery and site sidebar controls."""
import bpy

from . import operators, picker, sites
from .geo import Area
from .imagery import QUALITY, plan_imagery
from .site_tools import ACRE_M2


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
    bl_label = "BlendLocation 0.3"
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
            box.prop(state, "imagery", expand=True)
            for key in ("latitude", "longitude", "width_m", "height_m"):
                box.prop(state, key)
            box.operator("blendlocation.picker_action", text="Center Map Here").action = "CENTER"
            estimates(box, Area(state.latitude, state.longitude, state.width_m, state.height_m), settings)
            box.label(text=state.status[:68])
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
        layout.prop(settings, "sampling_m")
        site = sites.active_site(context)
        if site:
            acquisition_button(layout, "Replace Source Terrain…", "TERRAIN")
            layout.label(text="Replaces terrain edits; keeps object and modifiers", icon="INFO")
            manage_button(layout, "Select Terrain", "SELECT")
            manage_button(layout, "Toggle Terrain", "TERRAIN")
            layout.label(text=f"Elevation {site.get('elevation_min_m', 0):.1f}–{site.get('elevation_max_m', 0):.1f} m")
            layout.label(text=f"{site.get('dem_columns', 0)} × {site.get('dem_rows', 0)} samples · revision {site.get('terrain_revision', 1)}")
            layout.operator("blendlocation.measure", text="Refresh Elevation Information").action = "INFO"
            layout.label(text=f"Source: {site.get('dem_provider', 'Unknown')}")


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
