# -*- coding: utf-8 -*-
"""把多个同结构 MDB 合并成一个成果库（MDB 或 GDB）。"""

import os

from ..access_field_types import normalize_access_type
from ..config_schema import mdb_structure_pipe_codes
from ..mdb_decimals import apply_decimals_to_values
from ..pipe_catalog import pipeline_display_name
from ..sql_ident import ident_name, quote_access_ident
from .geometry_builder import (
    build_point_lookup,
    line_geometry_from_row,
    point_geometry_from_row,
)
from .mdb_connector import MdbConnection, create_empty_mdb
from .schema_detect import (
    discover_pipe_layers,
    match_mdb_render_group_from_connection,
    resolve_existing_table,
)
from .structure_convert import (
    _remove_output,
    _source_table_candidates,
    _target_table_name,
)

MDB_NAME_FIELD = "_mdb_name"
RESULT_BASENAME = "合并成果"
_EXACT_Z_FIELDS = ("Z", "H", "SURF_H", "SURFH", "SurfH")


class _MergeStopped(Exception):
    pass


class _FileRejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def merge_result_filename(output_format):
    fmt = (output_format or "mdb").strip().lower()
    if fmt == "gdb":
        return RESULT_BASENAME + ".gdb"
    if fmt == "gpkg":
        return RESULT_BASENAME + ".gpkg"
    return RESULT_BASENAME + ".mdb"


def merge_mdb_files(source_paths, output_dir, target_id, shared_config,
                    output_format="mdb", swap_xy=True, log=None,
                    progress_dialog=None, output_path=None):
    """
    按目标结构合并多个 MDB。
    结构用渲染字段识别，必须与目标结构相同；管类表在首次有数据时创建，之后只追加。
    返回 selected / success / failed / cancelled / out_path。
    """
    def _log(msg):
        if log:
            log(msg)

    fmt = (output_format or "mdb").strip().lower()
    if fmt not in ("mdb", "gdb"):
        raise RuntimeError("数据合并只支持 MDB 或 GDB。")
    target_id = (target_id or "").strip()
    target_structure = shared_config.get_mdb_structure(target_id) if shared_config else None
    if not target_structure:
        raise RuntimeError("未找到目标「MDB库结构」。")
    render_groups = shared_config.get_mdb_render_groups()
    target_render = None
    for group in render_groups or []:
        if (group.get("id") or "").strip() == target_id:
            target_render = group
            break
    if not target_render:
        raise RuntimeError(
            "目标结构没有对应的「MDB库渲染」结构组，无法判断被合并库的结构。"
        )
    target_label = (
        target_structure.get("label") or target_render.get("label") or target_id
    )
    allowed_codes = {
        (code or "").strip().upper()
        for code in mdb_structure_pipe_codes(target_structure)
        if (code or "").strip()
    }

    paths = []
    seen = set()
    for raw in source_paths or []:
        path = os.path.abspath(raw)
        key = os.path.normcase(path)
        if not path or key in seen:
            continue
        seen.add(key)
        paths.append(path)
    if not paths:
        raise RuntimeError("请选择要合并的 MDB 库。")

    if output_path:
        out_path = os.path.abspath(output_path)
        out_dir = os.path.dirname(out_path) or os.path.abspath(output_dir or "")
    else:
        out_dir = os.path.abspath(output_dir)
        out_path = os.path.join(out_dir, merge_result_filename(fmt))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    for path in paths:
        if os.path.normcase(path) == os.path.normcase(out_path):
            raise RuntimeError("成果文件不能与被合并的 MDB 是同一个文件。")

    if fmt == "gdb":
        from ..gdb_writer import (
            GdbWriter,
            gdb_write_unavailable_message,
            writable_gdb_drivers,
        )
        if not writable_gdb_drivers():
            raise RuntimeError(gdb_write_unavailable_message())

    stats = {
        "out_path": out_path,
        "format": fmt,
        "selected": len(paths),
        "success": [],
        "failed": [],
        "cancelled": False,
        "pending": [],
    }

    dst_conn = None
    gdb_writer = None
    created_tables = {}
    output_ready = False
    try:
        if fmt == "mdb":
            create_empty_mdb(out_path)
            dst_conn = MdbConnection(out_path)
        else:
            gdb_writer = GdbWriter(out_path, crs=None)
        output_ready = True
        _log("成果文件：%s" % out_path)

        for index, path in enumerate(paths, start=1):
            name = os.path.basename(path)
            if progress_dialog is not None and progress_dialog.was_cancelled():
                stats["cancelled"] = True
                stats["pending"] = [os.path.basename(p) for p in paths[index - 1:]]
                _log("合并已由用户停止")
                break
            if progress_dialog is not None:
                progress_dialog.begin_pipe(index, name, display_total=len(paths))
            _log("正在合并 [%s/%s] %s" % (index, len(paths), name))
            try:
                _merge_one_file(
                    path, target_id, target_label, target_structure, target_render,
                    render_groups, allowed_codes, fmt, dst_conn, gdb_writer,
                    created_tables, swap_xy, progress_dialog,
                )
            except _MergeStopped:
                stats["cancelled"] = True
                stats["failed"].append({
                    "name": name,
                    "reason": "已停止，该库未写入",
                })
                stats["pending"] = [os.path.basename(p) for p in paths[index:]]
                _log("合并已由用户停止")
                if progress_dialog is not None:
                    progress_dialog.finish_pipe(index, name, display_total=len(paths))
                break
            except _FileRejected as exc:
                stats["failed"].append({"name": name, "reason": exc.reason})
                _log("跳过 %s：%s" % (name, exc.reason))
            except Exception as exc:
                stats["failed"].append({"name": name, "reason": str(exc)})
                _log("合并失败 %s：%s" % (name, exc))
            else:
                stats["success"].append(name)
                _log("已合并 %s" % name)
            if progress_dialog is not None:
                progress_dialog.finish_pipe(index, name, display_total=len(paths))
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if progress_dialog is not None:
            progress_dialog.set_finalizing()

    if output_ready and not stats["success"]:
        _remove_output(out_path)
        stats["out_path"] = ""
        _log("没有成功合并的库，已删除空的成果文件")
    return stats


