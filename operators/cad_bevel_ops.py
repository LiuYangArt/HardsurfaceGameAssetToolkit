# -*- coding: utf-8 -*-
"""
CAD Bevel Mask Operators
========================

提供 Plasticity Bridge 复杂倒角面的标记、清除、选区复核、
候选 Fillet 预选以及 Bridge Refresh 后恢复标记的 Blender Operators。
"""

import bpy
import bmesh

from ..const import (
    CAD_BEVEL_MASK_ATTR,
    CAD_BEVEL_SIGN_ATTR,
    UCX_PREFIX,
)
from ..utils.cad_bevel_mask_utils import (
    apply_cad_bevel_mark_on_bmesh,
    decode_bridge_face_ids,
    detect_plasticity_fillet_candidates,
    ensure_cad_bevel_restored_if_missing,
    expand_faces_by_bridge_face_id,
    remove_cached_cad_bevel_face_ids,
    remove_mesh_cad_bevel_data,
    restore_cad_bevel_from_bridge,
    update_cached_cad_bevel_face_ids,
)


def _collect_target_meshes(context):
    """
    收集当前上下文中可用于 CAD Bevel 操作的有效 Mesh Object 列表。

    在 Edit Mode 下优先返回 `context.objects_in_mode` 中的有效 Mesh；
    在 Object Mode 下返回 `context.selected_objects` 中的有效 Mesh（排除 `UCX_` 碰撞体）。

    Args:
        context: Blender 当前上下文。

    Returns:
        list[bpy.types.Object]: 去重后的目标 Mesh Object 列表。
    """
    if context.mode == "EDIT_MESH":
        source_objects = list(getattr(context, "objects_in_mode", None) or [])
        if not source_objects and context.edit_object is not None:
            source_objects = [context.edit_object]
    else:
        source_objects = list(context.selected_objects or [])

    result = []
    seen = set()
    for obj in source_objects:
        if obj is None or obj.type != "MESH":
            continue
        if obj.name.startswith(UCX_PREFIX):
            continue
        if obj.as_pointer() in seen:
            continue
        seen.add(obj.as_pointer())
        result.append(obj)
    return result


def _ensure_edit_face_mode(context, target_meshes):
    """
    确保当前处于 Edit Mode 且选择模式为 Face 模式。

    Args:
        context: Blender 当前上下文。
        target_meshes: 目标 Mesh Object 列表。

    Returns:
        list[bpy.types.Object]: 当前处于 Edit Mode 的目标 Mesh Object 列表。
    """
    if context.mode != "EDIT_MESH":
        active_obj = context.active_object
        if active_obj not in target_meshes:
            context.view_layer.objects.active = target_meshes[0]
        bpy.ops.object.mode_set(mode="EDIT")

    context.tool_settings.mesh_select_mode = (False, False, True)
    edit_meshes = _collect_target_meshes(context)
    return edit_meshes if edit_meshes else target_meshes


