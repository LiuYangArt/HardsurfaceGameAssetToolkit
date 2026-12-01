# -*- coding: utf-8 -*-
"""
CAD Bevel Mask 工具函数
======================

提供 Plasticity Bridge 复杂倒角面标记、连通岛凹凸判定、
Bridge `groups`/`face_ids` 解码、缓存恢复与候选 Fillet 预选工具。
"""

import bpy
import bmesh
import json
import math
from collections import defaultdict, deque
from mathutils import Vector

from ..const import (
    CAD_BEVEL_FACE_IDS_PROP,
    CAD_BEVEL_MASK_ATTR,
    CAD_BEVEL_SIGN_ATTR,
)
from .mesh_attributes_utils import MeshAttributes

_CONVEXITY_EPSILON = 1e-7
_VALID_MARK_MODES = {"AUTO", "FORCE_CONVEX", "FORCE_CONCAVE"}


def get_or_create_bmesh_cad_bevel_layers(bm: bmesh.types.BMesh):
    """
    在 BMesh 上获取或创建 CAD Bevel 所需的 FACE 域属性层。

    Args:
        bm: 目标 BMesh 实例。

    Returns:
        tuple: `(mask_layer, sign_layer)`，分别对应 `HST_CADBevelMask`（FLOAT）与 `HST_CADBevelSign`（INT）。
    """
    mask_layer = bm.faces.layers.float.get(CAD_BEVEL_MASK_ATTR)
    if mask_layer is None:
        mask_layer = bm.faces.layers.float.new(CAD_BEVEL_MASK_ATTR)

    sign_layer = bm.faces.layers.int.get(CAD_BEVEL_SIGN_ATTR)
    if sign_layer is None:
        sign_layer = bm.faces.layers.int.new(CAD_BEVEL_SIGN_ATTR)

    return mask_layer, sign_layer


def ensure_mesh_cad_bevel_attributes(mesh_obj: bpy.types.Object):
    """
    在 Object Mode 下确保 Mesh 具备 CAD Bevel 所需的 FACE 域 Attribute。

    Args:
        mesh_obj: 目标 Mesh Object。

    Returns:
        tuple: `(mask_attr, sign_attr)`；若对象不是 MESH 则返回 `(None, None)`。
    """
    if mesh_obj is None or mesh_obj.type != "MESH":
        return None, None

    mask_attr = MeshAttributes.add(
        mesh_obj,
        attribute_name=CAD_BEVEL_MASK_ATTR,
        data_type="FLOAT",
        domain="FACE",
    )
    sign_attr = MeshAttributes.add(
        mesh_obj,
        attribute_name=CAD_BEVEL_SIGN_ATTR,
        data_type="INT",
        domain="FACE",
    )
    return mask_attr, sign_attr


def remove_mesh_cad_bevel_data(mesh_obj: bpy.types.Object) -> bool:
    """
    在 Object Mode 下清除整个 Mesh Object 的 CAD Bevel Attribute 与 Bridge face_id 缓存。

    Args:
        mesh_obj: 目标 Mesh Object。

    Returns:
        bool: 若实际移除了任意 Attribute 或 Object ID Prop 则返回 True，否则返回 False。
    """
    if mesh_obj is None or mesh_obj.type != "MESH":
        return False

    removed = False
    mesh_data = mesh_obj.data
    for attr_name in (CAD_BEVEL_MASK_ATTR, CAD_BEVEL_SIGN_ATTR):
        attr = mesh_data.attributes.get(attr_name)
        if attr is not None:
            mesh_data.attributes.remove(attr)
            removed = True

    if CAD_BEVEL_FACE_IDS_PROP in mesh_obj:
        del mesh_obj[CAD_BEVEL_FACE_IDS_PROP]
        removed = True

    if removed:
        mesh_data.update()
    return removed


def split_face_islands(bm: bmesh.types.BMesh, face_indices) -> list:
    """
    将给定的 Face 索引集合按共享 Edge 连通性拆分为多个连通岛。

    Args:
        bm: 目标 BMesh 实例。
        face_indices: 待拆分的 Face index 可迭代集合。

    Returns:
        list[set[int]]: 按每个岛最小 Face index 排序的连通岛列表。
    """
    bm.faces.ensure_lookup_table()
    face_count = len(bm.faces)
    valid_indices = {int(idx) for idx in face_indices if 0 <= int(idx) < face_count}
    visited = set()
    islands = []

    for seed_index in sorted(valid_indices):
        if seed_index in visited:
            continue
        island = set()
        queue = deque([seed_index])
        visited.add(seed_index)

        while queue:
            current_index = queue.popleft()
            island.add(current_index)
            current_face = bm.faces[current_index]
            for edge in current_face.edges:
                for neighbor_face in edge.link_faces:
                    neighbor_index = neighbor_face.index
                    if neighbor_index in valid_indices and neighbor_index not in visited:
                        visited.add(neighbor_index)
                        queue.append(neighbor_index)

        islands.append(island)

    islands.sort(key=lambda item: min(item))
    return islands


