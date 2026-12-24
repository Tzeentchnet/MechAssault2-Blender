"""Blender 5.2 Armature & Slotted Action builders for Granny2 skeletons and animations."""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

import bpy
import numpy as np
from mathutils import Matrix, Vector

from ..formats.gr2 import (
    Gr2Animation,
    Gr2Curve,
    Gr2Skeleton,
    Gr2Transform,
    evaluate_curve_np,
    loop_curve,
    parse_gr2,
)
from ..formats.mgf import AssetSource
from ..formats.model import AnimClipRef
from .coord import gr2_basis_to_blender, gr2_trs_to_blender_matrix


#: Bone ID property holding the bone's exact rest world matrix (Granny rest or model joint node) in
#: Blender space (16 floats, row-major). Edit bones cannot hold scale/shear or an arbitrary axis, so
#: actions use it to map Granny transforms onto the bone's actual rest frame.
GR2_REST_PROP = "ma2_gr2_rest_world"

#: Bone ID property holding the bone's Granny rest local transform (16 floats: position, xyzw
#: quaternion, row-major 3x3 scale/shear). A clip file rarely carries a skeleton, so this is what stands
#: in for the curves it leaves out when it is applied to an existing rig.
GR2_REST_LOCAL_PROP = "ma2_gr2_rest_local"

#: Object ID property marking armatures built by this importer
MA2_RIG_PROP = "ma2_rig"

#: Object ID property holding the scale a rig was imported at, so that later clips are scaled to match
MA2_SCALE_PROP = "ma2_scale"


