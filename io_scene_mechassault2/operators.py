"""Blender 5.2 Import operators, FileHandlers, and MGF Archive Browser operators."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import traceback
from typing import Iterable, Iterator, List, Optional, Tuple

import bpy
from bpy.props import BoolProperty, CollectionProperty, FloatProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from .formats.gr2 import parse_gr2
from .formats.index_cache import (
    BROWSER_CATEGORIES,
    SourceIndex,
    clear_index_cache,
    load_cached_index,
    load_state,
    record_last_source,
    scan_or_load_index,
)
from .formats.map_wdf import TemplateCatalog, load_map
from .formats.mgf import ArchiveSet, AssetSource, infer_game_files_dir, open_game_archives
from .formats.xiso import is_xiso_file
from .formats.mgic_texture import decode_mgic_texture
from .formats.model import AnimClipRef, ModelLoadOptions, load_model, parse_animation_set
from .formats.text_utils import file_name, file_stem, normalize_path
from .importers.animation_builder import MA2_SCALE_PROP, build_armature, build_clips
from .importers.map_builder import MapImportSettings, build_map_in_blender
from .importers.model_builder import ModelImportSettings, build_model_in_blender
from .importers.texture_builder import TextureLibrary, rgba_to_blender_image
from .preferences import get_preferences


# ---------------------------------------------------------------------------
# Opening sources
# ---------------------------------------------------------------------------

def _open_archives(source_path: Path, level_mgf: str = "") -> ArchiveSet:
    """Open every archive of a game folder, .mgf or Xbox image, the level archive `level_mgf` first."""
    iso_slices = None
    if source_path.is_file() and is_xiso_file(source_path):
        cached = load_cached_index(source_path)
        if cached is not None and cached.iso_mgfs:
            iso_slices = [(s.name, s.offset, s.size) for s in cached.iso_mgfs]
    return open_game_archives(source_path, level_mgf=level_mgf or None, iso_mgf_entries=iso_slices)


def _existing_path(raw: str) -> Optional[Path]:
    if not raw:
        return None
    p = Path(bpy.path.abspath(raw)).expanduser()
    return p if p.exists() else None


@contextmanager
def _source_for_file(filepath: str, context: bpy.types.Context) -> Iterator[Tuple[AssetSource, str]]:
    """The loose files around `filepath` backed by the game's archives, and the file's path within them."""
    fp = Path(filepath).resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"No such file: {fp}")
    prefs = get_preferences(context)
    archives_at = (
        (_existing_path(prefs.game_files_dir) if prefs else None)
        or _existing_path(load_state().last_source)
        or infer_game_files_dir(fp)
    )

    # Infer disk root if inside Models/ or Missions/ or Multiplay/ etc.
    disk_root = fp.parent
    rel_path = fp.name
    parts_low = [p.lower() for p in fp.parts]
    for anchor in ("models", "texture_dump", "envmaps", "missions", "multiplay", "roads", "specialeffects"):
        if anchor in parts_low:
            idx = len(parts_low) - 1 - parts_low[::-1].index(anchor)
            disk_root = Path(*fp.parts[:idx])
            rel_path = normalize_path(fp.relative_to(disk_root).as_posix())
            break

    # A map's own archive is named after its .wdf and must win over the other levels' archives
    archives = _open_archives(archives_at, level_mgf=f"{fp.stem}.mgf") if archives_at is not None else None
    try:
        yield AssetSource(archive_set=archives, disk_root=disk_root), rel_path
    finally:
        if archives is not None:
            archives.close()


# ---------------------------------------------------------------------------
# Imports shared by the File menu and the browser
# ---------------------------------------------------------------------------

def _make_active(context: bpy.types.Context, obj: bpy.types.Object) -> None:
    for other in context.selected_objects:
        other.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


def _import_model(
    context: bpy.types.Context,
    source: AssetSource,
    path: str,
    options: ModelLoadOptions,
    settings: ModelImportSettings,
) -> Tuple[str, List[str]]:
    mdef = load_model(source, path, options)
    root = build_model_in_blender(mdef, source, TextureLibrary(source, pack=settings.pack_textures), settings)
    _make_active(context, root)
    rig = f"; rig and clips from {mdef.wrapper_path}" if mdef.wrapper_path else ""
    return f"Imported {mdef.path} ({len(mdef.meshes)} sub-meshes){rig}", mdef.warnings


def _import_animation(
    context: bpy.types.Context,
    source: AssetSource,
    path: str,
    scale: float,
    fps: float = 30.0,
    use_active_armature: bool = True,
    create_armature: bool = True,
) -> Tuple[str, List[str]]:
    """Import a .gr2, or every clip of an .anm set, onto the active armature or a new one."""
    if path.lower().endswith(".anm"):
        clips = parse_animation_set(source.read(path), path, source)
        if not clips:
            raise ValueError(f"{path} names no animation clips")
    else:
        clips = [AnimClipRef(name=file_stem(path), path=path)]

    rig = context.active_object
    if not use_active_armature or rig is None or rig.type != "ARMATURE":
        rig = None
    built_rig = False
    if rig is None and create_armature:
        for clip in clips:
            if not source.exists(clip.path):
                continue
            gr2 = parse_gr2(source.read(clip.path))
            if gr2.skeletons:
                rig, _rest = build_armature(gr2.skeletons[0], name=gr2.skeletons[0].name or clip.name, scale=scale)
                _make_active(context, rig)
                built_rig = True
                if not gr2.animations:  # a skeleton file, not a clip
                    clips = [c for c in clips if c is not clip]
                break
    if rig is None:
        raise ValueError(f"{path} holds no skeleton; select the armature to animate and import it again")

    # Clips must match the scale the rig was imported at, whatever the dialog says
    actions, warnings = build_clips(rig, clips, source, fps=fps, scale=float(rig.get(MA2_SCALE_PROP, scale)))
    if not actions and not built_rig:
        raise ValueError(warnings[0] if warnings else f"{path} holds no animation")
    skeleton = "a skeleton and " if built_rig else ""
    return f"Imported {skeleton}{len(actions)} animation(s) onto {rig.name}", warnings


def _import_map(
    source: AssetSource,
    path: str,
    settings: MapImportSettings,
) -> Tuple[str, List[str]]:
    mdata = load_map(
        source,
        path,
        catalog=TemplateCatalog.from_source(source),
        generate_culture=settings.import_culture,
        max_culture_instances=settings.max_culture_instances,
    )
    build_map_in_blender(mdata, source, settings)
    return f"Imported map {mdata.name} ({len(mdata.entities)} entities)", mdata.warnings


def _import_texture(data: bytes, name: str, pack: bool) -> str:
    tex = decode_mgic_texture(data, all_mips=False)
    rgba = tex.top()
    if rgba is None:
        raise ValueError(f"{name} has no pixel data")
    img = rgba_to_blender_image(name, rgba, pack=pack)
    return f"Imported {img.name} ({img.size[0]}x{img.size[1]}, {tex.info.fmt.value})"


def _report_result(op: bpy.types.Operator, message: str, warnings: Iterable[str] = ()) -> None:
    listed = list(dict.fromkeys(warnings))
    for w in listed[:10]:
        op.report({"WARNING"}, w)
    if len(listed) > 10:
        op.report({"WARNING"}, f"... and {len(listed) - 10} more warnings (listed in the system console)")
        print("\n".join(f"MechAssault 2: {w}" for w in listed))
    op.report({"INFO"}, message)


# ---------------------------------------------------------------------------
# File > Import operators
# ---------------------------------------------------------------------------

class _FileImport(ImportHelper):
    """File picker, drag and drop, and multi-file handling shared by the File > Import operators."""

    # SKIP_SAVE: a path left over from the previous import would look like a dropped file to invoke()
    filepath: StringProperty(name="File Path", subtype="FILE_PATH", maxlen=1024, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})

    def import_file(self, context: bpy.types.Context, filepath: str) -> Tuple[str, List[str]]:
        """Import one file; returns the message to show and any warnings."""
        raise NotImplementedError

    def invoke(self, context: bpy.types.Context, _event: bpy.types.Event) -> set[str]:
        prefs = get_preferences(context)
        for prop, pref in (("scale", "default_scale"), ("pack_textures", "pack_textures")):
            if prefs is not None and hasattr(self, prop) and not self.properties.is_property_set(prop):
                setattr(self, prop, getattr(prefs, pref))
        # Dropped files arrive with their path set: confirm the options. Otherwise open the file browser.
        return self.invoke_popup(context)

    def execute(self, context: bpy.types.Context) -> set[str]:
        names = [f.name for f in self.files if f.name]
        paths = [str(Path(self.directory) / n) for n in names] if (names and self.directory) else [self.filepath]
        imported = 0
        for path in paths:
            try:
                message, warnings = self.import_file(context, path)
            except Exception as exc:
                traceback.print_exc()
                self.report({"ERROR"}, f"Failed to import {Path(path).name}: {exc}")
                continue
            imported += 1
            _report_result(self, message, warnings)
        return {"FINISHED"} if imported else {"CANCELLED"}


class IMPORT_SCENE_OT_ma2_model(bpy.types.Operator, _FileImport):
    """Import a MechAssault 2 model (.MGMODEL or .NODE)"""

    bl_idname = "import_scene.mechassault2_model"
    bl_label = "Import MechAssault 2 Model"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".mgmodel"
    filter_glob: StringProperty(default="*.mgmodel;*.node;*.MGMODEL;*.NODE", options={"HIDDEN"})

    scale: FloatProperty(name="Scale", default=1.0, min=0.001, max=1000.0, options={"SKIP_SAVE"})
    import_materials: BoolProperty(name="Import Materials & Textures", default=True)
    import_skeleton: BoolProperty(name="Import Skeleton (.gr2)", default=True)
    import_animations: BoolProperty(name="Import Linked Animations", default=False)
    apply_mtb: BoolProperty(name="Apply .mtb Visibility Rules", default=True)
    include_shadow_meshes: BoolProperty(
        name="Include Shadow Meshes",
        description="Also import the shadow hulls, hidden in the viewport and in renders",
        default=False,
    )
    all_lods: BoolProperty(name="Include All LODs", default=False)
    fps: FloatProperty(name="Animation FPS", default=30.0, min=1.0, max=240.0)
    pack_textures: BoolProperty(name="Pack Textures", default=True, options={"SKIP_SAVE"})

    def import_file(self, context: bpy.types.Context, filepath: str) -> Tuple[str, List[str]]:
        with _source_for_file(filepath, context) as (source, rel_path):
            return _import_model(
                context,
                source,
                rel_path,
                ModelLoadOptions(
                    include_shadow_meshes=self.include_shadow_meshes,
                    all_lods=self.all_lods,
                    apply_mtb=self.apply_mtb,
                ),
                ModelImportSettings(
                    scale=self.scale,
                    import_materials=self.import_materials,
                    import_skeleton=self.import_skeleton,
                    import_animations=self.import_animations,
                    all_lods=self.all_lods,
                    fps=self.fps,
                    pack_textures=self.pack_textures,
                ),
            )


class IMPORT_SCENE_OT_ma2_animation(bpy.types.Operator, _FileImport):
    """Import a MechAssault 2 Granny2 skeleton or animation (.gr2 / .anm)"""

    bl_idname = "import_scene.mechassault2_animation"
    bl_label = "Import MechAssault 2 Animation / Skeleton"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".gr2"
    filter_glob: StringProperty(default="*.gr2;*.anm;*.GR2;*.ANM", options={"HIDDEN"})

    scale: FloatProperty(
        name="Scale",
        description="Scale of a newly created armature; clips applied to an imported rig use the rig's own scale",
        default=1.0,
        min=0.001,
        max=1000.0,
        options={"SKIP_SAVE"},
    )
    fps: FloatProperty(name="FPS", default=30.0, min=1.0, max=240.0)
    import_skeleton: BoolProperty(name="Create Armature if Skeleton Present", default=True)
    use_active_armature: BoolProperty(name="Apply to Active Armature", default=True)

    def import_file(self, context: bpy.types.Context, filepath: str) -> Tuple[str, List[str]]:
        with _source_for_file(filepath, context) as (source, rel_path):
            return _import_animation(
                context,
                source,
                rel_path,
                scale=self.scale,
                fps=self.fps,
                use_active_armature=self.use_active_armature,
                create_armature=self.import_skeleton,
            )


class IMPORT_SCENE_OT_ma2_map(bpy.types.Operator, _FileImport):
    """Import a MechAssault 2 map (.wdf)"""

    bl_idname = "import_scene.mechassault2_map"
    bl_label = "Import MechAssault 2 Map"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".wdf"
    filter_glob: StringProperty(default="*.wdf;*.WDF", options={"HIDDEN"})

    scale: FloatProperty(name="Scale", default=1.0, min=0.001, max=1000.0, options={"SKIP_SAVE"})
    import_terrain: BoolProperty(name="Import Terrain", default=True)
    import_entities: BoolProperty(name="Import Buildings, Props & Units", default=True)
    import_roads: BoolProperty(name="Import Roads", default=True)
    import_water: BoolProperty(name="Import Water", default=True)
    import_sky: BoolProperty(name="Import Sky Dome", default=True)
    import_lights: BoolProperty(name="Import Lights & World", default=True)
    import_culture: BoolProperty(name="Import Culture Scatter", default=True)
    max_culture_instances: IntProperty(name="Max Scatter Instances", default=6000, min=0, max=100000)
    pack_textures: BoolProperty(name="Pack Textures", default=True, options={"SKIP_SAVE"})

    def import_file(self, context: bpy.types.Context, filepath: str) -> Tuple[str, List[str]]:
        with _source_for_file(filepath, context) as (source, rel_path):
            return _import_map(
                source,
                rel_path,
                MapImportSettings(
                    scale=self.scale,
                    import_terrain=self.import_terrain,
                    import_entities=self.import_entities,
                    import_roads=self.import_roads,
                    import_water=self.import_water,
                    import_sky=self.import_sky,
                    import_lights=self.import_lights,
                    import_culture=self.import_culture,
                    max_culture_instances=self.max_culture_instances,
                    pack_textures=self.pack_textures,
                ),
            )


class IMPORT_IMAGE_OT_ma2_texture(bpy.types.Operator, _FileImport):
    """Import a MechAssault 2 MGIc texture (.tif)"""

    bl_idname = "import_image.mechassault2_texture"
    bl_label = "Import MechAssault 2 MGIc Texture (.tif)"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".tif"
    filter_glob: StringProperty(default="*.tif;*.TIF", options={"HIDDEN"})
    pack_textures: BoolProperty(name="Pack Texture", default=True, options={"SKIP_SAVE"})

    def import_file(self, context: bpy.types.Context, filepath: str) -> Tuple[str, List[str]]:
        path = Path(filepath)
        return _import_texture(path.read_bytes(), path.name, self.pack_textures), []


# ---------------------------------------------------------------------------
# Sidebar MGF Archive Browser Operators
# ---------------------------------------------------------------------------

_RESTORING_BROWSER = False


def _browser_source(props) -> Optional[Path]:
    """The panel's source, else the one set in the preferences, if it exists."""
    prefs = get_preferences()
    return _existing_path(props.game_files_dir) or (_existing_path(prefs.game_files_dir) if prefs else None)