class HST_OT_MarkCADBevelFaces(bpy.types.Operator):
    """将选中的 CAD 倒角面固化为 HST_CADBevelMask / HST_CADBevelSign 属性"""

    bl_idname = "hst.mark_cad_bevel_faces"
    bl_label = "Mark CAD Bevel"
    bl_description = (
        "将当前选中的 CAD Fillet 面固化为 FACE 域属性（外凸进 WearMask G 通道，内凹置 0），"
        "并在存在 Plasticity Bridge face_ids 时缓存供 Refresh 后恢复"
    )
    bl_options = {"REGISTER", "UNDO"}

    mode: bpy.props.EnumProperty(
        name="Mode",
        description="倒角面凹凸判定与写入模式",
        items=[
            ("AUTO", "Auto", "按连通岛自动判凹凸：外凸写 Weight，内凹置 0"),
            ("FORCE_CONVEX", "Force Convex", "强制作为外凸写入 Weight 与 Sign=+1"),
            ("FORCE_CONCAVE", "Force Concave", "强制作为内凹写入 0.0 与 Sign=-1"),
        ],
        default="AUTO",
    )
    weight: bpy.props.FloatProperty(
        name="Weight",
        description="外凸 CAD 倒角面写入 HST_CADBevelMask 的权重",
        default=1.0,
        min=0.0,
        max=1.0,
    )
    expand_by_face_id: bpy.props.BoolProperty(
        name="Expand by Face ID",
        description="存在 Plasticity Bridge face_id 时，自动将选中面扩选为整块 B-Rep 面后再标记",
        default=True,
    )

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        is_edit_mode = context.mode == "EDIT_MESH"
        total_convex_islands = 0
        total_concave_islands = 0
        total_convex_faces = 0
        total_concave_faces = 0
        total_cached_ids = 0
        total_expanded_added = 0
        topology_mismatch_objects = []
        any_selected_faces = False

        for obj in target_meshes:
            if is_edit_mode:
                bm = bmesh.from_edit_mesh(obj.data)
            else:
                bm = bmesh.new()
                bm.from_mesh(obj.data)

            try:
                bm.faces.ensure_lookup_table()
                selected_face_indices = {
                    face.index for face in bm.faces if face.select
                }
                if not selected_face_indices:
                    continue

                any_selected_faces = True
                expected_face_count = len(bm.faces) if is_edit_mode else None
                expected_loop_count = (
                    sum(len(face.loops) for face in bm.faces) if is_edit_mode else None
                )
                decoded = decode_bridge_face_ids(
                    obj.data,
                    expected_face_count=expected_face_count,
                    expected_loop_count=expected_loop_count,
                )

                if self.expand_by_face_id and decoded["status"] == "ok":
                    poly_to_face_id = decoded["poly_to_face_id"]
                    face_id_to_polys = decoded["face_id_to_polys"]
                    expanded_indices = set(selected_face_indices)
                    for face_index in selected_face_indices:
                        face_id = poly_to_face_id.get(face_index)
                        if face_id is not None:
                            expanded_indices.update(face_id_to_polys.get(face_id, ()))
                    added_faces = len(expanded_indices) - len(selected_face_indices)
                    if added_faces > 0:
                        total_expanded_added += added_faces
                        selected_face_indices = expanded_indices
                        if is_edit_mode:
                            for face_index in selected_face_indices:
                                if 0 <= face_index < len(bm.faces):
                                    bm.faces[face_index].select = True
                            bm.select_flush_mode()

                stats = apply_cad_bevel_mark_on_bmesh(
                    bm,
                    selected_face_indices,
                    mode=self.mode,
                    weight=self.weight,
                )
                total_convex_islands += stats["convex_islands"]
                total_concave_islands += stats["concave_islands"]
                total_convex_faces += stats["convex_faces"]
                total_concave_faces += stats["concave_faces"]

                if decoded["status"] == "ok":
                    total_cached_ids += update_cached_cad_bevel_face_ids(
                        obj,
                        decoded["poly_to_face_id"],
                        selected_face_indices,
                        mode=self.mode,
                        weight=self.weight,
                    )
                elif decoded["status"] == "mismatch":
                    topology_mismatch_objects.append(obj.name)

                if is_edit_mode:
                    bmesh.update_edit_mesh(
                        obj.data, loop_triangles=False, destructive=False
                    )
                else:
                    bm.to_mesh(obj.data)
                    obj.data.update()
            finally:
                if not is_edit_mode:
                    bm.free()

        if not any_selected_faces:
            self.report(
                {"WARNING"},
                "No selected faces found; select CAD bevel faces in Edit Mode first",
            )
            return {"CANCELLED"}

        parts = [
            f"Marked {total_convex_islands} convex island(s) ({total_convex_faces} faces)"
        ]
        if total_concave_islands > 0:
            parts.append(
                f"{total_concave_islands} concave island(s) ({total_concave_faces} faces) set to 0"
            )
        if total_expanded_added > 0:
            parts.append(f"expanded +{total_expanded_added} face(s) by Face ID")
        if total_cached_ids > 0:
            parts.append(f"cached {total_cached_ids} Bridge face_id(s)")
        if topology_mismatch_objects:
            parts.append(
                f"Bridge face_ids skipped on {len(topology_mismatch_objects)} object(s) (topology changed)"
            )

        self.report({"INFO"}, "; ".join(parts))
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        col = box.column()
        col.prop(self, "mode")
        col.prop(self, "weight")
        col.prop(self, "expand_by_face_id")