def build_armature(
    skeleton: Gr2Skeleton,
    name: str = "",
    scale: float = 1.0,
    collection: Optional[bpy.types.Collection] = None,
    rest_world: Optional[Dict[str, Matrix]] = None,
) -> Tuple[bpy.types.Object, List[Matrix]]:
    """Build a Blender Armature from a Gr2Skeleton.

    `rest_world` optionally maps lower-cased bone names to armature-space rest matrices that override
    the skeleton's own rest pose. Models pass their joint nodes here. Skeletons are often shared
    between mechs, or lack the model's root offset and scale, so the model's joints are the true
    pivots. Bones without an entry are placed by their Granny local transform under their parent.

    Returns (armature_obj, rest_local_matrices_bl).
    """
    arm_name = name or skeleton.name or "MA2_Armature"
    arm_data = bpy.data.armatures.new(arm_name)
    arm_data.display_type = "STICK"
    arm_obj = bpy.data.objects.new(arm_name, arm_data)

    target_col = collection or bpy.context.scene.collection
    target_col.objects.link(arm_obj)

    bones = skeleton.bones
    n_bones = len(bones)

    local_mats: List[Matrix] = []
    world_mats: List[Matrix] = [Matrix.Identity(4)] * n_bones
    children_map: Dict[int, List[int]] = {i: [] for i in range(n_bones)}

    for i, b in enumerate(bones):
        lt = b.local_transform
        lm = gr2_trs_to_blender_matrix(lt.position, lt.orientation, lt.scale_shear, world_scale=scale, axes=skeleton.axes)
        local_mats.append(lm)
        if 0 <= b.parent_index < n_bones and b.parent_index != i:
            children_map[b.parent_index].append(i)

    # Compute world matrices in topological / parent-first order
    computed = [False] * n_bones

    def ensure_world(idx: int) -> Matrix:
        if computed[idx]:
            return world_mats[idx]
        computed[idx] = True  # guards against malformed parent cycles
        p = bones[idx].parent_index
        override = rest_world.get(bones[idx].name.lower()) if rest_world else None
        if override is not None:
            world_mats[idx] = override.copy()
        elif 0 <= p < n_bones and p != idx:
            world_mats[idx] = ensure_world(p) @ local_mats[idx]
        else:
            world_mats[idx] = local_mats[idx]
        return world_mats[idx]

    for i in range(n_bones):
        ensure_world(i)

    heads = [wm.translation.copy() for wm in world_mats]
    if n_bones:
        lo = Vector((min(h.x for h in heads), min(h.y for h in heads), min(h.z for h in heads)))
        hi = Vector((max(h.x for h in heads), max(h.y for h in heads), max(h.z for h in heads)))
        extent = (hi - lo).length
    else:
        extent = 0.0
    default_len = max(0.04 * extent, 0.05 * scale, 1e-3)
    min_len = 0.25 * default_len

    def axis_of(wm: Matrix, col: int) -> Vector:
        v = wm.to_3x3().col[col].copy()
        return v.normalized() if v.length > 1e-9 else Vector((0.0, 0.0, 0.0))

    # Bone directions: toward the farthest child joint when it is far enough away, else the parent's
    # direction (so zero-offset helper joints line up with the chain), else the joint's own +Y axis.
    directions: List[Optional[Vector]] = [None] * n_bones
    lengths: List[float] = [default_len] * n_bones

    def ensure_dir(i: int) -> Vector:
        if directions[i] is not None:
            return directions[i]
        directions[i] = Vector((0.0, 0.0, 1.0))  # placeholder against cycles
        best = None
        for c in children_map[i]:
            d = heads[c] - heads[i]
            if d.length > min_len and (best is None or d.length > best.length):
                best = d
        if best is not None:
            directions[i] = best.normalized()
            lengths[i] = best.length
        else:
            p = bones[i].parent_index
            y_axis = axis_of(world_mats[i], 1)
            if 0 <= p < n_bones and p != i:
                directions[i] = ensure_dir(p)
            elif y_axis.length > 0.5:
                directions[i] = y_axis
            else:
                directions[i] = Vector((0.0, 0.0, 1.0))
        return directions[i]

    for i in range(n_bones):
        ensure_dir(i)

    # Enter Edit Mode on the armature to create bones
    prev_active = bpy.context.view_layer.objects.active
    bpy.context.view_layer.objects.active = arm_obj
    bpy.ops.object.mode_set(mode="EDIT")
    bl_bone_names: List[str] = []
    try:
        ebones: List[bpy.types.EditBone] = []
        for i, b in enumerate(bones):
            eb = arm_data.edit_bones.new(b.name or f"Bone_{i}")
            bl_bone_names.append(eb.name)
            eb.head = heads[i]
            eb.tail = heads[i] + directions[i] * lengths[i]
            # Roll: keep the joint's own Z (or X) axis as close as possible to the bone's Z
            ref = axis_of(world_mats[i], 2)
            if ref.length < 0.5 or abs(ref.dot(directions[i])) > 0.99:
                ref = axis_of(world_mats[i], 0)
            if ref.length > 0.5 and abs(ref.dot(directions[i])) < 0.99:
                eb.align_roll(ref)
            ebones.append(eb)

        for i, b in enumerate(bones):
            if 0 <= b.parent_index < n_bones and b.parent_index != i:
                ebones[i].parent = ebones[b.parent_index]
    finally:
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.objects.active = prev_active

    # Tag the rig (scene-range sync, see range_sync.py) and select its bones: the Dope Sheet / Action
    # Editor's default "Only Show Selected" filter hides channels of unselected bones, so an
    # unselected rig looks like it has no keyframes
    arm_obj[MA2_RIG_PROP] = True
    arm_obj[MA2_SCALE_PROP] = scale
    for pb in arm_obj.pose.bones:
        pb.select = True

    # Remember each bone's exact Granny rest frame for build_action, and record rest locals
    actual_rest_local: List[Matrix] = []
    for i, b in enumerate(bones):
        bl_bone = arm_data.bones[bl_bone_names[i]]
        bl_bone[GR2_REST_PROP] = [v for row in world_mats[i] for v in row]
        lt = b.local_transform
        if not b.added_from_model and len(lt.scale_shear) == 9:
            bl_bone[GR2_REST_LOCAL_PROP] = [*lt.position, *lt.orientation, *lt.scale_shear]
        if 0 <= b.parent_index < n_bones and b.parent_index != i:
            parent_bl = arm_data.bones[bl_bone_names[b.parent_index]]
            actual_rest_local.append(parent_bl.matrix_local.inverted() @ bl_bone.matrix_local)
        else:
            actual_rest_local.append(bl_bone.matrix_local.copy())

    return arm_obj, actual_rest_local


def gr2_rest_world(bone: bpy.types.Bone) -> Matrix:
    """The Granny rest world matrix stored on `bone` by build_armature (falls back to its Blender rest)."""
    vals = bone.get(GR2_REST_PROP)
    if vals is not None and len(vals) == 16:
        return Matrix([list(vals[r * 4:(r + 1) * 4]) for r in range(4)])
    return bone.matrix_local.copy()