def _merge_one_file(path, target_id, target_label, target_structure, target_render,
                    render_groups, allowed_codes, fmt, dst_conn, gdb_writer,
                    created_tables, swap_xy, progress_dialog):
    if not os.path.isfile(path):
        raise _FileRejected("文件不存在")
    mdb_name = os.path.basename(path)
    src_conn = MdbConnection(path)
    created_now = []
    pending_gdb = []
    try:
        if progress_dialog is not None and progress_dialog.was_cancelled():
            raise _MergeStopped()
        tables = src_conn.list_user_tables()
        discovered = discover_pipe_layers(tables, render_groups=render_groups)
        if not discovered:
            raise _FileRejected("未能识别管线点/线表")
        group = match_mdb_render_group_from_connection(
            src_conn, discovered, render_groups, table_names=tables
        )
        if not group:
            raise _FileRejected("未能按「MDB库渲染」识别库结构")
        source_id = (group.get("id") or "").strip()
        if source_id != target_id:
            source_label = group.get("label") or source_id or "未知结构"
            raise _FileRejected(
                "识别为「%s」，与目标结构「%s」不一致" % (source_label, target_label)
            )
        unknown = [
            code for code in discovered
            if (code or "").strip().upper() not in allowed_codes
        ]
        if unknown:
            names = "、".join(pipeline_display_name(code) for code in unknown)
            raise _FileRejected("含有目标结构未配置的管类：%s" % names)

        point_lookups = {}
        for pipe_code in list(discovered.keys()):
            if progress_dialog is not None and progress_dialog.was_cancelled():
                raise _MergeStopped()
            canonical = _canonical_pipe_code(target_structure, pipe_code)
            for kind in ("point", "line"):
                src_table = resolve_existing_table(
                    tables,
                    _source_table_candidates(
                        canonical, kind, target_structure, target_render, discovered
                    ),
                )
                if not src_table or not src_conn.has_rows(src_table):
                    continue
                columns, rows = src_conn.read_all_rows(src_table)
                if not rows:
                    continue
                fields = _merge_fields(target_structure, canonical, kind)
                if not fields:
                    raise _FileRejected(
                        "%s%s没有字段定义" % (
                            pipeline_display_name(canonical),
                            "点表" if kind == "point" else "线表",
                        )
                    )
                dst_table = _target_table_name(
                    canonical, kind, target_structure, target_render
                )
                table_key = (canonical.upper(), kind)
                mapped_rows = []
                for row in rows:
                    if progress_dialog is not None and progress_dialog.was_cancelled():
                        raise _MergeStopped()
                    mapped = _copy_matching_fields(row, fields, mdb_name)
                    mapped = apply_decimals_to_values(
                        mapped, target_structure, canonical, kind
                    )
                    mapped_rows.append(mapped)
                if fmt == "mdb":
                    if table_key not in created_tables:
                        dst_conn.create_table(dst_table, fields)
                        created_tables[table_key] = dst_table
                        created_now.append(dst_table)
                    for mapped in mapped_rows:
                        dst_conn.insert_row(dst_table, mapped)
                else:
                    col_names = [
                        (col.get("name") if isinstance(col, dict) else col) or ""
                        for col in (columns or [])
                    ]
                    payload = _gdb_payload(
                        kind, canonical, rows, mapped_rows, col_names,
                        target_render, point_lookups, swap_xy,
                    )
                    if not payload:
                        continue
                    pending_gdb.append((table_key, dst_table, kind, fields, payload))

        if fmt == "mdb":
            dst_conn.commit()
        else:
            for table_key, dst_table, kind, fields, payload in pending_gdb:
                rows_out, wkts = payload
                gdb_writer.write_feature_class(
                    dst_table, kind, fields, rows_out, wkts,
                    append=table_key in created_tables,
                )
                created_tables[table_key] = dst_table
    except _FileRejected:
        _rollback_file(fmt, dst_conn, created_tables, created_now, mdb_name)
        raise
    except _MergeStopped:
        _rollback_file(fmt, dst_conn, created_tables, created_now, mdb_name)
        raise
    except Exception as exc:
        _rollback_file(fmt, dst_conn, created_tables, created_now, mdb_name)
        reason = str(exc)
        if fmt == "gdb":
            reason += "（GDB 里该库已经写入的部分无法撤回）"
        raise _FileRejected(reason)
    finally:
        src_conn.close()


