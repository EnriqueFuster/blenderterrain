"""User preferences owned by the BlenderTerrain extension."""

from __future__ import annotations

import bpy
from bpy.props import StringProperty


class BLENDERTERRAIN_AddonPreferences(bpy.types.AddonPreferences):
    """Configure downloaded data storage and provider accounts."""

    bl_idname = "blender_terrain"

    cache_directory: StringProperty(
        name="Cache Directory",
        description="Directory for downloaded source data and generated assets",
        subtype="DIR_PATH",
        default="",
    )

    def draw(self, context: bpy.types.Context) -> None:
        """Draw extension preferences."""

        storage = self.layout.box()
        storage.label(text="Cache Directory", icon="FILE_FOLDER")
        storage.prop(self, "cache_directory", text="Folder")
        if not self.cache_directory:
            storage.label(
                text="A cache directory will be required before importing.", icon="INFO"
            )
        from .provider_accounts import draw_provider_account

        draw_provider_account(self.layout, "dgt_cdd")
