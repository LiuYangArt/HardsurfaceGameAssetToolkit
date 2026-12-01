# -*- coding: utf-8 -*-
"""
UV 操作工具函数
==============

包含 UV 层管理、展开、缩放等功能。
"""

import bpy
import bmesh
from mathutils import Matrix, Vector


def rename_uv_layers(
    target_object: bpy.types.Object, new_name: str, uv_index: int = 0
) -> bpy.types.Object:
    """
    重命名 uv 层

    Args:
        target_object: 目标对象
        new_name: 新名称
        uv_index: UV 层索引

    Returns:
        UV 层对象
    """
    uv_layer = None
    for index, uv in enumerate(target_object.data.uv_layers):
        if index == uv_index:
            uv.name = new_name
            uv_layer = uv
            break
        else:
            print(target_object.name + " has no uv layer for index: " + str(uv_index))
    return uv_layer


def add_uv_layers(target_object: bpy.types.Object, uv_name: str) -> bpy.types.Object:
    """
    新建 uv 层

    Args:
        target_object: 目标对象
        uv_name: UV 层名称

    Returns:
        UV 层对象
    """
    uv_layer = target_object.data.uv_layers.get(
        uv_name
    ) or target_object.data.uv_layers.new(name=uv_name)
    return uv_layer


def check_uv_layer(mesh, uv_name: str) -> bpy.types.Object:
    """
    检查是否存在 uv_layer

    Args:
        mesh: 目标 mesh 对象
        uv_name: UV 层名称

    Returns:
        UV 层对象或 None
    """
    uv_layer = None
    uv_layer = mesh.data.uv_layers.get(uv_name)
    return uv_layer


def has_uv_attribute(mesh) -> bool:
    """
    检查是否存在 uv 属性

    Args:
        mesh: 目标 mesh 对象

    Returns:
        是否存在
    """
    has_uv = False
    for attributes in mesh.data.attributes:
        if attributes.domain == "CORNER" and attributes.data_type == "FLOAT2":
            has_uv = True
            break
    return has_uv


def scale_uv(mesh, uv_layer, scale=(1, 1), pivot=(0.5, 0.5)) -> None:
    """
    缩放 UV

    Args:
        mesh: 目标 mesh 对象
        uv_layer: UV 层
        scale: 缩放比例 (x, y)
        pivot: 缩放中心点 (x, y)
    """
    pivot = Vector(pivot)
    scale = Vector(scale)

    with bpy.context.temp_override(active_object=mesh):
        for uv_index in range(len(uv_layer.data)):
            v = uv_layer.data[uv_index].uv
            s = scale
            p = pivot
            x = p[0] + s[0] * (v[0] - p[0])
            y = p[1] + s[1] * (v[1] - p[1])
            uv_layer.data[uv_index].uv = x, y


def uv_editor_fit_view(area):
    """
    缩放 uv 视图填充窗口

    Args:
        area: UV 编辑器区域
    """
    if area.type == "IMAGE_EDITOR":
        for region in area.regions:
            if region.type == "WINDOW":
                with bpy.context.temp_override(area=area, region=region):
                    bpy.ops.image.view_all(fit_view=True)


def uv_unwrap(target_objects, method: str = "ANGLE_BASED", margin: float = 0.005, correct_aspect: bool = True):
    """
    UV 展开

    Args:
        target_objects: 目标对象列表
        method: 展开方法 (ANGLE_BASED, CONFORMAL)
        margin: 岛间距
        correct_aspect: 是否校正宽高比
    """
    bpy.ops.object.select_all(action="DESELECT")
    for object in target_objects:
        if object.type == "MESH":
            object.select_set(True)

    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.unwrap(
        method=method, fill_holes=False, correct_aspect=correct_aspect, margin=margin
    )
    bpy.ops.object.mode_set(mode="OBJECT")


def uv_average_scale(target_objects, uv_layer_name: str = "UVMap"):
    """
    UV 平均缩放（按单个 Mesh 隔离处理，跳过空网格与缺少目标 UV 层的对象）

    Args:
        target_objects: 目标对象列表
        uv_layer_name: UV 层名称
    """
    original_active = bpy.context.active_object
    original_selected = list(bpy.context.selected_objects)

    try:
        for obj in target_objects:
            if obj is None or obj.type != "MESH" or obj.data is None:
                continue
            if len(obj.data.polygons) == 0:
                continue
            if uv_layer_name not in obj.data.uv_layers:
                continue

            bpy.ops.object.select_all(action="DESELECT")
            obj.select_set(True)
            bpy.context.view_layer.objects.active = obj
            obj.data.uv_layers[uv_layer_name].active = True

            if not bpy.ops.object.mode_set.poll():
                continue

            bpy.ops.object.mode_set(mode="EDIT")
            try:
                bpy.ops.mesh.select_all(action="SELECT")
                if bpy.ops.uv.average_islands_scale.poll():
                    bpy.ops.uv.average_islands_scale()
            finally:
                if bpy.context.active_object and bpy.context.active_object.mode != "OBJECT":
                    bpy.ops.object.mode_set(mode="OBJECT")
    finally:
        bpy.ops.object.select_all(action="DESELECT")
        for obj in original_selected:
            if obj.name in bpy.data.objects:
                obj.select_set(True)
        if original_active and original_active.name in bpy.data.objects:
            bpy.context.view_layer.objects.active = original_active