def classify_island_convexity(bm: bmesh.types.BMesh, island_face_indices) -> int:
    """
    判定倒角连通岛为外凸（Convex）还是内凹（Concave）。

    对多段圆角优先使用岛内部共享 Edge 两侧 Face 的曲率折向累加 `internal_score`
    （不受开环圆角两端 90° 截断端盖的干扰）；若岛内面共面（如 1 段倒角），
    回退到岛外边界边并排除与倒角面近乎垂直（`dot < 0.15`）的截断端盖边。
    `score > 1e-7` 判为内凹（`-1`），否则判为外凸（`+1`）。

    Args:
        bm: 目标 BMesh 实例。
        island_face_indices: 当前连通岛包含的 Face index 集合。

    Returns:
        int: `+1` 表示外凸（Convex），`-1` 表示内凹（Concave）。
    """
    bm.faces.ensure_lookup_table()
    bm.normal_update()

    island_set = set(island_face_indices)
    internal_score = 0.0
    internal_edge_count = 0
    seen_internal_edges = set()

    tangent_boundary_score = 0.0
    tangent_boundary_count = 0
    all_boundary_score = 0.0
    all_boundary_count = 0

    for face_index in island_set:
        if face_index < 0 or face_index >= len(bm.faces):
            continue
        face_in = bm.faces[face_index]
        normal_in = face_in.normal
        if normal_in.length_squared <= 1e-12:
            continue
        center_in = face_in.calc_center_median()

        for edge in face_in.edges:
            if len(edge.link_faces) != 2:
                continue
            face_a, face_b = edge.link_faces
            other_face = face_b if face_a.index == face_index else face_a
            normal_other = other_face.normal
            if normal_other.length_squared <= 1e-12:
                continue
            edge_length = edge.calc_length()
            if edge_length <= 1e-12:
                continue
            edge_mid = (edge.verts[0].co + edge.verts[1].co) * 0.5

            if other_face.index in island_set:
                edge_key = (
                    min(face_index, other_face.index),
                    max(face_index, other_face.index),
                )
                if edge_key in seen_internal_edges:
                    continue
                seen_internal_edges.add(edge_key)
                center_other = other_face.calc_center_median()
                bend = (
                    (center_other - edge_mid).dot(normal_in)
                    + (center_in - edge_mid).dot(normal_other)
                ) * edge_length
                internal_score += bend
                internal_edge_count += 1
            else:
                term = (center_in - edge_mid).dot(normal_other) * edge_length
                all_boundary_score += term
                all_boundary_count += 1
                if normal_in.dot(normal_other) > 0.15:
                    tangent_boundary_score += term
                    tangent_boundary_count += 1

    if internal_edge_count > 0 and abs(internal_score) > _CONVEXITY_EPSILON:
        return -1 if internal_score > 0.0 else 1

    if tangent_boundary_count > 0 and abs(tangent_boundary_score) > _CONVEXITY_EPSILON:
        return -1 if tangent_boundary_score > 0.0 else 1

    if all_boundary_count > 0 and all_boundary_score > _CONVEXITY_EPSILON:
        return -1
    return 1


def apply_cad_bevel_mark_on_bmesh(
    bm: bmesh.types.BMesh,
    selected_face_indices,
    mode: str = "AUTO",
    weight: float = 1.0,
) -> dict:
    """
    在 BMesh 上对选中面按连通岛写入 `HST_CADBevelMask` 与 `HST_CADBevelSign`。

    Args:
        bm: 目标 BMesh 实例。
        selected_face_indices: 需要标记的 Face index 集合。
        mode: 标记模式，支持 `"AUTO"`、`"FORCE_CONVEX"`、`"FORCE_CONCAVE"`。
        weight: 外凸面写入的 Mask 权重，范围 `[0.0, 1.0]`。

    Returns:
        dict: 包含 `convex_islands`、`concave_islands`、`convex_faces`、
              `concave_faces`、`face_results`（`face_index -> (mask, sign)`）的统计字典。
    """
    clamped_weight = max(0.0, min(1.0, float(weight)))
    effective_mode = mode if mode in _VALID_MARK_MODES else "AUTO"
    mask_layer, sign_layer = get_or_create_bmesh_cad_bevel_layers(bm)
    islands = split_face_islands(bm, selected_face_indices)

    convex_islands = 0
    concave_islands = 0
    convex_faces = 0
    concave_faces = 0
    face_results = {}

    for island in islands:
        if effective_mode == "FORCE_CONVEX":
            sign = 1
        elif effective_mode == "FORCE_CONCAVE":
            sign = -1
        else:
            sign = classify_island_convexity(bm, island)

        if sign > 0:
            mask_value = clamped_weight
            convex_islands += 1
            convex_faces += len(island)
        else:
            mask_value = 0.0
            concave_islands += 1
            concave_faces += len(island)

        for face_index in island:
            face = bm.faces[face_index]
            face[mask_layer] = mask_value
            face[sign_layer] = sign
            face_results[face_index] = (mask_value, sign)

    return {
        "convex_islands": convex_islands,
        "concave_islands": concave_islands,
        "convex_faces": convex_faces,
        "concave_faces": concave_faces,
        "face_results": face_results,
    }