def gr2_rest_local(bone: bpy.types.Bone) -> Optional[Gr2Transform]:
    """The Granny rest local transform stored on `bone` by build_armature, if it has one."""
    vals = bone.get(GR2_REST_LOCAL_PROP)
    if vals is None or len(vals) != 16:
        return None
    v = [float(x) for x in vals]
    return Gr2Transform(position=tuple(v[:3]), orientation=tuple(v[3:7]), scale_shear=tuple(v[7:]))


def _fill_missing_from_rest(
    local: np.ndarray,
    rest_local: Matrix,
    has_pos: bool,
    has_rot: bool,
    has_scale: bool,
) -> None:
    """Replace the identity parts of (T, 4, 4) `local` (translation, then rotation @ scale) by `rest_local`'s."""
    rot = np.array(rest_local.to_quaternion().to_matrix(), dtype=np.float64)
    if not has_scale:
        local[:, :3, :3] = local[:, :3, :3] @ (rot.T @ np.array(rest_local.to_3x3(), dtype=np.float64))
    if not has_rot:
        local[:, :3, :3] = rot @ local[:, :3, :3]
    if not has_pos:
        local[:, :3, 3] = np.array(rest_local.translation, dtype=np.float64)


# --------------------------------------------------------------------------- #
# Vectorized Granny2 -> Blender transform helpers
# --------------------------------------------------------------------------- #

# Blender F-Curve keyframe interpolation enum values (for foreach_set)
_INTERP_CONSTANT = 0
_INTERP_LINEAR = 1

# MA2 (X, Y-up, Z) <-> Blender (X, Z, Y) axis permutation
_SWAP_YZ_PERM = [0, 2, 1]


def _quat_wxyz_to_mat3_np(q: np.ndarray) -> np.ndarray:
    """(T, 4) unit quaternions (w, x, y, z) -> (T, 3, 3) rotation matrices."""
    w, x, y, z = q[:, 0], q[:, 1], q[:, 2], q[:, 3]
    out = np.empty((q.shape[0], 3, 3), dtype=np.float64)
    out[:, 0, 0] = 1.0 - 2.0 * (y * y + z * z)
    out[:, 0, 1] = 2.0 * (x * y - w * z)
    out[:, 0, 2] = 2.0 * (x * z + w * y)
    out[:, 1, 0] = 2.0 * (x * y + w * z)
    out[:, 1, 1] = 1.0 - 2.0 * (x * x + z * z)
    out[:, 1, 2] = 2.0 * (y * z - w * x)
    out[:, 2, 0] = 2.0 * (x * z - w * y)
    out[:, 2, 1] = 2.0 * (y * z + w * x)
    out[:, 2, 2] = 1.0 - 2.0 * (x * x + y * y)
    return out


def _mat3_to_quat_wxyz_np(m: np.ndarray) -> np.ndarray:
    """(T, 3, 3) orthonormal rotation matrices -> (T, 4) unit quaternions (w, x, y, z), w >= 0."""
    m00, m01, m02 = m[:, 0, 0], m[:, 0, 1], m[:, 0, 2]
    m10, m11, m12 = m[:, 1, 0], m[:, 1, 1], m[:, 1, 2]
    m20, m21, m22 = m[:, 2, 0], m[:, 2, 1], m[:, 2, 2]
    trace = m00 + m11 + m22

    # Shepperd's method: pick the numerically largest of w, x, y, z per row
    cand = np.stack((trace, m00, m11, m22), axis=1)
    choice = np.argmax(cand, axis=1)

    s_w = 2.0 * np.sqrt(np.maximum(1.0 + trace, 1e-12))
    s_x = 2.0 * np.sqrt(np.maximum(1.0 + m00 - m11 - m22, 1e-12))
    s_y = 2.0 * np.sqrt(np.maximum(1.0 + m11 - m00 - m22, 1e-12))
    s_z = 2.0 * np.sqrt(np.maximum(1.0 + m22 - m00 - m11, 1e-12))

    q_w = np.stack((0.25 * s_w, (m21 - m12) / s_w, (m02 - m20) / s_w, (m10 - m01) / s_w), axis=1)
    q_x = np.stack(((m21 - m12) / s_x, 0.25 * s_x, (m01 + m10) / s_x, (m02 + m20) / s_x), axis=1)
    q_y = np.stack(((m02 - m20) / s_y, (m01 + m10) / s_y, 0.25 * s_y, (m12 + m21) / s_y), axis=1)
    q_z = np.stack(((m10 - m01) / s_z, (m02 + m20) / s_z, (m12 + m21) / s_z, 0.25 * s_z), axis=1)

    q = np.choose(choice[:, None], (q_w, q_x, q_y, q_z))
    q /= np.maximum(np.linalg.norm(q, axis=1, keepdims=True), 1e-12)
    q[q[:, 0] < 0.0] *= -1.0
    return q


