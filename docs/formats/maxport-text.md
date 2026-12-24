# MAXPort text models (`.node`, `.mesh`, `.mat`, `.road`)

**Files:** `*.node`, `*.mesh`, `*.mat`, `*.road`, and `Multiplay/*.ini`
**Reference:** [formats/model.py](../../io_scene_mechassault2/formats/model.py), [formats/text_utils.py](../../io_scene_mechassault2/formats/text_utils.py)

The legacy model format is a set of INI-style text files written by the game's 3ds Max exporter. A `.node` file holds the hierarchy, each `.mesh` names one mesh's geometry and material, and each `.mat` is one material. Geometry is the same [MGIc `VERS`/`INDX`](mgic-geometry.md) data that MGMODEL uses, stored as ordinary files.

## INI dialect

- Decode as Latin-1 and strip trailing NULs.
- `[section]` headers. Section names repeat freely, and **order matters**.
- `key = value`. Keys repeat (`mesh=`, `bone=`, `child=`); keep every occurrence in order.
- `;` starts a comment, except inside double quotes. Surrounding quotes are removed from values.
- A line with no `=` continues the previous value (joined with a space).
- Keys are case-insensitive.

Colours, vectors, angles (radians), bools and paths follow the same conventions as [MGMODEL](mgmodel.md#xml-dialect).

## `.node`: hierarchy

Sections are written in **depth-first pre-order**. Each node section's name is the node name; its children follow it immediately.

| Key | Default | Meaning |
| --- | --- | --- |
| `type` | `NODE` | Node type, below |
| `position`, `rot_axis`, `rot_angle`, `scale` | identity | Local transform, same maths as [MGMODEL](mgmodel.md#local-matrix) |
| `turned_on` | `true` | Default visibility |
| `mesh` (repeated) | | Path to a `.mesh` file to attach here |
| `bone` (repeated) | | Skin bone list for this node |
| `num_children` | `0` | Number of child nodes; that many subtrees follow |

Node types on the retail disc (matched case-insensitively):

| Type | Meaning |
| --- | --- |
| `NODE` | Plain group |
| `3DOBJECT` | Node with meshes |
| `SKIN` | Node with a skinned mesh and its `bone` list |
| `FACING` | Billboard that turns to the camera; the importer leaves it as authored |
| `LIGHT` | [Light](#light-nodes) |
| `ANIMNODE` | [Redirect](#animnode-redirects) to animated geometry |

`num_meshes`, `num_bones`, `num_shadow_bones` and `bone_transform` also appear. The importer does not read them.

Section-level rules:

- `[fileinfo]` is metadata; skip it.
- A section whose name starts with `animation` and that has an `animation=` key is an [animation entry](#animation-entries), not a node.
- Several top-level node trees can follow one another in the same file.

### Animation entries

`[animationN]` sections list the clips of an `ANIMNODE`. They use the same keys as an [`.anm` animation set](gr2.md#anm-animation-sets), with paths relative to the `.node`. `loop_count` is `-1` for clips that loop forever and *N* for clips that play *N* times. `reversed = true` plays the clip backwards: every retail use is a mech's `back` or `run back`, which names the forward clip's `.gr2`.

### `LIGHT` nodes

| Key | Meaning |
| --- | --- |
| `light_type` | `point` or `fake` (see [`node_light`](mgmodel.md#node_light)) |
| `light_on` | `yes` / `no`; always `yes` in retail files |
| `light_color` | 0–255 RGB |
| `light_inner_radius`, `light_radius` | Falloff radii |
| `light_lightmap` | `yes` = also lights the ground light map, using `light_lightmap_min_height`, `…_max_height`, `…_min_radius`, `…_max_radius`, `…_min_color` and `…_max_color` |
| `light_glow` | `yes` = draws a glow sprite, described by `light_glow_map`, `…_color`, `…_radius`, `…_maxscale`, `…_facing`, `…_dynamic` and `…_occluded` (not read) |

### `ANIMNODE` redirects

A node with `type=ANIMNODE` holds no meshes of its own. It points elsewhere:

| Key | Meaning |
| --- | --- |
| `skeleton` | [Granny2](gr2.md) skeleton |
| `child` (repeated) | Path to another `.node` or `.mgmodel` loaded as a subtree of this node |

`child` paths go through the usual [model fallbacks](mgf.md#path-resolution) (`_low`, `.node` ↔ `.mgmodel`). Redirects can nest; the importer caps the depth at 8.

The `.mgmodel` an `ANIMNODE` points at usually names no skeleton itself: shipped mechs keep their geometry in `<Mech>/Model/<mech>.mgmodel` and their rig only in the `ANIMNODE` beside it, `<Mech>/<mech>.NODE`, which also lists the `[animationN]` clips. One geometry file can have several wrappers (`novacat.NODE` for gameplay and `novacat_cinema_3_1a.NODE` / `_3_5.NODE` for cutscenes, each with its own clip list).

## `.mesh`

One `[mesh]` section:

| Key | Meaning |
| --- | --- |
| `name` | Mesh name (defaults to the file stem) |
| `vertices` | Path to the `VERS` file |
| `faces` | Path to the `INDX` file |
| `material` | Path to a `.mat` file |
| `type` | `IndexedStrip` for strips, anything else for a triangle list |
| `bone` (repeated) | Skin bone list; overrides the node's |

## `.mat`

One `[material]` section. Keys mirror MGMODEL's attributes with a few renames:

| `.mat` key | MGMODEL equivalent |
| --- | --- |
| `type` (`BASE`, `COMPLEX`, `SPECULAR_MASK`, `SOLID`, `DETAIL`, `ANIMATED`, `ENV`, `COLOR_SHIFT`, `WATER`) | element tag (`material_base`, …) |
| `diff_color` | `diffuse` |
| `selfillum_color` | `selfillum` |
| `base`, `detail`, `multi`, `waves`, `unique` | `basetexture`, `detailtexture`, `multitexture`, `wavetexture`, `uniquetexture` slots |
| `<slot>_tiling` (`base_tiling`, `multi_tiling`, …) | the slot's [`tiling`](mgmodel.md#texture-slots) |
| `env_map_type` or `envmaptype` | `envmaptype` |

`opacity`, `two_sided`, `shading`, `blending`, `alpha_kill`, `reflectivity`, `detail_blend`, `detail_blend_level`, `spec_color`, `shin_strength`, `shininess`, the `colorshift*` keys, `*_bloom`, and (for `type=water`) `deep_color`, `shallow_color`, `fresnel_min` and `fresnel_max` keep the same names. Several meshes can share one `.mat`.

## `.road`: road segment definition

Referenced by `MARoad` entities in [maps](maps.md#entities).

| Section | Key | Default | Meaning |
| --- | --- | --- | --- |
| `[model]` | `model` | | Road segment model (relative path) |
| `[boundary]` | `point1` | `13 0 0` | One corner of the segment's footprint |
| `[boundary]` | `point2` | `-13 0 -30` | Opposite corner |

The footprint is the XZ box spanned by the two points. One of the 17 retail files leaves both points at `0, 0, 0`. The importer reads the points but places only `model`. `[model]` also has `RWmodel`, and there are `[attachments]` (connection points) and `[Roads]` (AI path points) sections, which are not read.

## `Multiplay/*.ini`: multiplayer map descriptors

See [Maps](maps.md#finding-maps).