class HST_OT_ClearCADBevelFaces(bpy.types.Operator):
    """清除选中面或整个物体的 CAD Bevel 标记与缓存"""

    bl_idname = "hst.clear_cad_bevel_faces"
    bl_label = "Clear CAD Bevel"
    bl_description = (
        "Edit Mode 下清除选中面的 CAD Bevel 标记；"
        "Object Mode 下清除整物体的 HST_CADBevelMask / HST_CADBevelSign 与 Bridge 缓存"
    )
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        if context.mode == "EDIT_MESH":
            cleared_faces = 0
            any_selected_faces = False
            for obj in target_meshes:
                bm = bmesh.from_edit_mesh(obj.data)
                bm.faces.ensure_lookup_table()
                selected_face_indices = {
                    face.index for face in bm.faces if face.select
                }
                if not selected_face_indices:
                    continue
                any_selected_faces = True

                mask_layer = bm.faces.layers.float.get(CAD_BEVEL_MASK_ATTR)
                sign_layer = bm.faces.layers.int.get(CAD_BEVEL_SIGN_ATTR)
                if mask_layer is None and sign_layer is None:
                    continue

                for face_index in selected_face_indices:
                    face = bm.faces[face_index]
                    if mask_layer is not None:
                        face[mask_layer] = 0.0
                    if sign_layer is not None:
                        face[sign_layer] = 0
                    cleared_faces += 1

                remaining_marked = set()
                for face in bm.faces:
                    has_mask = mask_layer is not None and face[mask_layer] > 0.001
                    has_sign = sign_layer is not None and face[sign_layer] != 0
                    if has_mask or has_sign:
                        remaining_marked.add(face.index)

                decoded = decode_bridge_face_ids(
                    obj.data,
                    expected_face_count=len(bm.faces),
                    expected_loop_count=sum(len(face.loops) for face in bm.faces),
                )
                if decoded["status"] == "ok":
                    remove_cached_cad_bevel_face_ids(
                        obj,
                        decoded["poly_to_face_id"],
                        selected_face_indices,
                        remaining_marked,
                    )

                bmesh.update_edit_mesh(
                    obj.data, loop_triangles=False, destructive=False
                )

            if not any_selected_faces:
                self.report(
                    {"WARNING"},
                    "No selected faces to clear in Edit Mode",
                )
                return {"CANCELLED"}

            self.report({"INFO"}, f"Cleared CAD Bevel mark on {cleared_faces} face(s)")
            return {"FINISHED"}

        cleared_objects = 0
        for obj in target_meshes:
            if remove_mesh_cad_bevel_data(obj):
                cleared_objects += 1

        self.report(
            {"INFO"},
            f"Cleared CAD Bevel attributes and cache on {cleared_objects} object(s)",
        )
        return {"FINISHED"}


class HST_OT_ExpandPlasticityFaceID(bpy.types.Operator):
    """按 Plasticity Bridge face_id 将当前选中面一键扩选为整块 B-Rep 面"""

    bl_idname = "hst.expand_plasticity_face_id"
    bl_label = "Expand Face ID"
    bl_description = "根据当前选中的任意面，按 Plasticity Bridge face_id 一键扩选整块 B-Rep 面（Ngon/Tri 均适用）"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        edit_meshes = _ensure_edit_face_mode(context, target_meshes)
        any_selected_faces = False
        valid_bridge_objects = 0
        total_face_ids = 0
        total_selected_faces = 0

        for obj in edit_meshes:
            bm = bmesh.from_edit_mesh(obj.data)
            bm.faces.ensure_lookup_table()
            selected_indices = {face.index for face in bm.faces if face.select}
            if not selected_indices:
                continue
            any_selected_faces = True

            result = expand_faces_by_bridge_face_id(obj, selected_indices, bm=bm)
            if result["status"] != "ok":
                continue

            valid_bridge_objects += 1
            for face_index in result["expanded_face_indices"]:
                if 0 <= face_index < len(bm.faces):
                    bm.faces[face_index].select = True
            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)

            total_face_ids += len(result["matched_face_ids"])
            total_selected_faces += len(result["expanded_face_indices"])

        if not any_selected_faces:
            self.report(
                {"WARNING"},
                "No selected faces to expand; select at least one face first",
            )
            return {"CANCELLED"}

        if valid_bridge_objects == 0:
            self.report(
                {"WARNING"},
                "No valid Plasticity Bridge groups/face_ids found on selected mesh(es)",
            )
            return {"CANCELLED"}

        self.report(
            {"INFO"},
            f"Expanded {total_face_ids} Plasticity face_id(s) ({total_selected_faces} faces selected)",
        )
        return {"FINISHED"}


