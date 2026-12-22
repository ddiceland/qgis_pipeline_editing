# -*- coding: utf-8 -*-
"""解析、写回 TXT 地块范围点，并加载为 QGIS 面图层。"""

import os

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant

from .mdb.coord_utils import data_xy_to_map_xy
from .mdb.layer_style import apply_txt_parcel_layer_style


TXT_PARCEL_LAYER_GROUP = "TXT地块"
_COORD_EQUAL_TOL = 1e-6


def _read_text_lines(path):
    for encoding in ("utf-8-sig", "utf-8", "gbk", "gb2312"):
        try:
            with open(path, "r", encoding=encoding) as fp:
                return [ln.strip() for ln in fp.readlines() if ln.strip()], encoding
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别文件编码：%s" % path)


def _fmt_num(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "0"
    text = ("%.8f" % num).rstrip("0").rstrip(".")
    return text if text else "0"


def _split_fields(text):
    return [p.strip() for p in (text or "").replace("，", ",").split(",")]


def _parse_xy(x_text, y_text, line_no):
    try:
        return float(x_text), float(y_text)
    except (TypeError, ValueError) as exc:
        raise ValueError("第 %s 行坐标不是有效数字：%s, %s" % (
            line_no, x_text, y_text
        )) from exc


def _coords_equal(x1, y1, x2, y2, tol=_COORD_EQUAL_TOL):
    try:
        return abs(float(x1) - float(x2)) <= tol and abs(float(y1) - float(y2)) <= tol
    except (TypeError, ValueError):
        return False


def parse_txt_parcel_file(path):
    """
    解析 TXT 地块文件。

    两种行格式（整份文件必须一致）：点号,X,Y 或 X,Y。逗号可为英文或中文。
    返回 dict：encoding / has_point_no / points。
    """
    lines, encoding = _read_text_lines(path)
    if not lines:
        raise ValueError("TXT 文件为空")

    has_point_no = None
    points = []
    for idx, line in enumerate(lines, start=1):
        parts = _split_fields(line)
        while parts and parts[-1] == "":
            parts.pop()
        if not parts:
            continue
        nparts = len(parts)
        if nparts == 2:
            line_has_no = False
        elif nparts >= 3:
            line_has_no = True
            parts = parts[:3]
        else:
            raise ValueError(
                "第 %s 行格式错误，应为「点号,X,Y」或「X,Y」：%s" % (idx, line)
            )
        if has_point_no is None:
            has_point_no = line_has_no
        elif has_point_no != line_has_no:
            raise ValueError(
                "第 %s 行与文件其余行格式不一致（点号列有无必须统一）" % idx
            )
        if line_has_no:
            point_no = parts[0]
            x, y = _parse_xy(parts[1], parts[2], idx)
        else:
            x, y = _parse_xy(parts[0], parts[1], idx)
            point_no = str(len(points) + 1)
        points.append({
            "点号": point_no,
            "X": x,
            "Y": y,
        })

    if not points:
        raise ValueError("TXT 文件中没有有效的坐标行")
    return {
        "encoding": encoding,
        "has_point_no": bool(has_point_no),
        "points": points,
    }


def write_txt_parcel_file(path, points, encoding="utf-8", has_point_no=True):
    """按打开时的格式写回 TXT（覆盖原文件），不自动补闭合点。"""
    lines = []
    for index, point in enumerate(points or [], start=1):
        x = _fmt_num(point.get("X", 0))
        y = _fmt_num(point.get("Y", 0))
        if has_point_no:
            no = (point.get("点号") or "").strip() or str(index)
            lines.append("%s,%s,%s" % (no, x, y))
        else:
            lines.append("%s,%s" % (x, y))
    if not lines:
        raise ValueError("没有可保存的坐标行")
    out_encoding = encoding or "utf-8"
    if out_encoding.lower() in ("utf-8-sig",):
        out_encoding = "utf-8-sig"
    with open(path, "w", encoding=out_encoding, newline="\n") as fp:
        fp.write("\n".join(lines))
        fp.write("\n")


def closed_ring_xy(points):
    """按行序得到闭合环；末点与首点不等时只在几何上补回首点。"""
    coords = []
    for point in points or []:
        try:
            x = float(point.get("X", 0) or 0)
            y = float(point.get("Y", 0) or 0)
        except (TypeError, ValueError):
            continue
        coords.append((x, y))
    if len(coords) < 3:
        raise ValueError("至少需要 3 个坐标点才能构成地块范围面")
    if _coords_equal(coords[0][0], coords[0][1], coords[-1][0], coords[-1][1]):
        unique = len(coords) - 1
        if unique < 3:
            raise ValueError("至少需要 3 个不重合的坐标点才能构成地块范围面")
        return coords
    return coords + [coords[0]]


def _remove_txt_parcel_layers_for_path(txt_path):
    project = QgsProject.instance()
    abs_path = os.path.normcase(os.path.abspath(txt_path)) if txt_path else ""
    remove_ids = []
    for layer in project.mapLayers().values():
        stored = layer.customProperty("txt_parcel/source_path")
        if not stored:
            continue
        if os.path.normcase(os.path.abspath(str(stored))) == abs_path:
            remove_ids.append(layer.id())
    for layer_id in remove_ids:
        project.removeMapLayer(layer_id)
    root = project.layerTreeRoot()
    group = root.findGroup(TXT_PARCEL_LAYER_GROUP)
    if group is not None and not group.children():
        root.removeChildNode(group)


def load_txt_parcel_layer(txt_path, points=None, log=None, swap_xy=True):
    """解析 TXT（或使用已有点列）并加载为 QGIS 面图层。"""
    def _log(msg):
        if log:
            log(msg)

    txt_path = os.path.abspath(txt_path)
    has_point_no = True
    if points is None:
        parsed = parse_txt_parcel_file(txt_path)
        points = parsed["points"]
        has_point_no = parsed["has_point_no"]
    if not points:
        raise ValueError("没有可加载的坐标行")
    ring = closed_ring_xy(points)
    file_count = len(points)
    closed_by_geom = len(ring) == file_count + 1

    _log("TXT 地块：%s 个点" % file_count)
    if closed_by_geom:
        _log("末点与首点不同，成图时按第 1 点闭合（不改表格和文件）")
    _log("坐标约定：%s" % ("交换 X/Y" if swap_xy else "不交换 X/Y"))
    _remove_txt_parcel_layers_for_path(txt_path)

    project = QgsProject.instance()
    base_name = os.path.splitext(os.path.basename(txt_path))[0]
    layer_name = "%s-地块" % base_name
    layer = QgsVectorLayer("Polygon", layer_name, "memory")
    if not layer.isValid():
        raise RuntimeError("创建 TXT 地块面图层失败")
    layer.setCrs(QgsCoordinateReferenceSystem(), False)

    fields = QgsFields()
    fields.append(QgsField("名称", QVariant.String, len=200))
    fields.append(QgsField("点数", QVariant.Int))
    provider = layer.dataProvider()
    provider.addAttributes(fields)
    layer.updateFields()

    map_ring = []
    for x, y in ring:
        mx, my = data_xy_to_map_xy(x, y, swap=swap_xy)
        map_ring.append(QgsPointXY(mx, my))
    geom = QgsGeometry.fromPolygonXY([map_ring])
    if geom is None or geom.isEmpty():
        raise RuntimeError("无法由坐标点生成地块范围面")

    feat = QgsFeature(fields)
    feat.setGeometry(geom)
    feat.setAttributes([base_name, file_count])
    provider.addFeatures([feat])
    layer.updateExtents()
    apply_txt_parcel_layer_style(layer)

    root = project.layerTreeRoot()
    group = root.findGroup(TXT_PARCEL_LAYER_GROUP)
    if group is None:
        group = root.insertGroup(0, TXT_PARCEL_LAYER_GROUP)
    project.addMapLayer(layer, False)
    group.addLayer(layer)
    layer.setCustomProperty("txt_parcel/source_path", txt_path)
    layer.setCustomProperty("txt_parcel/swap_xy", "1" if swap_xy else "0")
    layer.setCustomProperty("txt_parcel/has_point_no", "1" if has_point_no else "0")
    _log("已加载 TXT 地块图层：%s" % layer_name)
    return layer, file_count
