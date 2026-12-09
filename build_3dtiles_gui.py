"""SHP → 3D Tiles 纠偏转换 GUI（包装同目录的 build_3dtiles.py）。

只用标准库 tkinter，不新增依赖；转换跑在子进程里，日志实时回显、可随时取消。
双击 启动界面.bat 或运行 `python build_3dtiles_gui.py` 打开。
"""

import contextlib
import io
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

BASE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(BASE, "build_3dtiles.py")
GEOID_TOOL = os.path.join(BASE, "geoid_offset.py")
TOOL_ARGS = {"shp": "--enable-lod --enable-simplify", "osgb": "--enable-simplify"}
ERR_WORDS = ("失败", "错误", "找不到", "Traceback", "Error", "ERROR")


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
            n += sum(1 for f in files if f.lower().endswith(".b3dm"))
    return n


def build_command(v):
    """界面字段 -> 子进程命令行；返回 (args, 错误信息)，出错时 args 为 None。

    v 的键：mode shp osgb out height_field dem geoid margin bbox limit name work bat
    tool_args（str），no_convert no_geo_fix（bool）。
    """
    errors = []
    out = v["out"].strip()
    if not out:
        errors.append("请填写输出目录")
    if v["mode"] == "osgb":
        return build_osgb_command(v, out, errors)

    shp = v["shp"].strip()
    if not shp:
        errors.append("请选择输入 SHP")
    elif not os.path.exists(shp):
        errors.append(f"找不到输入 SHP：{shp}")
    if errors:
        return None, "\n".join(errors)

    hf = v["height_field"].strip() or "Height"
    args = [sys.executable, "-u", SCRIPT,
            "--shp", shp, "--out", out, "--height-field", hf]

    dem = v["dem"].strip()
    if dem:
        if not os.path.exists(dem):
            errors.append(f"找不到 DEM 文件：{dem}")
        args += ["--dem", dem]
    geoid = v["geoid"].strip()
    if geoid:
        try:
            args += ["--geoid-offset", str(float(geoid))]
        except ValueError:
            errors.append("高程基准偏移必须是数字，例如 -22")

    margin = v["margin"].strip() or "5"
    try:
        args += ["--margin", str(float(margin))]
    except ValueError:
        errors.append("高度安全余量必须是数字")

    bbox = v["bbox"].strip()
    if bbox:
        parts = [p.strip() for p in bbox.split(",")]
        try:
            nums = [float(p) for p in parts]
            if len(nums) != 4:
                raise ValueError
            args += ["--bbox", ",".join(parts)]
        except ValueError:
            errors.append("bbox 需要 4 个数字：minx,miny,maxx,maxy")

    limit = v["limit"].strip()
    if limit:
        try:
            n = int(limit)
            if n <= 0:
                raise ValueError
            args += ["--limit", str(n)]
        except ValueError:
            errors.append("要素上限必须是正整数")

    name = v["name"].strip()
    if name:
        args += ["--name", name]
    work = v["work"].strip()
    if work:
        args += ["--work", work]

    append_common(args, v, errors, height_field=hf)
    if v["no_convert"]:
        args.append("--no-convert")

    if errors:
        return None, "\n".join(errors)
    return args, None


def append_common(args, v, errors, height_field=None):
    """两种输入都有的转换器路径与附加参数。"""
    bat = v["bat"].strip()
    if bat:
        if not os.path.exists(bat):
            errors.append(f"找不到转换器：{bat}")
        else:
            args += ["--bat", bat]
    tool_args = v["tool_args"].strip()
    if height_field:
        tool_args = sync_height(tool_args, height_field)
    if tool_args:
        # 值可能以 - 开头（如 --enable-simplify），必须用 --tool-args= 形式，
        # 否则 argparse 会把它当成新的选项而报「expected one argument」。
        args += [f"--tool-args={tool_args}"]


