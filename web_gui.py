"""Web 界面：浏览器里操作 build_3dtiles.py，字段与 tkinter GUI 共用 task_spec.py。

Windows：GUI 里点「Web 界面」或双击 启动Web服务.bat。
容器：镜像的入口就是本脚本（--host 0.0.0.0 --port 8000）。
只用标准库，没有鉴权，所以默认只监听 127.0.0.1；要对外服务请自己放到反代后面。

用法: python web_gui.py [--host 127.0.0.1] [--port 8765]
"""

import argparse
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import task_spec
import process_tree
from task_spec import (BASE, GEOID_TOOL, SCRIPT, build_command, count_b3dm,
                       count_terrain, guess_height_field, read_fields)

# 与桌面 GUI 同因：服务可能被 pythonw/隐藏窗口拉起，任务子进程若新分配控制台窗口，
# 用户关窗或 Ctrl+C 会以 0xC000013A 中断整棵进程树。统一隐藏子进程窗口。
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

MAX_LOG = 800
STATE = {
    "running": False,
    "code": None,
    "cancelled": False,
    "phase": "idle",
    "started": 0.0,
    "out": "",
    "tiles": 0,
    "mode": "shp",
}
LOG = collections.deque(maxlen=MAX_LOG)
LOG_SEQ = [0]
LOCK = threading.Lock()
PROC = [None]

PHASE_TEXT = {"idle": "空闲", "scan": "读 metadata.xml", "prep": "预处理", "convert": "转换",
              "patch": "写回纠偏矩阵", "wrap": "收尾", "done": "结束", "failed": "失败",
              "cancelled": "已取消"}


def log_line(line):
    with LOCK:
        LOG_SEQ[0] += 1
        LOG.append({"i": LOG_SEQ[0], "text": line})
    # 阶段标记来自 build_3dtiles.py / dem_terrain.py 的固定输出行；转换器 exe 主阶段几乎没输出
    if line.startswith("运行:"):
        STATE["phase"] = "convert"
    elif line.startswith("开始：") or line.startswith("进度:"):
        STATE["phase"] = "convert"
    elif line.startswith("OSGB 原点") or line.startswith("OSGB SRS"):
        STATE["phase"] = "scan"
    elif line.startswith("纠偏：") or line.startswith("工具实际原点") or line.startswith("根 transform"):
        STATE["phase"] = "patch"
    elif line.startswith("完成") or line.startswith("自检："):
        STATE["phase"] = "wrap"


def _drain(proc):
    for raw in proc.stdout:
        line = raw.rstrip(b"\r\n")
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            text = line.decode("gbk", errors="replace")
        log_line(text)
    code = proc.wait()
    try:
        proc.release()
    except OSError as exc:
        log_line(f"[任务控制目录清理失败] {exc}")
    with LOCK:
        STATE["running"] = False
        STATE["code"] = code
        STATE["phase"] = ("done" if code == 0 else
                          "cancelled" if STATE["cancelled"] else "failed")
        if code == 0:
            STATE["cancelled"] = False


def start(fields):
    args, err = build_command(fields)
    if err:
        return None, err
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    # 启动与状态置位都在锁内完成：否则取消请求可能落在 Popen 与 PROC 赋值之间，
    # 杀不到进程；启动失败也必须回滚，不然 running 永远卡在 True
    with LOCK:
        if STATE["running"]:
            return None, "已有任务在运行，请先取消或等它结束"
        mode = task_spec.text(fields, "mode")
        options = ({"scene_cache": os.path.join(BASE, ".temp")}
                   if mode in ("osm_city_scene", "shp_city_scene") else {})
        try:
            proc = process_tree.popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      cwd=BASE, env=env,
                                      creationflags=CREATE_NO_WINDOW, **options)
        except OSError as exc:
            STATE.update(running=False, code=None, phase="failed")
            return None, f"启动子进程失败：{exc}"
        PROC[0] = proc
        STATE.update(running=True, code=None, cancelled=False,
                     phase="scan" if mode == "osgb" else "prep",
                     started=time.time(), mode=mode,
                     out=(args[args.index("--out") + 1] if mode == "pbf_clip"
                          else task_spec.text(fields, "tif_out" if mode == "gcj" else "out")),
                     tiles=0)
        LOG.clear()
        LOG_SEQ[0] = 0
    log_line("$ " + " ".join(a if " " not in a else f'"{a}"' for a in args))
    threading.Thread(target=_drain, args=(proc,), daemon=True).start()
    return True, None


def cancel():
    with LOCK:
        if not STATE["running"]:
            return "没有正在运行的任务"
        proc = PROC[0]
        if proc and proc.poll() is None:
            try:
                proc.request_cancel()
            except OSError as exc:
                return f"取消请求失败：{exc}"
        STATE["cancelled"] = True
    return None