def _extract_int_sequence(value):
    """
    将 Blender IDPropertyArray 或 Python 序列安全转换为整数列表。

    Args:
        value: 待转换的序列对象。

    Returns:
        list[int] | None: 转换成功返回整数列表，否则返回 None。
    """
    if value is None:
        return None
    try:
        return [int(item) for item in value]
    except (TypeError, ValueError):
        return None


def _decode_ranges_as_faces(ranges: list, poly_count: int) -> dict:
    """
    将排序后的游程段按 Polygon 索引模式解码为 `poly_index -> face_id`。

    Args:
        ranges: `(start, count, face_id)` 元组列表。
        poly_count: Mesh Polygon 总数。

    Returns:
        dict[int, int]: Polygon index 到 Plasticity `face_id` 的映射。
    """
    poly_to_face_id = {}
    for start, count, face_id in ranges:
        if start < 0 or count <= 0:
            continue
        end = min(start + count, poly_count)
        for poly_index in range(start, end):
            if poly_index not in poly_to_face_id:
                poly_to_face_id[poly_index] = face_id
    return poly_to_face_id


def _decode_ranges_as_loops(ranges: list, mesh_data: bpy.types.Mesh) -> dict:
    """
    将排序后的游程段按 Loop 索引模式解码，并通过多数投票映射为 `poly_index -> face_id`。

    Args:
        ranges: `(start, count, face_id)` 元组列表。
        mesh_data: 目标 `bpy.types.Mesh` 数据块。

    Returns:
        dict[int, int]: Polygon index 到 Plasticity `face_id` 的映射。
    """
    loop_count = len(mesh_data.loops)
    loop_face_ids = [None] * loop_count
    for start, count, face_id in ranges:
        if start < 0 or count <= 0:
            continue
        end = min(start + count, loop_count)
        for loop_index in range(start, end):
            if loop_face_ids[loop_index] is None:
                loop_face_ids[loop_index] = face_id

    poly_to_face_id = {}
    for poly in mesh_data.polygons:
        loop_start = poly.loop_start
        loop_end = loop_start + poly.loop_total
        best_face_id = None
        best_count = 0
        counts = {}
        for loop_index in range(loop_start, loop_end):
            face_id = loop_face_ids[loop_index]
            if face_id is None:
                continue
            count = counts.get(face_id, 0) + 1
            counts[face_id] = count
            if count > best_count:
                best_count = count
                best_face_id = face_id
        if best_face_id is not None:
            poly_to_face_id[poly.index] = best_face_id
    return poly_to_face_id


