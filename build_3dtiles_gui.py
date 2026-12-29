"""3D Tiles 转换、SHP / OSM 城市场景、影像纠偏及 DEM 地形桌面 GUI。

各模式包装同目录的生成脚本，界面使用标准库 tkinter；
任务跑在子进程里，日志实时回显、可随时取消。双击 启动界面.bat 或运行
`python build_3dtiles_gui.py` 打开；命令行拼装与 web_gui.py 共用 task_spec.py。
"""

import contextlib
import copy
import io
import json
import os
import queue
import re
from collections import Counter
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

import process_tree
from app_version import VERSION
from tree_styles import (TREE_COLOR_MODES, TREE_STYLES, TREE_MODES, TREE_SEASONS,
                         PLANT_STYLES, PLANT_TYPES, GRASS_STYLES, resolve_plant_style)
from task_spec import (
    BASE,
    GCJ_SCRIPT,
    GEOID_TOOL,
    OSM_CITY_SCRIPT,
    SHP_CITY_SCRIPT,
    SHP_CITY_ROLES,
    SHP_CITY_STYLES,
    PBF_CLIP_SCRIPT,
    PYTHON,
    SCRIPT,
    TERRAIN_SCRIPT,
    TOOL_ARGS,
    build_command,
    count_b3dm,
    count_terrain,
    guess_height_field,
    read_fields,
)

ERR_WORDS = ("失败", "错误", "找不到", "Traceback", "Error", "ERROR")
WEB_SCRIPT = os.path.join(BASE, "web_gui.py")
ENGINES = [("自动（有转换器就用）", "auto"),
           ("Windows 转换器 _3dtile.exe（带 LOD）", "tool"),
           ("纯 Python 写出（无 LOD，可出 glb）", "native")]
ENGINE_NAME = {label: value for label, value in ENGINES}
WEB_PORT = 8765
FORMATS = [("b3dm（3D Tiles 1.0）", "b3dm"), ("glb（3D Tiles 1.1）", "glb")]
FORMAT_NAME = {label: value for label, value in FORMATS}
BUILDING_STYLES = [("白模", "white"), ("冷白玻璃", "futuristic"), ("暗黑玻璃", "dark")]
BUILDING_STYLE_NAME = {label: value for label, value in BUILDING_STYLES}
SHP_CITY_STYLE_NAME = {label: value for value, label in SHP_CITY_STYLES.items()}
_CITY_ROLE_BY_LABEL = {label: role for role, label in SHP_CITY_ROLES.items()}
_CITY_UNASSIGNED = "未指定"
_CITY_DATA_DIR = r"D:\DATA\QGIS\PROJECT\CHOGNQING\shp_to_use"
_CITY_ROLE_HINTS = {
    "building": (r"buildings?|bldg", "建筑|楼房"),
    "road": (r"roads?|highways?|streets?", "道路|公路|路网|街道"),
    "rail": (r"rails?|railways?|tramways?|trams?|subway", "轨道|铁路|地铁|轻轨"),
    "water_area": (r"water|waterareas?|waterbodies|lakes?|ponds?|reservoirs?", "水面|水体|水域|湖泊|水库|水系(?!线)"),
    "water_line": (r"waterways?|waterlines?|rivers?|streams?|canals?", "水系线|河流|河道|沟渠"),
    "green": (r"green|greenspace|parks?|grass|forest|wood|vegetation", "绿地|公园|草地|林地|植被"),
    "poi": (r"pois?|points_of_interest|amenities|amenity|facilities", "兴趣点|设施点|地标"),
}