class HST_OT_SelectCADBevelFaces(bpy.types.Operator):
    """按 HST_CADBevelMask / HST_CADBevelSign 选中已标记的 CAD 倒角面"""

    bl_idname = "hst.select_cad_bevel_faces"
    bl_label = "Select CAD Bevel"
    bl_description = "一键选中已标记的 CAD 倒角面（Refacet 后若 Mesh 属性被清空则自动从缓存恢复）"
    bl_options = {"REGISTER", "UNDO"}

    select_filter: bpy.props.EnumProperty(
        name="Filter",
        description="选择要高亮复核的 CAD 倒角面类别",
        items=[
            ("ALL", "All Marked", "选中全部已标记的 CAD 倒角面（含外凸与内凹）"),
            ("CONVEX", "Convex (Mask > 0)", "仅选中外凸有效倒角面"),
            ("CONCAVE", "Concave (Sign == -1)", "仅选中已判为内凹的圆角面"),
        ],
        default="ALL",
    )
    extend: bpy.props.BoolProperty(
        name="Extend Selection",
        description="追加到当前选区而不是替换选区",
        default=False,
    )

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        edit_meshes = _ensure_edit_face_mode(context, target_meshes)
        selected_count = 0
        selected_convex = 0
        selected_concave = 0
        auto_restored_ids = 0

        for obj in edit_meshes:
            bm = bmesh.from_edit_mesh(obj.data)
            bm.faces.ensure_lookup_table()

            restore_info = ensure_cad_bevel_restored_if_missing(obj, bm=bm)
            if restore_info["auto_restored"] and restore_info["result"] is not None:
                auto_restored_ids += restore_info["result"]["matched_ids"]

            mask_layer = bm.faces.layers.float.get(CAD_BEVEL_MASK_ATTR)
            sign_layer = bm.faces.layers.int.get(CAD_BEVEL_SIGN_ATTR)

            if not self.extend:
                for vert in bm.verts:
                    vert.select = False
                for edge in bm.edges:
                    edge.select = False
                for face in bm.faces:
                    face.select = False

            for face in bm.faces:
                mask_val = face[mask_layer] if mask_layer is not None else 0.0
                sign_val = face[sign_layer] if sign_layer is not None else 0
                if self.select_filter == "CONVEX":
                    matched = mask_val > 0.001
                elif self.select_filter == "CONCAVE":
                    matched = sign_val == -1
                else:
                    matched = mask_val > 0.001 or sign_val != 0

                if matched:
                    face.select = True
                    selected_count += 1
                    if mask_val > 0.001:
                        selected_convex += 1
                    elif sign_val == -1:
                        selected_concave += 1

            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)

        msg = (
            f"Selected {selected_count} CAD Bevel face(s) "
            f"({self.select_filter}: {selected_convex} convex, {selected_concave} concave)"
        )
        if auto_restored_ids > 0:
            msg = f"Auto-restored {auto_restored_ids} Bridge face_id(s); " + msg
        self.report({"INFO"}, msg)
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        col = box.column()
        col.prop(self, "select_filter")
        col.prop(self, "extend")