def state(since):
    with LOCK:
        lines = [dict(e) for e in LOG if e["i"] > since]
        if STATE["running"] and STATE["phase"] == "convert" and STATE.get("mode") != "pbf_clip":
            STATE["tiles"] = (count_terrain(STATE["out"])
                               if STATE.get("mode") == "terrain"
                               else count_b3dm(STATE["out"]))
        info = {
            "running": STATE["running"],
            "code": STATE["code"],
            "phase": STATE["phase"],
            "phaseText": ("OSMIUM 处理中" if STATE["running"] and STATE.get("mode") == "pbf_clip"
                          else PHASE_TEXT.get(STATE["phase"], STATE["phase"])),
            "elapsed": int(time.time() - STATE["started"]) if STATE["running"] else 0,
            "out": STATE["out"],
            "tiles": STATE["tiles"],
            "seq": LOG_SEQ[0],
            "log": lines,
        }
    return info


def info():
    tool = task_spec.tool_ready()
    return {
        "python": sys.version.split()[0],
        "os": os.name,
        "base": BASE,
        "toolReady": tool,
        "toolPath": task_spec.default_bat() if tool else "",
        "hasTk": _has_tk(),
        "fields": task_spec.FIELDS,
    }


def _has_tk():
    try:
        import tkinter  # noqa: F401
    except Exception:
        return False
    return True


def fields_of(shp):
    """返回 SHP 的 DBF 字段名与猜测的高度字段，给页面填下拉框。"""
    if not shp or not os.path.isfile(shp):
        return None, "找不到 SHP 文件"
    try:
        names = read_fields(shp)
    except Exception as exc:
        return None, f"读字段失败：{type(exc).__name__}: {exc}"
    return {"fields": names, "guess": guess_height_field(names)}, None


def geoid(fields):
    """跑 geoid_offset.py，把建议偏移原样返回给页面。"""
    args = [sys.executable, "-u", GEOID_TOOL]
    for key, flag in (("shp", "--shp"), ("osgb", "--osgb"), ("lon", "--lon"), ("lat", "--lat")):
        val = str(fields.get(key, "") or "").strip()
        if val:
            args += [flag, val]
    if len(args) == 3:
        return None, "至少给出 SHP 路径、OSGB 目录或经纬度"
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=BASE, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    out = (p.stdout or "") + (p.stderr or "")
    val = None
    for line in out.splitlines():
        if line.startswith("OFFSET="):
            val = line.split("=", 1)[1].strip()
    if p.returncode != 0 or val is None:
        return None, out.strip() or "查询失败"
    return {"offset": val, "log": out.strip()}, None


PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>3D Tiles 转换 / GCJ-02 影像纠偏</title>
<style>
:root{--fg:#1c1e21;--mut:#6b7280;--bd:#d5d9de;--bg:#f5f6f8;--ac:#1f6feb}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 "Segoe UI","Microsoft YaHei",system-ui,sans-serif;color:var(--fg);background:var(--bg)}
.wrap{max-width:1000px;margin:0 auto;padding:18px}
h1{font-size:18px;margin:0 0 4px}
.sub{color:var(--mut);font-size:12px;margin-bottom:14px}
.card{background:#fff;border:1px solid var(--bd);border-radius:8px;padding:14px;margin-bottom:12px}
.card h2{font-size:13px;margin:0 0 10px;color:var(--mut);font-weight:600;letter-spacing:.04em}
label{display:block;color:var(--mut);font-size:12px;margin-bottom:3px}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px}
input[type=text],select{width:100%;padding:6px 8px;border:1px solid var(--bd);border-radius:5px;font:inherit;background:#fff}
input[disabled],select[disabled]{background:#eef0f2;color:#9aa1a9}
.field{margin-bottom:10px}
.hint{font-size:11px;color:var(--mut);margin-top:2px}
.btns{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button{font:inherit;padding:7px 14px;border-radius:5px;border:1px solid var(--bd);background:#fff;cursor:pointer}
button.primary{background:var(--ac);border-color:var(--ac);color:#fff}
button:disabled{opacity:.5;cursor:default}
.bar{height:4px;background:#e5e7eb;border-radius:2px;overflow:hidden;margin:10px 0 4px}
.bar i{display:block;height:100%;background:var(--ac);width:0;transition:width .4s}
#status{font-size:12px;color:var(--mut)}
pre{background:#12141a;color:#d5d9de;border-radius:6px;padding:10px;height:340px;overflow:auto;
font:12px/1.45 Consolas,"Courier New",monospace;white-space:pre-wrap;word-break:break-all;margin:10px 0 0}
.err{color:#ff8f8f}.ok{color:#8fd18a}
.chk{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--fg)}
.chk input{margin:0}
.hidden{display:none}
.mode-tabs{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
.mode-tabs label{display:flex;align-items:center;gap:6px;padding:8px 16px;border:1px solid var(--bd);border-radius:6px;background:#fff;cursor:pointer;font-size:13px;color:var(--mut);margin:0}
.mode-tabs label.active{background:var(--ac);border-color:var(--ac);color:#fff;font-weight:600}
.mode-tabs input{position:absolute;opacity:0;pointer-events:none}
</style></head><body><div class="wrap">
<h1>3D Tiles 纠偏转换 / GCJ-02 影像纠偏</h1>
<div class="sub" id="env">读取环境信息…</div>

<div class="mode-tabs">
  <label class="active"><input type="radio" name="mode" value="shp" checked>建筑轮廓 SHP</label>
  <label><input type="radio" name="mode" value="osgb">倾斜摄影 OSGB</label>
  <label><input type="radio" name="mode" value="gcj">GCJ-02 影像纠偏</label>
  <label><input type="radio" name="mode" value="terrain">DEM 转 Cesium 地形</label>
  <label><input type="radio" name="mode" value="pbf_clip">OSMIUM 工具</label>
</div>

<div class="card">
  <h2>基本参数</h2>
  <div class="row pbf-clip-only hidden">
    <div class="field"><label>功能</label><select id="osmium_operation"><option>裁剪</option><option>标签筛选</option><option>合并</option><option>引用检查</option><option>文件信息</option><option>格式转换</option><option>GeoJSON 导出</option><option>标签统计</option><option>对象提取</option><option>数据排序</option><option>增量更新</option><option>差异比较</option><option>生成变更</option><option>历史筛选</option></select><div class="hint" id="osmium_hint"></div></div>
    <div class="field"><label>第二输入</label><input type="text" id="osmium_secondary"></div>
    <div class="field"><label>功能参数</label><input id="osmium_parameter"><div class="hint">筛选填写标签表达式，对象提取填写 n123 w456，历史筛选填写 ISO 时间。增量更新按底图、变更文件顺序输入。</div></div>
    <div class="field"><label>输入文件（多个完整路径以 | 分隔）</label><input type="text" id="clip_pbf_in"></div>
    <div class="field"><label>裁剪 GeoJSON（完整路径）</label><input type="text" id="clip_geojson"><div class="hint">WGS84 经纬度 Polygon / MultiPolygon</div></div>
    <div class="field"><label>输出文件（扩展名决定格式）</label><input type="text" id="clip_pbf_out"></div>
  </div>
  <div class="pbf-clip-only hidden"><div id="osmium_presets" class="hidden">
    <button type="button" data-rule="wr/building">建筑</button>
    <button type="button" data-rule="w/highway">道路</button>
    <button type="button" data-rule="wr/natural=water wr/waterway">水域</button>
    <button type="button" data-rule="wr/landuse=forest,grass,meadow wr/leisure=park wr/natural=wood">绿地</button>
    <button type="button" data-rule="w/railway">铁路</button>
  </div></div>
  <div class="row">
    <div class="field shp-only"><label>输入 SHP（.shp 完整路径）</label><input type="text" id="shp"><div class="hint">容器里填挂载进来的路径，如 /data/buildings.shp</div></div>
    <div class="field osgb-only hidden"><label>OSGB 成果目录</label><input type="text" id="osgb"><div class="hint">需含 Data\\ 与 metadata.xml</div></div>
    <div class="field gcj-only hidden"><label>输入 TIF（GCJ-02 影像）</label><input type="text" id="tif_in"><div class="hint">需带地理参考：GCJ-02 经纬度或墨卡托米</div></div>
    <div class="field gcj-only hidden"><label>输出 TIF</label><input type="text" id="tif_out"><div class="hint">默认自动加 _wgs84 / _3857 后缀，输出 LZW 压缩 GeoTIFF</div></div>
    <div class="field gcj-only hidden"><label>目标坐标系</label><select id="epsg">
      <option value="4326">WGS84 经纬度（EPSG:4326）</option>
      <option value="3857">Web 墨卡托（EPSG:3857）</option>
    </select></div>
    <div class="field terrain-out"><label>输出目录</label><input type="text" id="out"><div class="hint">tileset.json / layer.json 所在目录</div></div>
  </div>
  <div class="row">
    <div class="field shp-only"><label>高度字段</label><select id="height_field"></select><div class="hint" id="hfHint">选好 SHP 后自动读出字段并猜一个</div></div>
    <div class="field shp-only"><label>DEM GeoTIFF（可选）</label><input type="text" id="dem"><div class="hint">留空则楼底贴椭球面</div></div>
    <div class="field tiles-only"><label>高程基准偏移(m)</label>
      <div class="btns"><input type="text" id="geoid" style="flex:1"><button id="geoidBtn" type="button">自动计算</button></div>
      <div class="hint">EGM2008 高程异常；1985 基准 DEM / OSGB 成果才需要</div></div>
    <div class="field shp-only"><label>高度安全余量(m)</label><input type="text" id="margin" value="5"></div>
  </div>
</div>

<div class="card convert-only">
  <h2>高级参数</h2>
  <div class="row">
    <div class="field shp-only"><label>范围 bbox</label><input type="text" id="bbox" placeholder="minx,miny,maxx,maxy"></div>
    <div class="field shp-only"><label>要素上限</label><input type="text" id="limit" placeholder="试跑用，留空为全部"></div>
    <div class="field shp-only"><label>转换引擎</label><select id="engine">
      <option value="auto">自动（有转换器就用）</option>
      <option value="tool">Windows 转换器 _3dtile.exe（带 LOD）</option>
      <option value="native">纯 Python 写出（无 LOD，可出 glb）</option>
    </select></div>
  <div class="field shp-only"><label>建筑外观</label><select id="building_style">
    <option value="white">白模</option><option value="futuristic">冷白玻璃</option><option value="dark">暗黑玻璃</option>
  </select><div class="hint">冷白和暗黑玻璃共用 OSM 建筑造型</div></div>
  <div class="field shp-only"><label>纹理分类规则</label><select id="texture_rule"><option value="1">规则1：按楼层和面积</option><option value="2">规则2：空间连续随机</option></select><div class="hint">规则2以片区为单位控制变化，避免相邻建筑风格突变</div></div>
  <div class="field shp-only"><label>输出格式</label><select id="out_format">
    <option value="b3dm">b3dm（3D Tiles 1.0）</option>
    <option value="glb">glb（3D Tiles 1.1）</option>
  </select><div class="hint">glb 只在「纯 Python」引擎下可用</div></div>
  <div class="field shp-only"><label>瓦片边长(m)</label><input type="text" id="tile_size" value="256"><div class="hint">仅「纯 Python」引擎使用</div></div>
  <div class="field tiles-only"><label>可见距离(km)</label><input type="text" id="visible_km" placeholder="留空=按数据范围自动"><div class="hint">填 10 = 相机进入 10 km 内就开始出瓦片</div></div>
    <div class="field tiles-only"><label>转换器路径</label><input type="text" id="bat"><div class="hint">留空则用脚本旁 bin\\convert-shp.bat</div></div>
    <div class="field tiles-only"><label>工具附加参数</label><input type="text" id="tool_args" value="--enable-lod --enable-simplify"><div class="hint">--height 由高度字段同步</div></div>
    <div class="field gcj-only hidden"><label>控制点网格</label><input type="text" id="grid" value="12"><div class="hint">默认 12；越大越精细，TPS 计算也更慢</div></div>
    <div class="field shp-only"><label>中间 SHP 名</label><input type="text" id="name"></div>
    <div class="field shp-only"><label>中间目录</label><input type="text" id="work"></div>
    <div class="field terrain-only hidden"><label>输入 DEM（GeoTIFF 完整路径）</label><input type="text" id="terrain_dem"><div class="hint">任意坐标系自动重投影，无需预先转 4326</div></div>
    <div class="field terrain-only hidden"><label>图层名</label><input type="text" id="terr_name" value="terrain"><div class="hint">layer.json 名称与 mbtiles 文件名</div></div>
    <div class="field terrain-only hidden"><label>高程基准偏移(m)</label><input type="text" id="terr_geoid" placeholder="1985 基准 DEM 填，椭球高留空"><div class="hint">1985 高程基准 DEM 填 EGM2008 高程异常（与白膜贴地的偏移同值，楼与地形才对齐）；椭球高 DEM 留空。参考值：苏州约 +8.9，可用 geoid_offset.py --tif 查询</div></div>
    <div class="field terrain-only hidden"><label>输出格式</label><select id="terr_format">
      <option value="quantized-mesh">quantized-mesh（推荐，Cesium 标准）</option>
      <option value="heightmap">heightmap（旧格式，固定 65×65）</option>
    </select><div class="hint">quantized-mesh 体积小且带裙边防裂缝；heightmap 仅兼容老版 Cesium</div></div>
    <div class="field terrain-only hidden"><label>瓦片网格</label><select id="terr_grid">
      <option value="65">65（推荐，精度与体积均衡）</option>
      <option value="33">33（瓦片更小，轮廓更糙）</option>
      <option value="129">129（细节更多，文件更大）</option>
    </select><div class="hint">每瓦片每边采样点数；heightmap 固定 65</div></div>
    <div class="field terrain-only hidden"><label>采样算法</label><select id="terr_method">
      <option value="bilinear">bilinear（推荐，平滑准确）</option>
      <option value="average">average（降层级抗走样）</option>
      <option value="nearest">nearest（最快，有台阶感）</option>
      <option value="min">min（保守低估）</option>
      <option value="max">max（保守高估）</option>
    </select><div class="hint">低层级用 average 可防高峰被平均抹掉</div></div>
    <div class="field terrain-only hidden"><label>存储方式</label><select id="terr_storage">
      <option value="dir">散列文件目录（推荐，可直接静态发布）</option>
      <option value="mbtiles">SQLite mbtiles（单文件）</option>
      <option value="both">两者都输出</option>
    </select></div>
    <div class="field terrain-only hidden"><label>最大层级</label><input type="text" id="terr_maxzoom" value="auto"><div class="hint">auto=按 DEM 分辨率自适应（推荐）；也可填 1-22</div></div>
    <div class="field terrain-only hidden"><label>NoData 填充</label><select id="terr_nodata">
      <option value="smooth">smooth（平滑填充，推荐）</option>
      <option value="nearest">nearest（最近邻，快但有条纹）</option>
      <option value="value">value（固定值填充）</option>
      <option value="keep">keep（保留不填）</option>
    </select></div>
    <div class="field terrain-only hidden"><label>填充值(m)</label><input type="text" id="terr_fill_value" value="0"><div class="hint">仅「固定值填充」时生效</div></div>
    <div class="field terrain-only hidden"><label>线程数</label><input type="text" id="terr_threads" value="4"></div>
    <div class="field terrain-only hidden"><label>测试页 Cesium 目录</label><input type="text" id="terr_cesium_dir" placeholder="留空=输出目录下 ./Cesium/"><div class="hint">terrain.html 离线预览用</div></div>
  </div>
  <div class="field shp-only" style="margin-top:4px">
    <label class="chk"><input type="checkbox" id="draco"> <b>Draco 网格压缩</b> —— 几何体积降 3~6 倍，带宽省、首屏更快</label>
    <div class="hint">代价：转换更慢；客户端需 Draco 解码器。LOD 模式下 LOD0 不压缩、LOD1/LOD2 压缩，近处画质不变。CesiumJS 1.50+ 内置解码器；老版本或自打包缺 draco 会白屏，建议先小范围（要素上限）试。</div>
  </div>
  <div class="btns">
    <label class="chk shp-only"><input type="checkbox" id="no_convert"> 只预处理不转换</label>
    <label class="chk osgb-only hidden"><input type="checkbox" id="no_geo_fix"> 不纠偏，直接用工具结果</label>
    <label class="chk terrain-only hidden"><input type="checkbox" id="terr_crop" checked> 裁剪到有效数据范围（推荐）</label>
    <label class="chk terrain-only hidden"><input type="checkbox" id="terr_fillbase" checked> 全球根级填充 z0-z3（推荐：Cesium 全球视图不坠入虚空）</label>
    <label class="chk terrain-only hidden"><input type="checkbox" id="terr_testpage" checked> 生成 Cesium 离线测试页</label>
    <label class="chk terrain-only hidden"><input type="checkbox" id="terr_gzip"> GZIP 压缩（需服务器配 Content-Encoding）</label>
  </div>
</div>

<div class="card">
  <div class="btns">
    <button class="primary" id="start" type="button">开始转换</button>
    <button id="cancel" type="button" disabled>取消</button>
    <span id="status">就绪</span>
  </div>
  <div class="bar"><i id="bar"></i></div>
  <pre id="log"></pre>
</div>
</div>
<script>
let seq=0, polling=null, cfg={}, locked=false, autoOut="", autoTif="";
const OSMIUM_FORMS=__OSMIUM_FORMS__;
const TOOL_ARGS={shp:"--enable-lod --enable-simplify",osgb:"--enable-simplify"};
const $=id=>document.getElementById(id);
const names=["osmium_operation","osmium_parameter","osmium_secondary","clip_pbf_in","clip_geojson","clip_pbf_out","shp","osgb","out","height_field","dem","geoid","margin","bbox","limit","name","work","bat","tool_args","engine","tile_size","out_format","building_style","texture_rule","visible_km","tif_in","tif_out","epsg","grid","terrain_dem","terr_geoid","terr_name","terr_threads","terr_grid","terr_method","terr_format","terr_storage","terr_maxzoom","terr_nodata","terr_fill_value","terr_cesium_dir"];
function fields(){
  const v={mode:document.querySelector('input[name=mode]:checked').value};
  names.forEach(n=>v[n]=$(n)?$(n).value.trim():"");
  v.draco=$("draco").checked;
  v.no_convert=$("no_convert").checked; v.no_geo_fix=$("no_geo_fix").checked;
  v.terr_crop=$("terr_crop").checked; v.terr_gzip=$("terr_gzip").checked; v.terr_testpage=$("terr_testpage").checked;
  v.terr_fill_base=$("terr_fillbase").checked?"3":"0";
  return v;
}
function gcjAutoOut(){
  const src=$("tif_in").value.trim();
  if(!src)return;
  const suffix=$("epsg").value==="3857"?"_3857":"_wgs84";
  const ext=(src.match(/\\.[^.\\\\/]+$/)||[""])[0];
  const auto=src.slice(0,src.length-ext.length)+suffix+(ext||".tif");
  const cur=$("tif_out").value.trim();
  if(!cur||cur===autoTif){autoTif=auto;$("tif_out").value=auto;}
}
let osmiumPrevious=null; const osmiumOutputs={}, osmiumValues={};
const osmiumOperationFields=["osmium_parameter","osmium_secondary"];
function syncOsmiumForm(){
  const op=$("osmium_operation").value, f=OSMIUM_FORMS[op];
  if(osmiumPrevious!==op){
    if(osmiumPrevious!==null){
      osmiumOutputs[osmiumPrevious]=$("clip_pbf_out").value;
      osmiumValues[osmiumPrevious]=Object.fromEntries(osmiumOperationFields.map(id=>[id,$(id).value]));
    }
    if(osmiumPrevious!==null){
      $("clip_pbf_out").value=osmiumOutputs[op]||"";
      osmiumOperationFields.forEach(id=>{$(id).value=(osmiumValues[op]||{})[id]||"";});
    }
    osmiumPrevious=op;
  }
  const row=(id,label,visible)=>{const el=$(id).closest(".field");el.classList.toggle("hidden",!visible);el.querySelector("label").textContent=label;};
  row("clip_pbf_in",f.input,true);
  row("osmium_secondary",f.secondary,!!f.secondary);
  row("clip_geojson","裁剪 GeoJSON",f.polygon);
  row("osmium_parameter",f.parameter,!!f.parameter);
  row("clip_pbf_out",f.output,!!f.output);
  $("osmium_hint").textContent=f.hint+(f.output?"。输出格式 "+f.suffix:"。结果显示在运行日志。");
  $("clip_pbf_in").placeholder=op==="合并"?"多个完整路径以 | 分隔":"输入文件完整路径";
  $("osmium_secondary").placeholder=op==="增量更新"?"多个变更文件路径以 | 分隔":"新数据文件完整路径";
  $("osmium_parameter").placeholder=f.hint;
  $("osmium_parameter").closest(".field").querySelector(".hint").textContent=f.hint;
  $("clip_pbf_out").placeholder=f.suffix;
  $("osmium_presets").classList.toggle("hidden",op!=="标签筛选");
}
$("osmium_operation").addEventListener("change",syncOsmiumForm);
document.querySelectorAll("[data-rule]").forEach(button=>button.onclick=()=>{$("osmium_parameter").value=button.dataset.rule;});
function applyMode(){
  const m=fields().mode;
  document.querySelectorAll(".pbf-clip-only").forEach(e=>e.classList.toggle("hidden",m!=="pbf_clip"));
  document.querySelectorAll(".convert-only").forEach(e=>e.classList.toggle("hidden",m==="pbf_clip"));
  document.querySelectorAll(".shp-only").forEach(e=>e.classList.toggle("hidden",m!=="shp"));
  document.querySelectorAll(".osgb-only").forEach(e=>e.classList.toggle("hidden",m!=="osgb"));
  document.querySelectorAll(".gcj-only").forEach(e=>e.classList.toggle("hidden",m!=="gcj"));
  document.querySelectorAll(".terrain-only").forEach(e=>e.classList.toggle("hidden",m!=="terrain"));
  document.querySelectorAll(".tiles-only").forEach(e=>e.classList.toggle("hidden",m==="gcj"||m==="terrain"||m==="pbf_clip"));
  document.querySelectorAll(".terrain-out").forEach(e=>e.classList.toggle("hidden",m==="gcj"||m==="pbf_clip"));
  document.querySelectorAll(".mode-tabs label").forEach(l=>l.classList.toggle("active",l.querySelector("input").value===m));
  if(m==="pbf_clip"){syncOsmiumForm();return;}
  if(m==="gcj"){gcjAutoOut();return;}
  if(m==="terrain"){
    const src=$("terrain_dem").value.trim();
    const out=$("out").value.trim();
    if(src&&(!out||out===autoOut)){
      autoOut=src.replace(/[\\/][^\\/]*$/,"")+"/out_"+(src.split(/[\\/]/).pop()||"terrain").replace(/\\.\\w+$/,"")+"_terrain";
      $("out").value=autoOut;
    }
    syncTerrFormat();
    return;
  }
  const ta=$("tool_args").value.trim();
  if(!ta||ta===TOOL_ARGS[m==="shp"?"osgb":"shp"])$("tool_args").value=TOOL_ARGS[m];
  if(m==="osgb"&&$("engine").value==="native"){
    $("engine").value="auto";
    $("status").textContent="OSGB 不能用纯 Python 引擎，已切回「自动」";
  }
  const src=(m==="shp"?$("shp").value:$("osgb").value).trim();
  const out=$("out").value.trim();
  if(src&&(!out||out===autoOut)){
    autoOut=src.replace(/[\\\\/][^\\\\/]*$/,"")+"/out_"+(src.split(/[\\\\/]/).pop()||"tile").replace(/\\.\\w+$/,"");
    $("out").value=autoOut;
  }
  syncEngine();
}
function syncEngine(){
  const e=$("engine").value,native=e==="native";
  ["tool_args","margin"].forEach(n=>$(n).disabled=native||locked);
  $("draco").disabled=native||locked;
  $("no_convert").disabled=native||locked;
  if(native&&$("no_convert").checked)$("no_convert").checked=false;
  $("tile_size").disabled=e==="tool"||locked;
}
function setLocked(busy){
  locked=busy;
  names.forEach(n=>{const el=$(n);if(el)el.disabled=busy;});
  document.querySelectorAll('input[name=mode]').forEach(e=>e.disabled=busy);
  ["draco","no_convert","no_geo_fix","geoidBtn","terr_crop","terr_gzip","terr_testpage","terr_fillbase"].forEach(n=>{const el=$(n);if(el)el.disabled=busy;});
  if(!busy){syncEngine();syncTerrFormat();}
}
async function jget(u){const r=await fetch(u);return r.json();}
let lastShp="";
async function loadFields(){
  const p=$("shp").value.trim();
  if(!p||p===lastShp)return;
  lastShp=p;
  try{
    const r=await jget("/api/fields?shp="+encodeURIComponent(p));
    if(r.error){$("hfHint").textContent=r.error;return;}
    const sel=$("height_field"); sel.innerHTML="";
    r.fields.forEach(f=>{const o=document.createElement("option");o.value=f;o.textContent=f;sel.appendChild(o);});
    if(r.guess){sel.value=r.guess;$("hfHint").textContent="自动识别："+r.guess+"（共 "+r.fields.length+" 个字段）";}
    else{$("hfHint").textContent="共 "+r.fields.length+" 个字段，请自己选";}
  }catch(e){$("hfHint").textContent="读字段失败";}
}
$("draco") && $("draco").addEventListener("change",()=>{
  const parts=$("tool_args").value.split(" ").filter(Boolean).filter(t=>t!=="--enable-draco");
  if($("draco").checked)parts.push("--enable-draco");
  $("tool_args").value=parts.join(" ");
});
$("shp").addEventListener("change",loadFields);
$("shp").addEventListener("blur",loadFields);
function syncFormat(){
  if($("out_format").value==="glb"&&$("engine").value==="tool")$("engine").value="native";
  syncEngine();
}
$("out_format").addEventListener("change",syncFormat);
$("building_style").addEventListener("change",()=>{
  if(["futuristic","dark"].includes($("building_style").value))$("engine").value="native";
  syncEngine();
});
$("epsg").addEventListener("change",gcjAutoOut);
function syncTerrFormat(){
  const hm=$("terr_format").value==="heightmap";
  if(hm&&$("terr_grid").value!=="65"){$("terr_grid").value="65";$("status").textContent="heightmap 固定 65×65 网格，已自动改回";}
  $("terr_grid").disabled=hm||locked;
}
$("terr_format").addEventListener("change",syncTerrFormat);
$("engine").addEventListener("change",()=>{
  if($("engine").value==="tool"&&$("out_format").value==="glb")$("out_format").value="b3dm";
  if($("engine").value==="tool"&&["futuristic","dark"].includes($("building_style").value))$("building_style").value="white";
  syncEngine();
});
async function jpost(u,b){const r=await fetch(u,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b||{})});return r.json();}
function esc(s){return s.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));}
function paint(lines){
  const box=$("log");const atBottom=box.scrollHeight-box.scrollTop-box.clientHeight<40;
  let html="";
  lines.forEach(l=>{const w=["失败","错误","找不到","Traceback","Error","ERROR"].some(x=>l.text.includes(x));
    html+=(w?'<span class="err">':l.text.startsWith("[完成")?'<span class="ok">':'')
      +esc(l.text).replace(/\\n/g,"<br>")+((w||l.text.startsWith("[完成"))?"</span>":"")+"\\n";});
  box.innerHTML+=html;
  if(atBottom)box.scrollTop=box.scrollHeight;
}
async function poll(){
  const s=await jget("/api/state?since="+seq);
  seq=s.seq; paint(s.log);
  const busy=s.running;
  setLocked(busy);
  $("start").disabled=busy; $("cancel").disabled=!busy;
  $("bar").style.width=busy?"":(s.code===0?"100%":"0");
  let t=s.phaseText;
  if(busy){const mm=String(Math.floor(s.elapsed/60)).padStart(2,"0"),ss=String(s.elapsed%60).padStart(2,"0");
    t+="… 已用时 "+mm+":"+ss+(s.tiles?" / "+s.tiles+" 个瓦片":"");}
  else if(s.code!==null)t+=(s.code===0?"":"（退出码 "+s.code+"）");
  $("status").textContent=t;
  if(!busy&&polling){clearInterval(polling);polling=null;}
}
$("start").onclick=async()=>{
  $("log").value="";$("log").innerHTML="";seq=0;
  const r=await jpost("/api/start",fields());
  if(r.error){alert(r.error);return;}
  polling=setInterval(poll,800); poll();
};
$("cancel").onclick=async()=>{const r=await jpost("/api/cancel",{}); if(r.error)$("status").textContent=r.error;};
$("geoidBtn").onclick=async()=>{
  const v=fields(); const body=v.mode==="osgb"?{osgb:v.osgb}:{shp:v.shp};
  if(v.mode==="shp"&&!v.shp){alert("先填输入 SHP");return;}
  if(v.mode==="osgb"&&!v.osgb){alert("先填 OSGB 目录");return;}
  $("geoidBtn").disabled=true;
  $("status").textContent="查询高程异常…";
  try{
    const r=await jpost("/api/geoid",body);
    if(r.error){$("status").textContent="自动计算失败";alert(r.error);}
    else{$("geoid").value=r.offset;$("status").textContent="高程异常 "+r.offset+" m";}
  }finally{$("geoidBtn").disabled=locked;}
};
document.querySelectorAll('input[name=mode]').forEach(e=>e.onchange=applyMode);
names.forEach(n=>{const el=$(n);if(el)el.oninput=applyMode;});
(async()=>{
  cfg=await jget("/api/info");
  $("bat").value=cfg.toolPath||"";
  $("env").textContent="Python "+cfg.python+" · "+(cfg.os==="nt"?"Windows":"Linux/macOS")
    +" · 目录 "+cfg.base+" · Windows 转换器 "+(cfg.toolReady?"可用":"不可用（没有 bin\\_3dtile.exe）");
  if(!cfg.toolReady){
    const sel=$("engine"); sel.querySelector('option[value=tool]').disabled=true;
    sel.value="native";
    $("env").textContent+=" · 改走纯 Python（无 LOD）";
  }
  if(!cfg.hasTk)$("env").textContent+=" · GUI 未装 tkinter";
  syncFormat(); applyMode(); polling=setInterval(poll,2000);
})();
</script></body></html>
"""


from osmium_tools import OPERATIONS as _OSMIUM_OPERATIONS, form_for as _osmium_form
PAGE = PAGE.replace("__OSMIUM_FORMS__", json.dumps({key: _osmium_form(key) for key in _OSMIUM_OPERATIONS}, ensure_ascii=False))


class Handler(BaseHTTPRequestHandler):
    server_version = "3dtiles-converter-web"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        elif path == "/api/info":
            self._send(200, info())
        elif path == "/api/state":
            q = self.path.split("?", 1)
            since = 0
            if len(q) > 1:
                for kv in q[1].split("&"):
                    if kv.startswith("since="):
                        try:
                            since = int(kv[6:])
                        except ValueError:
                            pass
            self._send(200, state(since))
        elif path == "/api/fields":
            shp = ""
            q = self.path.split("?", 1)
            if len(q) > 1:
                for kv in q[1].split("&"):
                    if kv.startswith("shp="):
                        from urllib.parse import unquote
                        shp = unquote(kv[4:])
            res, err = fields_of(shp)
            self._send(200 if res else 400, res or {"error": err})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        body = self._body()
        if self.path == "/api/start":
            ok, err = start(body)
            self._send(200 if ok else 400, {"ok": bool(ok), "error": err})
        elif self.path == "/api/cancel":
            err = cancel()
            self._send(200, {"ok": err is None, "error": err})
        elif self.path == "/api/geoid":
            res, err = geoid(body)
            self._send(200 if res else 400, res or {"error": err})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt, *a):
        sys.stdout.write("[web] " + fmt % a + "\n")


def _our_server_up(host, port):
    """端口上跑的是不是本服务：探 /api/info 的返回结构，避免把别的应用当成本服务。"""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/info", timeout=2) as r:
            data = json.loads(r.read().decode("utf-8"))
        return isinstance(data, dict) and "toolReady" in data and "fields" in data
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="3D Tiles 转换器的 Web 界面")
    ap.add_argument("--host", default=os.environ.get("WEB_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("WEB_PORT", "8765")))
    ap.add_argument("--open-browser", action="store_true",
                    help="绑定成功后自动打开浏览器（启动脚本用，避免固定等待抢跑）")
    args = ap.parse_args()
    host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{host}:{args.port}/"
    # Windows 的 SO_REUSEADDR 允许重复绑定同一端口（不会报占用），所以复用检测
    # 必须主动探测：端口上已有本服务就直接开浏览器，不再起第二个实例
    if args.open_browser and _our_server_up(host, args.port):
        print(f"端口 {args.port} 已有 Web 服务在运行，直接打开浏览器复用")
        webbrowser.open(url)
        return 0
    try:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"启动失败：{exc}（端口 {args.port} 可能被其他程序占用）", file=sys.stderr)
        return 1
    print(f"Web 界面: {url}  （Ctrl+C 停止）")
    print(f"转换器: {'可用 ' + task_spec.default_bat() if task_spec.tool_ready() else '不可用，SHP 走纯 Python 引擎'}")
    if args.open_browser:
        # 构造成功即已 bind+listen，此时开浏览器不会抢跑
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