def decode_bridge_face_ids(
    mesh_data: bpy.types.Mesh,
    expected_face_count=None,
    expected_loop_count=None,
) -> dict:
    """
    解码 Plasticity Bridge 写入 Mesh 的 `groups` 游程编码与 `face_ids` 映射。

    对齐 Bridge 原生 `_build_face_id_map` 策略，兼容 Refacet 成 Ngon 后的 `faces`/`loops`
    双索引模式与部分未覆盖 Loop 情况；当拓扑越界或 Edit Mode 增删面导致失配时返回 `status="mismatch"`。

    Args:
        mesh_data: 目标 `bpy.types.Mesh` 数据块。
        expected_face_count: 可选，Edit Mode 下当前 BMesh 的 Face 数量，用于检测未同步的拓扑改动。
        expected_loop_count: 可选，Edit Mode 下当前 BMesh 的 Loop 总数，用于检测未同步的拓扑改动。

    Returns:
        dict: 包含 `status`（`"ok"` / `"missing"` / `"mismatch"`）、`mode`、
              `poly_to_face_id`、`face_id_to_polys` 与 `reason` 的结果字典。
    """
    if mesh_data is None or "groups" not in mesh_data or "face_ids" not in mesh_data:
        return {
            "status": "missing",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "no_bridge_data",
        }

    groups = _extract_int_sequence(mesh_data.get("groups"))
    face_ids = _extract_int_sequence(mesh_data.get("face_ids"))
    if (
        not groups
        or not face_ids
        or len(groups) < 2
        or len(groups) % 2 != 0
        or len(groups) // 2 != len(face_ids)
    ):
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "invalid_groups_layout",
        }

    poly_count = len(mesh_data.polygons)
    loop_count = len(mesh_data.loops)
    if poly_count == 0 or loop_count == 0:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "empty_mesh",
        }

    if expected_face_count is not None and int(expected_face_count) != poly_count:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "edit_face_count_changed",
        }
    if expected_loop_count is not None and int(expected_loop_count) != loop_count:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "edit_loop_count_changed",
        }

    counts_total = 0
    max_end = 0
    ranges = []
    group_count = len(face_ids)
    for group_idx in range(group_count):
        start = groups[group_idx * 2]
        count = groups[group_idx * 2 + 1]
        if start < 0 or count < 0:
            return {
                "status": "mismatch",
                "mode": None,
                "poly_to_face_id": {},
                "face_id_to_polys": {},
                "reason": "negative_range",
            }
        counts_total += count
        end = start + count
        if end > max_end:
            max_end = end
        if count > 0:
            ranges.append((start, count, face_ids[group_idx]))

    if not ranges:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "empty_ranges",
        }

    if max_end > loop_count:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "range_exceeds_loops",
        }

    ranges.sort(key=lambda item: item[0])

    if counts_total == loop_count and max_end <= loop_count:
        preferred_mode = "loops"
    elif max_end <= poly_count:
        preferred_mode = "faces"
    else:
        preferred_mode = "loops"

    loop_map = _decode_ranges_as_loops(ranges, mesh_data)
    if max_end <= poly_count:
        face_map = _decode_ranges_as_faces(ranges, poly_count)
        if preferred_mode == "faces":
            if len(loop_map) > len(face_map):
                mode = "loops"
                poly_to_face_id = loop_map
            else:
                mode = "faces"
                poly_to_face_id = face_map
        else:
            if len(face_map) > len(loop_map):
                mode = "faces"
                poly_to_face_id = face_map
            else:
                mode = "loops"
                poly_to_face_id = loop_map
    else:
        mode = "loops"
        poly_to_face_id = loop_map

    if not poly_to_face_id:
        return {
            "status": "mismatch",
            "mode": None,
            "poly_to_face_id": {},
            "face_id_to_polys": {},
            "reason": "empty_decoded_mapping",
        }

    face_id_to_polys = defaultdict(list)
    for poly_index in sorted(poly_to_face_id.keys()):
        face_id_to_polys[poly_to_face_id[poly_index]].append(poly_index)

    return {
        "status": "ok",
        "mode": mode,
        "poly_to_face_id": poly_to_face_id,
        "face_id_to_polys": dict(face_id_to_polys),
        "reason": "",
    }


def load_cached_cad_bevel_face_ids(mesh_obj: bpy.types.Object) -> dict:
    """
    从 Object ID Prop 读取已缓存的 Plasticity `face_id` 标记配置。

    Args:
        mesh_obj: 目标 Mesh Object。

    Returns:
        dict[str, dict]: 规范化后的缓存字典 `{str(face_id): {"mode": str, "weight": float}}`。
    """
    if mesh_obj is None or CAD_BEVEL_FACE_IDS_PROP not in mesh_obj:
        return {}

    raw_value = mesh_obj.get(CAD_BEVEL_FACE_IDS_PROP)
    if not raw_value:
        return {}

    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
    elif isinstance(raw_value, dict):
        parsed = raw_value
    else:
        return {}

    if not isinstance(parsed, dict):
        return {}

    normalized = {}
    for key, entry in parsed.items():
        try:
            face_id_key = str(int(key))
        except (TypeError, ValueError):
            continue

        if isinstance(entry, str):
            entry_mode = entry if entry in _VALID_MARK_MODES else "AUTO"
            entry_weight = 1.0
        elif isinstance(entry, dict):
            raw_mode = entry.get("mode", "AUTO")
            entry_mode = raw_mode if raw_mode in _VALID_MARK_MODES else "AUTO"
            try:
                entry_weight = max(0.0, min(1.0, float(entry.get("weight", 1.0))))
            except (TypeError, ValueError):
                entry_weight = 1.0
        else:
            continue

        normalized[face_id_key] = {
            "mode": entry_mode,
            "weight": entry_weight,
        }

    return normalized