def apply_browser_defaults(scene: bpy.types.Scene, overwrite: bool = False) -> None:
    """Start the browser's scale and packing options from the preferences.

    Values already set in `scene` are kept unless `overwrite` (the preference itself was just changed).
    """
    prefs = get_preferences()
    props = getattr(scene, "ma2_browser", None)
    if prefs is None or props is None:
        return
    for prop, pref in (("scale", "default_scale"), ("pack_textures", "pack_textures")):
        if overwrite or not props.is_property_set(prop):
            setattr(props, prop, getattr(prefs, pref))


def populate_browser_from_index(props, idx: SourceIndex, from_cache: bool) -> None:
    """Populate `scene.ma2_browser.items` for the active category from a `SourceIndex`."""
    props.items.clear()
    props.active_index = 0
    cat = props.category

    if cat == "MAPS":
        for m in idx.maps:
            item = props.items.add()
            item.name = m.display_name or m.name
            item.path = m.world_path
            item.archive_name = m.resource_mgf
            item.kind = "MAPS"
            item.resource_missing = not m.resource_present
    else:
        records = {
            "MECHS": idx.mechs,
            "MODELS": idx.models,
            "ANIMATIONS": idx.animations,
            "TEXTURES": idx.textures,
        }.get(cat, [])
        for rec in records:
            item = props.items.add()
            item.name = rec.name
            item.path = rec.path
            item.archive_name = rec.archive_name
            item.kind = cat

    origin = "Cached" if from_cache else "Indexed"
    kind_lbl = {"iso": "ISO", "dir": "Folder", "mgf": "MGF"}.get(idx.source_kind, idx.source_kind)
    props.cache_status = f"{origin} {kind_lbl}: {len(props.items)} {cat.lower()}"


