"""将用户选中的多个 SHP 图层生成独立的 3D Tiles 城市场景（不需要 PBF）。"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from time import perf_counter
from collections import Counter

from scene_run import SceneRun, check_cancelled, cli_cancellation, scene_durations, scene_stage
from shp_scene_taxonomy import SUBTYPES
from task_spec import CITY_BUILDING_STYLES
from tree_styles import GRASS_STYLES, resolve_grass_style


ROLE_NAMES = {"building": "建筑", "road": "道路", "rail": "轨道",
              "water_area": "水面", "water_line": "水系线", "green": "绿地", "poi": "设施点"}
STYLES = tuple(CITY_BUILDING_STYLES)


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def _tileset_index(children, out_format):
    regions = [child["boundingVolume"]["region"] for child in children]
    union = [(min if i in (0, 1, 4) else max)(region[i] for region in regions) for i in range(6)]
    error = max(child["geometricError"] for child in children)
    return {"asset": {"version": "1.1" if out_format == "glb" else "1.0"},
            "geometricError": error, "root": {"boundingVolume": {"region": union},
            "geometricError": error, "refine": "ADD", "children": children}}


def _write_category_indexes(stage, summaries, children, out_format):
    categories = {role: (name, (role,)) for role, name in ROLE_NAMES.items()}
    categories["water"] = ("水系（水面和水系线）", ("water_area", "water_line"))
    entries = []
    for category, (name, roles) in categories.items():
        selected = [(layer, child) for layer, child in zip(summaries, children) if layer["role"] in roles]
        if not selected:
            continue
        output = stage / "tilesets" / category
        output.mkdir(parents=True)
        refs = [{**child, "content": {"uri": "../../" + layer["uri"]}}
                for layer, child in selected]
        _write(output / "tileset.json", _tileset_index(refs, out_format))
        entry = {"id": category, "name": name, "uri": f"tilesets/{category}/tileset.json",
                 "layer_ids": [layer["id"] for layer, _ in selected]}
        subtypes = []
        for subtype, (label, _) in SUBTYPES.get(category, {}).items():
            matches = [(layer, layer["subtypes"][subtype]) for layer, _ in selected
                       if subtype in layer.get("subtypes", {})]
            if not matches:
                continue
            check_cancelled()
            detail = output / subtype
            detail.mkdir()
            refs = []
            for _, match in matches:
                source_index = json.loads((stage / match["uri"]).read_text(encoding="utf-8"))
                refs.append({"boundingVolume": source_index["root"]["boundingVolume"],
                             "geometricError": source_index["geometricError"],
                             "content": {"uri": "../../../" + match["uri"]}})
            _write(detail / "tileset.json", _tileset_index(refs, out_format))
            subtypes.append({"id": subtype, "name": label,
                             "uri": f"tilesets/{category}/{subtype}/tileset.json",
                             "layer_ids": [layer["id"] for layer, _ in matches],
                             "count": sum(match["count"] for _, match in matches)})
        if subtypes:
            entry["subtypes"] = subtypes
        entries.append(entry)
    return entries


def parse_bbox(value):
    if value is None:
        return None
    try:
        w, s, e, n = (float(v) for v in (value.split(",") if isinstance(value, str) else value))
    except (TypeError, ValueError) as error:
        raise ValueError("范围须为 WGS84 西,南,东,北 四个数字") from error
    if not (-180 <= w < e <= 180 and -90 <= s < n <= 90):
        raise ValueError("范围须为有效 WGS84 西,南,东,北（不跨日期变更线）")
    return w, s, e, n


def _polygon_parts(geometry):
    if geometry.is_empty:
        return
    if geometry.geom_type == "Polygon":
        yield geometry
    elif geometry.geom_type in ("MultiPolygon", "GeometryCollection"):
        for part in geometry.geoms:
            yield from _polygon_parts(part)


def _building_layer(path, directory, *, height_field, bbox, tile_size, out_format, building_style, workers, compression):
    import shapefile
    from pyproj import CRS, Transformer
    from shapely import force_2d, make_valid, transform
    from shapely.geometry import box, shape
    from shp_tiles import build_features

    prj = path.with_suffix(".prj")
    source_crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig")) if prj.is_file() else None
    xy_is_wgs84 = source_crs is None or source_crs.equals(CRS.from_epsg(4326), ignore_axis_order=True)
    project = None if xy_is_wgs84 else Transformer.from_crs(source_crs, 4326, always_xy=True)
    cpg = path.with_suffix(".cpg")
    encoding = cpg.read_text(encoding="utf-8-sig").strip() if cpg.is_file() else "utf-8"
    encoding = {"936": "gbk", "65001": "utf-8"}.get(encoding, encoding) or "utf-8"
    started = perf_counter()
    clip = box(*bbox) if bbox else None
    rings, heights = [], []
    stats = Counter()
    if not source_crs:
        print(f"提示：{path.name} 缺少 .prj，按 WGS84 经纬度读取", flush=True)
    with shapefile.Reader(str(path), encoding=encoding, encodingErrors="replace") as reader:
        if reader.shapeType not in (5, 15, 25):
            raise ValueError(f"{path.name} 不是建筑面图层")
        fields = [field[0] for field in reader.fields[1:]]
        matched = next((name for name in fields if name.casefold() == height_field.casefold()), None)
        if not matched:
            raise ValueError(f"{path.name} 缺少高度字段 {height_field}；可用字段：{', '.join(fields)}")
        # Filter on the stored SHP bounds before decoding attributes or building
        # GEOS geometries. Do not transform a clip envelope into a different CRS:
        # its edges can curve and a supposedly outside polygon could intersect.
        source_bbox = bbox if xy_is_wgs84 and (source_crs or all(
            -bound <= coord <= bound for coord, bound in zip(reader.bbox, (180, 90, 180, 90)))) else None
        if source_bbox is not None:
            stats["input_features"] = reader.numShapes
        for index, row in enumerate(reader.iterShapeRecords(fields=[matched], bbox=source_bbox)):
            if index % 128 == 0:
                check_cancelled()
            stats["bbox_candidates" if source_bbox is not None else "input_features"] += 1
            if row.shape.shapeType == 0:
                stats["empty_geometry"] += 1
                continue
            if not source_crs and not all(-bound <= coord <= bound for coord, bound in zip(row.shape.bbox, (180, 90, 180, 90))):
                raise ValueError(f"{path.name} 坐标超出 WGS84 范围，请提供正确的 .prj")
            try:
                height = float(row.record[0]) if row.record is not None else math.nan
            except (ValueError, TypeError):
                height = math.nan
            if not math.isfinite(height) or height <= 0:
                stats["invalid_height"] += 1
                continue
            polygon = force_2d(shape(row.shape.__geo_interface__))
            if project:
                polygon = transform(polygon, project.transform, interleaved=False)
            if not all(math.isfinite(v) for v in polygon.bounds):
                stats["empty_or_invalid_coordinates"] += 1
                continue
            if not polygon.is_valid:
                polygon = make_valid(polygon)
                stats["repaired_geometry"] += 1
            if clip is not None:
                polygon = polygon.intersection(clip)
            parts = []
            for part in _polygon_parts(polygon):
                parts.extend([list(part.exterior.coords), *(list(hole.coords) for hole in part.interiors)])
            if parts:
                rings.append(parts)
                heights.append(height)
            else:
                stats["empty_or_outside"] += 1
    if source_bbox is not None:
        stats["bbox_rejected"] = stats["input_features"] - stats["bbox_candidates"]
        stats["empty_or_outside"] += stats["bbox_rejected"]
    result = dict(stats)
    result["parse_seconds"] = round(perf_counter() - started, 3)
    if rings:
        started = perf_counter()
        result.update(build_features(rings, heights, str(directory), tile_size=tile_size,
                                     out_format=out_format, building_style=building_style, workers=workers,
                                     compression=compression))
        result["mesh_seconds"] = round(perf_counter() - started, 3)
    return result


def _generate(layers, stage, *, height_field, bbox, tile_size, out_format, building_style, workers, pack_cells,
              grass_style, cesium_dir, compression, published_dir=None):
    from osm_preview import write_preview
    from scene_readme import write_scene_readme

    children = []
    summaries = []
    layer_reports = []
    output_layers = []
    water_masks = tuple(path for role, path in layers if role == "water_area")
    for index, (role, path) in enumerate(layers, 1):
        print(f"图层 {index}/{len(layers)}：{ROLE_NAMES[role]} · {path.name}", flush=True)
        layer_id = f"{index:02d}-{role}"
        relative = f"layers/{layer_id}"
        directory = stage / relative
        with scene_stage("layer", index=index, role=role, source=str(path)):
            if role == "building":
                stats = _building_layer(path, directory, height_field=height_field, bbox=bbox,
                                        tile_size=tile_size, out_format=out_format,
                                        building_style=building_style, workers=workers, compression=compression)
            else:
                from shp_scene_elements import DEFAULT_PACK_CELLS, build_layer

                stats = build_layer(path, role, directory, tile_size=tile_size, out_format=out_format,
                                    clip_bbox=bbox, water_masks=water_masks if role in {"water_line", "green"} else (),
                                    pack_cells=DEFAULT_PACK_CELLS if pack_cells is None else pack_cells,
                                    grass_style=grass_style, split_subtypes=True, workers=workers)
        stats = dict(stats or {})
        scene_durations(stats, ("parse_seconds", "mesh_seconds"), index=index, role=role, source=str(path))
        layer_reports.append({"role": role, "source": str(path), **stats})
        file = directory / "tileset.json"
        if not file.is_file():
            print(f"提示：{path.name} 没有可输出的要素", flush=True)
            continue
        tileset = json.loads(file.read_text(encoding="utf-8"))
        uri = f"{relative}/tileset.json"
        children.append({"boundingVolume": tileset["root"]["boundingVolume"],
                         "geometricError": tileset["geometricError"], "content": {"uri": uri}})
        count = stats.get("features", stats.get("feature_count", 0))
        summary = {"id": layer_id, "role": role, "name": f"{ROLE_NAMES[role]} · {path.stem}",
                   "count": count, "uri": uri}
        if stats.get("subtypes"):
            summary["subtypes"] = {key: {**info, "uri": f"{relative}/{info['uri']}"}
                                   for key, info in stats["subtypes"].items()}
        if stats.get("surface_material"):
            summary["surface_material"] = stats["surface_material"]
        metadata = stats.get("metadata")
        if metadata and (directory / metadata).is_file():
            summary["metadata"] = f"{relative}/{metadata}"
        summaries.append(summary)
        output_layers.append((role, path))
    if not children:
        raise ValueError("所有图层都没有可输出的要素")
    with scene_stage("tileset_indexes"):
        _write(stage / "tileset.json", _tileset_index(children, out_format))
        categories = _write_category_indexes(stage, summaries, children, out_format)
    report = {"generator": "shp_city_scene", "version": 1, "clip_bbox": bbox, "altitude": "flat_ellipsoid",
              "format": out_format, "building_style": building_style, "grass_style": grass_style,
              "building_compression": compression,
              "building_features": sum(s["count"] for s in summaries if s["role"] == "building"),
              "element_features": sum(s["count"] for s in summaries if s["role"] != "building"), "layers": layer_reports}
    with scene_stage("lod"):
        from shp_scene_lod import build_scene_lod

        print("生成远近景 LOD…", flush=True)
        report["lod"] = build_scene_lod(stage, output_layers, bbox=bbox, cesium_dir=cesium_dir,
                                        published_dir=published_dir, height_field=height_field)
        _write(stage / "scene_layers.json", {"layers": summaries, "categories": categories, "lod": report["lod"]})
    _write(stage / "scene_report.json", report)
    with scene_stage("preview"):
        write_preview(stage, cesium_dir=cesium_dir, title="SHP 城市场景预览", published_dir=published_dir)
        write_scene_readme(stage, kind="shp", published_dir=published_dir)
    return report


def _validate_layers(layers, bbox, grass_style, tile_size, pack_cells, out_format, building_style, workers):
    bbox = parse_bbox(bbox)
    grass_style = resolve_grass_style(grass_style)
    if not math.isfinite(tile_size) or tile_size <= 0:
        raise ValueError("瓦片尺寸必须是正数")
    if pack_cells is not None and (type(pack_cells) is not int or not 1 <= pack_cells <= 16):
        raise ValueError("合并网格数必须是 1 到 16 的整数")
    if out_format not in ("b3dm", "glb") or building_style not in STYLES or workers < 0:
        raise ValueError("输出格式、建筑样式或进程数无效")
    checked, seen = [], set()
    for role, name in layers:
        path = Path(name).resolve()
        if role not in ROLE_NAMES:
            raise ValueError(f"未知图层用途：{role}（可用：{', '.join(ROLE_NAMES)}）")
        if path.suffix.lower() != ".shp" or not path.is_file() or not path.with_suffix(".dbf").is_file():
            raise ValueError(f"SHP 不存在或缺少 DBF：{path}")
        if path in seen:
            raise ValueError(f"同一 SHP 不能重复添加：{path}")
        seen.add(path)
        checked.append((role, path))
    if not checked:
        raise ValueError("请至少选择一个 SHP 图层")
    return checked, bbox, grass_style


def build(layers, out_dir, *, height_field="Height", bbox=None, tile_size=256.0,
          out_format="b3dm", building_style="white", workers=0, pack_cells=None,
          grass_style="natural", cesium_dir=None, compression="meshopt"):
    run = SceneRun(out_dir, "shp_city_scene")
    with run.run():
        with run.stage("validate"):
            run.validate_output()
            checked, bbox, grass_style = _validate_layers(layers, bbox, grass_style, tile_size, pack_cells,
                                                          out_format, building_style, workers)
            if compression not in {"none", "meshopt"}:
                raise ValueError("建筑压缩必须为 meshopt 或 none")
            if compression == "meshopt" and any(role == "building" for role, _ in checked):
                from shp_meshopt import ensure_available
                ensure_available()
        with run.stage("build_scene"):
            stage = run.make_staging()
            stage.mkdir()
            result = _generate(checked, stage, height_field=height_field, bbox=bbox, tile_size=tile_size,
                               out_format=out_format, building_style=building_style, workers=workers, pack_cells=pack_cells,
                               grass_style=grass_style, cesium_dir=cesium_dir, compression=compression,
                               published_dir=run.output)
        run.publish()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=f"可用图层用途：{', '.join(ROLE_NAMES)}")
    parser.add_argument("--layer", nargs=2, action="append", required=True, metavar=("ROLE", "PATH"))
    parser.add_argument("--out", required=True)
    parser.add_argument("--height-field", default="Height")
    parser.add_argument("--bbox", help="可选：WGS84 西,南,东,北，留空保留所选图层全范围")
    parser.add_argument("--tile-size", type=float, default=256, help="建筑瓦片与其他图层的基础网格边长（米）")
    parser.add_argument("--pack-cells", type=int, help="非建筑图层每轴合并的基础网格数（默认 4，1 表示不合并）")
    parser.add_argument("--out-format", choices=("b3dm", "glb"), default="b3dm")
    parser.add_argument("--building-style", choices=STYLES, default="white")
    parser.add_argument("--grass-style", choices=tuple(GRASS_STYLES), default="natural")
    parser.add_argument("--cesium-dir")
    parser.add_argument("--workers", type=int, default=0, help="网格进程数，0 自动，1 串行")
    parser.add_argument("--building-compression", choices=("meshopt", "none"), default="meshopt",
                        help="建筑 Meshopt 无损压缩（默认）；none 兼容旧客户端")
    args = parser.parse_args()
    try:
        with cli_cancellation():
            report = build(args.layer, args.out, height_field=args.height_field, bbox=args.bbox,
                           tile_size=args.tile_size, out_format=args.out_format, building_style=args.building_style,
                           workers=args.workers, pack_cells=args.pack_cells, grass_style=args.grass_style,
                           cesium_dir=args.cesium_dir, compression=args.building_compression)
    except KeyboardInterrupt:
        print("转换已取消", file=sys.stderr, flush=True)
        return 130
    except (OSError, ValueError) as error:
        print(f"转换失败：{error}", file=sys.stderr, flush=True)
        return 1
    print(f"已生成 {Path(args.out) / 'tileset.json'}（建筑 {report['building_features']}，其他要素 {report['element_features']}）", flush=True)
    print(f"远近景入口：{Path(args.out) / report['lod']['uri']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