def _scale_shear_to_mat3_np(ss: np.ndarray) -> np.ndarray:
    """(T, 9) row-major 3x3, (T, 3) diagonal, or (T, 1) uniform scale -> (T, 3, 3)."""
    n, dim = ss.shape
    if dim >= 9:
        return ss[:, :9].reshape((n, 3, 3)).copy()
    out = np.zeros((n, 3, 3), dtype=np.float64)
    if dim >= 3:
        out[:, 0, 0], out[:, 1, 1], out[:, 2, 2] = ss[:, 0], ss[:, 1], ss[:, 2]
    else:
        out[:, 0, 0] = out[:, 1, 1] = out[:, 2, 2] = ss[:, 0]
    return out


def gr2_trs_to_blender_np(
    pos: np.ndarray,
    rot_xyzw: np.ndarray,
    scale_shear: np.ndarray,
    world_scale: float = 1.0,
    axes: Optional[Sequence[Sequence[float]]] = None,
) -> np.ndarray:
    """Batched `coord.gr2_trs_to_blender_matrix`: (T, 3), (T, 4), (T, 9|3|1) -> (T, 4, 4) Blender matrices."""
    n = pos.shape[0]
    if axes:
        q = np.stack((rot_xyzw[:, 3], rot_xyzw[:, 0], rot_xyzw[:, 1], rot_xyzw[:, 2]), axis=1)
    else:
        # Legacy: quaternion (x, y, z, w) under the Y<->Z reflection -> Blender (w, -x, -z, -y)
        q = np.stack((rot_xyzw[:, 3], -rot_xyzw[:, 0], -rot_xyzw[:, 2], -rot_xyzw[:, 1]), axis=1)
    q_norm = np.linalg.norm(q, axis=1, keepdims=True)
    q = np.where(q_norm > 1e-12, q / np.where(q_norm > 1e-12, q_norm, 1.0), np.array([1.0, 0.0, 0.0, 0.0]))

    s_src = _scale_shear_to_mat3_np(scale_shear)
    out = np.zeros((n, 4, 4), dtype=np.float64)
    out[:, 3, 3] = 1.0
    if axes:
        k = gr2_basis_to_blender(axes)
        out[:, :3, :3] = k @ (_quat_wxyz_to_mat3_np(q) @ s_src) @ k.T
        out[:, :3, 3] = (pos @ k.T) * world_scale
    else:
        s_bl = s_src[:, _SWAP_YZ_PERM][:, :, _SWAP_YZ_PERM]  # C * S * C
        out[:, :3, :3] = _quat_wxyz_to_mat3_np(q) @ s_bl
        out[:, :3, 3] = pos[:, _SWAP_YZ_PERM] * world_scale
    return out