def restore_browser_from_cache(scene: Optional[bpy.types.Scene] = None) -> bool:
    """Restore browser source path, category, and cached items after Blender startup or File->New."""
    global _RESTORING_BROWSER
    if _RESTORING_BROWSER:
        return False
    scn = scene or getattr(bpy.context, "scene", None)
    if scn is None or not hasattr(scn, "ma2_browser"):
        return False

    props = scn.ma2_browser
    apply_browser_defaults(scn)
    _RESTORING_BROWSER = True
    try:
        st = load_state()
        if not props.game_files_dir and _existing_path(st.last_source) is not None:
            props.game_files_dir = st.last_source
            if st.last_category in BROWSER_CATEGORIES:
                props.category = st.last_category
        target = _browser_source(props)
        if target is None:
            return False
        if not props.game_files_dir:
            props.game_files_dir = str(target)
        cached = load_cached_index(target)
        if cached is None:
            return False
        populate_browser_from_index(props, cached, from_cache=True)
        return True
    except Exception:
        return False
    finally:
        _RESTORING_BROWSER = False


def refresh_browser_items(props) -> bool:
    """Show the active category from the source's cached index; empty the list if there is none."""
    if _RESTORING_BROWSER:
        return False
    target = _browser_source(props)
    cached = load_cached_index(target) if target is not None else None
    if cached is None:
        props.items.clear()
        props.active_index = 0
        props.cache_status = "Not indexed yet: click Scan / Index" if target is not None else ""
        return False
    populate_browser_from_index(props, cached, from_cache=True)
    try:
        record_last_source(target, category=props.category)
    except Exception:
        pass
    return True