def save_cached_cad_bevel_face_ids(mesh_obj: bpy.types.Object, cache_dict: dict):
    """
    将 Plasticity `face_id` 标记配置序列化写入 Object ID Prop。

    Args:
        mesh_obj: 目标 Mesh Object。
        cache_dict: 规范化后的缓存字典；若为空则移除该 Object ID Prop。
    """
    if mesh_obj is None:
        return

    if not cache_dict:
        if CAD_BEVEL_FACE_IDS_PROP in mesh_obj:
            del mesh_obj[CAD_BEVEL_FACE_IDS_PROP]
        return

    mesh_obj[CAD_BEVEL_FACE_IDS_PROP] = json.dumps(
        cache_dict,
        sort_keys=True,
        separators=(",", ":"),
    )


def update_cached_cad_bevel_face_ids(
    mesh_obj: bpy.types.Object,
    poly_to_face_id: dict,
    face_indices,
    mode: str,
    weight: float,
) -> int:
    """
    将本次标记涉及的 Plasticity `face_id` 增量合并写入 Object 缓存。

    Args:
        mesh_obj: 目标 Mesh Object。
        poly_to_face_id: `poly_index -> face_id` 映射字典。
        face_indices: 本次被标记的 Face index 集合。
        mode: 标记模式（`"AUTO"` / `"FORCE_CONVEX"` / `"FORCE_CONCAVE"`）。
        weight: 写入权重。

    Returns:
        int: 本次更新的唯一 `face_id` 数量。
    """
    if not poly_to_face_id or not face_indices:
        return 0

    effective_mode = mode if mode in _VALID_MARK_MODES else "AUTO"
    clamped_weight = max(0.0, min(1.0, float(weight)))
    cache = load_cached_cad_bevel_face_ids(mesh_obj)

    touched_ids = set()
    for face_index in face_indices:
        face_id = poly_to_face_id.get(int(face_index))
        if face_id is not None:
            touched_ids.add(str(int(face_id)))

    if not touched_ids:
        return 0

    for face_id_key in touched_ids:
        cache[face_id_key] = {
            "mode": effective_mode,
            "weight": clamped_weight,
        }

    save_cached_cad_bevel_face_ids(mesh_obj, cache)
    return len(touched_ids)


def remove_cached_cad_bevel_face_ids(
    mesh_obj: bpy.types.Object,
    poly_to_face_id: dict,
    cleared_face_indices,
    remaining_marked_face_indices,
) -> int:
    """
    从 Object 缓存中移除已被清空且不再包含其他已标记面的 Plasticity `face_id`。

    Args:
        mesh_obj: 目标 Mesh Object。
        poly_to_face_id: `poly_index -> face_id` 映射字典。
        cleared_face_indices: 本次清除标记的 Face index 集合。
        remaining_marked_face_indices: 清除后仍带有 CAD Bevel 标记的 Face index 集合。

    Returns:
        int: 从缓存中移除的 `face_id` 数量。
    """
    if not poly_to_face_id or not cleared_face_indices:
        return 0

    cache = load_cached_cad_bevel_face_ids(mesh_obj)
    if not cache:
        return 0

    remaining_ids = {
        str(int(poly_to_face_id[idx]))
        for idx in remaining_marked_face_indices
        if int(idx) in poly_to_face_id
    }

    removed_count = 0
    for face_index in cleared_face_indices:
        face_id = poly_to_face_id.get(int(face_index))
        if face_id is None:
            continue
        face_id_key = str(int(face_id))
        if face_id_key in cache and face_id_key not in remaining_ids:
            del cache[face_id_key]
            removed_count += 1

    if removed_count > 0:
        save_cached_cad_bevel_face_ids(mesh_obj, cache)
    return removed_count