class HST_OT_PreselectPlasticityFillets(bpy.types.Operator):
    """基于 Plasticity Bridge groups/face_ids 预选候选 CAD Fillet 面"""

    bl_idname = "hst.preselect_plasticity_fillets"
    bl_label = "Auto Fillets"
    bl_description = (
        "读取 Plasticity Bridge 的 groups/face_ids，按法线弯曲角、面积比与邻接数预选候选外凸 Fillet"
    )
    bl_options = {"REGISTER", "UNDO"}

    min_curvature_angle: bpy.props.FloatProperty(
        name="Min Curvature Angle",
        description="B-Rep 面组内法线最大弯曲角阈值（度）",
        default=5.0,
        min=0.0,
        max=180.0,
    )
    max_area_ratio: bpy.props.FloatProperty(
        name="Max Area Ratio",
        description="相对最大邻接面组的面积比上限",
        default=0.06,
        min=0.001,
        max=1.0,
    )
    min_adjacent_groups: bpy.props.IntProperty(
        name="Min Adjacent Groups",
        description="最小邻接 B-Rep 面组数量",
        default=2,
        min=1,
        max=10,
    )
    convex_only: bpy.props.BoolProperty(
        name="Convex Only",
        description="仅预选外凸候选 Fillet，自动排除内凹圆角",
        default=True,
    )
    extend: bpy.props.BoolProperty(
        name="Extend Selection",
        description="追加到当前选区而不是替换选区",
        default=False,
    )

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        edit_meshes = _ensure_edit_face_mode(context, target_meshes)
        valid_bridge_objects = 0
        total_groups = 0
        total_faces = 0
        total_skipped_concave = 0

        for obj in edit_meshes:
            bm = bmesh.from_edit_mesh(obj.data)
            result = detect_plasticity_fillet_candidates(
                obj,
                bm,
                min_curvature_angle=self.min_curvature_angle,
                max_area_ratio=self.max_area_ratio,
                min_adjacent_groups=self.min_adjacent_groups,
                convex_only=self.convex_only,
            )
            if result["status"] != "ok":
                continue

            valid_bridge_objects += 1
            if not self.extend:
                for vert in bm.verts:
                    vert.select = False
                for edge in bm.edges:
                    edge.select = False
                for face in bm.faces:
                    face.select = False

            bm.faces.ensure_lookup_table()
            for face_index in result["candidate_face_indices"]:
                if 0 <= face_index < len(bm.faces):
                    bm.faces[face_index].select = True

            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)

            total_groups += result["candidate_group_count"]
            total_faces += len(result["candidate_face_indices"])
            total_skipped_concave += result["skipped_concave_groups"]

        if valid_bridge_objects == 0:
            self.report(
                {"WARNING"},
                "No valid Plasticity Bridge groups/face_ids found on selected mesh(es)",
            )
            return {"CANCELLED"}

        msg = f"Preselected {total_groups} candidate fillet group(s) ({total_faces} faces)"
        if total_skipped_concave > 0:
            msg += f"; skipped {total_skipped_concave} concave group(s)"
        self.report({"INFO"}, msg)
        return {"FINISHED"}

    def draw(self, context):
        layout = self.layout
        box = layout.box()
        col = box.column()
        col.prop(self, "min_curvature_angle")
        col.prop(self, "max_area_ratio")
        col.prop(self, "min_adjacent_groups")
        col.prop(self, "convex_only")
        col.prop(self, "extend")


class HST_OT_RestoreCADBevelFromBridge(bpy.types.Operator):
    """Bridge Refresh 后根据缓存的 face_ids 恢复 CAD Bevel 标记"""

    bl_idname = "hst.restore_cad_bevel_from_bridge"
    bl_label = "Restore CAD Bevel"
    bl_description = "Plasticity Bridge Refresh 后，按物体缓存的 hst_cad_bevel_face_ids 一键恢复倒角标记"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}
        return self.execute(context)

    def execute(self, context):
        target_meshes = _collect_target_meshes(context)
        if not target_meshes:
            self.report(
                {"ERROR"},
                "No selected mesh object, please select mesh objects and retry | "
                "没有选中Mesh物体，请选中Mesh物体后重试",
            )
            return {"CANCELLED"}

        is_edit_mode = context.mode == "EDIT_MESH"
        restored_objects = 0
        total_matched = 0
        total_cached = 0
        total_missing = 0
        total_convex_faces = 0
        total_concave_faces = 0
        failure_reasons = []

        for obj in target_meshes:
            bm = bmesh.from_edit_mesh(obj.data) if is_edit_mode else None
            result = restore_cad_bevel_from_bridge(obj, bm=bm)
            if result["status"] != "ok":
                failure_reasons.append(f"{obj.name}({result['reason']})")
                continue

            restored_objects += 1
            total_matched += result["matched_ids"]
            total_cached += result["total_cached_ids"]
            total_missing += result["missing_ids"]
            total_convex_faces += result["convex_faces"]
            total_concave_faces += result["concave_faces"]

        if restored_objects == 0:
            detail = ", ".join(failure_reasons) if failure_reasons else "no cache or bridge data"
            self.report({"WARNING"}, f"Failed to restore CAD Bevel from Bridge: {detail}")
            return {"CANCELLED"}

        msg = (
            f"Restored {total_matched}/{total_cached} cached CAD bevel face_id(s) "
            f"({total_convex_faces} convex faces, {total_concave_faces} concave faces)"
        )
        if total_missing > 0:
            msg += f"; {total_missing} missing"
        self.report({"INFO"}, msg)
        return {"FINISHED"}