class MA2_OT_scan_archives(bpy.types.Operator):
    """Scan and persistently index a MechAssault 2 directory, .mgf archive, or Xbox .iso"""

    bl_idname = "ma2.scan_archives"
    bl_label = "Scan / Index"

    force_rescan: BoolProperty(
        name="Force Re-Index",
        description="Rebuild the cached index from scratch instead of loading from disk cache",
        default=False,
    )

    def execute(self, context: bpy.types.Context) -> set[str]:
        props = context.scene.ma2_browser
        target = _browser_source(props)
        if target is None:
            self.report({"ERROR"}, "Set a valid game_files folder, .mgf archive, or Xbox .iso file first")
            return {"CANCELLED"}

        try:
            idx, from_cache = scan_or_load_index(
                target,
                force_rescan=self.force_rescan,
                category=props.category,
            )
            populate_browser_from_index(props, idx, from_cache=from_cache)
            tag = "Loaded cached index" if from_cache else "Indexed & cached"
            self.report({"INFO"}, f"{tag}: {len(props.items)} item(s)")
            return {"FINISHED"}
        except Exception as exc:
            traceback.print_exc()
            self.report({"ERROR"}, f"Scan failed: {exc}")
            return {"CANCELLED"}


class MA2_OT_clear_cache(bpy.types.Operator):
    """Clear the cached MechAssault 2 index files"""

    bl_idname = "ma2.clear_cache"
    bl_label = "Clear Cache"

    def execute(self, context: bpy.types.Context) -> set[str]:
        removed = clear_index_cache()
        props = context.scene.ma2_browser
        props.items.clear()
        props.active_index = 0
        props.cache_status = "Cache cleared"
        self.report({"INFO"}, f"Removed {removed} cached index file(s)")
        return {"FINISHED"}