def build_osgb_command(v, out, errors):
    """OSGB 倾斜摄影模式的命令行。"""
    src = v["osgb"].strip()
    if not src:
        errors.append("请选择 OSGB 成果目录")
    elif not os.path.isdir(src):
        errors.append(f"找不到 OSGB 目录：{src}")
    elif not os.path.isdir(os.path.join(src, "Data")):
        errors.append(f"{src} 下没有 Data 目录，不是标准 OSGB 成果")
    if errors:
        return None, "\n".join(errors)

    args = [sys.executable, "-u", SCRIPT, "--osgb", src, "--out", out]
    geoid = v["geoid"].strip()
    if geoid:
        try:
            args += ["--geoid-offset", str(float(geoid))]
        except ValueError:
            errors.append("高程基准偏移必须是数字，例如 -4.58")
    append_common(args, v, errors)
    if v["no_geo_fix"]:
        args.append("--no-geo-fix")
    if errors:
        return None, "\n".join(errors)
    return args, None


class App:
    def __init__(self, root):
        self.root = root
        self.proc = None
        self.cancelled = False
        self.done = True
        self.phase = "prep"
        self._t0 = 0.0
        self.log_q = queue.Queue()
        self._auto_out = ""

        self.vars = {
            "shp": tk.StringVar(),
            "osgb": tk.StringVar(),
            "out": tk.StringVar(),
            "height_field": tk.StringVar(value="Height"),
            "dem": tk.StringVar(),
            "geoid": tk.StringVar(),
            "margin": tk.StringVar(value="5"),
            "bbox": tk.StringVar(),
            "limit": tk.StringVar(),
            "name": tk.StringVar(),
            "work": tk.StringVar(),
            "bat": tk.StringVar(),
            "tool_args": tk.StringVar(value=TOOL_ARGS["shp"]),
        }
        self.var_no_convert = tk.BooleanVar()
        self.var_no_geo_fix = tk.BooleanVar()
        self.var_mode = tk.StringVar(value="shp")
        self._rows = {}
        self._hints = {}

        root.title("SHP / OSGB → 3D Tiles 纠偏转换器")
        root.geometry("880x860")
        root.minsize(780, 680)

        self._build_ui()
        self._poll_log()
        self._tick()
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- 界面 ----------

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)

        basic = ttk.LabelFrame(main, text="基本参数", padding=8)
        basic.pack(fill="x")
        mode_row = ttk.Frame(basic)
        mode_row.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        ttk.Label(mode_row, text="输入类型", width=12, anchor="e").pack(side="left")
        for text, val in (("建筑轮廓 SHP", "shp"), ("倾斜摄影 OSGB", "osgb")):
            ttk.Radiobutton(mode_row, text=text, value=val, variable=self.var_mode,
                            command=self._apply_mode).pack(side="left", padx=(8, 0))
        self._row(basic, 1, "shp", "输入 SHP", browse=self._pick_shp, only="shp")
        self._row(basic, 2, "osgb", "OSGB 目录", browse=self._pick_osgb, only="osgb")
        self._row(basic, 3, "out", "输出目录", browse=self._pick_out)
        self._row(basic, 4, "height_field", "高度字段", only="shp")
        self._row(basic, 5, "dem", "DEM（可选）", browse=self._pick_dem, only="shp")
        self._row(basic, 6, "geoid", "高程基准偏移", browse=self._calc_geoid, btn_text="自动计算")
        self._row(basic, 7, "margin", "安全余量(m)", hint="最低点抬到 0 以上的余量，默认 5",
                  only="shp")
        self.meta_var = tk.StringVar(value="")
        self._lbl(basic, 8, self.meta_var, only="osgb")
        self.hint_var = tk.StringVar(value="")
        self._lbl(basic, 9, self.hint_var)

        adv = ttk.LabelFrame(main, text="高级参数（试跑与调试用，一般不用改）", padding=8)
        adv.pack(fill="x", pady=(6, 0))
        self._row(adv, 0, "bbox", "范围 bbox", hint="试跑：minx,miny,maxx,maxy", only="shp")
        self._row(adv, 1, "limit", "要素上限", hint="试跑：只处理前 N 个要素", only="shp")
        self._row(adv, 2, "name", "中间 SHP 名", only="shp")
        self._row(adv, 3, "work", "中间目录", only="shp")
        self._row(adv, 4, "bat", "转换器路径", browse=self._pick_bat,
                  hint="默认自动找 bin\\convert-shp.bat")
        self._row(adv, 5, "tool_args", "工具附加参数",
                  hint="--height 由高度字段自动同步，无需在此填写")
        self.chk_convert = ttk.Checkbutton(adv, text="只预处理不转换（--no-convert）",
                                           variable=self.var_no_convert)
        self.chk_convert.grid(row=6, column=1, sticky="w", padx=4, pady=3)
        self.chk_geofix = ttk.Checkbutton(adv, text="不纠偏，直接用工具结果（--no-geo-fix）",
                                          variable=self.var_no_geo_fix)
        self.chk_geofix.grid(row=7, column=1, sticky="w", padx=4, pady=3)
        adv.columnconfigure(1, weight=1)
        self._mode_widgets = {"shp": [self.chk_convert], "osgb": [self.chk_geofix]}

        logbox = ttk.LabelFrame(main, text="运行日志", padding=8)
        logbox.columnconfigure(0, weight=1)
        logbox.rowconfigure(0, weight=1)
        font = tkfont.Font(family="Consolas", size=9)
        self.log_text = tk.Text(logbox, height=12, font=font, state="disabled",
                                wrap="none", background="#1e1e1e", foreground="#d4d4d4")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(logbox, command=self.log_text.yview, orient="vertical")
        bar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=bar.set)
        self.log_text.tag_configure("err", foreground="#f48771")
        self.log_text.tag_configure("ok", foreground="#6a9955")

        # 底部控件先按 side=bottom 入包：窗口再矮也只是压缩日志区，按钮不会被挤掉
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(main, textvariable=self.status_var, foreground="#666").pack(
            side="bottom", anchor="w")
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
        logbox.pack(fill="both", expand=True, pady=(6, 0))

        self.start_btn = ttk.Button(btns, text="开始转换", command=self._start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="取消", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.open_btn = ttk.Button(btns, text="打开输出目录", command=self._open_output)
        self.open_btn.pack(side="right")
        self._apply_mode()

    def _row(self, parent, r, key, label, browse=None, hint=None, btn_text="浏览…", only=None):
        pad = dict(padx=4, pady=3)
        items = []
        lab = ttk.Label(parent, text=label, width=12, anchor="e")
        spec = dict(row=r, column=0, sticky="e", **pad)
        lab.grid(**spec)
        items.append((lab, spec))
        ent = ttk.Entry(parent, textvariable=self.vars[key])
        spec = dict(row=r, column=1, sticky="ew", **pad)
        ent.grid(**spec)
        items.append((ent, spec))
        if browse:
            spec = dict(row=r, column=2, **pad)
            btn = ttk.Button(parent, text=btn_text, width=8, command=browse)
            btn.grid(**spec)
            items.append((btn, spec))
        elif hint:
            spec = dict(row=r, column=2, sticky="w", **pad)
            hl = ttk.Label(parent, text=hint, foreground="#888")
            hl.grid(**spec)
            items.append((hl, spec))
            self._hints[key] = hl
        parent.columnconfigure(1, weight=1)
        self._rows[key] = (items, only)

    def _lbl(self, parent, r, var, only=None, colspan=3):
        lab = ttk.Label(parent, textvariable=var, foreground="#888")
        spec = dict(row=r, column=0, columnspan=colspan, sticky="w", padx=4)
        lab.grid(**spec)
        self._rows.setdefault("lbl" + str(r), ([(lab, spec)], only))

    # ---------- 模式切换 ----------

    HINTS = {
        "shp": "偏移=EGM2008 高程异常（1985 高程基准 DEM 必填，椭球高 DEM 留空）；"
               "「自动计算」按 SHP 中心位置查询",
        "osgb": "OSGB 的 z 多为 1985 正常高：偏移填 EGM2008 高程异常"
                "（「自动计算」按 metadata.xml 原点查询），已是椭球高的成果留空",
    }
    TOOL_ARGS_HINT = {
        "shp": "--height 由高度字段自动同步，无需在此填写",
        "osgb": "OSGB 不用 --height，一般保持 --enable-simplify 即可",
    }

    def _apply_mode(self):
        mode = self.var_mode.get()
        for items, only in self._rows.values():
            for w, spec in items:
                if only in (None, mode):
                    w.grid(**spec)
                else:
                    w.grid_remove()
        for m, widgets in self._mode_widgets.items():
            for w in widgets:
                w.grid() if m == mode else w.grid_remove()
        cur = self.vars["tool_args"].get().strip()
        if not cur or cur == TOOL_ARGS["osgb" if mode == "shp" else "shp"]:
            self.vars["tool_args"].set(TOOL_ARGS[mode])
        if "tool_args" in self._hints:
            self._hints["tool_args"].configure(text=self.TOOL_ARGS_HINT[mode])
        self.hint_var.set(self.HINTS[mode])
        if mode == "osgb":
            p = self.vars["osgb"].get().strip()
            if p and os.path.isdir(p) and not self.meta_var.get():
                self._show_meta(p)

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

    def _pick_shp(self):
        init = os.path.join(BASE, "input")
        p = filedialog.askopenfilename(
            parent=self.root, title="选择建筑轮廓 SHP",
            initialdir=init if os.path.isdir(init) else BASE,
            filetypes=[("Shapefile", "*.shp"), ("所有文件", "*.*")])
        if not p:
            return
        self.vars["shp"].set(p)
        stem = os.path.splitext(os.path.basename(p))[0]
        auto = os.path.join(BASE, "output", stem)
        cur = self.vars["out"].get().strip()
        if not cur or cur == self._auto_out:
            self.vars["out"].set(auto)
            self._auto_out = auto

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

    def _pick_bat(self):
        p = filedialog.askopenfilename(
            parent=self.root, title="选择 convert-shp.bat 或 _3dtile.exe",
            initialdir=os.path.join(BASE, "bin") if os.path.isdir(os.path.join(BASE, "bin")) else BASE,
            filetypes=[("转换入口", "*.bat *.exe"), ("所有文件", "*.*")])
        if p:
            self.vars["bat"].set(p)

    def _calc_geoid(self):
        osgb = self.var_mode.get() == "osgb"
        src = self.vars["osgb" if osgb else "shp"].get().strip()
        if not src or not os.path.exists(src):
            messagebox.showinfo("自动计算", "请先选择输入数据，再点「自动计算」", parent=self.root)
            return
        if not os.path.exists(GEOID_TOOL):
            messagebox.showerror("自动计算", f"找不到 {GEOID_TOOL}", parent=self.root)
            return
        self.status_var.set("正在查 EGM2008 高程异常…")
        try:
            r = subprocess.run([sys.executable, "-u", GEOID_TOOL,
                                "--osgb" if osgb else "--shp", src],
                               capture_output=True, timeout=120, cwd=BASE,
                               env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        except subprocess.TimeoutExpired:
            self.status_var.set("就绪")
            messagebox.showerror("自动计算", "查询超时", parent=self.root)
            return
        out = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", errors="replace")
        value = None
        for line in out.splitlines():
            if line.startswith("OFFSET="):
                value = line.split("=", 1)[1].strip()
        if value is not None:
            self.vars["geoid"].set(value)
            self.status_var.set(f"已按{'模型原点' if osgb else 'SHP 中心'}查 EGM2008："
                                f"建议偏移 {value}")
        else:
            self.status_var.set("就绪")
            messagebox.showerror("自动计算", "查询失败，输出：\n" + out[-800:], parent=self.root)

    # ---------- 转换 ----------

    def _start(self):
        if self.proc and self.proc.poll() is None:
            messagebox.showwarning("正在转换", "已有转换任务在运行，请先取消或等它结束", parent=self.root)
            return
        if not os.path.exists(SCRIPT):
            messagebox.showerror("缺少脚本", f"找不到 {SCRIPT}", parent=self.root)
            return
        v = {k: var.get() for k, var in self.vars.items()}
        v["mode"] = self.var_mode.get()
        v["no_convert"] = self.var_no_convert.get()
        v["no_geo_fix"] = self.var_no_geo_fix.get()
        args, err = build_command(v)
        if err:
            messagebox.showerror("参数有误", err, parent=self.root)
            return

        self._clear_log()
        self._append_log(" ".join(f'"{a}"' if " " in a else a for a in args[2:]) + "\n\n")
        self.cancelled = False
        self.done = False
        self.phase = "scan" if v["mode"] == "osgb" else "prep"
        self._t0 = time.time()
        self.status_var.set("转换中…")
        self.phase_var.set("读 metadata.xml…" if self.phase == "scan" else "预处理中…")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")

        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     cwd=BASE, env=env)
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
            self.log_q.put(("done", code))

    def _cancel(self):
        if self.proc and self.proc.poll() is None:
            self.cancelled = True
            self.proc.kill()
            self.status_var.set("正在终止…")

    def _poll_log(self):
        try:
            while True:
                item = self.log_q.get_nowait()
                if isinstance(item, tuple) and item[0] == "done":
                    self._finished(item[1])
                else:
                    self._on_log_line(item)
        except queue.Empty:
            pass
        self.root.after(120, self._poll_log)

    def _on_log_line(self, text):
        # 阶段标记来自 build_3dtiles.py 的固定输出行；转换器 exe 主阶段无输出
        if text.startswith("运行:"):
            self.phase = "convert"
        elif text.startswith("OSGB 原点") or text.startswith("OSGB SRS"):
            self.phase = "scan"
        elif text.startswith("纠偏：") or text.startswith("工具实际原点") \
                or text.startswith("根 transform"):
            self.phase = "patch"
        elif text.startswith("完成"):
            self.phase = "wrap"
        self._append_log(text + "\n")

    def _tick(self):
        if self.proc is not None and self.proc.poll() is None:
            elapsed = int(time.time() - self._t0)
            mm, ss = divmod(elapsed, 60)
            base = {"scan": "读 metadata.xml…", "prep": "预处理中…", "convert": "转换中…",
                    "patch": "写回纠偏矩阵…", "wrap": "收尾…"}.get(self.phase, "转换中…")
            suffix = ""
            if self.phase == "convert":
                n = count_b3dm(self.vars["out"].get().strip())
                if n:
                    suffix = f" 已生成 {n} 个瓦片"
            self.phase_var.set(f"{base}{suffix}  已用时 {mm:02d}:{ss:02d}")
        elif self.done:
            self.phase_var.set("")
        self.root.after(1000, self._tick)

    def _finished(self, code):
        self.done = True
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        if self.cancelled:
            self.status_var.set("已取消")
            self._append_log("\n[已取消]\n", "err")
        elif code == 0:
            out = self.vars["out"].get().strip()
            self.status_var.set("完成")
            if self.var_no_convert.get():
                self._append_log("\n[完成] 只做了预处理，未调用转换器\n", "ok")
            else:
                self._append_log(f"\n[完成] tileset.json：{os.path.join(out, 'tileset.json')}\n", "ok")
        else:
            self.status_var.set(f"失败（退出码 {code}），看日志最后几行")
            self._append_log(f"\n[失败] 退出码 {code}\n", "err")

    def _append_log(self, text, tag=None):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text, tag or self._line_tag(text))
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
        out = self.vars["out"].get().strip()
        if os.path.isdir(out):
            os.startfile(out)
        else:
            messagebox.showinfo("输出目录", f"目录不存在：\n{out}", parent=self.root)

    def _on_close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askokcancel(
                    "退出", "转换仍在运行，退出会终止它。确定退出？", parent=self.root):
                return
            self.proc.kill()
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