def compute_group_stats(group_faces: list, bm: bmesh.types.BMesh):
    """
    计算每个 B-Rep Face Group 的总面积与组内法线最大弯曲夹角（度）。

    Args:
        group_faces: 二维列表，`group_faces[g]` 为第 `g` 个 group 的 Face index 列表。
        bm: 目标 BMesh 实例。

    Returns:
        tuple: `(group_areas, group_max_angles)`。
    """
    bm.faces.ensure_lookup_table()
    bm.normal_update()

    group_count = len(group_faces)
    group_areas = [0.0] * group_count
    group_normal_sums = [Vector((0.0, 0.0, 0.0)) for _ in range(group_count)]

    for group_idx, faces in enumerate(group_faces):
        for face_index in faces:
            if face_index < 0 or face_index >= len(bm.faces):
                continue
            face = bm.faces[face_index]
            group_areas[group_idx] += face.calc_area()
            group_normal_sums[group_idx] += face.normal

    group_max_angles = [0.0] * group_count
    for group_idx, faces in enumerate(group_faces):
        normal_sum = group_normal_sums[group_idx]
        if normal_sum.length_squared > 0.0:
            avg_normal = normal_sum.normalized()
        else:
            avg_normal = Vector((0.0, 0.0, 1.0))

        max_angle = 0.0
        for face_index in faces:
            if face_index < 0 or face_index >= len(bm.faces):
                continue
            face = bm.faces[face_index]
            dot_val = max(-1.0, min(1.0, avg_normal.dot(face.normal)))
            angle = math.degrees(math.acos(dot_val))
            if angle > max_angle:
                max_angle = angle
        group_max_angles[group_idx] = max_angle

    return group_areas, group_max_angles


def build_group_adjacency(bm: bmesh.types.BMesh, face_to_group: dict, group_count: int) -> list:
    """
    构建各 B-Rep Face Group 之间通过流形 Edge 连接的邻接表。

    Args:
        bm: 目标 BMesh 实例。
        face_to_group: `face_index -> group_idx` 映射字典。
        group_count: Group 总数。

    Returns:
        list[set[int]]: 每个 group 相邻的其他 group 索引集合。
    """
    adjacency = [set() for _ in range(group_count)]
    for edge in bm.edges:
        if len(edge.link_faces) != 2:
            continue
        face_a, face_b = edge.link_faces
        group_a = face_to_group.get(face_a.index)
        group_b = face_to_group.get(face_b.index)
        if group_a is None or group_b is None or group_a == group_b:
            continue
        adjacency[group_a].add(group_b)
        adjacency[group_b].add(group_a)
    return adjacency


def is_fillet_group(
    group_idx: int,
    group_areas: list,
    group_max_angles: list,
    adjacency: list,
    min_curvature_angle: float,
    max_area_ratio: float,
    min_adjacent_groups: int,
) -> bool:
    """
    判断单个 B-Rep Face Group 是否符合 CAD Fillet 的法线弯曲角、面积比与邻接数特征。

    Args:
        group_idx: 待判定的 group 索引。
        group_areas: 所有 group 的总面积列表。
        group_max_angles: 所有 group 的组内法线最大夹角（度）列表。
        adjacency: group 邻接表。
        min_curvature_angle: 最小法线弯曲角阈值（度）。
        max_area_ratio: 相对最大邻接面组面积的面积比上限。
        min_adjacent_groups: 最小邻接 group 数量。

    Returns:
        bool: 符合候选 Fillet 条件返回 True，否则返回 False。
    """
    if group_max_angles[group_idx] < min_curvature_angle:
        return False
    neighbors = adjacency[group_idx]
    if len(neighbors) < min_adjacent_groups:
        return False
    max_neighbor_area = 0.0
    for neighbor_id in neighbors:
        area = group_areas[neighbor_id]
        if area > max_neighbor_area:
            max_neighbor_area = area
    if max_neighbor_area <= 0.0:
        return False
    return group_areas[group_idx] <= max_neighbor_area * max_area_ratio


