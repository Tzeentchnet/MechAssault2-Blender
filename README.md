# MechAssault 2 Importer for Blender 5.2

A zero-external-dependency **Blender 5.2 Extension** (`io_scene_mechassault2`) for importing **MechAssault 2: Lone Wolf** models, materials, textures, skeletons, animations, and full maps directly from Xbox `.iso` / `.xiso.iso` disc images, `.mgf` archives, or extracted files on disk.

## Screenshots

![Asset browser in the 3D Viewport sidebar](docs/images/ma2_interface.png)
*The MechAssault 2 sidebar: scan a disc image, filter, and import.*

![Imported map](docs/images/ma2_map_example.png)
*A full map imported from a `.wdf`.*

![Animated mech](docs/images/ma2_mechanimation.png)
*A rigged mech with a Granny2 animation applied.*

![Animated character](docs/images/ma2_characteranimation.png)
*A character skin bound to its rig and animated.*

## Documentation

- [Features](docs/features.md): what the extension imports.
- [File format notes](docs/README.md): layouts of the MechAssault 2 formats it reads (XISO, MGF, MGIc textures and geometry, MGMODEL, WDF/MTB, maps, Granny2), written for people building their own tools.

## Installation (Blender 5.2)

1. Package the extension with Blender:
   ```bash
   blender --command extension build --source-dir io_scene_mechassault2 --output-dir dist
   ```
   (Or zip the `io_scene_mechassault2/` directory directly.)
2. In Blender 5.2: **Edit → Preferences → Get Extensions → Install from Disk...** and select the built `.zip`.
3. (Optional) In the extension preferences:
   - **MechAssault 2 Source (Folder / .mgf / .iso)** lets loose `.mgmodel`, `.node`, `.anm`, or `.wdf` imports find shared textures, skeletons, templates, and archives. Without it, the importer uses the last source you indexed in the sidebar, then looks for a `common.mgf` in the folders above the file.
   - **Default Scale** and **Pack Decoded Textures** are the values the import dialogs and the sidebar start with.
   - **Sync Scene Range to Clip** sets the scene's frame range when you switch an imported rig to another action.

## Usage

- **File → Import**:
  - *MechAssault 2 Model (`.mgmodel` / `.node`)*
  - *MechAssault 2 Animation / Skeleton (`.gr2` / `.anm`)*
  - *MechAssault 2 Map (`.wdf`)*
  - *MechAssault 2 Texture (`.tif`)*
- **Drag & Drop**: Drop one or more `.mgmodel`, `.node`, `.gr2`, `.anm`, or `.wdf` files onto the 3D Viewport and confirm the options. Textures go through **File → Import**, because Blender handles dropped `.tif` files itself.
- **Animations**: Select an imported rig, then import a `.gr2` clip, or an `.anm` set to add all of its clips. Each clip becomes an action, scaled to match the rig. With no rig selected, a new armature is built if the file holds a skeleton; most clip files don't.
- **3D Viewport Sidebar (`N` → `MechAssault 2`)**: Point `Source` at an Xbox `.xiso.iso`/`.iso`, a `game_files` folder, or any `.mgf` archive, click **Scan / Index**, filter by name, and click **Import Selected**. Scans are cached on disk and persist across Blender resets (`File → New`) and restarts; use the refresh button to force re-indexing. An empty list marked *Not indexed yet* means the source is new or has changed since it was scanned.
  - **Mechs** lists each mech and power armor variant once (`[Heavy] NovaCat`, `[Heavy] NovaCat (low)`, `[Heavy] NovaCat (cinema_3_5)`, …), choosing the rigged `.NODE` entry point over the bare geometry it wraps. **Models** holds everything else; entries sharing a file name are labelled by folder or `NODE`.

## Coordinate System

MechAssault 2 uses left-handed Y-up coordinates (metres), while Blender uses right-handed Z-up coordinates. The importer applies a symmetric basis reflection swapping Y and Z (`(x, y, z) → (x, z, y)`) together with triangle winding reversal (`(i0, i1, i2) → (i0, i2, i1)`), `C · M · C` transform conjugation, and UV V-flipping (`1.0 - v`). See [docs/coordinates.md](docs/coordinates.md) for the full conversion, including Granny2 files.

## Running the Tests

```bash
# Format parsers: any Python 3.11+ with NumPy
python -m unittest tests.test_parsers

# Importers: headless Blender
blender --background --factory-startup --python-exit-code 1 --python tests/test_blender_integration.py
```

Both use small synthetic files, so no game data is needed.

## Credits & References

- [MGF-Explorer](https://github.com/larvalextract/mgf-explorer) by LarvalExtract — MGF, MGIc, WDF, model, and shader format research.
- [MechAssault 2 PC Recomp](https://github.com/Mazillion/MechAssault2-PC-Recomp) — `ma2models`, scenario editor, terrain, culture scatter, and shader documentation.