class MA2_OT_import_browser_item(bpy.types.Operator):
    """Import the selected asset or map directly from indexed MGF archives or Xbox ISO"""

    bl_idname = "ma2.import_browser_item"
    bl_label = "Import Selected"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context: bpy.types.Context) -> set[str]:
        props = context.scene.ma2_browser
        if not props.items or props.active_index < 0 or props.active_index >= len(props.items):
            self.report({"ERROR"}, "No item selected")
            return {"CANCELLED"}
        item = props.items[props.active_index]
        target = _browser_source(props)
        if target is None:
            self.report({"ERROR"}, "Set a valid source folder, .mgf, or Xbox .iso first")
            return {"CANCELLED"}

        archives: Optional[ArchiveSet] = None
        try:
            archives = _open_archives(target, level_mgf=item.archive_name)
            source = AssetSource(archive_set=archives)
            warnings: List[str] = []
            if item.kind == "MAPS":
                message, warnings = _import_map(
                    source,
                    item.path,
                    MapImportSettings(
                        scale=props.scale,
                        import_culture=props.import_culture,
                        max_culture_instances=props.max_culture_instances,
                        pack_textures=props.pack_textures,
                    ),
                )
            elif item.kind in ("MECHS", "MODELS"):
                message, warnings = _import_model(
                    context,
                    source,
                    item.path,
                    ModelLoadOptions(apply_mtb=props.apply_mtb),
                    ModelImportSettings(
                        scale=props.scale,
                        import_skeleton=props.import_skeleton,
                        import_animations=props.import_animations,
                        pack_textures=props.pack_textures,
                    ),
                )
            elif item.kind == "ANIMATIONS":
                message, warnings = _import_animation(context, source, item.path, scale=props.scale)
            else:
                message = _import_texture(source.read(item.path), file_name(item.path), props.pack_textures)
            _report_result(self, message, warnings)
            return {"FINISHED"}
        except Exception as exc:
            traceback.print_exc()
            self.report({"ERROR"}, f"Import failed: {exc}")
            return {"CANCELLED"}
        finally:
            if archives is not None:
                archives.close()