def detect_plasticity_fillet_candidates(
    mesh_obj: bpy.types.Object,
    bm: bmesh.types.BMesh,
    min_curvature_angle: float = 5.0,
    max_area_ratio: float = 0.06,
    min_adjacent_groups: int = 2,
    convex_only: bool = True,
) -> dict:
    """
    基于 Plasticity Bridge `groups`/`face_ids` 预选候选 CAD Fillet 面。

    Args:
        mesh_obj: 目标 Mesh Object。
        bm: 与该 Mesh 对应的 BMesh 实例。
        min_curvature_angle: 最小法线弯曲角阈值（度）。
        max_area_ratio: 相对最大邻接面组的面积比上限。
        min_adjacent_groups: 最小邻接 group 数量。
        convex_only: 为 True 时仅保留外凸候选 Fillet，过滤内凹圆角。

    Returns:
        dict: 包含 `status`、`candidate_face_indices`、`candidate_group_count`、
              `skipped_concave_groups` 与 `reason` 的字典。
    """
    bm.faces.ensure_lookup_table()
    expected_face_count = len(bm.faces)
    expected_loop_count = sum(len(face.loops) for face in bm.faces)
    decoded = decode_bridge_face_ids(
        mesh_obj.data,
        expected_face_count=expected_face_count,
        expected_loop_count=expected_loop_count,
    )
    if decoded["status"] != "ok":
        return {
            "status": decoded["status"],
            "candidate_face_indices": set(),
            "candidate_group_count": 0,
            "skipped_concave_groups": 0,
            "reason": decoded["reason"],
        }

    face_id_to_polys = decoded["face_id_to_polys"]
    group_face_ids = sorted(face_id_to_polys.keys())
    group_faces = [face_id_to_polys[face_id] for face_id in group_face_ids]
    face_to_group = {}
    for group_idx, faces in enumerate(group_faces):
        for face_index in faces:
            face_to_group[face_index] = group_idx

    group_areas, group_max_angles = compute_group_stats(group_faces, bm)
    adjacency = build_group_adjacency(bm, face_to_group, len(group_faces))

    candidate_face_indices = set()
    candidate_group_count = 0
    skipped_concave_groups = 0

    for group_idx, faces in enumerate(group_faces):
        if not is_fillet_group(
            group_idx,
            group_areas,
            group_max_angles,
            adjacency,
            min_curvature_angle,
            max_area_ratio,
            min_adjacent_groups,
        ):
            continue

        if convex_only and classify_island_convexity(bm, set(faces)) < 0:
            skipped_concave_groups += 1
            continue

        candidate_group_count += 1
        candidate_face_indices.update(faces)

    return {
        "status": "ok",
        "candidate_face_indices": candidate_face_indices,
        "candidate_group_count": candidate_group_count,
        "skipped_concave_groups": skipped_concave_groups,
        "reason": "",
    }


def restore_cad_bevel_from_bridge(
    mesh_obj: bpy.types.Object,
    bm: bmesh.types.BMesh = None,
) -> dict:
    """
    根据 Object 缓存的 `hst_cad_bevel_face_ids` 与当前 Mesh 的 Bridge `groups`/`face_ids` 恢复倒角标记。

    Args:
        mesh_obj: 目标 Mesh Object。
        bm: 可选，若调用方处于 Edit Mode，传入 `bmesh.from_edit_mesh(mesh_obj.data)`；
            为 None 时在 Object Mode 下自行读写 `mesh_obj.data`。

    Returns:
        dict: 包含 `status`、`matched_ids`、`total_cached_ids`、`missing_ids`、
              `convex_faces`、`concave_faces` 与 `reason` 的结果字典。
    """
    cache = load_cached_cad_bevel_face_ids(mesh_obj)
    if not cache:
        return {
            "status": "no_cache",
            "matched_ids": 0,
            "total_cached_ids": 0,
            "missing_ids": 0,
            "convex_faces": 0,
            "concave_faces": 0,
            "reason": "no_cached_face_ids",
        }

    expected_face_count = len(bm.faces) if bm is not None else None
    expected_loop_count = sum(len(face.loops) for face in bm.faces) if bm is not None else None
    decoded = decode_bridge_face_ids(
        mesh_obj.data,
        expected_face_count=expected_face_count,
        expected_loop_count=expected_loop_count,
    )
    if decoded["status"] != "ok":
        return {
            "status": decoded["status"],
            "matched_ids": 0,
            "total_cached_ids": len(cache),
            "missing_ids": len(cache),
            "convex_faces": 0,
            "concave_faces": 0,
            "reason": decoded["reason"],
        }

    face_id_to_polys = decoded["face_id_to_polys"]
    auto_groups = defaultdict(set)
    force_convex_groups = defaultdict(set)
    force_concave_faces = set()
    matched_ids = 0
    missing_ids = 0

    for face_id_key, entry in cache.items():
        face_id = int(face_id_key)
        polys = face_id_to_polys.get(face_id)
        if not polys:
            missing_ids += 1
            continue
        matched_ids += 1
        entry_mode = entry["mode"]
        entry_weight = round(float(entry["weight"]), 6)
        if entry_mode == "FORCE_CONVEX":
            force_convex_groups[entry_weight].update(polys)
        elif entry_mode == "FORCE_CONCAVE":
            force_concave_faces.update(polys)
        else:
            auto_groups[entry_weight].update(polys)

    owns_bm = bm is None
    if owns_bm:
        bm = bmesh.new()
        bm.from_mesh(mesh_obj.data)

    try:
        bm.faces.ensure_lookup_table()
        mask_layer, sign_layer = get_or_create_bmesh_cad_bevel_layers(bm)
        for face in bm.faces:
            face[mask_layer] = 0.0
            face[sign_layer] = 0

        convex_faces = 0
        concave_faces = 0

        for weight_val, face_set in auto_groups.items():
            stats = apply_cad_bevel_mark_on_bmesh(
                bm, face_set, mode="AUTO", weight=weight_val
            )
            convex_faces += stats["convex_faces"]
            concave_faces += stats["concave_faces"]

        for weight_val, face_set in force_convex_groups.items():
            stats = apply_cad_bevel_mark_on_bmesh(
                bm, face_set, mode="FORCE_CONVEX", weight=weight_val
            )
            convex_faces += stats["convex_faces"]

        if force_concave_faces:
            stats = apply_cad_bevel_mark_on_bmesh(
                bm, force_concave_faces, mode="FORCE_CONCAVE", weight=0.0
            )
            concave_faces += stats["concave_faces"]

        if owns_bm:
            bm.to_mesh(mesh_obj.data)
            mesh_obj.data.update()
        else:
            bmesh.update_edit_mesh(mesh_obj.data, loop_triangles=False, destructive=False)
    finally:
        if owns_bm:
            bm.free()

    return {
        "status": "ok",
        "matched_ids": matched_ids,
        "total_cached_ids": len(cache),
        "missing_ids": missing_ids,
        "convex_faces": convex_faces,
        "concave_faces": concave_faces,
        "reason": "",
    }


