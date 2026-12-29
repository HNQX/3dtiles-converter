"""界面字段 -> build_3dtiles.py 命令行的共用拼装。

tkinter GUI 与 web_gui 都用这里，所以本模块只依赖标准库：容器镜像里没有 tkinter，
也不该因为要拼一条命令行而把 GUI 拖进来。
"""

import math
import os
from pathlib import Path
import sys

from scene_run import empty_or_log_only, is_link
from tree_styles import (resolve_tree_color, resolve_tree_season, resolve_tree_types,
                         resolve_plant_style, resolve_plant_types, resolve_grass_style,
                         PLANT_STYLES, GRASS_STYLES)

BASE = os.path.dirname(os.path.abspath(__file__))


def project_python():
    """Return the project interpreter when its managed virtual environment exists."""
    candidates = [
        os.path.join(BASE, ".temp", "venv", "Scripts", "python.exe"),
        os.path.join(BASE, ".temp", "venv", "bin", "python"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return sys.executable


PYTHON = project_python()
SCRIPT = os.path.join(BASE, "build_3dtiles.py")
GEOID_TOOL = os.path.join(BASE, "geoid_offset.py")
GCJ_SCRIPT = os.path.join(BASE, "gcj_raster.py")
TERRAIN_SCRIPT = os.path.join(BASE, "dem_terrain.py")
OSM_CITY_SCRIPT = os.path.join(BASE, "osm_city_scene.py")
SHP_CITY_SCRIPT = os.path.join(BASE, "shp_city_scene.py")
PBF_CLIP_SCRIPT = os.path.join(BASE, "pbf_clip.py")
TOOL_ARGS = {"shp": "--enable-lod --enable-simplify", "osgb": "--enable-simplify"}
ERR_WORDS = ("失败", "错误", "找不到", "Traceback", "Error", "ERROR")

# 转换器默认位置：便携包布局优先，最后回退旧安装位置
BAT_CANDIDATES = [
    os.path.join(BASE, "bin", "convert-shp.bat"),
    os.path.join(BASE, "convert-shp.bat"),
    r"C:\Users\WORK\Documents\tools\3dtiles-release\convert-shp.bat",
]


def default_bat():
    for p in BAT_CANDIDATES:
        if os.path.exists(p):
            return p
    return BAT_CANDIDATES[0]


def tool_ready(bat=None):
    """Windows 转换器是否可用：bat 与它旁边的 _3dtile.exe 都得在。

    Linux/容器里没有这套二进制（上游只发 Windows 包），SHP 路线改走 shp_tiles 的
    纯 Python 写出器。
    """
    bat = bat or default_bat()
    if not bat or os.name != "nt" or not os.path.exists(bat):
        return False
    return os.path.exists(os.path.join(os.path.dirname(os.path.abspath(bat)), "_3dtile.exe"))


SHP_BUILDING_STYLES = {"white": "白模", "futuristic": "冷白玻璃", "dark": "暗黑玻璃"}
CITY_BUILDING_STYLES = {**SHP_BUILDING_STYLES, "textured": "建筑贴图", "civic": "城市建筑",
                        "fresh": "清新建筑", "neon": "霓虹建筑", "ice": "冰晶建筑"}
SHP_CITY_STYLES = CITY_BUILDING_STYLES
SHP_CITY_ROLES = {"building": "建筑", "road": "道路", "rail": "轨道",
                  "water_area": "水面", "water_line": "水系线", "green": "绿地", "poi": "兴趣点"}
BUILDING_PRESETS = {"residential": "普通住宅", "office": "特色办公",
                    "low": "低层建筑", "highrise": "高层塔楼"}


def resolve_engine(engine, out_format="b3dm", bat=None, building_style="white"):
    """把 auto 解析成实际引擎，glb 和建筑贴图由 native 写出。"""
    engine = engine or "auto"
    if engine != "auto":
        return engine
    if out_format == "glb" or (building_style in CITY_BUILDING_STYLES and building_style != "white"):
        return "native"
    return "tool" if tool_ready(bat) else "native"

# 两种界面都从这份默认值起步，字段名保持一致
FIELDS = {
    "mode": "shp",
    "shp": "",
    "osgb": "",
    "osm_pbf": "",
    "clip_pbf_in": "",
    "clip_geojson": "",
    "clip_pbf_out": "",
    "osm_shp": "",
    "osm_height_field": "Height",
    "osm_clip": "",
    "osm_bbox": "120.62,31.29,120.63,31.30",
    "osm_tile_size": "256",
    "osm_workers": "0",
    "osm_building_style": "futuristic",
    "osm_tree_mode": "all",
    "osm_tree_types": "round,spreading,oval,ginkgo,willow",
    "osm_tree_season": "summer",
    "osm_tree_color": "season",
    "osm_plant_style": "mesh",
    "osm_plant_types": "tree,shrub,flowers",
    "osm_grass_style": "natural",
    "shp_city_layers": (),
    "shp_city_height_field": "Height",
    "shp_city_bbox": "",
    "shp_city_tile_size": "256",
    "shp_city_workers": "0",
    "shp_city_compression": "meshopt",
    "shp_city_out_format": "b3dm",
    "shp_city_building_style": "white",
    "shp_city_grass_style": "natural",
    "out": "",
    "height_field": "Height",
    "dem": "",
    "geoid": "",
    "margin": "5",
    "bbox": "",
    "limit": "",
    "name": "",
    "work": "",
    "bat": "",
    "tool_args": TOOL_ARGS["shp"],
    "engine": "auto",
    "tile_size": "256",
    "workers": "0",
    "out_format": "b3dm",
    "building_style": "white",
    "texture_rule": "1",
    "visible_km": "",
    "draco": False,
    "no_convert": False,
    "no_geo_fix": False,
    # GCJ-02 影像纠偏（第三个页签）
    "tif_in": "",
    "tif_out": "",
    "epsg": "4326",
    "grid": "12",
    # DEM → Cesium 地形（第四个页签）
    "terrain_dem": "",
    "terr_geoid": "",
    "terr_name": "terrain",
    "terr_threads": "4",
    "terr_grid": "65",
    "terr_method": "bilinear",
    "terr_format": "quantized-mesh",
    "terr_storage": "dir",
    "terr_maxzoom": "auto",
    "terr_nodata": "smooth",
    "terr_fill_value": "0",
    "terr_cesium_dir": "",
    "terr_fill_base": "3",
    "terr_gzip": False,
    "terr_crop": True,
    "terr_testpage": True,
}


def spec(**over):
    v = dict(FIELDS)
    v.update(over)
    return v


def text(v, key):
    return str(v.get(key, "") or "").strip()


def toggle_arg(tool_args, flag, on):
    """在附加参数串里加/去某个布尔开关，其余参数原样保留。"""
    parts = tool_args.split()
    if on:
        if flag not in parts:
            parts.append(flag)
    else:
        parts = [p for p in parts if p != flag]
    return " ".join(parts)


def has_arg(tool_args, flag):
    return flag in tool_args.split()


def sync_height(tool_args, height_field):
    """附加参数里的 --height 一律剔除，换成与高度字段一致的值，避免两处不同步。"""
    parts = tool_args.split()
    rest = []
    i = 0
    while i < len(parts):
        if parts[i] in ("--height", "--height-field"):
            i += 2 if i + 1 < len(parts) else 1
            continue
        rest.append(parts[i])
        i += 1
    return f"--height {height_field} " + " ".join(rest)


def count_b3dm(root_dir):
    n = 0
    if root_dir and os.path.isdir(root_dir):
        for _, _, files in os.walk(root_dir):
            n += sum(1 for f in files if f.lower().endswith((".b3dm", ".glb")))
    return n


def count_terrain(root_dir):
    """已生成的 .terrain 瓦片数（第四页签运行中进度用）。"""
    n = 0
    if root_dir and os.path.isdir(root_dir):
        for _, _, files in os.walk(root_dir):
            n += sum(1 for f in files if f.lower().endswith(".terrain"))
    return n


# 高度字段的常见命名，按优先级从高到低匹（dlbf 字段名限 10 字符，所以缩写很多）
HEIGHT_HINTS = ("bldg_heigh", "bldgheight", "buildheight", "buildingheight", "height",
                "hight", "bldg_h", "bldgh", "height_m", "h_m", "floors", "floor",
                "层数", "楼高", "高度", "层高")


def read_fields(shp_path):
    """读 DBF 字段名列表（按文件里的顺序，不含 DeletionFlag）。

    只用 pyshp，不引入 GIS 依赖；GUI/Web 拿它填高度字段下拉框。
    """
    import shapefile

    reader = shapefile.Reader(shp_path)
    try:
        return [f[0] for f in reader.fields[1:]]
    finally:
        reader.close()


def guess_height_field(fields):
    """按名字猜个高度字段；猜不到就返回空串，让用户自己选。"""
    low = [f.lower() for f in fields]
    for hint in HEIGHT_HINTS:
        for i, name in enumerate(low):
            if name == hint:
                return fields[i]
    for hint in HEIGHT_HINTS:
        for i, name in enumerate(low):
            if hint in name:
                return fields[i]
    return ""


def append_common(args, v, errors, height_field=None):
    """两种输入都有的转换器路径与附加参数。"""
    bat = text(v, "bat")
    engine = text(v, "engine") or "auto"
    if not bat and engine == "tool":
        # 没填就自动用脚本旁的 bin\\convert-shp.bat，不让用户先填路径才能跑
        auto_bat = default_bat()
        if os.path.exists(auto_bat):
            bat = auto_bat
    if bat:
        if not os.path.exists(bat):
            if engine == "tool":
                errors.append(f"找不到转换器：{bat}")
            else:
                print(f"提示：转换器 {bat} 不存在，交给脚本按 --engine 判断")
        else:
            args += ["--bat", bat]
    elif engine == "tool":
        errors.append(f"找不到 Windows 转换器，请把便携包的 bin\\ 目录放回：{default_bat()}")
    tool_args = text(v, "tool_args")
    if engine == "native":
        tool_args = ""  # 没有外部工具可传参，留着只会让人以为生效了
    else:
        # 界面上「Draco 压缩」勾选框是权威来源：勾了补 --enable-draco，取消就删掉，
        # 不靠用户自己往附加参数里手打
        tool_args = toggle_arg(tool_args, "--enable-draco", bool(v.get("draco")))
    if height_field and tool_args:
        tool_args = sync_height(tool_args, height_field)
    if tool_args:
        # 值可能以 - 开头（如 --enable-simplify），必须用 --tool-args= 形式，
        # 否则 argparse 会把它当成新的选项而报「expected one argument」。
        args += [f"--tool-args={tool_args}"]


def build_osm_city_command(v, errors):
    """OSM 城市场景参数校验与独立生成器命令。"""
    pbf = text(v, "osm_pbf")
    out = text(v, "out")
    if not pbf:
        errors.append("请选择 OSM PBF 文件")
    elif not os.path.isfile(pbf):
        errors.append(f"找不到 OSM PBF 文件：{pbf}")
    if not out:
        errors.append("请填写输出目录")
    style = text(v, "osm_building_style") or "futuristic"
    if style not in CITY_BUILDING_STYLES:
        errors.append("建筑外观只能是 white、futuristic 或 dark")
    tree_mode = text(v, "osm_tree_mode") or "all"
    tree_types = str(v.get("osm_tree_types", "round,spreading,oval,ginkgo,willow"))
    selected = [item.strip() for item in tree_types.split(",") if item.strip()]
    tree_season = text(v, "osm_tree_season") or "summer"
    try:
        resolve_tree_season(tree_season)
    except ValueError as exc:
        errors.append(f"树木季节配色无效：{exc}")
    try:
        if tree_mode not in ("all", "custom"):
            raise ValueError("树木生成方式只能是 all 或 custom")
        resolve_tree_types(tree_mode, selected if tree_mode == "custom" else None)
    except (ValueError, TypeError) as exc:
        errors.append(f"树木类型选择无效：{exc}")
    tree_color = text(v, "osm_tree_color") or "season"
    try:
        resolve_tree_color(tree_color)
    except ValueError as exc:
        errors.append(f"树木颜色选择无效：{exc}")
    plant_style = text(v, "osm_plant_style") or "mesh"
    plant_style = next((key for key, label in PLANT_STYLES.items() if label == plant_style), plant_style)
    plant_types = str(v.get("osm_plant_types", "tree,shrub,flowers"))
    grass_style = text(v, "osm_grass_style") or "natural"
    grass_style = next((key for key, label in GRASS_STYLES.items() if label == grass_style), grass_style)
    try:
        plant_style = resolve_plant_style(plant_style)
        resolve_plant_types(plant_types)
        resolve_grass_style(grass_style)
    except (ValueError, TypeError) as exc:
        errors.append(f"植物选项无效：{exc}")
    args = [PYTHON, "-u", OSM_CITY_SCRIPT, "--pbf", pbf, "--out", out,
            "--height-field", text(v, "osm_height_field") or "Height",
            "--building-style", style, "--out-format", "b3dm", "--tree-mode", tree_mode,
            "--tree-season", tree_season, "--tree-color", tree_color,
            "--plant-style", plant_style, "--plant-types", plant_types,
            "--grass-style", grass_style]
    if tree_mode == "custom":
        args += ["--tree-types", ",".join(selected)]
    if v.get("osm_buildings_only"):
        args.append("--buildings-only")
    for key, flag, label in (("osm_shp", "--shp", "建筑 SHP"),
                             ("osm_clip", "--clip", "裁剪 GeoJSON")):
        path = text(v, key)
        if path:
            if not os.path.isfile(path):
                errors.append(f"找不到{label}：{path}")
            args += [flag, path]
    bbox = text(v, "osm_bbox")
    if bbox:
        try:
            bounds = [float(value) for value in bbox.replace(",", " ").split()]
            if len(bounds) != 4 or not all(math.isfinite(value) for value in bounds):
                raise ValueError
            west, south, east, north = bounds
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError
            args += ["--bbox=" + ",".join(str(value) for value in bounds)]
        except ValueError:
            errors.append("OSM bbox 须为 WGS84 经度最小值,纬度最小值,经度最大值,纬度最大值")
    try:
        tile_size = float(text(v, "osm_tile_size") or "256")
        if not math.isfinite(tile_size) or tile_size <= 0:
            raise ValueError
        args += ["--tile-size", str(tile_size)]
    except ValueError:
        errors.append("OSM 瓦片边长必须是正数（米）")
    try:
        workers = int(text(v, "osm_workers") or "0")
        if workers < 0:
            raise ValueError
        args += ["--workers", str(workers)]
    except ValueError:
        errors.append("OSM 瓦片进程数必须是非负整数，0 表示自动")
    if errors:
        return None, "\n".join(errors)
    return args, None


def build_shp_city_command(v, errors):
    """Validate the explicitly enabled SHPs and compose one independent scene task."""
    out = text(v, "out")
    if not out:
        errors.append("请填写输出目录")
    elif is_link(Path(out)):
        errors.append(f"请选择新的或空的输出目录，不可使用符号链接：{out}")
    elif os.path.exists(out):
        if not os.path.isdir(out):
            errors.append(f"输出路径不是目录：{out}")
        else:
            try:
                if not empty_or_log_only(Path(out)):
                    errors.append(f"请选择新的或空的输出目录，不会覆盖已有数据：{out}")
            except OSError as exc:
                errors.append(f"无法检查输出目录：{exc}")
    args = [PYTHON, "-u", SHP_CITY_SCRIPT, "--out", out,
            "--height-field", text(v, "shp_city_height_field") or "Height"]
    layers = v.get("shp_city_layers", ())
    if not isinstance(layers, (list, tuple)) or not layers:
        errors.append("请启用至少一个 SHP 图层")
        layers = ()
    seen = set()
    output_path = os.path.normcase(os.path.realpath(out)) if out else ""
    for layer in layers:
        if (not isinstance(layer, (list, tuple)) or len(layer) != 2
                or not all(isinstance(item, str) for item in layer)):
            errors.append("SHP 图层必须包含用途和文件路径")
            continue
        role, path = layer
        if role not in SHP_CITY_ROLES:
            errors.append(f"SHP 图层用途无效：{role or '未指定'}（{path}）")
        if not path.lower().endswith(".shp") or not os.path.isfile(path):
            errors.append(f"找不到有效的 SHP 文件：{path}")
            continue
        canonical = os.path.normcase(os.path.realpath(path))
        if canonical in seen:
            errors.append(f"同一个 SHP 不能重复启用：{path}")
        seen.add(canonical)
        if output_path:
            try:
                overlaps = os.path.commonpath([output_path, canonical]) == output_path
            except ValueError:  # Windows 下输入输出可能在不同盘符。
                overlaps = False
            if overlaps:
                errors.append(f"输出目录不能包含输入 SHP，请另选输出目录：{path}")
        args += ["--layer", role, path]
    style = text(v, "shp_city_building_style") or "white"
    if style not in SHP_CITY_STYLES:
        errors.append("SHP 城市场景的建筑外观选项无效")
    fmt = text(v, "shp_city_out_format") or "b3dm"
    if fmt not in ("b3dm", "glb"):
        errors.append("输出格式只能是 b3dm 或 glb")
    args += ["--building-style", style, "--out-format", fmt]
    try:
        grass_style = resolve_grass_style(text(v, "shp_city_grass_style") or "natural")
        args += ["--grass-style", grass_style]
    except ValueError as error:
        errors.append(str(error))
    bbox = text(v, "shp_city_bbox")
    if bbox:
        try:
            west, south, east, north = map(float, bbox.split(","))
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError
            # 等号形式允许最小经度为负，不会被 argparse 解释成选项。
            args += [f"--bbox={west},{south},{east},{north}"]
        except ValueError:
            errors.append("SHP bbox 须为 WGS84 最小经度,最小纬度,最大经度,最大纬度")
    try:
        tile_size = float(text(v, "shp_city_tile_size") or "256")
        if not math.isfinite(tile_size) or tile_size <= 0:
            raise ValueError
        args += ["--tile-size", str(tile_size)]
    except ValueError:
        errors.append("SHP 城市场景瓦片边长必须是有限正数（米）")
    try:
        workers = int(text(v, "shp_city_workers") or "0")
        if workers < 0:
            raise ValueError
        args += ["--workers", str(workers)]
    except ValueError:
        errors.append("SHP 城市场景瓦片进程数必须是非负整数，0 表示自动")
    compression = text(v, "shp_city_compression") or "meshopt"
    if compression not in ("meshopt", "none"):
        errors.append("SHP 建筑压缩必须为 meshopt 或 none")
    else:
        args += ["--building-compression", compression]
    if errors:
        return None, "\n".join(errors)
    return args, None


def build_pbf_clip_command(v, errors):
    """Validate the standalone PBF polygon clipping task."""
    source = text(v, "clip_pbf_in")
    polygon = text(v, "clip_geojson")
    output = text(v, "clip_pbf_out")
    for path, label in ((source, "输入 PBF"), (polygon, "裁剪 GeoJSON")):
        if not path:
            errors.append(f"请选择{label}文件")
        elif not os.path.isfile(path):
            errors.append(f"找不到{label}文件：{path}")
    if not output:
        errors.append("请填写输出 PBF 文件")
    elif source and os.path.normcase(os.path.realpath(source)) == os.path.normcase(os.path.realpath(output)):
        errors.append("输出 PBF 不能与输入 PBF 相同")
    if errors:
        return None, "\n".join(errors)
    return [PYTHON, "-u", PBF_CLIP_SCRIPT, "--input", source,
            "--clip", polygon, "--out", output], None


def build_command(v):
    """界面字段 -> 子进程命令行；返回 (args, 错误信息)，出错时 args 为 None。"""
    errors = []
    mode = text(v, "mode")
    if mode == "pbf_clip" and text(v, "osmium_operation"):
        import json
        from osmium_tools import command_for, OPERATIONS, form_for
        operation = text(v, "osmium_operation")
        inputs = [p.strip() for p in text(v, "clip_pbf_in").split("|") if p.strip()]
        if operation in OPERATIONS and form_for(operation)["secondary"]:
            secondary = [p.strip() for p in text(v, "osmium_secondary").split("|") if p.strip()]
            if len(inputs) != 1 or not secondary:
                return None, "请选择一个底图或旧数据文件，并单独选择变更或新数据文件"
            inputs += secondary
        parameter = text(v, "clip_geojson") if operation == "裁剪" else text(v, "osmium_parameter")
        try:
            command_for(operation, inputs, parameter)
            from osmium_tools import validate_output
            output = text(v, "clip_pbf_out") if OPERATIONS[operation][2] else ""
            validate_output(operation, inputs, output, parameter)
        except (ValueError, KeyError) as error:
            return None, str(error)
        return [PYTHON, "-u", os.path.join(BASE, "osmium_tools.py"), "--operation", operation,
                "--inputs", json.dumps(inputs), "--parameter", parameter, "--out", output], None
    if mode == "pbf_clip":
        return build_pbf_clip_command(v, errors)
    if mode == "gcj":
        return build_gcj_command(v, errors)
    if mode == "terrain":
        return build_terrain_command(v, errors)
    if mode == "osm_city_scene":
        return build_osm_city_command(v, errors)
    if mode == "shp_city_scene":
        return build_shp_city_command(v, errors)
    out = text(v, "out")
    if not out:
        errors.append("请填写输出目录")
    if text(v, "mode") == "osgb":
        return build_osgb_command(v, out, errors)

    shp = text(v, "shp")
    if not shp:
        errors.append("请选择输入 SHP")
    elif not os.path.exists(shp):
        errors.append(f"找不到输入 SHP：{shp}")
    if errors:
        return None, "\n".join(errors)

    hf = text(v, "height_field") or "Height"
    args = [PYTHON, "-u", SCRIPT,
            "--shp", shp, "--out", out, "--height-field", hf]

    dem = text(v, "dem")
    if dem:
        if not os.path.exists(dem):
            errors.append(f"找不到 DEM 文件：{dem}")
        args += ["--dem", dem]
    _append_numbers(args, v, errors)

    name = text(v, "name")
    if name:
        args += ["--name", name]
    work = text(v, "work")
    if work:
        args += ["--work", work]

    fmt = text(v, "out_format") or "b3dm"
    # 先把 auto 解析成实际引擎再校验/拼参数：glb 只能由 native 写，
    # 回写 v["engine"] 让 append_common 与界面运行态快照拿到一致的结果
    style = text(v, "building_style") or "white"
    if style not in SHP_BUILDING_STYLES:
        errors.append("建筑外观只能是 white、futuristic 或 dark")
    engine = resolve_engine(text(v, "engine") or "auto", fmt, text(v, "bat") or None,
                            building_style=style)
    if style in ("textured", "civic", "fresh", "neon", "ice", "futuristic", "dark") and engine == "tool":
        errors.append("建筑外观需要纯 Python 引擎，请选择「自动」或「纯 Python」")
    if style != "white":
        args += ["--building-style", style]
    if style in ("futuristic", "dark"):
        rule = text(v, "texture_rule") or "1"
        if rule not in ("1", "2"):
            errors.append("纹理规则只能选择 1 或 2")
        args += ["--texture-rule", rule]
    v["engine"] = engine
    args += ["--engine", engine]
    if engine == "native":
        try:
            tsz = float(text(v, "tile_size") or "256")
            if tsz <= 0:
                raise ValueError
            args += ["--tile-size", str(tsz)]
        except ValueError:
            errors.append("瓦片边长必须是正数（米）")
        try:
            worker_count = int(text(v, "workers") or "0")
            if worker_count < 0:
                raise ValueError
            args += ["--workers", str(worker_count)]
        except ValueError:
            errors.append("瓦片进程数必须是非负整数，0 表示自动")
    vis = text(v, "visible_km")
    if vis:
        try:
            km = float(vis)
            if km <= 0:
                raise ValueError
            args += ["--visible-km", str(km)]
        except ValueError:
            errors.append("可见距离必须是正数（公里），例如 10")
    if fmt not in ("b3dm", "glb"):
        errors.append("输出格式只能是 b3dm 或 glb")
    elif fmt == "glb" and engine == "tool":
        errors.append("Windows 转换器只能写 b3dm；要用 glb（3D Tiles 1.1）请把引擎切到「纯 Python」")
    else:
        args += ["--out-format", fmt]
    append_common(args, v, errors, height_field=hf)
    if v.get("no_convert"):
        if engine == "native":
            errors.append("纯 Python 引擎一步写出瓦片，没有「只预处理」阶段；"
                          "要只生成中间 SHP 请把引擎切到「Windows 转换器」")
        else:
            args.append("--no-convert")

    if errors:
        return None, "\n".join(errors)
    return args, None


def _append_numbers(args, v, errors):
    """SHP 模式里要转成数字的几个字段。"""
    geoid = text(v, "geoid")
    if geoid:
        try:
            args += ["--geoid-offset", str(float(geoid))]
        except ValueError:
            errors.append("高程基准偏移必须是数字，例如 -22")
    margin = text(v, "margin") or "5"
    try:
        args += ["--margin", str(float(margin))]
    except ValueError:
        errors.append("高度安全余量必须是数字")
    bbox = text(v, "bbox")
    if bbox:
        parts = [p.strip() for p in bbox.split(",")]
        try:
            nums = [float(p) for p in parts]
            if len(nums) != 4:
                raise ValueError
            args += ["--bbox", ",".join(parts)]
        except ValueError:
            errors.append("bbox 需要 4 个数字：minx,miny,maxx,maxy")
    limit = text(v, "limit")
    if limit:
        try:
            n = int(limit)
            if n <= 0:
                raise ValueError
            args += ["--limit", str(n)]
        except ValueError:
            errors.append("要素上限必须是正整数")


def build_gcj_command(v, errors):
    """GCJ-02 影像纠偏模式：只跑 gcj_raster.py，不涉及 3D Tiles 转换器。"""
    src = text(v, "tif_in")
    if not src:
        errors.append("请选择输入 TIF")
    elif not os.path.isfile(src):
        errors.append(f"找不到输入 TIF：{src}")
    dst = text(v, "tif_out")
    if not dst:
        errors.append("请填写输出 TIF 路径")
    elif os.path.abspath(dst) == os.path.abspath(src):
        errors.append("输出不能与输入是同一个文件")
    epsg = text(v, "epsg") or "4326"
    if epsg not in ("4326", "3857"):
        errors.append("目标坐标系只能是 EPSG:4326 或 EPSG:3857")
    grid = text(v, "grid") or "12"
    try:
        n = int(grid)
        if n < 2:
            raise ValueError
    except ValueError:
        errors.append("控制点网格必须是 ≥2 的整数")
        n = 12
    if errors:
        return None, "\n".join(errors)
    args = [PYTHON, "-u", GCJ_SCRIPT,
            "--input", src, "--output", dst, "--epsg", epsg, "--grid", str(n)]
    return args, None


def build_terrain_command(v, errors):
    """DEM → Cesium 地形模式：只跑 dem_terrain.py，不涉及 3D Tiles 转换器。"""
    src = text(v, "terrain_dem")
    if not src:
        errors.append("请选择输入 DEM GeoTIFF")
    elif not os.path.isfile(src):
        errors.append(f"找不到输入 DEM：{src}")
    out = text(v, "out")
    if not out:
        errors.append("请填写输出目录")
    fmt = text(v, "terr_format") or "quantized-mesh"
    if fmt not in ("quantized-mesh", "heightmap"):
        errors.append("地形输出格式只能是 quantized-mesh 或 heightmap")
    grid = text(v, "terr_grid") or "65"
    try:
        grid = int(grid)
        if grid not in (33, 65, 129):
            raise ValueError
    except ValueError:
        errors.append("瓦片网格只能是 33 / 65 / 129")
        grid = 65
    if fmt == "heightmap" and grid != 65:
        grid = 65  # heightmap 规范固定 65×65，界面上同步锁死
    v["terr_grid"] = str(grid)
    method = text(v, "terr_method") or "bilinear"
    if method not in ("bilinear", "average", "nearest", "min", "max"):
        errors.append("采样算法只能是 bilinear/average/nearest/min/max")
    storage = text(v, "terr_storage") or "dir"
    if storage not in ("dir", "mbtiles", "both"):
        errors.append("存储方式只能是目录 / mbtiles / 两者")
    maxzoom = text(v, "terr_maxzoom") or "auto"
    if maxzoom != "auto":
        try:
            z = int(maxzoom)
            if not 1 <= z <= 22:
                raise ValueError
            maxzoom = str(z)
        except ValueError:
            errors.append("最大层级须是 1-22 的整数或 auto")
    threads = text(v, "terr_threads") or "4"
    try:
        threads = max(1, int(threads))
    except ValueError:
        errors.append("线程数须是正整数")
        threads = 4
    nodata = text(v, "terr_nodata") or "smooth"
    if nodata not in ("smooth", "nearest", "value", "keep"):
        errors.append("NoData 处理只能是 smooth/nearest/value/keep")
    h_off = None
    geoid = text(v, "terr_geoid")
    if geoid:
        try:
            h_off = float(geoid)
        except ValueError:
            errors.append("高程基准偏移必须是数字，例如 8.93")
    fill_base = text(v, "terr_fill_base") or "3"
    try:
        fill_base = int(fill_base)
        if not 0 <= fill_base <= 10:
            raise ValueError
        fill_base = str(fill_base)
    except ValueError:
        errors.append("全球根级填充层级须是 0-10（0=关闭）")
        fill_base = "3"
    fill = text(v, "terr_fill_value") or "0"
    try:
        fill = str(float(fill))
    except ValueError:
        errors.append("填充值必须是数字")
    name = text(v, "terr_name") or "terrain"
    if errors:
        return None, "\n".join(errors)
    args = [PYTHON, "-u", TERRAIN_SCRIPT,
            "--input", src, "--output", out, "--name", name,
            "--grid", str(grid), "--format", fmt, "--storage", storage,
            "--method", method, "--max-zoom", maxzoom, "--threads", str(threads),
            "--nodata", nodata]
    if h_off is not None:
        # Cesium 地形是椭球高：1985 基准 DEM 必须加高程异常（与白膜贴地同值，楼与地形才对齐）
        args += ["--height-offset", str(h_off)]
    if nodata == "value":
        args += ["--fill-value", fill]
    if fill_base != "3":
        args += ["--fill-base", fill_base]
    if not v.get("terr_crop"):
        args.append("--no-crop")
    if v.get("terr_gzip"):
        args.append("--gzip")
    if not v.get("terr_testpage"):
        args.append("--no-testpage")
    cesium_dir = text(v, "terr_cesium_dir")
    if cesium_dir:
        args += ["--cesium-dir", cesium_dir]
    return args, None


def build_osgb_command(v, out, errors):
    """OSGB 倾斜摄影模式的命令行：只有 Windows 转换器一条路。"""
    src = text(v, "osgb")
    if not src:
        errors.append("请选择 OSGB 成果目录")
    elif not os.path.isdir(src):
        errors.append(f"找不到 OSGB 目录：{src}")
    elif not os.path.isdir(os.path.join(src, "Data")):
        errors.append(f"{src} 下没有 Data 目录，不是标准 OSGB 成果")
    if errors:
        return None, "\n".join(errors)
    if text(v, "engine") == "native":
        errors.append("OSGB 是实景网格，纯 Python 引擎做不了，请用 Windows 转换器")
    v["engine"] = resolve_engine(text(v, "engine") or "auto", "b3dm", text(v, "bat") or None)

    args = [PYTHON, "-u", SCRIPT, "--osgb", src, "--out", out]
    geoid = text(v, "geoid")
    if geoid:
        try:
            args += ["--geoid-offset", str(float(geoid))]
        except ValueError:
            errors.append("高程基准偏移必须是数字，例如 -4.58")
    vis = text(v, "visible_km")
    if vis:
        try:
            km = float(vis)
            if km <= 0:
                raise ValueError
            args += ["--visible-km", str(km)]
        except ValueError:
            errors.append("可见距离必须是正数（公里），例如 10")
    append_common(args, v, errors)
    if v.get("no_geo_fix"):
        args.append("--no-geo-fix")
    if errors:
        return None, "\n".join(errors)
    return args, None