# ---------------------------------------------------------------------------
# Blender 5.2 Drag & Drop FileHandlers
# ---------------------------------------------------------------------------

class MA2_FH_model(bpy.types.FileHandler):
    bl_idname = "MA2_FH_model"
    bl_label = "MechAssault 2 Model"
    bl_import_operator = "import_scene.mechassault2_model"
    bl_file_extensions = ".mgmodel;.node"

    @classmethod
    def poll_drop(cls, context: bpy.types.Context) -> bool:
        return context.area is not None and context.area.type == "VIEW_3D"


class MA2_FH_animation(bpy.types.FileHandler):
    bl_idname = "MA2_FH_animation"
    bl_label = "MechAssault 2 Animation / Skeleton"
    bl_import_operator = "import_scene.mechassault2_animation"
    bl_file_extensions = ".gr2;.anm"

    @classmethod
    def poll_drop(cls, context: bpy.types.Context) -> bool:
        return context.area is not None and context.area.type == "VIEW_3D"


class MA2_FH_map(bpy.types.FileHandler):
    bl_idname = "MA2_FH_map"
    bl_label = "MechAssault 2 Map"
    bl_import_operator = "import_scene.mechassault2_map"
    bl_file_extensions = ".wdf"

    @classmethod
    def poll_drop(cls, context: bpy.types.Context) -> bool:
        return context.area is not None and context.area.type == "VIEW_3D"