def decompose_np(mats: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Batched `Matrix.decompose()`: (T, 4, 4) -> loc (T, 3), quat wxyz (T, 4), scale (T, 3)."""
    loc = mats[:, :3, 3].copy()
    m3 = mats[:, :3, :3]
    size = np.linalg.norm(m3, axis=1)  # column lengths, (T, 3)
    negative = np.linalg.det(m3) < 0.0
    size[negative] *= -1.0
    rot = m3 / np.where(np.abs(size) > 1e-12, size, 1.0)[:, None, :]
    return loc, _mat3_to_quat_wxyz_np(rot), size


def make_quats_continuous(quats: np.ndarray) -> np.ndarray:
    """Flip quaternion signs so consecutive keys stay in the same hemisphere (shortest-path interpolation)."""
    if quats.shape[0] < 2:
        return quats
    dots = np.einsum("ij,ij->i", quats[1:], quats[:-1])
    signs = np.concatenate(([1.0], np.cumprod(np.where(dots < 0.0, -1.0, 1.0))))
    return quats * signs[:, None]


def _animated_curves(curves: Sequence[Optional[Gr2Curve]]) -> List[Gr2Curve]:
    return [
        c for c in curves
        if c is not None and not c.constant_value and len(c.knots) > 1 and len(c.controls) > 1
    ]


def track_key_times(
    curves: Sequence[Optional[Gr2Curve]],
    duration: float,
    sample_fps: float,
) -> Tuple[np.ndarray, int]:
    """Choose key times (seconds) and F-Curve interpolation for one bone track.

    Degree-1 (linear) and degree-0 (stepped) Granny curves are keyed exactly at their own knots,
    which reproduces them losslessly with LINEAR / CONSTANT interpolation. Higher-degree B-splines,
    or tracks mixing stepped and linear curves, are baked at `sample_fps` with LINEAR interpolation.
    """
    animated = _animated_curves(curves)
    if not animated:
        return np.zeros(1, dtype=np.float64), _INTERP_CONSTANT

    degrees = {max(0, c.degree) for c in animated}
    if degrees in ({0}, {1}):
        knots = np.concatenate([np.asarray(c.knots, dtype=np.float64) for c in animated])
        knots = knots[(knots > 0.0) & (knots < duration)]
        times = np.unique(np.concatenate(([0.0, duration], knots)))
        return times, (_INTERP_CONSTANT if degrees == {0} else _INTERP_LINEAR)

    frame_count = max(1, int(round(duration * sample_fps)) + 1)
    times = np.minimum(np.arange(frame_count, dtype=np.float64) / sample_fps, duration)
    return times, _INTERP_LINEAR


def _write_fcurve(
    action: bpy.types.Action,
    armature_obj: bpy.types.Object,
    data_path: str,
    index: int,
    group_name: str,
    frames: np.ndarray,
    values: np.ndarray,
    interpolation: int,
    cyclic: bool = False,
) -> None:
    fc = action.fcurve_ensure_for_datablock(armature_obj, data_path, index=index, group_name=group_name)
    count = frames.size
    co = np.empty((count, 2), dtype=np.float32)
    co[:, 0] = frames
    co[:, 1] = values
    fc.keyframe_points.add(count)
    fc.keyframe_points.foreach_set("co", co.ravel())
    fc.keyframe_points.foreach_set("interpolation", np.full(count, interpolation, dtype=np.int32))
    if cyclic and count > 1:
        fc.modifiers.new(type="CYCLES")
    fc.update()


def clip_is_closed(anim: Gr2Animation, tolerance: float = 0.1) -> bool:
    """True if every animated curve of `anim` ends (nearly) where it starts, as authored loops do.

    Compares raw curve values (quaternion components, local positions) at t = 0 and t = duration.
    """
    duration = anim.duration
    if duration <= 0.0:
        return False
    ends = np.array([0.0, duration])
    for tg in anim.track_groups:
        for track in tg.transform_tracks:
            for curve in (track.position, track.orientation, track.scale_shear):
                if curve is None or curve.constant_value or len(curve.knots) < 2:
                    continue
                v = evaluate_curve_np(curve, ends, (0.0,) * max(1, curve.dimension))
                gap = v[1] - v[0]
                if curve.dimension == 4 and np.dot(v[0], v[1]) < 0.0:
                    gap = v[1] + v[0]  # q and -q are the same rotation
                if np.abs(gap).max() > tolerance:
                    return False
    return True


def playback_end_frame(action: bpy.types.Action) -> int:
    """Last scene frame for playing `action` once. A cyclic clip's final frame duplicates its first, so
    it is left out to keep looped playback seamless."""
    # Durations are float32 seconds: 0.9333334 s * 30 fps lands on frame 29.000002, which is frame 29
    nearest = round(action.frame_end)
    end = int(nearest) if abs(action.frame_end - nearest) < 1e-3 else int(math.ceil(action.frame_end))
    if action.use_cyclic and end - 1 > int(action.frame_start):
        end -= 1
    return max(int(action.frame_start), end)


def build_action(
    armature_obj: bpy.types.Object,
    anim: Gr2Animation,
    skeleton: Optional[Gr2Skeleton] = None,
    fps: float = 30.0,
    scale: float = 1.0,
    action_name: str = "",
    push_to_nla: bool = True,
    set_scene_range: bool = True,
    loop: Optional[bool] = None,
    reverse: bool = False,
) -> bpy.types.Action:
    """Create a Blender 5.2 Slotted Action on `armature_obj` from a Gr2Animation.

    Keys are generated with NumPy per bone track (see `track_key_times`), grouped per bone, and the
    action gets a manual frame range (and cyclic flag for looping clips) for NLA / Action Editor use.

    `loop` says whether the clip cycles; the game's .anm `loop_count` is authoritative. When None, a clip
    loops if its Granny DefaultLoopCount is 0 (loop forever) and its end pose returns to its start pose
    (`clip_is_closed`), since MA2 exports leave DefaultLoopCount at 0 on one-shot clips too.
    Looping clips are sampled periodically (see `loop_curve`): the last key equals the first, and
    each F-curve gets a Cycles modifier so playback wraps without a seam.

    `reverse` plays the clip backwards, as the game does for entries marked `reversed`.

    A track may leave out a position, orientation or scale curve; the bone then keeps its rest value, taken
    from `skeleton`, else from what build_armature stored on the bone, else from the bone's rest matrix.
    """
    clip_name = action_name or anim.name or "MA2_Animation"
    action = bpy.data.actions.new(name=clip_name)
    action.use_fake_user = True
    slot = action.slots.new(id_type="OBJECT", name=armature_obj.name)

    if armature_obj.animation_data is None:
        armature_obj.animation_data_create()
    armature_obj.animation_data.action = action
    armature_obj.animation_data.action_slot = slot

    arm_data = armature_obj.data
    bone_by_lower = {b.name.lower(): b for b in arm_data.bones}

    # Granny file axes: prefer the animation's own ArtToolInfo, else the skeleton's
    axes = anim.axes or (skeleton.axes if skeleton is not None else None)

    skel_rest_by_lower: Dict[str, Gr2Transform] = {}
    if skeleton is not None:
        for sb in skeleton.bones:
            skel_rest_by_lower[sb.name.lower()] = sb.local_transform

    duration = max(0.0, anim.duration)
    if loop is None:
        loop = anim.default_loop_count == 0 and clip_is_closed(anim)
    cyclic = bool(loop) and duration > 0.0
    sample_fps = fps if fps > 0.0 else (1.0 / anim.time_step if anim.time_step > 0.0 else 30.0)

    for tg in anim.track_groups:
        for track in tg.transform_tracks:
            bl_bone = bone_by_lower.get(track.name.lower())
            if bl_bone is None:
                continue
            bname = bl_bone.name
            pose_bone = armature_obj.pose.bones.get(bname)
            if pose_bone is None:
                continue
            pose_bone.rotation_mode = "QUATERNION"

            # Pose basis that makes the bone follow the Granny pose exactly (see build_armature):
            #   basis = (B^-1 @ G_parent) @ L_anim @ (G^-1 @ B)
            # B = Blender rest frame, G = Granny rest world frame, L_anim = animated Granny local.
            g_rest = gr2_rest_world(bl_bone)
            g_parent = gr2_rest_world(bl_bone.parent) if bl_bone.parent is not None else Matrix.Identity(4)
            left = np.array(bl_bone.matrix_local.inverted() @ g_parent, dtype=np.float64)
            right = np.array(g_rest.inverted() @ bl_bone.matrix_local, dtype=np.float64)
            s_rest = skel_rest_by_lower.get(track.name.lower()) or gr2_rest_local(bl_bone)
            defaults = s_rest or Gr2Transform()

            times, interpolation = track_key_times(
                (track.position, track.orientation, track.scale_shear), duration, sample_fps
            )
            if cyclic:
                pos_c, rot_c, ss_c = (loop_curve(c, duration) for c in (track.position, track.orientation, track.scale_shear))
            else:
                pos_c, rot_c, ss_c = track.position, track.orientation, track.scale_shear
            pos = evaluate_curve_np(pos_c, times, defaults.position)
            rot = evaluate_curve_np(rot_c, times, defaults.orientation)
            ss = evaluate_curve_np(ss_c, times, defaults.scale_shear)

            local = gr2_trs_to_blender_np(pos, rot, ss, world_scale=scale, axes=axes)
            if s_rest is None and any(c is None for c in (pos_c, rot_c, ss_c)):
                _fill_missing_from_rest(
                    local, g_parent.inverted() @ g_rest, pos_c is not None, rot_c is not None, ss_c is not None
                )
            basis = left @ local @ right
            if reverse and times.size > 1:
                order = np.arange(times.size)[::-1]
                if interpolation == _INTERP_CONSTANT:
                    # A held key shows the value of the interval after it, which started one key earlier
                    order = np.append(order[1:], 0)
                basis = basis[order]
                times = (duration - times)[::-1]
            locs, quats, scales = decompose_np(basis)
            quats = make_quats_continuous(quats)
            if cyclic and times.size > 1 and abs(times[-1] - duration) < 1e-6 and abs(times[0]) < 1e-6:
                # Close the cycle exactly (periodic sampling already matches to float precision)
                locs[-1], scales[-1] = locs[0], scales[0]
                quats[-1] = quats[0] * (1.0 if np.dot(quats[-1], quats[0]) >= 0.0 else -1.0)

            frames = 1.0 + times * sample_fps
            bone_path = f'pose.bones["{bpy.utils.escape_identifier(bname)}"]'
            for prop, values in (("location", locs), ("rotation_quaternion", quats), ("scale", scales)):
                for idx in range(values.shape[1]):
                    _write_fcurve(
                        action, armature_obj, f"{bone_path}.{prop}", idx, bname,
                        frames, values[:, idx], interpolation, cyclic,
                    )

    # Manual frame range for the Action Editor / NLA, flagged cyclic for looping clips
    frame_end = 1.0 + duration * sample_fps
    action.use_frame_range = True
    action.frame_end = max(frame_end, 1.0)
    action.frame_start = 1.0
    action.use_cyclic = cyclic

    if set_scene_range:
        scene = bpy.context.scene
        fps_int = max(1, int(round(sample_fps)))
        scene.render.fps = fps_int
        scene.render.fps_base = fps_int / sample_fps
        scene.frame_start = 1
        scene.frame_end = playback_end_frame(action)

    if push_to_nla:
        track_nla = armature_obj.animation_data.nla_tracks.new()
        track_nla.name = clip_name
        strip = track_nla.strips.new(clip_name, 1, action)
        strip.action_slot = slot
        track_nla.mute = True

    return action


def build_clips(
    armature_obj: bpy.types.Object,
    clips: Sequence[AnimClipRef],
    source: AssetSource,
    skeleton: Optional[Gr2Skeleton] = None,
    fps: float = 30.0,
    scale: float = 1.0,
) -> Tuple[List[bpy.types.Action], List[str]]:
    """Build an action on `armature_obj` for every clip; returns (actions, warnings).

    The primary clip (else the first) is left active, with the scene's frame range and rate set to it.
    `skeleton` supplies the rest pose; without it, a skeleton in the clip's own file does.
    """
    actions: List[bpy.types.Action] = []
    warnings: List[str] = []
    active: Optional[bpy.types.Action] = None
    preferred = next((c for c in clips if c.primary), clips[0] if clips else None)
    bone_names = {b.name.lower() for b in armature_obj.data.bones}

    for clip in clips:
        try:
            gr2 = parse_gr2(source.read(clip.path))
            if not gr2.animations:
                warnings.append(f"{clip.path} holds no animation")
            for anim in gr2.animations:
                tracks = {t.name.lower() for tg in anim.track_groups for t in tg.transform_tracks}
                if not tracks & bone_names:
                    warnings.append(f"Animation {clip.path} moves no bone of {armature_obj.name}")
                    continue
                action = build_action(
                    armature_obj,
                    anim,
                    skeleton=skeleton or (gr2.skeletons[0] if gr2.skeletons else None),
                    fps=fps,
                    scale=scale,
                    action_name=(clip.name if len(gr2.animations) == 1 else "") or anim.name,
                    set_scene_range=False,
                    loop=clip.loop,
                    reverse=clip.reverse,
                )
                actions.append(action)
                if active is None or clip is preferred:
                    active = action
        except Exception as exc:
            warnings.append(f"Animation {clip.path} load failed: {exc}")

    if active is not None:
        armature_obj.animation_data.action = active
        armature_obj.animation_data.action_slot = active.slots[0]
        scene = bpy.context.scene
        if fps > 0.0:
            fps_int = max(1, int(round(fps)))
            scene.render.fps = fps_int
            scene.render.fps_base = fps_int / fps
        scene.frame_start = int(active.frame_start)
        scene.frame_end = playback_end_frame(active)
    return actions, warnings