def _rollback_file(fmt, dst_conn, created_tables, created_now, mdb_name):
    if fmt != "mdb" or dst_conn is None:
        return
    try:
        dst_conn.rollback()
    except Exception:
        pass
    fresh = set(created_now or [])
    for table_key, table_name in list(created_tables.items()):
        try:
            dst_conn.cursor.execute(
                "DELETE FROM %s WHERE %s = ?" % (
                    quote_access_ident(table_name),
                    quote_access_ident(MDB_NAME_FIELD),
                ),
                [mdb_name],
            )
        except Exception:
            pass
        if table_name in fresh:
            try:
                dst_conn.cursor.execute(
                    "DROP TABLE %s" % quote_access_ident(table_name)
                )
            except Exception:
                pass
            created_tables.pop(table_key, None)
    try:
        dst_conn.commit()
    except Exception:
        pass


def _canonical_pipe_code(structure, code):
    pipes = (structure or {}).get("pipes") or {}
    upper = (code or "").strip().upper()
    for key in pipes:
        if str(key).strip().upper() == upper:
            return str(key).strip()
    return upper


def _merge_fields(structure, pipe_code, kind):
    table_key = "point_fields" if kind == "point" else "line_fields"
    pipe_cfg = ((structure or {}).get("pipes") or {}).get(pipe_code) or {}
    if not pipe_cfg:
        upper = (pipe_code or "").upper()
        for key, val in ((structure or {}).get("pipes") or {}).items():
            if str(key).upper() == upper and isinstance(val, dict):
                pipe_cfg = val
                break
    fields = []
    seen = set()
    for item in pipe_cfg.get(table_key) or []:
        name = ident_name(item.get("name"))
        if not name or name.upper() in seen:
            continue
        seen.add(name.upper())
        fields.append({
            "name": name,
            "mdb_type": normalize_access_type(item.get("mdb_type")),
            "mdb_size": (item.get("mdb_size") or "").strip(),
            "decimal_places": str(item.get("decimal_places") or "").strip(),
        })
    if MDB_NAME_FIELD.upper() not in seen:
        fields.append({
            "name": MDB_NAME_FIELD,
            "mdb_type": "TEXT",
            "mdb_size": "255",
            "decimal_places": "",
        })
    return fields


def _copy_matching_fields(source_row, fields, mdb_name):
    exact = {}
    if isinstance(source_row, dict):
        for key, value in source_row.items():
            name = str(key)
            if name not in exact:
                exact[name] = value
    values = {}
    for field in fields:
        name = field.get("name")
        if name == MDB_NAME_FIELD:
            values[name] = mdb_name
        elif name in exact:
            values[name] = exact[name]
    return values


def _exact_value(row, field_name):
    if not field_name or not isinstance(row, dict):
        return None
    if field_name in row:
        return row.get(field_name)
    return None


def _gdb_payload(kind, pipe_code, rows, mapped_rows, col_names, render_group,
                 point_lookups, swap_xy):
    point_cfg = (render_group or {}).get("point") or {}
    line_cfg = (render_group or {}).get("line") or {}
    kept_rows = []
    wkts = []
    if kind == "point":
        x_field = (point_cfg.get("x_field") or "").strip()
        y_field = (point_cfg.get("y_field") or "").strip()
        pk_field = (point_cfg.get("pk_field") or "").strip()
        z_field = ""
        for candidate in _EXACT_Z_FIELDS:
            if any(str(name) == candidate for name in col_names):
                z_field = candidate
                break
        lookup_rows = []
        for row, mapped in zip(rows, mapped_rows):
            if x_field not in row or y_field not in row:
                continue
            geom = point_geometry_from_row(
                x_field, y_field, row, z_field=z_field or None, with_z=True,
                swap_xy=swap_xy,
            )
            if geom is None or geom.isEmpty():
                continue
            kept_rows.append(mapped)
            wkts.append(geom.asWkt())
            lookup_rows.append(row)
        if pk_field:
            point_lookups[pipe_code] = build_point_lookup(
                lookup_rows, pk_field, x_field, y_field,
                z_field=z_field or None, with_z=True, swap_xy=swap_xy,
            )
    else:
        start_field = (line_cfg.get("start_field") or "").strip()
        end_field = (line_cfg.get("end_field") or "").strip()
        lookup = point_lookups.get(pipe_code) or {}
        for row, mapped in zip(rows, mapped_rows):
            if start_field not in row or end_field not in row:
                continue
            geom = line_geometry_from_row(start_field, end_field, row, lookup)
            if geom is None or geom.isEmpty():
                continue
            kept_rows.append(mapped)
            wkts.append(geom.asWkt())
    if not kept_rows:
        return None
    return kept_rows, wkts