def _calculate_td_metrics(
    mesh,
    texture_size_x: int,
    texture_size_y: int,
    uv_layer_name: str | None = None,
    apply_world_scale: bool = True,
) -> tuple[list[float], float, float]:
    """
    计算 Mesh 的逐面 Texel Density 列表、总 UV 像素面积和总 3D 表面积

    Args:
        mesh: 目标 Mesh Object
        texture_size_x: 贴图宽度（px）
        texture_size_y: 贴图高度（px）
        uv_layer_name: 指定 UV 层名称；为 None 时使用当前激活 UV 层
        apply_world_scale: 是否将 Object 的 world 缩放与旋转矩阵应用到临时 BMesh

    Returns:
        (per_face_tds, total_uv_area_pixels, total_face_area_3d)
    """
    td_areas: list[float] = []
    total_uv_area_pixels = 0.0
    total_face_area_3d = 0.0

    if mesh is None or mesh.type != "MESH" or mesh.data is None or len(mesh.data.polygons) == 0:
        return td_areas, total_uv_area_pixels, total_face_area_3d

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh.data)
        if apply_world_scale:
            # 仅取 3x3 线性部分（保留 obj.scale 与父级缩放/旋转，避免大世界坐标平移损失精度）
            world_linear_matrix = mesh.matrix_world.to_3x3().to_4x4()
            bm.transform(world_linear_matrix)

        uv_layer = (
            bm.loops.layers.uv.get(uv_layer_name)
            if uv_layer_name
            else bm.loops.layers.uv.active
        )
        if uv_layer is None:
            return td_areas, total_uv_area_pixels, total_face_area_3d

        pixel_scale = float(texture_size_x) * float(texture_size_y)
        for face in bm.faces:
            face_area_3d = face.calc_area()
            if face_area_3d <= 0.0:
                continue

            uvs = [loop[uv_layer].uv for loop in face.loops]
            uv_area = 0.0
            loop_count = len(uvs)
            for i in range(loop_count):
                j = (i + 1) % loop_count
                uv_area += uvs[i].x * uvs[j].y
                uv_area -= uvs[j].x * uvs[i].y
            uv_area = abs(uv_area) / 2.0

            uv_area_pixels = uv_area * pixel_scale
            total_uv_area_pixels += uv_area_pixels
            total_face_area_3d += face_area_3d
            td_areas.append((uv_area_pixels / face_area_3d) ** 0.5)
    finally:
        bm.free()

    return td_areas, total_uv_area_pixels, total_face_area_3d


def culculate_td_areas(
    mesh,
    texture_size_x: int,
    texture_size_y: int,
    uv_layer_name: str | None = None,
    apply_world_scale: bool = True,
):
    """
    计算 TD 每个面的大小，输出列表

    Args:
        mesh: 目标 mesh 对象
        texture_size_x: 贴图宽度
        texture_size_y: 贴图高度
        uv_layer_name: 指定 UV 层名称；为 None 时使用激活 UV 层
        apply_world_scale: 是否计入 Object 的 world 缩放

    Returns:
        TD 面积列表
    """
    td_areas, _, _ = _calculate_td_metrics(
        mesh,
        int(texture_size_x),
        int(texture_size_y),
        uv_layer_name=uv_layer_name,
        apply_world_scale=apply_world_scale,
    )
    return td_areas


def get_texel_density(
    target_object,
    texture_size_x: int = 1024,
    texture_size_y: int = 1024,
    uv_layer_name: str | None = None,
    apply_world_scale: bool = True,
):
    """
    获取 UV 的 Texel Density（按表面积加权计算整体 TD）

    Args:
        target_object: 目标对象
        texture_size_x: 贴图宽度
        texture_size_y: 贴图高度
        uv_layer_name: 指定 UV 层名称；为 None 时使用激活 UV 层
        apply_world_scale: 是否计入 Object 的 world 缩放

    Returns:
        整体 Texel Density（px/BU），若无有效 Mesh 或 3D 表面积为 0 则返回 None
    """
    if target_object is None or target_object.type != "MESH":
        return None

    _, total_uv_area_pixels, total_face_area_3d = _calculate_td_metrics(
        target_object,
        int(texture_size_x),
        int(texture_size_y),
        uv_layer_name=uv_layer_name,
        apply_world_scale=apply_world_scale,
    )
    if total_face_area_3d <= 0.0:
        return None

    return (total_uv_area_pixels / total_face_area_3d) ** 0.5


class UV:
    """UV 操作工具类"""

    @staticmethod
    def show_uv_in_object_mode():
        """
        显示 UV 编辑器（在对象模式下）
        """
        # 检查是否已有 UV 编辑器
        for area in bpy.context.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                return area
        
        # 如果没有，分割当前区域创建一个
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                with bpy.context.temp_override(area=area):
                    bpy.ops.screen.area_split(direction='VERTICAL', factor=0.5)
                
                # 设置新区域为 UV 编辑器
                new_area = bpy.context.screen.areas[-1]
                new_area.type = 'IMAGE_EDITOR'
                return new_area
        
        return None