def expand_faces_by_bridge_face_id(
    mesh_obj: bpy.types.Object,
    face_indices,
    bm: bmesh.types.BMesh = None,
) -> dict:
    """
    按 Plasticity Bridge 的 `face_id` 将给定的 Face 索引集合扩选为整块 B-Rep 面。

    Args:
        mesh_obj: 目标 Mesh Object。
        face_indices: 初始选中的 Face index 集合。
        bm: 可选，若处于 Edit Mode，传入当前 BMesh 以校验拓扑一致性。

    Returns:
        dict: 包含 `status`、`expanded_face_indices`、`matched_face_ids`、
              `added_count` 与 `reason` 的字典。
    """
    base_set = {int(idx) for idx in face_indices}
    expected_face_count = len(bm.faces) if bm is not None else None
    expected_loop_count = sum(len(face.loops) for face in bm.faces) if bm is not None else None
    decoded = decode_bridge_face_ids(
        mesh_obj.data,
        expected_face_count=expected_face_count,
        expected_loop_count=expected_loop_count,
    )
    if decoded["status"] != "ok":
        return {
            "status": decoded["status"],
            "expanded_face_indices": base_set,
            "matched_face_ids": set(),
            "added_count": 0,
            "reason": decoded["reason"],
        }

    poly_to_face_id = decoded["poly_to_face_id"]
    face_id_to_polys = decoded["face_id_to_polys"]
    matched_ids = set()
    expanded = set(base_set)

    for face_index in base_set:
        face_id = poly_to_face_id.get(face_index)
        if face_id is None:
            continue
        matched_ids.add(face_id)
        expanded.update(face_id_to_polys.get(face_id, ()))

    return {
        "status": "ok",
        "expanded_face_indices": expanded,
        "matched_face_ids": matched_ids,
        "added_count": max(0, len(expanded) - len(base_set)),
        "reason": "",
    }


def ensure_cad_bevel_restored_if_missing(
    mesh_obj: bpy.types.Object,
    bm: bmesh.types.BMesh = None,
) -> dict:
    """
    若 Mesh 上的 CAD Bevel Attribute 已被 Refacet/Refresh 清空但 Object 缓存仍在，则自动恢复。

    Args:
        mesh_obj: 目标 Mesh Object。
        bm: 可选，若处于 Edit Mode，传入 `bmesh.from_edit_mesh(mesh_obj.data)`；
            为 None 时按 Object Mode 检查并恢复。

    Returns:
        dict: 包含 `auto_restored`（bool）与 `result`（恢复结果字典或 None）。
    """
    if mesh_obj is None or mesh_obj.type != "MESH":
        return {"auto_restored": False, "result": None}

    cache = load_cached_cad_bevel_face_ids(mesh_obj)
    if not cache:
        return {"auto_restored": False, "result": None}

    if bm is not None:
        has_attrs = (
            bm.faces.layers.float.get(CAD_BEVEL_MASK_ATTR) is not None
            or bm.faces.layers.int.get(CAD_BEVEL_SIGN_ATTR) is not None
        )
    else:
        has_attrs = (
            CAD_BEVEL_MASK_ATTR in mesh_obj.data.attributes
            or CAD_BEVEL_SIGN_ATTR in mesh_obj.data.attributes
        )

    if has_attrs:
        return {"auto_restored": False, "result": None}

    restore_result = restore_cad_bevel_from_bridge(mesh_obj, bm=bm)
    auto_restored = (
        restore_result["status"] == "ok" and restore_result["matched_ids"] > 0
    )
    return {"auto_restored": auto_restored, "result": restore_result}