def guess_shp_city_role(path):
    """Suggest a role from the filename only; unknown or conflicting names stay unassigned."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    # Preserve compound English roles so `water_line` doesn't also match `water`.
    stem = re.sub(r"water[ _-]+(area|line)s?(?![a-z0-9])", r"water\1", stem)
    stem = stem.replace("points_of_interest", "poi")
    stem = re.sub(r"公交(?:车)?站|地铁站(?:出入口)?|轨道交通站点", " poi ", stem)
    matches = [role for role, (english, chinese) in _CITY_ROLE_HINTS.items()
               if re.search(rf"(?<![a-z0-9])(?:{english})(?![a-z0-9])", stem)
               or re.search(chinese, stem)]
    return matches[0] if len(matches) == 1 else ""
# GUI 经 pythonw 启动、自身没有控制台：不加 CREATE_NO_WINDOW 时 Windows 会给每个
# 任务子进程新分配一个黑色控制台窗口，用户关掉它或按 Ctrl+C 就会以 0xC000013A
# （退出码 3221225786）中断整棵进程树。隐藏窗口从根上断掉这条误触路径。
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# 第四页签：DEM → Cesium 地形。下拉里只放短标签（避免选中后被裁断），
# 每项的详细优缺点放 TERRAIN_DETAILS，选中后实时显示在该行右侧；默认第一项即推荐项
TERRAIN_FORMATS = [("quantized-mesh（推荐）", "quantized-mesh"),
                   ("heightmap（旧格式）", "heightmap")]
TERRAIN_FORMAT_NAME = {label: value for label, value in TERRAIN_FORMATS}
TERRAIN_GRIDS = [("65（推荐）", "65"), ("33", "33"), ("129", "129")]
TERRAIN_GRID_NAME = {label: value for label, value in TERRAIN_GRIDS}
TERRAIN_METHODS = [("bilinear（推荐）", "bilinear"), ("average", "average"),
                   ("nearest", "nearest"), ("min", "min"), ("max", "max")]
TERRAIN_METHOD_NAME = {label: value for label, value in TERRAIN_METHODS}
TERRAIN_STORAGES = [("目录（推荐）", "dir"), ("mbtiles", "mbtiles"), ("两者都输出", "both")]
TERRAIN_STORAGE_NAME = {label: value for label, value in TERRAIN_STORAGES}
TERRAIN_NODATA = [("smooth（推荐）", "smooth"), ("nearest", "nearest"),
                  ("value", "value"), ("keep", "keep")]
TERRAIN_NODATA_NAME = {label: value for label, value in TERRAIN_NODATA}
# 每个选项的详细说明（选中即展示）：下拉短标签放不下，也不必放
TERRAIN_DETAILS = {
    "terr_format": {
        "quantized-mesh": "Cesium 标准：体积小、带裙边防裂缝",
        "heightmap": "仅兼容老版 Cesium；体积更大，固定 65×65",
    },
    "terr_grid": {
        "65": "精度与体积均衡",
        "33": "瓦片更小下载快，山脊轮廓稍糙",
        "129": "细节更多，体积与加载量更大",
    },
    "terr_method": {
        "bilinear": "平滑准确，通用首选",
        "average": "低层级抗走样，防高峰被抹平",
        "nearest": "最快，但有台阶感",
        "min": "保守低估（如防洪分析）",
        "max": "保守高估",
    },
    "terr_storage": {
        "dir": "目录可直接 nginx/IIS 静态发布",
        "mbtiles": "单文件 SQLite，便于拷贝分发",
        "both": "目录与 mbtiles 都写，最灵活",
    },
    "terr_nodata": {
        "smooth": "平滑补面，无条纹",
        "nearest": "最近邻，快但可能有条纹",
        "value": "用下方填充值填平",
        "keep": "保留不填，洞区出低值",
    },
}


class App:
    def __init__(self, root, config_path=None):
        self.root = root
        self.config_path = os.fspath(config_path) if config_path is not None else os.path.join(BASE, "config.json")
        self._restoring_config = False
        self.proc = None
        self.cancelled = False
        self._close_after_task = False
        self.done = True
        self.phase = "prep"
        self._t0 = 0.0
        self.log_q = queue.Queue()
        self._auto_out = ""
        self.web_proc = None
        self._task = {}  # 启动时的字段快照：运行中显示/收尾一律以它为准

        self.vars = {
            "shp": tk.StringVar(),
            "osgb": tk.StringVar(),
            "osm_pbf": tk.StringVar(),
            "clip_pbf_in": tk.StringVar(),
            "clip_geojson": tk.StringVar(),
            "clip_pbf_out": tk.StringVar(),
            "osm_shp": tk.StringVar(),
            "osm_height_field": tk.StringVar(value="Height"),
            "osm_clip": tk.StringVar(),
            "osm_bbox": tk.StringVar(value="120.62,31.29,120.63,31.30"),
            "osm_tile_size": tk.StringVar(value="256"),
            "osm_workers": tk.StringVar(value="0"),
            "osm_buildings_only": tk.BooleanVar(value=False),
            "osm_building_style": tk.StringVar(value="冷白玻璃"),
            "osm_tree_mode": tk.StringVar(value=TREE_MODES["all"]),
            "osm_tree_types": tk.StringVar(value="round,spreading,oval,ginkgo,willow"),
            "osm_tree_season": tk.StringVar(value=TREE_SEASONS["summer"]),
            "osm_tree_color": tk.StringVar(value=TREE_COLOR_MODES["season"]),
            "osm_plant_style": tk.StringVar(value=PLANT_STYLES["mesh"]),
            "osm_plant_types": tk.StringVar(value=",".join(PLANT_TYPES)),
            "osm_grass_style": tk.StringVar(value=GRASS_STYLES["natural"]),
            "shp_city_out": tk.StringVar(),
            "shp_city_height_field": tk.StringVar(value="Height"),
            "shp_city_building_style": tk.StringVar(value=SHP_CITY_STYLES["white"]),
            "shp_city_grass_style": tk.StringVar(value=GRASS_STYLES["natural"]),
            "shp_city_out_format": tk.StringVar(value=FORMATS[0][0]),
            "shp_city_tile_size": tk.StringVar(value="256"),
            "shp_city_workers": tk.StringVar(value="0"),
            "shp_city_compression": tk.StringVar(value="meshopt"),
            "shp_city_bbox": tk.StringVar(),
            "out": tk.StringVar(),
            "height_field": tk.StringVar(value="Height"),
            "texture_rule": tk.StringVar(value="规则1：按楼层和面积"),
            "dem": tk.StringVar(),
            "geoid": tk.StringVar(),
            "margin": tk.StringVar(value="5"),
            "bbox": tk.StringVar(),
            "limit": tk.StringVar(),
            "name": tk.StringVar(),
            "work": tk.StringVar(),
            "bat": tk.StringVar(),
            "tool_args": tk.StringVar(value=TOOL_ARGS["shp"]),
            "engine": tk.StringVar(value=ENGINES[0][0]),
            "tile_size": tk.StringVar(value="256"),
            "out_format": tk.StringVar(value=FORMATS[0][0]),
            "building_style": tk.StringVar(value=BUILDING_STYLES[0][0]),
            "visible_km": tk.StringVar(),
            "tif_in": tk.StringVar(),
            "tif_out": tk.StringVar(),
            "grid": tk.StringVar(value="12"),
            "terrain_dem": tk.StringVar(),
            "terr_geoid": tk.StringVar(),
            "terr_name": tk.StringVar(value="terrain"),
            "terr_threads": tk.StringVar(value="4"),
            "terr_grid": tk.StringVar(value=TERRAIN_GRIDS[0][0]),
            "terr_method": tk.StringVar(value=TERRAIN_METHODS[0][0]),
            "terr_format": tk.StringVar(value=TERRAIN_FORMATS[0][0]),
            "terr_storage": tk.StringVar(value=TERRAIN_STORAGES[0][0]),
            "terr_maxzoom": tk.StringVar(value="auto"),
            "terr_nodata": tk.StringVar(value=TERRAIN_NODATA[0][0]),
            "terr_fill_value": tk.StringVar(value="0"),
            "terr_cesium_dir": tk.StringVar(),
        }
        self.var_draco = tk.BooleanVar(value=False)
        self.var_no_convert = tk.BooleanVar()
        self.var_no_geo_fix = tk.BooleanVar()
        self.var_terr_crop = tk.BooleanVar(value=True)
        self.var_terr_gzip = tk.BooleanVar(value=False)
        self.var_terr_testpage = tk.BooleanVar(value=True)
        self.var_terr_fillbase = tk.BooleanVar(value=True)
        self.var_mode = tk.StringVar(value="shp")
        self.var_epsg = tk.StringVar(value="4326")
        self._hints = {}
        self.widgets = {}   # key -> 控件实例列表（同一字段可能在多个页签出现，共用同一变量）
        self._btns = {}
        self._readonly = set()
        self._epsg_radios = []
        self._gcj_auto = ""

        root.title(f"3D Tiles 转换工具 v{VERSION}")
        root.geometry("1280x860")
        root.minsize(1000, 650)
        self._configure_style()

        self._build_ui()
        # 偏移只在用到 DEM 的链路上有意义：没选 DEM 就把「自动计算」禁掉，防误用
        self.vars["dem"].trace_add("write", self._sync_calc_btns)
        self.vars["terrain_dem"].trace_add("write", self._sync_calc_btns)
        self._sync_calc_btns()
        self._poll_log()
        self._tick()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._config_defaults = self._snapshot_config()
        try:
            self._load_config()
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, UnicodeError) as exc:
            self._append_log(f"[加载配置失败] {self.config_path}：{exc}\n", "err")

    # ---------- 配置 ----------

    def _config_options(self):
        return {name[4:]: value for name, value in vars(self).items()
                if name.startswith("var_") and name != "var_mode"
                and isinstance(value, tk.Variable)}

    def _config_selections(self):
        return {"osm_tree_types": self._osm_tree_vars,
                "osm_plant_types": self._osm_plant_vars}

    def _snapshot_config(self):
        from osmium_tools import OPERATIONS
        operations = {
            operation: {
                "clip_pbf_out": self._osmium_outputs.get(operation, ""),
                "osmium_parameter": self._osmium_operation_values.get(operation, {}).get("osmium_parameter", ""),
                "osmium_secondary": self._osmium_operation_values.get(operation, {}).get("osmium_secondary", ""),
            }
            for operation in OPERATIONS
        }
        operations[self.vars["osmium_operation"].get()] = {
            key: self.vars[key].get()
            for key in ("clip_pbf_out", "osmium_parameter", "osmium_secondary")}
        return {
            "version": 1,
            "mode": self.var_mode.get(),
            "vars": {key: variable.get() for key, variable in self.vars.items()},
            "options": {key: variable.get() for key, variable in self._config_options().items()},
            "selections": {
                key: {name: variable.get() for name, variable in variables.items()}
                for key, variables in self._config_selections().items()},
            "advanced": [toggle.get() for toggle, _content, _button in self._advanced_sections],
            "osmium_operations": operations,
            "shp_city_layers": [dict(row) for row in self._city_layers.values()],
        }

    def _validate_config(self, document):
        if not isinstance(document, dict):
            raise ValueError("配置必须是 JSON 对象")
        version = document.get("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("不支持的配置版本")
        result = copy.deepcopy(self._config_defaults)
        mode = document.get("mode", result["mode"])
        if not isinstance(mode, str) or mode not in self._tab_modes.values():
            raise ValueError("配置中的转换模式无效")
        result["mode"] = mode
        for section in ("vars", "options"):
            values = document.get(section, {})
            if not isinstance(values, dict):
                raise ValueError(f"配置中的 {section} 必须是对象")
            for key, default in result[section].items():
                if key not in values:
                    continue
                value = values[key]
                if type(value) is not type(default):
                    raise ValueError(f"配置字段 {section}.{key} 类型无效")
                result[section][key] = value
        choices = {key: tuple(self.widgets[key][0].cget("values"))
                   for key in self._readonly}
        choices.update({
            "osm_tree_mode": tuple(TREE_MODES.values()),
            "osm_tree_season": tuple(TREE_SEASONS.values()),
            "osm_tree_color": tuple(TREE_COLOR_MODES.values()),
            "osm_plant_style": (*PLANT_STYLES.values(), *PLANT_STYLES),
            "osm_grass_style": tuple(GRASS_STYLES.values()),
        })
        for key, allowed in choices.items():
            if result["vars"][key] not in allowed:
                raise ValueError(f"配置字段 {key} 的选项无效")
        if result["options"]["epsg"] not in ("4326", "3857"):
            raise ValueError("配置中的目标坐标系无效")
        selections = document.get("selections", {})
        if not isinstance(selections, dict):
            raise ValueError("配置中的 selections 必须是对象")
        for key, defaults in result["selections"].items():
            selected = selections.get(key, {})
            if not isinstance(selected, dict):
                raise ValueError(f"配置中的 selections.{key} 必须是对象")
            for name in defaults:
                if name in selected:
                    if type(selected[name]) is not bool:
                        raise ValueError(f"配置中的 {key}.{name} 必须是布尔值")
                    defaults[name] = selected[name]
            # 早期配置可能只保存了逗号分隔的类型列表。
            if key not in selections and key in document.get("vars", {}):
                names = result["vars"][key].split(",") if result["vars"][key] else []
                if any(name not in defaults for name in names):
                    raise ValueError(f"配置中的 {key} 含有未知类型")
                result["selections"][key] = {name: name in names for name in defaults}
        advanced = document.get("advanced", result["advanced"])
        if not isinstance(advanced, list) or any(type(value) is not bool for value in advanced):
            raise ValueError("配置中的 advanced 必须是布尔值列表")
        result["advanced"][:len(advanced)] = advanced[:len(result["advanced"])]
        operations = document.get("osmium_operations", {})
        if not isinstance(operations, dict):
            raise ValueError("配置中的 osmium_operations 必须是对象")
        for operation, defaults in result["osmium_operations"].items():
            values = operations.get(operation, {})
            if not isinstance(values, dict):
                raise ValueError(f"配置中的 {operation} 参数必须是对象")
            for key in defaults:
                if key in values:
                    if not isinstance(values[key], str):
                        raise ValueError(f"配置中的 {operation}.{key} 必须是字符串")
                    defaults[key] = values[key]
        city_layers = document.get("shp_city_layers", [])
        if not isinstance(city_layers, list):
            raise ValueError("配置中的 shp_city_layers 必须是列表")
        seen = set()
        for row in city_layers:
            if (not isinstance(row, dict) or not isinstance(row.get("path"), str)
                    or not row["path"].lower().endswith(".shp")
                    or not isinstance(row.get("role"), str)
                    or (row["role"] and row["role"] not in SHP_CITY_ROLES)
                    or type(row.get("enabled")) is not bool
                    or (row["enabled"] and not row["role"])):
                raise ValueError("配置中的 SHP 城市场景图层格式无效")
            key = os.path.normcase(os.path.abspath(row["path"]))
            if key in seen:
                raise ValueError("配置中的 SHP 城市场景图层路径重复")
            seen.add(key)
        result["shp_city_layers"] = [{key: row[key] for key in ("path", "role", "enabled")}
                                     for row in city_layers]
        return result

    def _ensure_config_unlocked(self):
        if getattr(self, "_form_locked", False) or not self.done:
            raise RuntimeError("转换运行中不能加载配置")

    def _restore_config(self, config):
        self._restoring_config = True
        try:
            self._osmium_outputs = {
                operation: values["clip_pbf_out"]
                for operation, values in config["osmium_operations"].items()}
            self._osmium_operation_values = {
                operation: {key: values[key] for key in ("osmium_parameter", "osmium_secondary")}
                for operation, values in config["osmium_operations"].items()}
            self.vars["osmium_operation"].set(config["vars"]["osmium_operation"])
            for key, variable in self.vars.items():
                variable.set(config["vars"][key])
            for key, variable in self._config_options().items():
                variable.set(config["options"][key])
            for key, variables in self._config_selections().items():
                for name, variable in variables.items():
                    variable.set(config["selections"][key][name])
            for expanded, (toggle, content, _button) in zip(config["advanced"], self._advanced_sections):
                toggle.set(expanded)
                if expanded:
                    content.pack(fill="x", pady=(8, 0))
                else:
                    content.pack_forget()
            self.var_mode.set(config["mode"])
            tab = next(tab for tab, mode in self._tab_modes.items() if mode == config["mode"])
            self.notebook.select(tab)
            self._auto_out = ""
            self._gcj_auto = ""
            self.meta_var.set("")
            for iid in tuple(self._city_layers):
                self._city_layer_tree.delete(iid)
            self._city_layers.clear()
            self._city_field_cache.clear()
            for row in config["shp_city_layers"]:
                self._insert_city_layer(**row)
            self._sync_city_controls()
            for key in ("height_field", "osm_height_field", "shp_city_height_field"):
                for combo in self.widgets.get(key, []):
                    value = self.vars[key].get()
                    combo.configure(values=[value] if value else [])
            self._apply_mode()
            self._refresh_form_layout()
            self._sync_plant_controls()
            self._on_terr_format()
            self._sync_calc_btns()
        finally:
            self._restoring_config = False
        return config

    def _apply_config(self, document):
        self._ensure_config_unlocked()
        return self._restore_config(self._validate_config(document))

    @staticmethod
    def _write_config(path, document):
        path = os.path.abspath(os.fspath(path))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                             dir=os.path.dirname(path), prefix=".config-",
                                             suffix=".tmp", delete=False) as stream:
                temporary = stream.name
                json.dump(document, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    def _save_config(self, path=None):
        document = self._snapshot_config()
        self._write_config(self.config_path if path is None else path, document)
        return document

    def _load_config(self, path=None):
        self._ensure_config_unlocked()
        source = os.path.abspath(os.fspath(self.config_path if path is None else path))
        with open(source, encoding="utf-8-sig") as stream:
            config = self._validate_config(json.load(stream))
        self.config_path = source
        return self._restore_config(config)

    def _save_config_dialog(self):
        if getattr(self, "_form_locked", False):
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="保存配置", initialfile="config.json",
            initialdir=os.path.dirname(os.path.abspath(self.config_path)),
            defaultextension=".json", filetypes=[("JSON 配置", "*.json"), ("所有文件", "*.*")])
        if path:
            try:
                self._save_config(path)
                self.config_path = os.path.abspath(path)
                self.status_var.set(f"已保存配置：{path}")
            except (OSError, ValueError, TypeError) as exc:
                messagebox.showerror("保存配置失败", str(exc), parent=self.root)

    def _load_config_dialog(self):
        if getattr(self, "_form_locked", False) or not self.done:
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="加载配置",
            initialdir=os.path.dirname(os.path.abspath(self.config_path)),
            filetypes=[("JSON 配置", "*.json"), ("所有文件", "*.*")])
        if path:
            try:
                self._load_config(path)
                self.status_var.set(f"已加载配置：{path}")
            except (OSError, ValueError, TypeError, UnicodeError) as exc:
                messagebox.showerror("加载配置失败", str(exc), parent=self.root)

    # ---------- 界面 ----------

    def _configure_style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family="Microsoft YaHei UI", size=10)
        background = "#f3f5f9"
        self.root.configure(background=background)
        style.configure(".", background=background, foreground="#25334a")
        style.configure("TFrame", background=background)
        style.configure("TLabel", background=background)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Version.TLabel", foreground="#51627a", font=("Segoe UI", 11))
        style.configure("TLabelframe", background=background, bordercolor="#d7dfea",
                        relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TEntry", padding=(8, 6), fieldbackground="#ffffff")
        style.configure("TCombobox", padding=(8, 6), fieldbackground="#ffffff")
        style.map("TCombobox", fieldbackground=[("readonly", "#ffffff"),
                                               ("disabled", "#edf0f5")])
        style.configure("TButton", padding=(12, 7), background="#ffffff",
                        bordercolor="#d4dce8")
        style.map("TButton", background=[("active", "#e9eef7")])
        style.configure("Primary.TButton", background="#2563eb", foreground="#ffffff",
                        font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Primary.TButton", background=[("disabled", "#d4dce8"),
                                                ("active", "#1d4ed8")],
                  foreground=[("disabled", "#7d8aa0")])
        style.configure("TNotebook", background=background, borderwidth=0)
        style.configure("TNotebook.Tab", background="#e8edf5", foreground="#59677c",
                        padding=(12, 8), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", "#e2e8f2"),
                                                ("active", "#edf1f7")],
                  foreground=[("selected", "#25334a")])
        style.configure("Horizontal.TProgressbar", background="#2563eb",
                        troughcolor="#e2e8f0", borderwidth=0, thickness=6)

    def _advanced_section(self, page):
        toggle = tk.BooleanVar(value=False)
        section = ttk.Frame(page)
        section.pack(fill="x", pady=(12, 0))
        content = ttk.LabelFrame(section, text="高级参数", padding=12)

        def toggle_content():
            if toggle.get():
                content.pack(fill="x", pady=(8, 0))
            else:
                content.pack_forget()
            self._refresh_form_layout()

        button = ttk.Checkbutton(section, text="展开高级参数", variable=toggle,
                                 command=toggle_content)
        button.pack(anchor="w")
        self._advanced_sections.append((toggle, content, button))
        return content

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=(18, 14))
        main.pack(fill="both", expand=True)

        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 14))
        ttk.Label(header, text="3D Tiles 转换工具", style="Title.TLabel").pack(side="left")
        self.version_label = ttk.Label(header, text=f"v{VERSION}", style="Version.TLabel")
        self.version_label.pack(side="left", padx=(12, 0), anchor="s", pady=(0, 4))
        self.save_config_btn = ttk.Button(header, text="保存配置", command=self._save_config_dialog)
        self.save_config_btn.pack(side="right")
        self.load_config_btn = ttk.Button(header, text="加载配置", command=self._load_config_dialog)
        self.load_config_btn.pack(side="right", padx=(0, 8))
        self._advanced_sections = []

        # 左表单 / 右日志：日志占满整列高度，分隔条可拖动调宽
        pane = ttk.PanedWindow(main, orient="horizontal")
        left = ttk.Frame(pane)
        pane.add(left, weight=3)
        self._form_views = {}
        self._form_layouts = {}
        self._form_wheel_tag = f"FormWheel{id(self)}"
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind_class(self._form_wheel_tag, sequence, self._on_form_wheel)

        # 共享字段（输出目录、高程偏移、转换器
        # 路径等）在多个页签各建一个控件，绑同一 StringVar，切页签不丢值。
        self.notebook = ttk.Notebook(left)
        self.notebook.pack(fill="both", expand=True)
        self.hint_var = tk.StringVar(value=self.HINTS["shp"])
        self.meta_var = tk.StringVar(value="")
        page_shp = ttk.Frame(self.notebook, padding=6)
        page_osm = ttk.Frame(self.notebook, padding=6)
        page_city = ttk.Frame(self.notebook, padding=6)
        page_osgb = ttk.Frame(self.notebook, padding=6)
        page_gcj = ttk.Frame(self.notebook, padding=6)
        page_terrain = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(page_shp, text="建筑 SHP")
        self.notebook.add(page_osm, text="OSM 城市场景")
        self.notebook.add(page_city, text="SHP 城市场景")
        self.notebook.add(page_osgb, text="倾斜摄影 OSGB")
        self.notebook.add(page_gcj, text="影像纠偏")
        self.notebook.add(page_terrain, text="DEM 地形")
        page_clip = ttk.Frame(self.notebook, padding=6)
        self.notebook.add(page_clip, text="OSMIUM 工具")
        self.notebook.enable_traversal()
        self._tab_modes = {str(page): mode for page, mode in (
            (page_shp, "shp"), (page_osm, "osm_city_scene"), (page_city, "shp_city_scene"),
            (page_osgb, "osgb"), (page_gcj, "gcj"), (page_terrain, "terrain"), (page_clip, "pbf_clip"))}
        # Tab headers stay fixed; each page keeps its own scroll position.
        for page, builder in ((page_shp, self._build_shp_page), (page_osm, self._build_osm_page),
                              (page_osgb, self._build_osgb_page), (page_gcj, self._build_gcj_page),
                              (page_terrain, self._build_terrain_page), (page_city, self._build_shp_city_page),
                              (page_clip, self._build_pbf_clip_page)):
            self._build_scrollable_page(page, builder)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab)

        logbox = ttk.LabelFrame(pane, text="运行日志", padding=12)
        logbox.columnconfigure(0, weight=1)
        logbox.rowconfigure(0, weight=1)
        font = tkfont.Font(family="Consolas", size=9)
        self.log_text = tk.Text(logbox, height=12, width=36, font=font, state="disabled",
                                wrap="word", background="#172133", foreground="#dce5f3",
                                relief="flat", padx=12, pady=10, borderwidth=0,
                                selectbackground="#33558c")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(logbox, command=self.log_text.yview, orient="vertical")
        bar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=bar.set)
        self.log_text.tag_configure("err", foreground="#f48771")
        self.log_text.tag_configure("ok", foreground="#80d5b0")
        self._append_log("选择输入数据和输出目录，确认参数后点击「开始转换」。\n")
        pane.add(logbox, weight=1)

        # 底部控件先按 side=bottom 入包：窗口再矮也只是压缩日志区，按钮不会被挤掉
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(main, textvariable=self.status_var, foreground="#666").pack(
            side="bottom", anchor="w", pady=(2, 2))
        btns = ttk.Frame(main, padding=(0, 8, 0, 0))
        btns.pack(side="bottom", fill="x")
        prog = ttk.Frame(main, padding=(0, 6, 0, 0))
        prog.pack(side="bottom", fill="x")
        # 空闲时保持 determinate 0：部分 Tk 版本对 indeterminate 会自动播放动画
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=100, value=0)
        self.progress.pack(side="left", fill="x", expand=True)
        self.phase_var = tk.StringVar(value="")
        ttk.Label(prog, textvariable=self.phase_var, foreground="#666").pack(
            side="left", padx=(8, 0))
        pane.pack(fill="both", expand=True, pady=(6, 0))

        self.start_btn = ttk.Button(btns, text="开始转换", style="Primary.TButton", command=self._start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="取消任务", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.open_btn = ttk.Button(btns, text="打开输出目录", command=self._open_output)
        self.open_btn.pack(side="right")
        self.web_btn = ttk.Button(btns, text="Web 界面", command=self._open_web)
        self.web_btn.pack(side="right", padx=(0, 8))
        self._apply_mode()
        for w in self.widgets.get("building_style", []):
            w.bind("<<ComboboxSelected>>", lambda _e: self._on_building_style())
        for w in self.widgets.get("engine", []):
            w.bind("<<ComboboxSelected>>", lambda _e: self._sync_format())
        for w in self.widgets.get("out_format", []):
            w.bind("<<ComboboxSelected>>", lambda _e: self._on_format())
        for w in self.widgets.get("terr_format", []):
            w.bind("<<ComboboxSelected>>", lambda _e: self._on_terr_format())
        for key in ("terr_grid", "terr_method", "terr_storage", "terr_nodata"):
            for w in self.widgets.get(key, []):
                w.bind("<<ComboboxSelected>>", lambda _e, k=key: self._sync_terr_hints())

    def _build_pbf_clip_page(self, page):
        from osmium_tools import OPERATIONS
        self.vars["osmium_operation"] = tk.StringVar(value="裁剪")
        self.vars["osmium_parameter"] = tk.StringVar()
        self.vars["osmium_secondary"] = tk.StringVar()
        chooser = ttk.LabelFrame(page, text="OSMIUM 功能", padding=8)
        chooser.pack(fill="x")
        self._row(chooser, 0, "osmium_operation", "选择功能", values=list(OPERATIONS))
        self.osmium_hint = tk.StringVar()
        self._lbl(chooser, 1, self.osmium_hint, wrap=700)
        basic = ttk.LabelFrame(page, text="输入与输出", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "clip_pbf_in", "输入文件", browse=self._pick_clip_pbf)
        self._row(basic, 1, "clip_geojson", "裁剪 GeoJSON", browse=self._pick_clip_geojson,
                  hint="WGS84 经纬度 Polygon / MultiPolygon")
        self._row(basic, 2, "osmium_parameter", "功能参数")
        self._row(basic, 3, "clip_pbf_out", "输出文件", browse=self._pick_clip_output)
        self._row(basic, 5, "osmium_secondary", "第二输入", browse=self._pick_osmium_secondary)
        presets = ttk.Frame(basic)
        presets.grid(row=5, column=0, columnspan=3, sticky="w")
        for label, rule in (("建筑", "wr/building"), ("道路", "w/highway"), ("水域", "wr/natural=water wr/waterway"), ("绿地", "wr/landuse=forest,grass,meadow wr/leisure=park wr/natural=wood"), ("铁路", "w/railway")):
            ttk.Button(presets, text=label, command=lambda r=rule: self.vars["osmium_parameter"].set(r)).pack(side="left", padx=3)
        rows = {row: [widget for widget in basic.grid_slaves(row=row) if widget is not presets]
                for row in (0, 1, 2, 3, 5)}
        self._osmium_rows = rows
        self._osmium_presets = presets
        self._osmium_outputs = {}
        self._osmium_operation_values = {}
        operation_fields = ("osmium_parameter", "osmium_secondary")
        previous_operation = [None]
        def refresh(*_):
            from osmium_tools import form_for
            operation = self.vars["osmium_operation"].get()
            form = form_for(operation)
            if (not self._restoring_config and previous_operation[0] is not None
                    and previous_operation[0] != operation):
                self._osmium_outputs[previous_operation[0]] = self.vars["clip_pbf_out"].get()
                self._osmium_operation_values[previous_operation[0]] = {
                    key: self.vars[key].get() for key in operation_fields}
                self.vars["clip_pbf_out"].set(self._osmium_outputs.get(operation, ""))
                for key in operation_fields:
                    self.vars[key].set(self._osmium_operation_values.get(operation, {}).get(key, ""))
            previous_operation[0] = operation
            labels = {0: form["input"], 1: "裁剪 GeoJSON" if form["polygon"] else "",
                      2: form["parameter"], 3: form["output"], 5: form["secondary"]}
            for row, label in labels.items():
                for widget in rows[row]:
                    if label:
                        widget.grid(row={0: 0, 5: 1, 1: 2, 2: 3, 3: 4}[row])
                        if isinstance(widget, ttk.Label):
                            widget.configure(text=label, wraplength=125, width=16)
                    else:
                        widget.grid_remove()
            if self.vars["osmium_operation"].get() == "标签筛选":
                presets.grid()
            else:
                presets.grid_remove()
            self.osmium_hint.set(form["hint"] + ("。结果显示在运行日志。" if not form["output"] else "。输出格式 " + form["suffix"]))
            self._refresh_form_layout()
        self.vars["osmium_operation"].trace_add("write", refresh)
        refresh()

    def _pick_clip_pbf(self):
        multiple = self.vars["osmium_operation"].get() == "合并"
        picker = filedialog.askopenfilenames if multiple else filedialog.askopenfilename
        selected = picker(parent=self.root, title="选择输入文件",
                          filetypes=[("OSM 数据", "*.pbf *.osm *.osc *.opl *.gz"), ("所有文件", "*.*")])
        if selected:
            self.vars["clip_pbf_in"].set("|".join(selected) if multiple else selected)

    def _pick_clip_geojson(self):
        path = filedialog.askopenfilename(parent=self.root, title="选择裁剪多边形",
                                         filetypes=[("GeoJSON", "*.geojson *.json"), ("所有文件", "*.*")])
        if path:
            self.vars["clip_geojson"].set(path)

    def _pick_osmium_secondary(self):
        multiple = self.vars["osmium_operation"].get() == "增量更新"
        picker = filedialog.askopenfilenames if multiple else filedialog.askopenfilename
        selected = picker(parent=self.root, title="选择变更文件" if multiple else "选择新数据文件",
                          filetypes=[("OSM 数据", "*.pbf *.osm *.osc *.opl *.gz"), ("所有文件", "*.*")])
        if selected:
            self.vars["osmium_secondary"].set("|".join(selected) if multiple else selected)

    def _pick_clip_output(self):
        from osmium_tools import form_for
        form = form_for(self.vars["osmium_operation"].get())
        filters = [("OSM PBF", "*.pbf")]
        if self.vars["osmium_operation"].get() == "格式转换":
            filters += [("OSM XML", "*.osm"), ("OSM OPL", "*.opl")]
        elif form["suffix"] == ".geojson":
            filters = [("GeoJSON", "*.geojson")]
        elif form["suffix"] == ".osc":
            filters = [("OSM 变更", "*.osc")]
        path = filedialog.asksaveasfilename(parent=self.root, title=form["output"],
                                           defaultextension=form["suffix"], filetypes=filters)
        if path:
            self.vars["clip_pbf_out"].set(path)

    def _build_shp_page(self, page):
        basic = ttk.LabelFrame(page, text="基本参数", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "shp", "输入 SHP", browse=self._pick_shp)
        self._row(basic, 1, "out", "输出目录", browse=self._pick_out)
        self._row(basic, 2, "height_field", "高度字段", values=[], editable=True)
        self._row(basic, 3, "dem", "DEM（可选）", browse=self._pick_dem)
        self._row(basic, 4, "geoid", "高程基准偏移", browse=self._calc_geoid, btn_text="自动计算",
                  btn_key="geoid_shp")
        self._row(basic, 5, "margin", "安全余量(m)", hint="最低点抬到 0 以上的余量，默认 5")
        self._lbl(basic, 6, self.hint_var, wrap=580)

        self._row(basic, 7, "building_style", "建筑外观",
                  values=[label for label, _v in BUILDING_STYLES],
                  hint="未来科技按高度与占地尺寸区分住宅、办公和高层外观")
        adv = self._advanced_section(page)
        self._row(basic, 8, "texture_rule", "纹理分类规则", values=["规则1：按楼层和面积", "规则2：空间连续随机"], hint="规则2保持邻近建筑风格连续")
        self._row(adv, 0, "bbox", "范围 bbox", hint="试跑：minx,miny,maxx,maxy")
        self._row(adv, 1, "limit", "要素上限", hint="试跑：只处理前 N 个要素")
        self._row(adv, 2, "name", "中间 SHP 名")
        self._row(adv, 3, "work", "中间目录")
        output = ttk.LabelFrame(page, text="输出设置", padding=12)
        output.pack(fill="x", pady=(12, 0), before=adv.master)
        self._row(output, 0, "engine", "转换引擎",
                  values=[label for label, _v in ENGINES],
                  hint="纯 Python 无 LOD，适合小数据/容器/要 glb")
        self._row(output, 1, "out_format", "输出格式",
                  values=[label for label, _v in FORMATS],
                  hint="glb 只在「纯 Python」引擎下可用；转换器只能写 b3dm")
        self._row(output, 2, "tile_size", "瓦片边长(m)",
                  hint="仅「纯 Python」引擎用，按切平面米数网格分块")
        self._row(output, 3, "visible_km", "可见距离(km)",
                  hint="留空=按数据范围自动；填 10 = 10 km 内开始出瓦片")
        self._row(adv, 8, "bat", "转换器路径", browse=self._pick_bat,
                  hint="默认自动找 bin\\convert-shp.bat")
        self._row(adv, 9, "tool_args", "工具附加参数", hint=self.TOOL_ARGS_HINT["shp"])
        self.chk_draco = ttk.Checkbutton(
            adv, variable=self.var_draco,
            text="Draco 网格压缩（体积降 3~6 倍，转换更慢，客户端需解码器）")
        self.chk_draco.grid(row=10, column=0, columnspan=3, sticky="w", padx=4, pady=(6, 0))
        ttk.Label(adv, foreground="#888", wraplength=560, justify="left",
                  text="LOD 模式下 LOD0 不压缩、LOD1/LOD2 压缩，近处画质不变。"
                       "CesiumJS 1.50+ 内置解码器；老版本或自打包缺 draco 会白屏，"
                       "建议先 --limit 小范围试。").grid(
            row=11, column=0, columnspan=3, sticky="w", padx=(28, 4))
        self.chk_convert = ttk.Checkbutton(adv, text="只预处理不转换（--no-convert）",
                                           variable=self.var_no_convert)
        self.chk_convert.grid(row=12, column=1, sticky="w", padx=4, pady=3)
        adv.columnconfigure(1, weight=1)

    def _build_shp_city_page(self, page):
        layers = ttk.LabelFrame(page, text="SHP 图层", padding=8)
        layers.pack(fill="both", expand=True)
        self._city_layers = {}
        self._city_field_cache = {}
        self._city_source_dir = ""
        self._city_role_var = tk.StringVar(value=_CITY_UNASSIGNED)
        self._city_layers_info = tk.StringVar(value="")
        self._city_selection_path = tk.StringVar(value="")

        source_buttons = ttk.Frame(layers)
        source_buttons.pack(fill="x")
        for key, label, handler in (("city_add", "添加 SHP…", self._pick_city_files),
                                    ("city_scan", "扫描目录…", self._pick_city_folder)):
            button = ttk.Button(source_buttons, text=label, command=handler)
            button.pack(side="left", padx=(0, 5))
            self._btns[key] = [button]
        tip = ttk.Label(layers, text="扫描只列出候选；双击「生成」列可切换，按 Ctrl 或 Shift 可多选。",
                        foreground="#66758a")
        self._pack_wrapping_hint(tip, pady=(5, 3))

        listing = ttk.Frame(layers)
        listing.pack(fill="both", expand=True)
        table_font = tkfont.nametofont("TkDefaultFont", root=self.root)
        line_height = table_font.metrics("linespace")
        table_style = "ShpCity.Treeview"
        # ttk's theme row height is in pixels and may not scale with the font.
        ttk.Style(self.root).configure(table_style, font=table_font,
                                       rowheight=line_height + max(6, line_height // 3))
        self._city_layer_tree = tree = ttk.Treeview(listing, show="headings", height=3, style=table_style,
                                                   columns=("enabled", "role", "path"), selectmode="extended")
        for col, label, width, sample in (("enabled", "生成", 55, "生成"), ("role", "用途", 88, "水系线"),
                                          ("path", "SHP 文件", 285, "SHP 文件")):
            width = max(width, table_font.measure(sample) + 18)
            tree.heading(col, text=label)
            tree.column(col, width=width, minwidth=width if col != "path" else 140, stretch=(col == "path"))
        tree.pack(fill="both", expand=True)
        tree.bind("<<TreeviewSelect>>", self._sync_city_controls)
        tree.bind("<Double-Button-1>", self._city_double_click)

        edit = ttk.Frame(layers)
        edit.pack(fill="x", pady=(5, 0))
        self._city_role_combo = ttk.Combobox(edit, textvariable=self._city_role_var, width=10,
                                             values=[_CITY_UNASSIGNED, *SHP_CITY_ROLES.values()])
        self._city_role_combo.pack(side="left", padx=(0, 5))
        self._city_role_combo.bind("<<ComboboxSelected>>", self._set_city_role)
        for key, label, handler in (("city_enable", "启用", lambda: self._enable_city_selection(True)),
                                    ("city_disable", "停用", lambda: self._enable_city_selection(False)),
                                    ("city_remove", "移除", self._remove_city_selection)):
            button = ttk.Button(edit, text=label, command=handler, width=6)
            button.pack(side="left", padx=(0, 5))
            self._btns[key] = [button]
        selected_path = ttk.Frame(layers)
        selected_path.pack(fill="x", pady=(5, 0))
        ttk.Label(selected_path, textvariable=self._city_layers_info, foreground="#66758a").pack(side="left")
        ttk.Entry(selected_path, textvariable=self._city_selection_path, state="readonly", width=12).pack(
            side="left", fill="x", expand=True, padx=(8, 0))

        output = ttk.LabelFrame(page, text="场景输出", padding=8)
        output.pack(fill="x", pady=(8, 0))
        self._row(output, 0, "shp_city_out", "输出目录", browse=self._pick_city_out,
                  hint="请选择空目录或新目录。场景不采样 DEM；有合格水面时，LOD1 仅水面、LOD2 完整细节；无合格水面时仅输出细节索引。")
        self._row(output, 1, "shp_city_height_field", "建筑高度字段", values=[], editable=True,
                  hint="所有启用的建筑 SHP 共用一个高度字段（单位：米）")
        self._row(output, 2, "shp_city_building_style", "建筑外观", values=list(SHP_CITY_STYLES.values()))
        self._row(output, 3, "shp_city_out_format", "输出格式", values=list(FORMAT_NAME))
        self._row(output, 4, "shp_city_tile_size", "瓦片边长(m)")
        self._row(output, 5, "shp_city_workers", "瓦片进程数", hint="0 为自动，1 为单进程；适用于建筑和其他图层")
        self._row(output, 6, "shp_city_bbox", "WGS84 bbox",
                  hint="默认留空，不裁剪。可显式填写最小经度,最小纬度,最大经度,最大纬度，裁剪所有启用图层。")
        self._row(output, 7, "shp_city_grass_style", "草地纹理", values=list(GRASS_STYLES.values()))
        ttk.Button(output, text="草地预览", command=lambda: self._preview_grass("shp_city_grass_style")).grid(
            row=8, column=1, sticky="w", padx=4, pady=3)
        self._row(output, 9, "shp_city_compression", "建筑压缩", values=["meshopt", "none"],
                  hint="meshopt 无损保留近景细节；旧客户端不支持时选 none。")
        self._sync_city_controls()

    def _build_osm_page(self, page):
        basic = ttk.LabelFrame(page, text="城市数据", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "osm_pbf", "OSM PBF", browse=self._pick_osm_pbf)
        self._row(basic, 1, "osm_shp", "建筑 SHP（可选）", browse=self._pick_osm_shp)
        self._row(basic, 2, "osm_height_field", "高度字段", values=[], editable=True,
                  hint="使用建筑 SHP 时读取该字段，默认 Height，单位为米")
        self._row(basic, 3, "osm_clip", "裁剪 GeoJSON", browse=self._pick_osm_clip,
                  hint="可选，与 bbox 同时填写时取交集")
        self._row(basic, 4, "out", "输出目录", browse=self._pick_out)
        self._row(basic, 5, "osm_bbox", "WGS84 bbox",
                  hint="预填苏州约 1 平方公里验证范围，格式 minlon,minlat,maxlon,maxlat；清空后处理完整输入范围")
        output = ttk.LabelFrame(page, text="场景输出", padding=8)
        output.pack(fill="x", pady=(12, 0))
        self._row(output, 0, "osm_building_style", "建筑风格",
                  values=list(SHP_CITY_STYLES.values()))
        self._row(output, 1, "osm_tile_size", "瓦片边长(m)",
                  hint="按局部米制网格分块，默认 256 米")
        self._row(output, 2, "osm_workers", "瓦片进程数", hint="0 为自动，1 为单进程")
        ttk.Checkbutton(output, text="仅生成建筑（调试）",
                        variable=self.vars["osm_buildings_only"]).grid(
            row=3, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(output, text="默认生成完整城市要素；有合格水面时，LOD1 仅水面、LOD2 完整细节。",
                  wraplength=480).grid(row=4, column=1, sticky="w", padx=4, pady=3)

        tree_box = ttk.LabelFrame(output, text="植物", padding=5)
        tree_box.grid(row=5, column=0, columnspan=3, sticky="ew", padx=4, pady=4)
        self._osm_tree_mode = ttk.Combobox(
            tree_box, textvariable=self.vars["osm_tree_mode"],
            values=[TREE_MODES[key] for key in ("all", "custom")], state="readonly", width=18)
        self._osm_tree_mode.grid(row=0, column=0, sticky="w", padx=4, pady=3)
        self._osm_tree_season = ttk.Combobox(
            tree_box, textvariable=self.vars["osm_tree_season"],
            values=[TREE_SEASONS[key] for key in TREE_SEASONS], state="readonly", width=16)
        self._osm_tree_season.grid(row=0, column=1, sticky="w", padx=4, pady=3)
        self._osm_tree_color = ttk.Combobox(
            tree_box, textvariable=self.vars["osm_tree_color"],
            values=[TREE_COLOR_MODES[key] for key in TREE_COLOR_MODES],
            state="readonly", width=12)
        self._osm_tree_color.grid(row=0, column=2, sticky="w", padx=4, pady=3)
        ttk.Label(tree_box, text="松树保持绿色，银杏秋季偏金黄").grid(
            row=4, column=0, columnspan=4, sticky="w", padx=4, pady=2)
        self._osm_tree_checks = {}
        self._osm_tree_previews = {}
        self._osm_tree_vars = {}
        styles_box = ttk.Frame(tree_box)
        styles_box.grid(row=0, column=3, sticky="w", padx=4, pady=3)
        self._osm_plant_style_vars = {}
        self._osm_plant_style_checks = {}
        for style in ("mesh", "billboard"):
            var = tk.BooleanVar(value=style == "mesh")
            check = ttk.Checkbutton(styles_box, text=PLANT_STYLES[style], variable=var,
                                    command=lambda selected_style=style: self._update_plant_style(selected_style))
            check.pack(anchor="w")
            self._osm_plant_style_vars[style] = var
            self._osm_plant_style_checks[style] = check
        plant_box = ttk.LabelFrame(output, text="草地", padding=5)
        plant_box.grid(row=6, column=0, columnspan=3, sticky="ew", padx=4, pady=4)
        self._osm_grass_style = ttk.Combobox(
            plant_box, textvariable=self.vars["osm_grass_style"],
            values=list(GRASS_STYLES.values()), state="readonly", width=18)
        self._osm_grass_style.grid(row=0, column=0, sticky="w", padx=4, pady=3)
        self._osm_grass_preview = ttk.Button(
            plant_box, text="草地预览", command=self._preview_grass)
        self._osm_grass_preview.grid(row=0, column=1, padx=4, pady=3)
        self._osm_plant_checks = {}
        self._osm_plant_vars = {}
        self._osm_plant_previews = {}
        for index, (kind, label) in enumerate(PLANT_TYPES.items()):
            var = tk.BooleanVar(value=True)
            self._osm_plant_vars[kind] = var
            item = ttk.Frame(tree_box)
            item.grid(row=1, column=index, sticky="w", padx=4, pady=3)
            check = ttk.Checkbutton(item, text=label, variable=var,
                                    command=self._sync_plant_controls)
            check.pack(side="left")
            preview = ttk.Button(item, text="预览", width=5,
                                 command=lambda kind=kind: self._preview_plant(kind))
            preview.pack(side="left", padx=(3, 0))
            self._osm_plant_checks[kind] = check
            self._osm_plant_previews[kind] = preview
        self.vars["osm_plant_style"].trace_add("write", lambda *_: self._sync_plant_controls())
        defaults = {"round", "spreading", "oval", "ginkgo", "willow"}
        for index, (tree_id, label) in enumerate(TREE_STYLES.items()):
            var = tk.BooleanVar(value=tree_id in defaults)
            self._osm_tree_vars[tree_id] = var
            item = ttk.Frame(tree_box)
            item.grid(row=2 + index // 3, column=index % 3, sticky="w", padx=4, pady=2)
            check = ttk.Checkbutton(item, text=label, variable=var,
                                    command=lambda selected_tree=tree_id: self._update_tree_selection(selected_tree))
            check.pack(side="left")
            preview = ttk.Button(item, text="预览", width=5,
                                 command=lambda kind=tree_id: self._preview_tree(kind))
            preview.pack(side="left", padx=(3, 0))
            self._osm_tree_checks[tree_id] = check
            self._osm_tree_previews[tree_id] = preview
        self.vars["osm_tree_mode"].trace_add("write", lambda *_: self._sync_tree_controls())
        self.vars["osm_tree_color"].trace_add("write", lambda *_: self._sync_tree_controls())
        self._sync_plant_controls()

    def _plant_style(self):
        value = self.vars["osm_plant_style"].get()
        return resolve_plant_style(next((key for key, label in PLANT_STYLES.items()
                                         if label == value), value))

    def _update_plant_style(self, selected_style=None):
        selected = [style for style, var in self._osm_plant_style_vars.items() if var.get()]
        if selected:
            self.vars["osm_plant_style"].set(PLANT_STYLES[resolve_plant_style(selected)])
        self._sync_plant_controls()

    def _update_tree_selection(self, selected_tree=None):
        # Clicking any tree type enters custom mode so every type can be edited.
        self.vars["osm_tree_mode"].set(TREE_MODES["custom"])
        self._sync_tree_controls()

    def _sync_tree_controls(self, locked=None):
        if locked is None:
            locked = getattr(self, "_form_locked", False)
        billboard = self._plant_style() == "billboard"
        self._osm_tree_mode.configure(state="disabled" if locked else "readonly")
        self._osm_tree_color.configure(state="disabled" if locked else "readonly")
        seasonal = self.vars["osm_tree_color"].get() == TREE_COLOR_MODES["season"]
        self._osm_tree_season.configure(state="readonly" if seasonal and not locked else "disabled")
        mode = next((key for key, label in TREE_MODES.items()
                     if label == self.vars["osm_tree_mode"].get()), "all")
        for check in self._osm_tree_checks.values():
            check.configure(state="disabled" if locked else "normal")
        for preview in self._osm_tree_previews.values():
            preview.configure(state="disabled" if locked or billboard else "normal")

    def _sync_plant_controls(self):
        locked = getattr(self, "_form_locked", False)
        style = self._plant_style()
        billboard = style in ("billboard", "both")
        for key, check in self._osm_plant_style_checks.items():
            self._osm_plant_style_vars[key].set(style in (key, "both"))
            check.configure(state="disabled" if locked else "normal")
        self._osm_grass_style.configure(state="disabled" if locked else "readonly")
        self._osm_grass_preview.configure(state="disabled" if locked else "normal")
        for control in (*self._osm_plant_checks.values(), *self._osm_plant_previews.values()):
            control.configure(state="normal" if billboard and not locked else "disabled")
        if not self._restoring_config:
            self.vars["osm_plant_types"].set(",".join(
                kind for kind, var in self._osm_plant_vars.items() if var.get()))
        self._sync_tree_controls()

    def _preview_tree(self, tree_type):
        season = next((key for key, label in TREE_SEASONS.items() if label == self.vars["osm_tree_season"].get()), "summer")
        color_mode = next((key for key, label in TREE_COLOR_MODES.items() if label == self.vars["osm_tree_color"].get()), "season")
        from tree_preview import show_tree_preview
        show_tree_preview(self.root, tree_type, season, color_mode)

    def _preview_grass(self, field="osm_grass_style"):
        style = next((key for key, label in GRASS_STYLES.items() if label == self.vars[field].get()), "natural")
        from tree_preview import show_grass_preview
        show_grass_preview(self.root, style)
    def _preview_plant(self, plant_type):
        season = next((key for key, label in TREE_SEASONS.items() if label == self.vars["osm_tree_season"].get()), "summer")
        color_mode = next((key for key, label in TREE_COLOR_MODES.items() if label == self.vars["osm_tree_color"].get()), "season")
        from tree_preview import show_plant_preview
        show_plant_preview(self.root, plant_type, season, color_mode)

    def _build_osgb_page(self, page):
        basic = ttk.LabelFrame(page, text="基本参数", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "osgb", "OSGB 目录", browse=self._pick_osgb)
        self._row(basic, 1, "out", "输出目录", browse=self._pick_out)
        self._row(basic, 2, "geoid", "高程基准偏移", browse=self._calc_geoid, btn_text="自动计算",
                  btn_key="geoid_osgb")
        self._lbl(basic, 3, self.meta_var, wrap=580)
        self._lbl(basic, 4, self.hint_var, wrap=580)

        adv = self._advanced_section(page)
        self._row(adv, 0, "visible_km", "可见距离(km)",
                  hint="留空=按数据范围自动；填 10 = 10 km 内开始出瓦片")
        self._row(adv, 1, "bat", "转换器路径", browse=self._pick_bat,
                  hint="默认自动找 bin\\convert-shp.bat")
        self._row(adv, 2, "tool_args", "工具附加参数", hint=self.TOOL_ARGS_HINT["osgb"])
        self.chk_geofix = ttk.Checkbutton(adv, text="不纠偏，直接用工具结果（--no-geo-fix）",
                                          variable=self.var_no_geo_fix)
        self.chk_geofix.grid(row=3, column=1, sticky="w", padx=4, pady=3)
        adv.columnconfigure(1, weight=1)

    def _build_gcj_page(self, page):
        basic = ttk.LabelFrame(page, text="基本参数", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "tif_in", "输入 TIF", browse=self._pick_tif_in)
        self._row(basic, 1, "tif_out", "输出 TIF", browse=self._pick_tif_out, btn_text="另存为…")
        lab = ttk.Label(basic, text="目标坐标系", width=12, anchor="e")
        lab.grid(row=2, column=0, sticky="e", padx=4, pady=3)
        epsg_row = ttk.Frame(basic)
        epsg_row.grid(row=2, column=1, columnspan=2, sticky="w", padx=4, pady=3)
        for text, val in (("WGS84 经纬度 (EPSG:4326)", "4326"),
                          ("Web 墨卡托 (EPSG:3857)", "3857")):
            rb = ttk.Radiobutton(epsg_row, text=text, value=val, variable=self.var_epsg,
                                 command=self._gcj_auto_out)
            rb.pack(side="left", padx=(0, 12))
            self._epsg_radios.append(rb)
        gcj_hint = tk.StringVar(value="把 GCJ-02（火星坐标）影像纠偏到真实坐标：输入须带地理参考"
                                      "（GCJ-02 经纬度或墨卡托米），输出为 LZW 压缩 GeoTIFF；"
                                      "输出名默认自动加 _wgs84 / _3857 后缀")
        self._lbl(basic, 3, gcj_hint, wrap=580)

        adv = self._advanced_section(page)
        self._row(adv, 0, "grid", "控制点网格", hint="默认 12；越大越精细，TPS 计算也更慢")
        adv.columnconfigure(1, weight=1)
        # 手输输入路径也自动补输出名（与浏览选择一致）
        self.vars["tif_in"].trace_add("write", lambda *_a: self._gcj_auto_out())

    def _build_terrain_page(self, page):
        basic = ttk.LabelFrame(page, text="基本参数", padding=8)
        basic.pack(fill="x")
        self._row(basic, 0, "terrain_dem", "输入 DEM", browse=self._pick_terrain_dem)
        self._row(basic, 1, "out", "输出目录", browse=self._pick_out)
        self._row(basic, 2, "terr_name", "图层名",
                  hint="layer.json 名称与 mbtiles 文件名")
        self._row(basic, 3, "terr_geoid", "高程基准偏移(m)",
                  browse=self._calc_geoid, btn_text="自动计算", btn_key="geoid_terr",
                  hint="1985 高程基准 DEM 填 EGM2008 高程异常（按 DEM 中心查询），"
                       "选了 DEM 才可自动计算；与白膜贴地的偏移同值楼与地形才对齐；椭球高 DEM 留空")
        hint = tk.StringVar(value="把 DEM GeoTIFF 切成 Cesium 可直接加载的 .terrain 地形瓦片；"
                                  "输出 layer.json + {z}/{x}/{y}.terrain，用 CesiumTerrainProvider 加载。"
                                  "任意坐标系自动重投影，无需预先转 4326。")
        self._lbl(basic, 4, hint, wrap=580)

        adv = ttk.LabelFrame(page, text="生成参数（已选推荐值；右侧提示随 selections 显示当前项说明）",
                             padding=8)
        adv.pack(fill="x", pady=(6, 0))
        self._row(adv, 0, "terr_format", "输出格式",
                  values=[label for label, _v in TERRAIN_FORMATS], combo_width=24,
                  hint=TERRAIN_DETAILS["terr_format"]["quantized-mesh"])
        self._row(adv, 1, "terr_grid", "瓦片网格",
                  values=[label for label, _v in TERRAIN_GRIDS], combo_width=24,
                  hint=TERRAIN_DETAILS["terr_grid"]["65"] + "（heightmap 固定 65）")
        self._row(adv, 2, "terr_method", "采样算法",
                  values=[label for label, _v in TERRAIN_METHODS], combo_width=24,
                  hint=TERRAIN_DETAILS["terr_method"]["bilinear"])
        self._row(adv, 3, "terr_storage", "存储方式",
                  values=[label for label, _v in TERRAIN_STORAGES], combo_width=24,
                  hint=TERRAIN_DETAILS["terr_storage"]["dir"])
        self._row(adv, 4, "terr_maxzoom", "最大层级",
                  hint="auto=按 DEM 分辨率自适应；也可填 1-22")
        self._row(adv, 5, "terr_nodata", "NoData 填充",
                  values=[label for label, _v in TERRAIN_NODATA], combo_width=24,
                  hint=TERRAIN_DETAILS["terr_nodata"]["smooth"])
        self._row(adv, 6, "terr_fill_value", "填充值(m)",
                  hint="仅「固定值填充」时生效")
        self._row(adv, 7, "terr_threads", "线程数",
                  hint="默认 4；多线程加速切片")
        self._row(adv, 8, "terr_cesium_dir", "Cesium 目录",
                  browse=self._pick_cesium_dir, btn_text="浏览…")
        self.chk_terr_crop = ttk.Checkbutton(
            adv, variable=self.var_terr_crop,
            text="裁剪到有效数据范围（去掉四周 NoData，推荐）")
        self.chk_terr_crop.grid(row=9, column=0, columnspan=3, sticky="w", padx=4, pady=(6, 0))
        ttk.Label(adv, foreground="#888", wraplength=560, justify="left",
                  text="不裁剪时四周 NoData 会被填充面拉出去，瓦片范围比实际数据大。").grid(
            row=10, column=0, columnspan=3, sticky="w", padx=(28, 4))
        self.chk_terr_fillbase = ttk.Checkbutton(
            adv, variable=self.var_terr_fillbase,
            text="全球根级填充 z0-z3（推荐：Cesium 全球视图不坠入虚空）")
        self.chk_terr_fillbase.grid(row=11, column=0, columnspan=3, sticky="w", padx=4)
        ttk.Label(adv, foreground="#888", wraplength=560, justify="left",
                  text="Cesium 对元数据未覆盖的区域不渲染椭球回退；局部 DEM 不铺满根级时，开启地形后"
                       "未覆盖半球会整体变成黑洞。勾选后 z0-z3 全域生成（约 +170 片小瓦片，几 MB）。"
                       "关掉可复现旧版行为。在 z4+ 仍只切数据范围。").grid(
            row=12, column=0, columnspan=3, sticky="w", padx=(28, 4))
        self.chk_terr_gzip = ttk.Checkbutton(
            adv, variable=self.var_terr_gzip,
            text="GZIP 压缩瓦片（体积约减半；服务器需配 Content-Encoding: gzip）")
        self.chk_terr_gzip.grid(row=13, column=0, columnspan=3, sticky="w", padx=4)
        ttk.Label(adv, foreground="#888", wraplength=560, justify="left",
                  text="生产建议勾选并在 nginx 加 gzip_static on；用 python -m http.server 快速预览时请关闭，"
                       "否则 Cesium 解不开瓦片。").grid(
            row=14, column=0, columnspan=3, sticky="w", padx=(28, 4))
        self.chk_terr_testpage = ttk.Checkbutton(
            adv, variable=self.var_terr_testpage,
            text="生成 Cesium 离线测试页 terrain.html（推荐）")
        self.chk_terr_testpage.grid(row=15, column=0, columnspan=3, sticky="w", padx=4)
        ttk.Label(adv, foreground="#888", wraplength=560, justify="left",
                  text="Cesium 目录留空 = 输出目录下 ./Cesium/；把 Cesium 构建放进去后双击 terrain.html "
                       "即可离线预览（不联网拉影像）。改这个目录用上一行「Cesium 目录」。").grid(
            row=16, column=0, columnspan=3, sticky="w", padx=(28, 4))
        adv.columnconfigure(1, weight=1)

    def _on_terr_format(self):
        """heightmap 固定 65×65：选中时锁死瓦片网格，防止无效组合。"""
        if self.var_mode.get() != "terrain" and not self.widgets.get("terr_format"):
            return
        hm = TERRAIN_FORMAT_NAME.get(self.vars["terr_format"].get()) == "heightmap"
        if (not self._restoring_config and hm
                and TERRAIN_GRID_NAME.get(self.vars["terr_grid"].get()) != "65"):
            self.vars["terr_grid"].set(TERRAIN_GRIDS[0][0])
            self.status_var.set("heightmap 固定 65×65 网格，已自动改回")
        for w in self.widgets.get("terr_grid", []):
            try:
                w.configure(state="disabled" if hm else "readonly")
            except tk.TclError:
                pass
        self._sync_terr_hints()

    def _sync_terr_hints(self):
        """地形页签：下拉右侧提示随当前选择实时切换为该项的详细说明。"""
        specs = (("terr_format", TERRAIN_FORMAT_NAME),
                 ("terr_grid", TERRAIN_GRID_NAME),
                 ("terr_method", TERRAIN_METHOD_NAME),
                 ("terr_storage", TERRAIN_STORAGE_NAME),
                 ("terr_nodata", TERRAIN_NODATA_NAME))
        for key, mapping in specs:
            val = mapping.get(self.vars[key].get(), "")
            text = TERRAIN_DETAILS.get(key, {}).get(val)
            if not text:
                continue
            for hl in self._hints.get(key, []):
                if key == "terr_grid":
                    extra = "（heightmap 固定 65）" \
                        if TERRAIN_FORMAT_NAME.get(self.vars["terr_format"].get()) == "heightmap" \
                        else ""
                    hl.configure(text=text + extra)
                else:
                    hl.configure(text=text)

    def _build_scrollable_page(self, page, builder):
        page.columnconfigure(0, weight=1)
        page.rowconfigure(0, weight=1)
        canvas = tk.Canvas(page, highlightthickness=0, borderwidth=0, width=650, height=1,
                           yscrollincrement=1, background=ttk.Style(self.root).lookup("TFrame", "background"))
        canvas.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        body = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, window=body, anchor="nw")
        self._form_views[page] = canvas
        self._form_views[canvas] = canvas

        # The embedded frame needs its natural height even when it is taller
        # than the viewport. Coalesce child geometry changes after Tk lays out.
        scheduled = None

        def update_layout():
            nonlocal scheduled
            scheduled = None
            layout()

        def schedule_layout(_event=None):
            nonlocal scheduled
            if scheduled is None and canvas.winfo_ismapped():
                scheduled = self.root.after_idle(update_layout)

        def cancel_layout(_event):
            nonlocal scheduled
            if scheduled is not None:
                self.root.after_cancel(scheduled)
                scheduled = None

        # Leave height automatic when content overflows: a requested-size
        # change (e.g. adding rows) then produces a body Configure notification.
        def layout(_event=None):
            view_height, width = canvas.winfo_height(), canvas.winfo_width()
            height = body.winfo_reqheight()
            overflow = height > view_height
            canvas.itemconfigure(window, width=width, height=0 if overflow else view_height)
            canvas.configure(scrollregion=(0, 0, width, max(height, view_height)))
            if overflow and not bar.winfo_manager():
                bar.grid(row=0, column=1, sticky="ns")
            elif not overflow and bar.winfo_manager():
                bar.grid_remove()
                canvas.yview_moveto(0)

        canvas.configure(yscrollcommand=bar.set)
        canvas.bind("<Configure>", schedule_layout)
        body.bind("<Configure>", schedule_layout)
        canvas.bind("<Map>", schedule_layout)
        canvas.bind("<Destroy>", cancel_layout)
        builder(body)

        def register(widget):
            widget.bindtags((self._form_wheel_tag, *widget.bindtags()))
            for child in widget.winfo_children():
                register(child)

        register(page)
        # A fixed-height canvas window does not emit Configure when only its
        # requested height changes; explicitly refresh after expanding controls.
        self._form_layouts[page] = schedule_layout
        schedule_layout()

    def _refresh_form_layout(self):
        page = self.notebook.select()
        if page:
            schedule = self._form_layouts.get(self.notebook.nametowidget(page))
            if schedule:
                schedule()

    def _on_form_wheel(self, event):
        widget = event.widget
        while widget is not None and widget not in self._form_views:
            widget = getattr(widget, "master", None)
        if widget is None:
            return
        canvas = self._form_views[widget]
        # Explicit pixel increments keep one notch independent of the window height.
        number = getattr(event, "num", None)
        delta = 120 if number == 4 else -120 if number == 5 else event.delta
        pixels = round(-delta * 48 / 120)
        if pixels and canvas.yview() != (0.0, 1.0):
            canvas.yview_scroll(pixels, "units")
        # Consume before the Treeview/Combobox class bindings, including when
        # the page fits: hovering never scrolls an inner table or edits a value.
        return "break"


    def _on_building_style(self):
        if BUILDING_STYLE_NAME.get(self.vars["building_style"].get()) in ("futuristic", "dark"):
            self.vars["engine"].set(ENGINES[2][0])
            self.status_var.set("建筑贴图使用纯 Python 引擎")
        self._sync_engine_state()

    def _sync_format(self):
        """切到 tool 引擎时，glb 退回 b3dm（转换器写不了 glb；auto+glb 会解析成 native）。"""
        engine = ENGINE_NAME.get(self.vars["engine"].get(), "auto")
        if engine == "tool":
            self.vars["building_style"].set(BUILDING_STYLES[0][0])
        if engine == "tool" and FORMAT_NAME.get(self.vars["out_format"].get()) == "glb":
            self.vars["out_format"].set(FORMATS[0][0])
            self.status_var.set("Windows 转换器只能写 b3dm，已从 glb 改回")
        self._sync_engine_state()

    def _on_format(self):
        """选 glb 且当前是 tool 引擎时，自动切到纯 Python；auto 可保持不变。"""
        if FORMAT_NAME.get(self.vars["out_format"].get()) != "glb":
            return
        if ENGINE_NAME.get(self.vars["engine"].get(), "auto") == "tool":
            self.vars["engine"].set(ENGINES[2][0])
            self.status_var.set("已切到「纯 Python」引擎：glb（3D Tiles 1.1）只有它能写")
        self._sync_engine_state()

    def _sync_engine_state(self):
        """native 引擎下与外部工具有关的参数不生效：锁住，避免误以为生效。"""
        if not self.done:
            return  # 运行中全表单已锁定，解锁时再恢复
        engine = ENGINE_NAME.get(self.vars["engine"].get(), "auto")
        native = engine == "native"
        for key in ("tool_args", "margin"):
            for w in self.widgets.get(key, []):
                w.configure(state="disabled" if native else "normal")
        self.chk_draco.configure(state="disabled" if native else "normal")
        self.chk_convert.configure(state="disabled" if native else "normal")
        if native and self.var_no_convert.get() and not self._restoring_config:
            self.var_no_convert.set(False)
            self.status_var.set("纯 Python 引擎一步出瓦片，已取消「只预处理」")
        for ts in self.widgets.get("tile_size", []):
            # auto 在无转换器时也会落到 native，所以只有明确 tool 才锁瓦片边长
            ts.configure(state="disabled" if engine == "tool" else "normal")

    def _set_form_locked(self, locked):
        """运行中锁定整个表单（含页签切换），防止改出与运行任务不一致的显示。"""
        for key, ws in self.widgets.items():
            if locked:
                state = "disabled"
            else:
                state = "readonly" if key in self._readonly else "normal"
            for w in ws:
                try:
                    w.configure(state=state)
                except tk.TclError:
                    pass
        for bs in self._btns.values():
            for b in bs:
                b.configure(state="disabled" if locked else "normal")
        for w in (self.chk_draco, self.chk_convert, self.chk_geofix,
                  self.chk_terr_crop, self.chk_terr_gzip, self.chk_terr_testpage,
                  self.chk_terr_fillbase):
            w.configure(state="disabled" if locked else "normal")
        for rb in self._epsg_radios:
            rb.configure(state="disabled" if locked else "normal")
        self._osm_tree_mode.configure(state="disabled" if locked else "readonly")
        self._osm_tree_season.configure(state="disabled" if locked else "readonly")
        self._osm_tree_color.configure(state="disabled" if locked else "readonly")
        self._form_locked = locked
        self._sync_city_controls()
        self.save_config_btn.configure(state="disabled" if locked else "normal")
        self.load_config_btn.configure(state="disabled" if locked else "normal")
        self._sync_plant_controls()
        try:
            self.notebook.state(["disabled"] if locked else ["!disabled"])
        except tk.TclError:
            pass
        if not locked:
            self._sync_engine_state()
            self._on_terr_format()
            self._sync_calc_btns()

    @staticmethod
    def _pack_wrapping_hint(label, **pack_options):
        # Wrapping may change the requested height, but must not resize the
        # field horizontally and feed back into its next wrap width.
        label.configure(width=1)
        label.pack(fill="x", **pack_options)

        wrap_width = None

        def wrap(event):
            nonlocal wrap_width
            width = max(1, event.width)
            if wrap_width != width:
                label.configure(wraplength=width)
                wrap_width = width

        label.bind("<Configure>", wrap)

    def _row(self, parent, r, key, label, browse=None, hint=None, btn_text="浏览…",
             values=None, editable=False, combo_width=26, btn_key=None):
        pad = dict(padx=4, pady=5)
        lab = ttk.Label(parent, text=label, width=12, anchor="e")
        lab.grid(row=r, column=0, sticky="e", **pad)
        field = ttk.Frame(parent)
        field.grid(row=r, column=1, columnspan=1 if browse else 2, sticky="ew", **pad)
        if values is not None:
            ent = ttk.Combobox(field, textvariable=self.vars[key], values=values,
                               width=combo_width,
                               state="normal" if editable else "readonly")
            if not editable:
                self._readonly.add(key)
        else:
            ent = ttk.Entry(field, textvariable=self.vars[key])
        ent.pack(fill="x", expand=True)
        self.widgets.setdefault(key, []).append(ent)
        if browse:
            btn = ttk.Button(parent, text=btn_text, width=8, command=browse)
            btn.grid(row=r, column=2, **pad)
            # 默认按钮与字段同名；「自动计算」这类要在不同页签独立启停的按钮用 btn_key 分开注册
            self._btns.setdefault(btn_key or key, []).append(btn)
        if hint:
            hl = ttk.Label(field, text=hint, foreground="#66758a", wraplength=450,
                           justify="left")
            self._pack_wrapping_hint(hl, pady=(3, 0))
            self._hints.setdefault(key, []).append(hl)
        parent.columnconfigure(1, weight=1)

    def _lbl(self, parent, r, var, colspan=3, wrap=0):
        lab = ttk.Label(parent, textvariable=var, foreground="#888")
        if wrap:
            lab.configure(wraplength=wrap, justify="left")
        lab.grid(row=r, column=0, columnspan=colspan, sticky="w", padx=4)

    # ---------- 模式切换 ----------

    HINTS = {
        "shp": "偏移=EGM2008 高程异常（1985 高程基准 DEM 必填，椭球高 DEM 留空）；"
               "选了 DEM 才能点「自动计算」（按 SHP 中心位置查询），没配 DEM 偏移不参与计算",
        "osgb": "OSGB 的 z 多为 1985 正常高：偏移填 EGM2008 高程异常"
                "（「自动计算」按 metadata.xml 原点查询），已是椭球高的成果留空",
    }
    TOOL_ARGS_HINT = {
        "shp": "--height 由高度字段自动同步，无需在此填写",
        "osgb": "OSGB 不用 --height，一般保持 --enable-simplify 即可",
    }

    def _on_tab(self, _e=None):
        try:
            mode = self._tab_modes[self.notebook.select()]
        except (tk.TclError, KeyError):
            return
        self._refresh_form_layout()
        if self._restoring_config or mode == self.var_mode.get():
            return
        self.var_mode.set(mode)
        self._apply_mode()

    def _apply_mode(self):
        mode = self.var_mode.get()
        if mode in ("shp", "osgb"):
            cur = self.vars["tool_args"].get().strip()
            if (not self._restoring_config
                    and (not cur or cur == TOOL_ARGS["osgb" if mode == "shp" else "shp"])):
                self.vars["tool_args"].set(TOOL_ARGS[mode])
            for hl in self._hints.get("tool_args", []):
                hl.configure(text=self.TOOL_ARGS_HINT[mode])
            self.hint_var.set(self.HINTS[mode])
            if mode == "osgb" and not self._restoring_config:
                # OSGB 只有转换器一条路：残留的 native 选择会让启动直接报错
                if ENGINE_NAME.get(self.vars["engine"].get(), "auto") == "native":
                    self.vars["engine"].set(ENGINES[0][0])
                    self.status_var.set("OSGB 不能用纯 Python 引擎，已切回「自动」")
                p = self.vars["osgb"].get().strip()
                if p and os.path.isdir(p) and not self.meta_var.get():
                    self._show_meta(p)
        elif mode == "gcj":
            self._gcj_auto_out()
        self._sync_engine_state()

    def _gcj_auto_out(self):
        """输入/目标坐标系变化时自动补输出名；用户改过的自定义输出不覆盖。"""
        if self._restoring_config:
            return
        src = self.vars["tif_in"].get().strip()
        if not src:
            return
        base, ext = os.path.splitext(src)
        suffix = "_wgs84" if self.var_epsg.get() == "4326" else "_3857"
        auto = f"{base}{suffix}{ext or '.tif'}"
        cur = self.vars["tif_out"].get().strip()
        if not cur or cur == self._gcj_auto:
            self.vars["tif_out"].set(auto)
            self._gcj_auto = auto

    def _pick_tif_in(self):
        p = filedialog.askopenfilename(
            parent=self.root, title="选择 GCJ-02 影像 GeoTIFF",
            filetypes=[("GeoTIFF", "*.tif *.tiff"), ("所有文件", "*.*")])
        if p:
            self.vars["tif_in"].set(p)
            self._gcj_auto_out()

    def _pick_tif_out(self):
        p = filedialog.asksaveasfilename(
            parent=self.root, title="输出 GeoTIFF 另存为", defaultextension=".tif",
            filetypes=[("GeoTIFF", "*.tif")])
        if p:
            self.vars["tif_out"].set(p)

    def _show_meta(self, path):
        """读 metadata.xml，把解出的原点显示出来（不弹框，失败只写一行提示）。"""
        try:
            if BASE not in sys.path:
                sys.path.insert(0, BASE)
            import build_3dtiles as core

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                meta = core.read_osgb_metadata(path)
        except SystemExit as exc:
            self.meta_var.set(f"原点：{exc}")
            return
        except Exception as exc:
            self.meta_var.set(f"原点：读不了 metadata.xml（{type(exc).__name__}: {exc}）")
            return
        kind = meta.get("kind")
        if kind == "projected":
            self.meta_var.set(f"原点：{meta['srs']} → lon={meta['lon0']:.6f} "
                              f"lat={meta['lat0']:.6f} h={meta['h0']:.2f}（投影坐标系，逐瓦片纠偏）")
        elif kind:
            self.meta_var.set(f"原点：{meta['srs']}（{kind}，无需纠偏）")
        else:
            self.meta_var.set(f"原点：{meta.get('srs') or '未识别'}")

    # ---------- 文件选择 ----------

    def _refresh_fields(self, path=None):
        """读 DBF 字段名，把「高度字段」变下拉框；猜不到时保留原值不动。"""
        shp_key = "osm_shp" if self.var_mode.get() == "osm_city_scene" else "shp"
        height_key = "osm_height_field" if shp_key == "osm_shp" else "height_field"
        combos = self.widgets.get(height_key, [])
        path = (path or self.vars[shp_key].get()).strip()
        if not path or not os.path.isfile(path):
            for combo in combos:
                combo.configure(values=[])
            return
        try:
            fields = read_fields(path)
        except Exception as exc:  # 文件被占用 / 不是 shapefile 等，不弹框
            self.status_var.set(f"读字段失败：{exc}")
            return
        for combo in combos:
            combo.configure(values=fields)
        cur = self.vars[height_key].get().strip()
        if cur in fields:
            return
        guess = guess_height_field(fields)
        if guess:
            self.vars[height_key].set(guess)
            self.status_var.set(f"高度字段自动识别为 {guess}（共 {len(fields)} 个字段）")
        elif fields:
            self.vars[height_key].set(fields[0])
            self.status_var.set("猜不出高度字段，已列出全部字段，请自己选")

    def _city_initial_dir(self):
        candidates = (self._city_source_dir, os.path.join(BASE, "shp_to_use"), _CITY_DATA_DIR,
                      os.path.join(BASE, "input", "shp_to_use"), os.path.join(BASE, "input"), BASE)
        return next(path for path in candidates if path and os.path.isdir(path))

    def _pick_city_files(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="选择一个或多个 SHP 图层",
                                           initialdir=self._city_initial_dir(),
                                           filetypes=[("Shapefile", "*.shp")])
        if paths:
            self._city_source_dir = os.path.dirname(paths[0])
            self._add_city_paths(paths, enable_unambiguous=True)

    def _pick_city_folder(self):
        folder = filedialog.askdirectory(parent=self.root, title="选择存放 SHP 的目录（例如 shp_to_use）",
                                         initialdir=self._city_initial_dir(), mustexist=True)
        if not folder:
            return
        try:
            with os.scandir(folder) as entries:
                paths = sorted((entry.path for entry in entries if entry.is_file()
                                and entry.name.lower().endswith(".shp")), key=str.casefold)
        except OSError as exc:
            messagebox.showerror("扫描目录失败", str(exc), parent=self.root)
            return
        self._city_source_dir = folder
        self._add_city_paths(paths)

    def _pick_city_out(self):
        initial = self.vars["shp_city_out"].get().strip()
        if not os.path.isdir(initial):
            project_output = os.path.join(BASE, "output")
            initial = project_output if os.path.isdir(project_output) else BASE
        path = filedialog.askdirectory(parent=self.root, title="选择 SHP 城市场景输出目录", initialdir=initial)
        if path:
            self.vars["shp_city_out"].set(path)

    def _insert_city_layer(self, path, role, enabled):
        iid = self._city_layer_tree.insert("", "end")
        self._city_layers[iid] = {"path": path, "role": role, "enabled": enabled}
        self._render_city_layer(iid)
        return iid

    def _add_city_paths(self, paths, enable_unambiguous=False):
        seen = {os.path.normcase(os.path.realpath(row["path"])) for row in self._city_layers.values()}
        role_counts = Counter(row["role"] for row in self._city_layers.values())
        new = []
        for path in paths:
            path = os.path.abspath(path)
            key = os.path.normcase(os.path.realpath(path))
            if not path.lower().endswith(".shp") or key in seen:
                continue
            seen.add(key)
            role = guess_shp_city_role(path)
            role_counts[role] += 1
            new.append((path, role))
        for path, role in new:
            self._insert_city_layer(path, role, bool(enable_unambiguous and role and role_counts[role] == 1))
        self._sync_city_controls()
        if enable_unambiguous:
            self._refresh_city_fields(guess=True)
        self.status_var.set(f"已添加 {len(new)} 个 SHP 图层" if new else "目录或所选文件中没有新的 SHP")

    def _render_city_layer(self, iid):
        row = self._city_layers[iid]
        self._city_layer_tree.item(iid, values=("是" if row["enabled"] else "否",
                                              SHP_CITY_ROLES.get(row["role"], _CITY_UNASSIGNED),
                                              os.path.basename(row["path"])))

    def _sync_city_controls(self, _event=None):
        locked = getattr(self, "_form_locked", False)
        self._city_layer_tree.state(["disabled"] if locked else ["!disabled"])
        selected = [self._city_layers[iid] for iid in self._city_layer_tree.selection() if iid in self._city_layers]
        height = max(3, len(self._city_layers))
        if int(self._city_layer_tree.cget("height")) != height:
            self._city_layer_tree.configure(height=height)
            self._refresh_form_layout()
        self._city_selection_path.set(selected[0]["path"] if len(selected) == 1 else
                                      f"已选中 {len(selected)} 项" if selected else "选中图层后显示完整路径（可复制）")
        roles = {row["role"] for row in selected}
        role = next(iter(roles)) if len(roles) == 1 else ""
        self._city_role_var.set(SHP_CITY_ROLES.get(role, _CITY_UNASSIGNED))
        self._city_role_combo.configure(state="readonly" if selected and not locked else "disabled")
        for key, allowed in (("city_enable", bool(selected) and all(row["role"] for row in selected)),
                             ("city_disable", any(row["enabled"] for row in selected)),
                             ("city_remove", bool(selected))):
            self._btns[key][0].configure(state="normal" if allowed and not locked else "disabled")
        rows = self._city_layers.values()
        enabled = sum(row["enabled"] for row in rows)
        self._city_layers_info.set(f"已启用 {enabled} / {len(rows)} 个图层")

    def _set_city_role(self, _event=None):
        if getattr(self, "_form_locked", False):
            return
        role = _CITY_ROLE_BY_LABEL.get(self._city_role_var.get(), "")
        for iid in self._city_layer_tree.selection():
            row = self._city_layers[iid]
            row["role"] = role
            if not role:
                row["enabled"] = False
            self._render_city_layer(iid)
        self._sync_city_controls()
        self._refresh_city_fields(guess=True)

    def _enable_city_selection(self, enabled):
        if getattr(self, "_form_locked", False):
            return
        for iid in self._city_layer_tree.selection():
            row = self._city_layers[iid]
            row["enabled"] = enabled and bool(row["role"])
            self._render_city_layer(iid)
        self._sync_city_controls()
        self._refresh_city_fields(guess=enabled)

    def _city_double_click(self, event):
        if getattr(self, "_form_locked", False) or self._city_layer_tree.identify_column(event.x) != "#1":
            return
        iid = self._city_layer_tree.identify_row(event.y)
        if iid in self._city_layers:
            self._city_layer_tree.selection_set(iid)
            self._enable_city_selection(not self._city_layers[iid]["enabled"])
        return "break"

    def _remove_city_selection(self):
        if getattr(self, "_form_locked", False):
            return
        for iid in self._city_layer_tree.selection():
            row = self._city_layers.pop(iid)
            self._city_field_cache.pop(row["path"], None)
            self._city_layer_tree.delete(iid)
        self._sync_city_controls()
        self._refresh_city_fields()

    def _refresh_city_fields(self, guess=False):
        common = None
        for row in self._city_layers.values():
            if row["role"] != "building" or not row["enabled"]:
                continue
            path = row["path"]
            if path not in self._city_field_cache:
                try:
                    self._city_field_cache[path] = read_fields(path)
                except Exception:
                    # A missing/unreadable DBF must not prevent editing the task.
                    continue
            fields = self._city_field_cache[path]
            lower_fields = {field.casefold() for field in fields}
            common = fields if common is None else [field for field in common if field.casefold() in lower_fields]
        combo = self.widgets["shp_city_height_field"][0]
        combo.configure(values=common or [])
        var = self.vars["shp_city_height_field"]
        if guess and common and var.get() in ("", "Height"):
            if var.get().casefold() not in {field.casefold() for field in common}:
                guessed = guess_height_field(common)
                if guessed:
                    var.set(guessed)

    def _pick_shp(self):
        init = os.path.join(BASE, "input")
        p = filedialog.askopenfilename(
            parent=self.root, title="选择建筑轮廓 SHP",
            initialdir=init if os.path.isdir(init) else BASE,
            filetypes=[("Shapefile", "*.shp"), ("所有文件", "*.*")])
        if not p:
            return
        self.vars["shp"].set(p)
        self._refresh_fields(p)
        stem = os.path.splitext(os.path.basename(p))[0]
        auto = os.path.join(BASE, "output", stem)
        cur = self.vars["out"].get().strip()
        if not cur or cur == self._auto_out:
            self.vars["out"].set(auto)
            self._auto_out = auto

    def _pick_osm_pbf(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择 OSM PBF 数据",
            filetypes=[("OSM PBF", "*.pbf"), ("所有文件", "*.*")])
        if not path:
            return
        self.vars["osm_pbf"].set(path)
        stem = os.path.basename(path)
        if stem.lower().endswith(".osm.pbf"):
            stem = stem[:-8]
        else:
            stem = os.path.splitext(stem)[0]
        auto = os.path.join(BASE, "output", stem + "_city")
        current = self.vars["out"].get().strip()
        if not current or current == self._auto_out:
            self.vars["out"].set(auto)
            self._auto_out = auto

    def _pick_osm_shp(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择可选建筑 SHP",
            filetypes=[("Shapefile", "*.shp"), ("所有文件", "*.*")])
        if path:
            self.vars["osm_shp"].set(path)
            self._refresh_fields(path)

    def _pick_osm_clip(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择可选裁剪 GeoJSON",
            filetypes=[("GeoJSON", "*.geojson *.json"), ("所有文件", "*.*")])
        if path:
            self.vars["osm_clip"].set(path)

    def _pick_osgb(self):
        init = os.path.join(BASE, "input")
        p = filedialog.askdirectory(
            parent=self.root, title="选择 OSGB 成果目录（含 Data 与 metadata.xml）",
            initialdir=init if os.path.isdir(init) else BASE)
        if not p:
            return
        self.vars["osgb"].set(p)
        stem = os.path.basename(os.path.normpath(p))
        auto = os.path.join(BASE, "output", stem)
        cur = self.vars["out"].get().strip()
        if not cur or cur == self._auto_out:
            self.vars["out"].set(auto)
            self._auto_out = auto
        self._show_meta(p)

    def _pick_out(self):
        init = os.path.join(BASE, "output")
        p = filedialog.askdirectory(
            parent=self.root, title="选择 3D Tiles 输出目录",
            initialdir=init if os.path.isdir(init) else BASE)
        if p:
            self.vars["out"].set(p)

    def _pick_dem(self):
        p = filedialog.askopenfilename(
            parent=self.root, title="选择 DEM GeoTIFF",
            filetypes=[("GeoTIFF", "*.tif *.tiff"), ("所有文件", "*.*")])
        if p:
            self.vars["dem"].set(p)

    def _pick_terrain_dem(self):
        init = os.path.join(BASE, "input")
        p = filedialog.askopenfilename(
            parent=self.root, title="选择 DEM GeoTIFF",
            initialdir=init if os.path.isdir(init) else BASE,
            filetypes=[("GeoTIFF", "*.tif *.tiff"), ("所有文件", "*.*")])
        if not p:
            return
        self.vars["terrain_dem"].set(p)
        stem = os.path.splitext(os.path.basename(p))[0]
        auto = os.path.join(BASE, "output", stem + "_terrain")
        cur = self.vars["out"].get().strip()
        if not cur or cur == self._auto_out:
            self.vars["out"].set(auto)
            self._auto_out = auto

    def _pick_cesium_dir(self):
        p = filedialog.askdirectory(
            parent=self.root, title="选择本地 Cesium 构建目录（含 Cesium.js 的 Build/Cesium）",
            initialdir=BASE)
        if p:
            self.vars["terr_cesium_dir"].set(p)

    def _pick_bat(self):
        p = filedialog.askopenfilename(
            parent=self.root, title="选择 convert-shp.bat 或 _3dtile.exe",
            initialdir=os.path.join(BASE, "bin") if os.path.isdir(os.path.join(BASE, "bin")) else BASE,
            filetypes=[("转换入口", "*.bat *.exe"), ("所有文件", "*.*")])
        if p:
            self.vars["bat"].set(p)

    def _calc_geoid(self):
        mode = self.var_mode.get()
        if mode == "terrain":
            btn_key, flag = "geoid_terr", "--tif"
            src = self.vars["terrain_dem"].get().strip()
        elif mode == "osgb":
            btn_key, flag = "geoid_osgb", "--osgb"
            src = self.vars["osgb"].get().strip()
        else:
            btn_key, flag = "geoid_shp", "--shp"
            src = self.vars["shp"].get().strip()
        if not src or not os.path.exists(src):
            messagebox.showinfo("自动计算", "请先选择输入数据，再点「自动计算」", parent=self.root)
            return
        if not os.path.exists(GEOID_TOOL):
            messagebox.showerror("自动计算", f"找不到 {GEOID_TOOL}", parent=self.root)
            return
        self.status_var.set("正在查 EGM2008 高程异常…")
        for btn in self._btns.get(btn_key, []):
            btn.configure(state="disabled")
        # 查询可能要几十秒，放进工作线程，结果经日志队列回 Tk 主线程，不阻塞窗口
        threading.Thread(target=self._geoid_worker, args=(btn_key, flag, src, mode), daemon=True).start()

    def _sync_calc_btns(self, *_a):
        """「自动计算」按钮启停：偏移只在用到 DEM 的链路上才参与计算。

        SHP 页签没选 DEM、地形页签没选 DEM 时按钮禁用（这时偏移是死参数，查了也白查）；
        OSGB 页签的偏移用于模型原点纠偏，不经过 DEM，始终可用。
        """
        if not self.done:  # 运行中表单整体已锁，别抢状态
            return
        for btn in self._btns.get("geoid_shp", []):
            btn.configure(state="normal" if self.vars["dem"].get().strip() else "disabled")
        for btn in self._btns.get("geoid_terr", []):
            btn.configure(state="normal" if self.vars["terrain_dem"].get().strip() else "disabled")

    def _geoid_worker(self, btn_key, flag, src, mode):
        try:
            r = subprocess.run([PYTHON, "-u", GEOID_TOOL, flag, src],
                               capture_output=True, timeout=120, cwd=BASE,
                               env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                               creationflags=CREATE_NO_WINDOW)
            out = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", errors="replace")
            value = None
            for line in out.splitlines():
                if line.startswith("OFFSET="):
                    value = line.split("=", 1)[1].strip()
            self.log_q.put(("geoid", value, out, (btn_key, mode)))
        except subprocess.TimeoutExpired:
            self.log_q.put(("geoid", None, "查询超时（120 秒）", (btn_key, mode)))
        except Exception as exc:
            self.log_q.put(("geoid", None, f"{type(exc).__name__}: {exc}", (btn_key, mode)))

    def _geoid_done(self, value, out, payload):
        btn_key, mode = payload
        # 查询期间用户可能清掉了 DEM：交回统一裁决，别盲目恢复可用
        self._sync_calc_btns()
        if value is not None:
            self.vars["terr_geoid" if mode == "terrain" else "geoid"].set(value)
            where = {"osgb": "模型原点", "shp": "SHP 中心", "terrain": "DEM 中心"}.get(mode, mode)
            self.status_var.set(f"已按{where}查 EGM2008：建议偏移 {value}")
        else:
            self.status_var.set("就绪")
            messagebox.showerror("自动计算", "查询失败，输出：\n" + out[-800:], parent=self.root)

    # ---------- 转换 ----------

    def _values(self):
        """tk 变量 -> task_spec.build_command 认得的字段字典。"""
        v = {k: var.get() for k, var in self.vars.items()}
        v["mode"] = self.var_mode.get()
        if v["mode"] == "shp_city_scene":
            v["out"] = v["shp_city_out"]
            v["shp_city_layers"] = [(row["role"], row["path"]) for row in self._city_layers.values()
                                     if row["enabled"]]
            v["shp_city_building_style"] = SHP_CITY_STYLE_NAME[v["shp_city_building_style"]]
            v["shp_city_grass_style"] = next(key for key, label in GRASS_STYLES.items()
                                           if label == v["shp_city_grass_style"])
            v["shp_city_out_format"] = FORMAT_NAME[v["shp_city_out_format"]]
        if v["mode"] == "osm_city_scene":
            v["osm_building_style"] = SHP_CITY_STYLE_NAME.get(self.vars["osm_building_style"].get(), "futuristic")
            v["osm_tree_mode"] = next((key for key, label in TREE_MODES.items()
                                       if label == self.vars["osm_tree_mode"].get()), "all")
            v["osm_tree_types"] = ",".join(
                tree_id for tree_id, var in self._osm_tree_vars.items() if var.get())
            v["osm_tree_season"] = next((key for key, label in TREE_SEASONS.items()
                                         if label == self.vars["osm_tree_season"].get()), "summer")
            v["osm_tree_color"] = next((key for key, label in TREE_COLOR_MODES.items()
                                         if label == self.vars["osm_tree_color"].get()), "season")
            v["osm_plant_style"] = self._plant_style()
            v["osm_plant_types"] = ",".join(k for k, var in self._osm_plant_vars.items() if var.get())
            v["osm_grass_style"] = next((key for key, label in GRASS_STYLES.items()
                                          if label == self.vars["osm_grass_style"].get()), "natural")
        v["draco"] = self.var_draco.get()
        v["no_convert"] = self.var_no_convert.get()
        v["no_geo_fix"] = self.var_no_geo_fix.get()
        v["engine"] = ENGINE_NAME.get(self.vars["engine"].get(), "auto")
        v["out_format"] = FORMAT_NAME.get(self.vars["out_format"].get(), "b3dm")
        v["building_style"] = BUILDING_STYLE_NAME.get(self.vars["building_style"].get(), "white")
        v["texture_rule"] = "2" if v.get("texture_rule", "").startswith("规则2") else "1"
        v["epsg"] = self.var_epsg.get()
        for key, mapping in (("terr_format", TERRAIN_FORMAT_NAME),
                             ("terr_grid", TERRAIN_GRID_NAME),
                             ("terr_method", TERRAIN_METHOD_NAME),
                             ("terr_storage", TERRAIN_STORAGE_NAME),
                             ("terr_nodata", TERRAIN_NODATA_NAME)):
            v[key] = mapping.get(self.vars[key].get(), self.vars[key].get().split("（")[0])
        v["terr_gzip"] = self.var_terr_gzip.get()
        v["terr_crop"] = self.var_terr_crop.get()
        v["terr_testpage"] = self.var_terr_testpage.get()
        # 根级填充勾选框：勾=z0-z3 全域（默认），不勾=0（仅数据范围，旧版行为）
        v["terr_fill_base"] = "3" if self.var_terr_fillbase.get() else "0"
        return v

    def _start(self):
        if self.proc and self.proc.poll() is None:
            messagebox.showwarning("正在转换", "已有转换任务在运行，请先取消或等它结束", parent=self.root)
            return
        v = self._values()
        script = {"gcj": GCJ_SCRIPT, "terrain": TERRAIN_SCRIPT,
                  "osm_city_scene": OSM_CITY_SCRIPT, "shp_city_scene": SHP_CITY_SCRIPT,
                  "pbf_clip": os.path.join(BASE, "osmium_tools.py")}.get(v["mode"], SCRIPT)
        if not os.path.exists(script):
            messagebox.showerror("缺少脚本", f"找不到 {script}", parent=self.root)
            return
        args, err = build_command(v)
        if err:
            messagebox.showerror("参数有误", err, parent=self.root)
            return

        self._clear_log()
        try:
            self._save_config()
        except (OSError, ValueError, TypeError) as exc:
            self._append_log(f"[保存配置失败] {exc}\n", "err")
        self._append_log(" ".join(f'"{a}"' if " " in a else a for a in args[2:]) + "\n\n")
        self._city_progress_label = ""
        self.cancelled = False
        self.done = False
        self.phase = "scan" if v["mode"] == "osgb" else "prep"
        self._t0 = time.time()
        self.status_var.set("OSMIUM 处理中…" if v["mode"] == "pbf_clip"
                            else "城市场景生成中…" if v["mode"] in ("osm_city_scene", "shp_city_scene")
                            else "地形生成中…" if v["mode"] == "terrain"
                            else "纠偏中…" if v["mode"] == "gcj" else "转换中…")
        if self.phase == "scan":
            self.phase_var.set("读 metadata.xml…")
        else:
            self.phase_var.set("OSMIUM 处理中…" if v["mode"] == "pbf_clip"
                              else "读取 OSM 数据…" if v["mode"] == "osm_city_scene"
                              else "读取 SHP 图层…" if v["mode"] == "shp_city_scene"
                              else "读取 DEM…" if v["mode"] == "terrain"
                              else "影像纠偏中…" if v["mode"] == "gcj" else "预处理中…")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")

        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        options = ({"scene_cache": os.path.join(BASE, ".temp")}
                   if v["mode"] in ("osm_city_scene", "shp_city_scene") else {})
        try:
            self.proc = process_tree.popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           cwd=BASE, env=env,
                                           creationflags=CREATE_NO_WINDOW, **options)
        except OSError as exc:
            # 启动失败必须回滚运行态，否则开始按钮永远 disabled、界面卡死
            self.done = True
            self.progress.stop()
            self.progress.configure(mode="determinate", value=0)
            self.start_btn.configure(state="normal")
            self.cancel_btn.configure(state="disabled")
            self.status_var.set("启动失败")
            self.phase_var.set("")
            self._append_log(f"\n[启动子进程失败] {exc}\n", "err")
            messagebox.showerror("启动失败", f"没能启动转换子进程：\n{exc}", parent=self.root)
            return
        self._task = dict(v)  # build_command 已把 auto 解析成实际引擎，快照与命令行一致
        self._set_form_locked(True)
        threading.Thread(target=self._drain, args=(self.proc,), daemon=True).start()

    def _drain(self, proc):
        # 脚本输出 UTF-8，转换器 exe 输出 GBK，按行先试 UTF-8 再退 GBK
        try:
            for raw in proc.stdout:
                line = raw.rstrip(b"\r\n")
                try:
                    text = line.decode("utf-8")
                except UnicodeDecodeError:
                    text = line.decode("gbk", errors="replace")
                self.log_q.put(text)
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            code = proc.wait()
            try:
                proc.release()
            except OSError as exc:
                self.log_q.put(f"[任务控制目录清理失败] {exc}")
            finally:
                self.log_q.put(("done", code))

    def _cancel(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.request_cancel()
            except OSError as exc:
                self._append_log(f"\n[取消请求失败] {exc}\n", "err")
                return False
            self.cancelled = True
            self.cancel_btn.configure(state="disabled")
            self.status_var.set("正在取消并清理…")
        return True

    def _poll_log(self):
        try:
            while True:
                item = self.log_q.get_nowait()
                if isinstance(item, tuple) and item[0] == "done":
                    closing = self._close_after_task
                    self._finished(item[1])
                    if closing:
                        return
                elif isinstance(item, tuple) and item[0] == "geoid":
                    self._geoid_done(item[1], item[2], item[3])
                else:
                    self._on_log_line(item)
        except queue.Empty:
            pass
        self.root.after(120, self._poll_log)

    def _on_log_line(self, text):
        # 阶段标记来自各转换脚本的固定输出行；转换器 exe 主阶段无输出
        layer_progress = re.match(r"图层 (\d+/\d+)：", text) if self._task.get("mode") == "shp_city_scene" else None
        if layer_progress:
            self.phase = "convert"
            self._city_progress_label = f"处理图层 {layer_progress[1]}…"
        elif text.startswith("已生成 ") and self._task.get("mode") == "shp_city_scene":
            self.phase = "wrap"
        elif text.startswith("运行:"):
            self.phase = "convert"
        elif text.startswith(("开始：", "瓦片划分：", "进度:")):
            self.phase = "convert"
        elif text.startswith("OSGB 原点") or text.startswith("OSGB SRS"):
            self.phase = "scan"
        elif text.startswith("纠偏：") or text.startswith("工具实际原点") \
                or text.startswith("根 transform"):
            self.phase = "patch"
        elif text.startswith("完成") or text.startswith("自检："):
            self.phase = "wrap"
        self._append_log(text + "\n")

    def _tick(self):
        if self.proc is not None and self.proc.poll() is None:
            elapsed = int(time.time() - self._t0)
            mm, ss = divmod(elapsed, 60)
            if self._task.get("mode") == "pbf_clip":
                base, suffix = "OSMIUM 处理中…", ""
            elif self._task.get("mode") == "gcj":
                base, suffix = "影像纠偏中…", ""
            elif self._task.get("mode") == "terrain":
                base = {"prep": "读取 DEM…", "convert": "地形切片中…",
                        "wrap": "自检…"}.get(self.phase, "地形切片中…")
                suffix = ""
                if self.phase == "convert":
                    n = count_terrain((self._task.get("out") or "").strip())
                    if n:
                        suffix = f" 已生成 {n} 个瓦片"
            elif self._task.get("mode") == "shp_city_scene":
                base = {"prep": "读取 SHP 图层…", "wrap": "写出场景…"}.get(
                    self.phase, self._city_progress_label or "生成场景瓦片…")
                suffix = ""
            else:
                base = {"scan": "读 metadata.xml…", "prep": "预处理中…", "convert": "转换中…",
                        "patch": "写回纠偏矩阵…", "wrap": "收尾…"}.get(self.phase, "转换中…")
                suffix = ""
                if self.phase == "convert":
                    n = count_b3dm((self._task.get("out") or "").strip())
                    if n:
                        suffix = f" 已生成 {n} 个瓦片"
            self.phase_var.set(f"{base}{suffix}  已用时 {mm:02d}:{ss:02d}")
        elif self.done and not self._t0:
            self.phase_var.set("")
        self.root.after(1000, self._tick)

    def _finished(self, code):
        self.done = True
        if self._close_after_task:
            self._close_after_task = False
            self._close_window()
            return
        if code == 0:
            self.cancelled = False  # 提交阶段不可打断；若已发布，显示为成功
        self.progress.stop()
        self.progress.configure(mode="determinate", value=100 if code == 0 and not self.cancelled else 0)
        elapsed = max(0, int(time.time() - self._t0)) if self._t0 else 0
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        duration = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        self.phase_var.set(f"总用时 {duration}")
        self._append_log(f"\n[任务用时] {duration}\n")
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self._set_form_locked(False)
        if self.cancelled:
            self.status_var.set("已取消")
            self._append_log("\n[已取消]\n", "err")
        elif code == 0:
            # 一律用启动时的任务快照，不读运行中可能被改过的当前变量
            out = (self._task.get("out") or "").strip()
            self.status_var.set("完成")
            if self._task.get("mode") == "pbf_clip":
                from osmium_tools import form_for
                operation = self._task.get("osmium_operation", "裁剪")
                result = ("输出：" + self._task.get("clip_pbf_out", "")
                          if form_for(operation)["output"] else "结果请查看运行日志")
                self._append_log(f"\n[完成] {operation}，{result}\n", "ok")
            elif self._task.get("mode") == "gcj":
                self._append_log(f"\n[完成] 输出：{self._task.get('tif_out')}\n", "ok")
            elif self._task.get("mode") == "terrain":
                self._append_log(f"\n[完成] layer.json：{os.path.join(out, 'layer.json')}\n", "ok")
            elif self._task.get("mode") == "shp_city_scene":
                self._append_log(f"\n[完成] LOD 入口：{os.path.join(out, 'lod', 'tileset.json')}\n"
                                 f"[LOD 预览] {os.path.join(out, 'lod', 'index.html')}\n"
                                 f"[完整场景] {os.path.join(out, 'tileset.json')}\n", "ok")
            elif self._task.get("no_convert"):
                self._append_log("\n[完成] 只做了预处理，未调用转换器\n", "ok")
            else:
                self._append_log(f"\n[完成] tileset.json：{os.path.join(out, 'tileset.json')}\n", "ok")
        else:
            self.status_var.set(f"失败（退出码 {code}），看日志最后几行")
            self._append_log(f"\n[失败] 退出码 {code}\n", "err")

    def _append_log(self, text, tag=None):
        follow = self.log_text.yview()[1] >= 0.999
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text, tag or self._line_tag(text))
        if follow:
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _line_tag(self, text):
        for w in ERR_WORDS:
            if w in text:
                return "err"
        return None

    # ---------- 其它 ----------

    def _open_output(self):
        if self.var_mode.get() == "pbf_clip":
            from osmium_tools import form_for
            key = "clip_pbf_out" if form_for(self.vars["osmium_operation"].get())["output"] else "clip_pbf_in"
            path = self.vars[key].get().strip().split("|")[0]
            out = os.path.dirname(os.path.abspath(path)) if path else ""
        elif self.var_mode.get() == "gcj":
            out = os.path.dirname(self.vars["tif_out"].get().strip())
        elif self.var_mode.get() == "shp_city_scene":
            out = self.vars["shp_city_out"].get().strip()
        else:
            out = self.vars["out"].get().strip()
        if out and os.path.isdir(out):
            os.startfile(out)
        else:
            messagebox.showinfo("输出目录", f"目录不存在：\n{out}", parent=self.root)

    def _web_up(self):
        import socket
        with socket.socket() as sock:
            sock.settimeout(0.3)
            return sock.connect_ex(("127.0.0.1", WEB_PORT)) == 0

    def _open_web(self):
        """拉起 web_gui（只在 127.0.0.1 监听）；浏览器由服务绑定成功后自己打开，
        已在运行则直接开浏览器复用，重复点击不会起第二个服务。"""
        import webbrowser
        url = f"http://127.0.0.1:{WEB_PORT}/"
        if self._web_up():
            webbrowser.open(url)
        else:
            if not os.path.exists(WEB_SCRIPT):
                messagebox.showerror("缺少脚本", f"找不到 {WEB_SCRIPT}", parent=self.root)
                return
            self.web_proc = subprocess.Popen(
                [PYTHON, "-u", WEB_SCRIPT, "--host", "127.0.0.1",
                 "--port", str(WEB_PORT), "--open-browser"],
                cwd=BASE, env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                creationflags=CREATE_NO_WINDOW)
            # 冷启动（杀毒扫描/便携包首次运行）可能超过几秒，等到 10 秒再提示
            for _ in range(40):
                if self._web_up():
                    break
                time.sleep(0.25)
            else:
                messagebox.showwarning("Web 界面", f"服务似乎没起来，看看 {BASE}\\web.log",
                                       parent=self.root)
        self.status_var.set("Web 界面：" + url)

    def _on_close(self):
        if self._close_after_task:
            return
        if self.proc and self.proc.poll() is None:
            if not messagebox.askokcancel(
                    "退出", "转换仍在运行。取消任务并在清理后退出？", parent=self.root):
                return
            self._close_after_task = self._cancel()
            return
        self._close_window()

    def _close_window(self):
        if self.web_proc and self.web_proc.poll() is None:
            self.web_proc.kill()
        try:
            self._save_config()
        except (OSError, ValueError, TypeError) as exc:
            messagebox.showerror("保存配置失败", str(exc), parent=self.root)
        self.root.destroy()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
