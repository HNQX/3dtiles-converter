"""带自动纠偏的 SHP -> 3D Tiles 生成脚本（配合 fanvanzh/3dtiles 的 _3dtile.exe）。

工具本身把经纬度映射到一个写死常数的切平面上：
    x = rad(lon - lon0) / 1.56785e-7 * cos(rad(lat0))      # tileset.cpp longti_to_meter
    y = rad(lat - lat0) / 1.57891e-7                        # tileset.cpp lati_to_meter
    z = 顶点Z，根节点原点高度按 0 处理
两个常数既不是 WGS84 的子午圈曲率半径也不是卯酉圈半径，且整个图层共用一个平面，
所以产物会随离中心越远越偏（太原实测：市中心 24 m，bbox 角 550 m），楼底还会整体浮空。

本脚本在转换前把 SHP 顶点预畸变，使工具算出来的平面坐标正好等于该点真实 ENU：
    lon' = lon0 + deg(E * 1.56785e-7 / cos(rad(lat0)))
    lat' = lat0 + deg(N * 1.57891e-7)
    z'   = U + C            # C 把最小 z 抬到非负（工具假定最低高度 0）
再把根 transform 的平移改成 ECEF(lon0, lat0, -C)，与 C 精确抵消。
平面原点必须等于工具自己算的 bbox 中心，所以这里对原点做定点迭代直到自洽。

不传 --dem 时地面高取 0，即楼底贴椭球面（无 terrain provider 的场景就是贴地）；
传 --dem 时按顶点采样 DEM，楼底贴合地形起伏。

OSGB（倾斜摄影）走另一条纠偏路径：--osgb <成果目录>。
工具会读成果根目录的 metadata.xml，把 SRSOrigin（如 EPSG:4548 的高斯平面坐标）用 PROJ
正解成 WGS84 原点，但瓦片顶点仍是相对原点的平面偏移量，被直接当作原点的东/北坐标使用，
因此带三类误差：子午线收敛角（约 1.9 m/km）、投影比例尺（3 mm/km）、切平面与椭面的曲率差
（r²/2R，7 km 处约 4 m 竖向）。网格顶点改不了，这里在转换后给每个瓦片节点写一个以自身
中心为锚点的 transform（该点的真实 ECEF，旋转取平面偏移到 ECEF 的局部映射），把三类误差
一次性消掉。
"""

import argparse
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
import shapefile

A = 6378137.0
E2 = 6.6943799901413165e-3
K_LAT = 1.57891e-7   # 工具常数：rad -> m 的倒数（子午向）
K_LON = 1.56785e-7   # 工具常数：rad -> m 的倒数（东西向，再乘 cos(中心纬度)）

# 中间 SHP 的顶点是预畸变后的 WGS84 经纬度，prj 必须照此声明
WGS84_PRJ = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
             'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
             'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')
D2R = math.pi / 180.0
R2D = 180.0 / math.pi

# 转换器默认位置与可用性判断放在 task_spec 里，GUI/Web 界面共用同一套判断
from task_spec import SHP_BUILDING_STYLES, default_bat, guess_height_field, read_fields, resolve_engine  # noqa: E402


def ecef(lon, lat, h):
    """大地坐标 -> ECEF（numpy 广播）"""
    lam = np.radians(lon)
    phi = np.radians(lat)
    sp, cp = np.sin(phi), np.cos(phi)
    n = A / np.sqrt(1.0 - E2 * sp * sp)
    return np.stack(
        [(n + h) * cp * np.cos(lam), (n + h) * cp * np.sin(lam), (n * (1.0 - E2) + h) * sp],
        axis=-1,
    )


def enu_basis(lon0, lat0):
    """切平面原点的地东/地北/天顶单位向量"""
    lam, phi = lon0 * D2R, lat0 * D2R
    sl, cl, sp, cp = math.sin(lam), math.cos(lam), math.sin(phi), math.cos(phi)
    east = np.array([-sl, cl, 0.0])
    north = np.array([-sp * cl, -sp * sl, cp])
    up = np.array([cp * cl, cp * sl, sp])
    return east, north, up


def ecef_to_geodetic(x, y, z):
    """ECEF -> 大地经纬度与椭球高（Bowring 闭式解，迭代一次即够）"""
    lam = math.atan2(y, x)
    p = math.hypot(x, y)
    phi = math.atan2(z, p * (1.0 - E2))
    for _ in range(3):
        sp = math.sin(phi)
        n = A / math.sqrt(1.0 - E2 * sp * sp)
        h = p / math.cos(phi) - n
        phi = math.atan2(z, p * (1.0 - E2 * n / (n + h)))
    sp = math.sin(phi)
    n = A / math.sqrt(1.0 - E2 * sp * sp)
    return lam * R2D, phi * R2D, p / math.cos(phi) - n


def tool_forward(lon_w, lat_w, z_w, lon0, lat0, c_shift):
    """按工具的实际算法，把预畸变坐标正算回 ECEF，用于自校验"""
    x = np.radians(lon_w - lon0) / K_LON * math.cos(lat0 * D2R)
    y = np.radians(lat_w - lat0) / K_LAT
    east, north, up = enu_basis(lon0, lat0)
    origin = ecef(lon0, lat0, -c_shift)
    return (
        origin[..., 0] + x * east[0] + y * north[0] + z_w * up[0],
        origin[..., 1] + x * east[1] + y * north[1] + z_w * up[1],
        origin[..., 2] + x * east[2] + y * north[2] + z_w * up[2],
    )


def read_shapes(reader, bbox, limit, hi, classification=None):
    """按 bbox / limit 取要素，返回 (rings列表, 楼高列表)"""
    rings, heights = [], []
    for shape_rec in reader.iterShapeRecords():
        shp, rec = shape_rec.shape, shape_rec.record
        if shp.shapeType not in (5, 15, 25):
            continue
        parts = list(shp.parts) + [len(shp.points)]
        outer = []
        for i in range(len(parts) - 1):
            seg = shp.points[parts[i]:parts[i + 1]]
            if not seg:
                continue
            if bbox and (
                max(p[0] for p in seg) < bbox[0]
                or min(p[0] for p in seg) > bbox[2]
                or max(p[1] for p in seg) < bbox[1]
                or min(p[1] for p in seg) > bbox[3]
            ):
                continue
            outer.append(seg)
        if not outer:
            continue
        h = rec[hi]
        rings.append(outer)
        heights.append(h)
        if classification is not None:
            functions, classify = classification
            functions.append(classify(rec, outer))
        if limit and len(rings) >= limit:
            break
    return rings, heights


def dem_sampler(path, nodata_fallback=None):
    """返回按 (lon,lat) 数组批量采样高程的函数（栅格最近邻）

    输入 lon/lat 是 WGS84 经纬度：DEM 是投影坐标系时先变换到 DEM 的 CRS 再查像元；
    像元定位用完整仿射逆变换（含旋转/剪切项），不能只拿 a/e 两个对角项。
    数据读完立即关闭数据源，不把文件句柄留到进程结束。

    nodata_fallback 为 None 时用有效像元的中位数补洞。不能直接拿掩膜数组当普通数组：
    np.asarray(masked) 取到的是底层填充值（DEM 里常见 32767），楼底会被抬到三万米，
    z 范围一旦离谱，后面 z 非负抬升、根节点平移全都跟着错。
    """
    import rasterio
    from rasterio.warp import transform as warp_transform

    with rasterio.open(path) as src:
        data = np.ma.asarray(src.read(1, masked=True), dtype=np.float64)
        t = src.transform
        nodata = src.nodata
        crs = src.crs
        width, height = src.width, src.height
    inv = ~t
    print(f"DEM: {os.path.basename(path)} size={width}x{height} "
          f"res={abs(t.a):.6g}x{abs(t.e):.6g} nodata={nodata} crs={crs}")
    # 无 CRS 时沿用旧行为（当作 WGS84 经纬度）；非 4326 的地理系也要变换
    need_warp = crs is not None and not (crs.is_geographic and crs.to_epsg() == 4326)

    def sample(lons, lats):
        xs = np.asarray(lons, dtype=np.float64)
        ys = np.asarray(lats, dtype=np.float64)
        if need_warp:
            wx, wy = warp_transform("EPSG:4326", crs,
                                    xs.ravel().tolist(), ys.ravel().tolist())
            xs = np.asarray(wx, dtype=np.float64).reshape(xs.shape)
            ys = np.asarray(wy, dtype=np.float64).reshape(ys.shape)
        cols = np.floor(inv.a * xs + inv.b * ys + inv.c).astype(np.int64)
        rows = np.floor(inv.d * xs + inv.e * ys + inv.f).astype(np.int64)
        ok = (cols >= 0) & (cols < width) & (rows >= 0) & (rows < height)
        vals = np.ma.filled(data[rows[ok], cols[ok]].astype(np.float64), np.nan)
        if nodata is not None:
            vals[vals == float(nodata)] = np.nan
        out = np.full(xs.shape, np.nan)
        out[ok] = vals
        good = np.isfinite(out)
        if nodata_fallback is None:
            fallback = float(np.median(out[good])) if good.any() else 0.0
        else:
            fallback = float(nodata_fallback)
        holes = int((~good).sum())
        if holes:
            print(f"DEM 采样：{holes} 个点落在 nodata/范围外，按 {fallback:.2f} m 补齐")
        return np.where(good, out, fallback)

    return sample


def prep(shp_path, out_base, height_field, dem_path, geoid_offset, bbox, limit, margin):
    reader = shapefile.Reader(shp_path)
    fields = [f[0] for f in reader.fields[1:]]
    if height_field not in fields:
        raise SystemExit(f"字段 {height_field} 不存在，可用字段: {fields}")
    hi = fields.index(height_field)

    rings, heights = read_shapes(reader, bbox, limit, hi)
    if not rings:
        raise SystemExit("没有取到任何面要素")
    flat_lon = np.array([p[0] for r in rings for seg in r for p in seg])
    flat_lat = np.array([p[1] for r in rings for seg in r for p in seg])
    print(f"要素 {len(rings)} 个，顶点 {flat_lon.size} 个")

    ground = np.zeros(flat_lon.size)
    if dem_path:
        raw = dem_sampler(dem_path)(flat_lon, flat_lat)
        ground = raw + geoid_offset
        print(f"DEM 采样：min={raw.min():.1f} max={raw.max():.1f} "
              f"geoid_offset={geoid_offset:+.1f} -> 椭球高 min={ground.min():.1f} max={ground.max():.1f}")

    # 定点迭代：预畸变后的 bbox 中心必须等于工具使用的切平面原点
    lon0 = 0.5 * (float(min(flat_lon)) + float(max(flat_lon)))
    lat0 = 0.5 * (float(min(flat_lat)) + float(max(flat_lat)))
    for it in range(1, 9):
        east, north, up = enu_basis(lon0, lat0)
        d = ecef(flat_lon, flat_lat, ground) - ecef(lon0, lat0, 0.0)
        E = d[..., 0] * east[0] + d[..., 1] * east[1] + d[..., 2] * east[2]
        N = d[..., 0] * north[0] + d[..., 1] * north[1] + d[..., 2] * north[2]
        U = d[..., 0] * up[0] + d[..., 1] * up[1] + d[..., 2] * up[2]
        lon_w = lon0 + np.degrees(E * K_LON / math.cos(lat0 * D2R))
        lat_w = lat0 + np.degrees(N * K_LAT)
        clon = 0.5 * (float(lon_w.min()) + float(lon_w.max()))
        clat = 0.5 * (float(lat_w.min()) + float(lat_w.max()))
        drift = math.hypot((clon - lon0) * math.cos(lat0 * D2R), clat - lat0) * 111320.0
        print(f"原点迭代 {it}: lon0={lon0:.8f} lat0={lat0:.8f} 中心偏差={drift:.3f} m")
        if drift < 0.001:
            break
        lon0, lat0 = clon, clat

    c_shift = max(0.0, math.floor(-U.min()) + margin)
    z_w = U + c_shift

    # 自校验：预畸变坐标按工具算法正算回 ECEF，与真实位置比较
    idx = np.linspace(0, flat_lon.size - 1, min(2000, flat_lon.size)).astype(int)
    bx, by, bz = tool_forward(lon_w[idx], lat_w[idx], z_w[idx], lon0, lat0, c_shift)
    truth = ecef(flat_lon[idx], flat_lat[idx], ground[idx])
    err = np.linalg.norm(np.stack([bx - truth[..., 0], by - truth[..., 1], bz - truth[..., 2]]), axis=0)
    naive_e = np.radians(flat_lon[idx] - lon0) / K_LON * math.cos(lat0 * D2R)
    naive_n = np.radians(flat_lat[idx] - lat0) / K_LAT
    naive_err = np.hypot(naive_e - E[idx], naive_n - N[idx])
    print(f"偏移最大 {naive_err.max():.1f} 米，已纠偏，残差 max={err.max():.6f} 米")

    out_shp = out_base + ".shp"
    for ext in ("shp", "shx", "dbf"):
        p = out_base + "." + ext
        if os.path.exists(p):
            os.remove(p)
    w = shapefile.Writer(out_base, shapeType=shapefile.POLYGONZ)
    w.field(height_field, "N", 18, 8)
    pos = 0
    for segs, h in zip(rings, heights):
        if h is None:
            raise SystemExit("高度字段读取失败（DBF 字段数与预期不符）")
        out_segs, first_z = [], None
        for seg in segs:
            ring = []
            for k, p in enumerate(seg):
                z = float(z_w[pos + k])
                if first_z is None:
                    first_z = z
                ring.append((float(lon_w[pos + k]), float(lat_w[pos + k]), z))
            out_segs.append(ring)
            pos += len(seg)
        w.polyz(out_segs)
        w.record(first_z + float(h))
    w.close()

    # 中间 SHP 的顶点坐标已经是 WGS84 经纬度（预畸变后的 lon'/lat'），prj 必须照此声明。
    # 照抄原 SHP 的 prj 会把「度」当成高斯平面米再转一次投影，产物直接飞掉。
    with open(out_base + ".prj", "w", encoding="ascii") as gh:
        gh.write(WGS84_PRJ)

    info = {
        "lon0": lon0, "lat0": lat0, "C": c_shift, "transform_height": -c_shift,
        "z_min": float(z_w.min()), "z_max": float(z_w.max()),
        "height_field": height_field, "features": len(rings), "vertices": int(flat_lon.size),
        "dem": dem_path or None, "geoid_offset": geoid_offset,
        "residual_max_m": float(err.max()),
    }
    print(f"输出 {out_shp}  C={c_shift}  z范围=[{z_w.min():.2f}, {z_w.max():.2f}]")
    return out_shp, info


def _is_ascii(path):
    return str(path).isascii()


def _non_ascii_desc(paths):
    """汇总路径里非 ASCII 字符的类别与示例，供日志措辞使用。

    区分中文、全角符号与其他非 ASCII（emoji、重音字母等），
    日志按实际检测到的类别描述，不一律说成中文。
    """
    chars = []
    for p in paths:
        for c in str(p):
            if not c.isascii() and c not in chars:
                chars.append(c)
    if not chars:
        return None

    def is_cjk(c):
        return "\u4e00" <= c <= "\u9fff" or "\u3400" <= c <= "\u4dbf"

    def is_fullwidth(c):
        return "\u3000" <= c <= "\u303f" or "\uff00" <= c <= "\uffef"

    kinds = []
    if any(is_cjk(c) for c in chars):
        kinds.append("中文字符")
    if any(is_fullwidth(c) for c in chars):
        kinds.append("全角符号")
    if any(not is_cjk(c) and not is_fullwidth(c) for c in chars):
        kinds.append("其他非 ASCII 字符")
    return "、".join(kinds), "".join(chars[:8])


def _link_dir(src, link):
    """给目录建 junction：输工具一个纯 ASCII 的别名，数据不拷、位置不变。

    Windows 上 mklink /J 不需要管理员权限；非 NTFS 或已存在则返回 None。
    只用于输出目录：新版 _3dtile.exe 会把输入 junction 规范化成真实路径，
    含中文时 osgDB 全部「file not found」（详见 _mirror_tree），输入不再走 junction。
    """
    if os.name != "nt" or os.path.exists(link):
        return None
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", link, src],
                       capture_output=True, check=False)
    except OSError:
        return None
    return link if os.path.isdir(link) else None


def _mirror_tree(src, dst):
    """把 src 整棵镜像成一份纯 ASCII 路径的副本：目录真实创建，文件优先硬链接。

    为什么输入不用 junction：现役 _3dtile.exe 会把传入路径规范化成“真实路径”
    再交给 osgDB（带长路径前缀的中文原路径），中文经 ANSI 转码后打不开，
    每个瓦片都报「Error reading file: file not found」但退出码仍是 0——
    目录能枚举（所以骨架照建），42k 个 osgb 一个都读不进去。
    硬链接路径本身就是最终路径，不会被解析穿透；链接不占额外空间，
    删镜像不碰原文件。跨盘或文件系统不支持时逐文件退化为复制。
    """
    n_link, n_copy = 0, 0
    for dirpath, _, filenames in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        target = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(target, exist_ok=True)
        for name in filenames:
            s, d = os.path.join(dirpath, name), os.path.join(target, name)
            try:
                os.link(s, d)           # 同盘：零拷贝，工具读它就是读原文件
                n_link += 1
            except OSError:
                shutil.copy2(s, d)      # 跨盘 / 链接不支持：老实复制
                n_copy += 1
    return n_link, n_copy


def _ascii_scratch(out_dir, extra_drives=()):
    """找一个可写且全 ASCII 的临时目录。extra_drives 里的盘优先——
    OSGB 镜像要同盘才硬链接得成，输入所在盘排在输出盘前面。
    顺序上优先系统 TEMP（一般在用户目录里），输盘/出盘卷根只做兜底，
    避免随便往盘根写目录。"""
    out_abs = os.path.abspath(out_dir)
    drive = os.path.splitdrive(out_abs)[0]
    cands = [os.path.join(tempfile.gettempdir(), "_3dtiles_tmp")]
    for d in extra_drives:
        if d and d != os.path.splitdrive(cands[0])[0]:
            cands.append(os.path.join(d + os.sep, "_3dtiles_tmp"))
    cands.append(os.path.join(os.path.dirname(out_abs), "_3dtiles_tmp"))
    if drive and drive not in extra_drives:
        cands.append(os.path.join(drive + os.sep, "_3dtiles_tmp"))
    for base in cands:
        if not _is_ascii(base):
            continue
        try:
            os.makedirs(base, exist_ok=True)
            probe = os.path.join(base, "probe.tmp")
            with open(probe, "wb") as fh:
                fh.write(b"1")
            os.remove(probe)
            return tempfile.mkdtemp(prefix="run_", dir=base)
        except OSError:
            continue
    return None


def _merge_tree(src, dst):
    """把 src 下的内容搬进已存在的 dst（同名覆盖）"""
    for name in os.listdir(src):
        s, d = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(s):
            os.makedirs(d, exist_ok=True)
            _merge_tree(s, d)
        else:
            if os.path.exists(d):
                os.remove(d)
            shutil.move(s, d)


def _run_tool(bat, fmt, in_path, out_dir, extra_args):
    cmd = [bat, "-f", fmt, "-i", in_path, "-o", out_dir] + extra_args
    print("运行:", " ".join(cmd))
    # _3dtile.exe 由 GUI/pythonw 无控制台拉起时，直接往 CON 设备写日志，
    # 继承的管道里什么都看不到——用户在界面日志里只看到“假成功”。
    # 这里把输出接到自己的管道再逐行转发，GUI / CLI / Web 都能看到它的报错。
    # 它按 ANSI(GBK) 控制台写字节流，按本机代码页解码。
    enc = "mbcs" if os.name == "nt" else "utf-8"
    p = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT)
    if p.stdout is not None:
        for raw in p.stdout:
            print("  " + raw.decode(enc, "replace").rstrip(), flush=True)
    rc = p.wait()
    if rc != 0:
        if rc in (3221225786, -1073741510):  # 0xC000013A STATUS_CONTROL_C_EXIT
            print("[失败] 转换器被 Ctrl+C 或关闭其控制台窗口中断（退出码 3221225786）。"
                  "请重新运行，转换期间不要关闭命令行窗口或按 Ctrl+C。", flush=True)
        raise SystemExit(f"转换失败，退出码 {rc}")


def convert(bat, fmt, in_path, out_dir, extra_args):
    """调用转换工具。

    工具内部用 SQLite 写 attributes.db、用 GDAL 读 SHP、用 osgDB 读 OSGB，走的是
    ANSI 路径：输入/输出目录里有中文时：SHP 是属性库建不出（日志骂一句退出码仍
    0），OSGB 是每个 osgb 都 file not found（同样退出码 0、只留一堆空目录骨架）。
    所以路径带非 ASCII 字符时：输入镜像成同盘硬链接（_mirror_tree），输出在
    ASCII 时直接写实目录，输出也只有非 ASCII 时才走 junction。
    """
    os.makedirs(out_dir, exist_ok=True)
    in_abs, out_abs = os.path.abspath(in_path), os.path.abspath(out_dir)
    if _is_ascii(in_abs) and _is_ascii(out_abs) and _is_ascii(bat):
        _run_tool(bat, fmt, in_path, out_dir, extra_args)
        return

    kind, sample = _non_ascii_desc([in_abs, out_abs, bat]) or ("非 ASCII 字符", "")
    print(f"检测到路径含{kind}（如「{sample}」），已自动转换为工具可用的 ASCII 路径运行（工具只认 ANSI 路径）…")
    in_drive = os.path.splitdrive(in_abs)[0]
    stage = _ascii_scratch(out_abs, extra_drives=(in_drive,))
    if stage is None:
        raise SystemExit("找不到可写的 ASCII 临时目录；请把输入和输出都放到纯英文路径下重跑")
    links = []
    try:
        src = in_abs
        if not _is_ascii(in_abs):
            if fmt == "shape":
                src_dir = os.path.join(stage, "in")
                os.makedirs(src_dir, exist_ok=True)
                # 中间 SHP 也改成纯 ASCII 文件名，别把非 ASCII 字符带进临时目录
                for ext in ("shp", "shx", "dbf", "prj", "cpg"):
                    p = os.path.splitext(in_abs)[0] + "." + ext
                    if os.path.exists(p):
                        shutil.copy2(p, os.path.join(src_dir, "input." + ext))
                src = os.path.join(src_dir, "input.shp")
            else:
                mirror = os.path.join(stage, "in")
                print("OSGB 输入镜像到 ASCII 临时目录（硬链接，不复制数据，不影响原文件）…")
                n_link, n_copy = _mirror_tree(in_abs, mirror)
                tail = f"，跨盘复制 {n_copy} 个" if n_copy else ""
                print(f"镜像完成：硬链接 {n_link} 个文件{tail}")
                src = mirror

        if _is_ascii(out_abs):
            # 输出路径本身是 ASCII：直接写真实输出目录，不绕道
            _run_tool(bat, fmt, src, out_abs, extra_args)
        else:
            stage_out = _link_dir(out_abs, os.path.join(stage, "out"))
            if stage_out is not None:
                links.append(stage_out)
                _run_tool(bat, fmt, src, stage_out, extra_args)
            else:
                stage_out = os.path.join(stage, "out")
                os.makedirs(stage_out, exist_ok=True)
                _run_tool(bat, fmt, src, stage_out, extra_args)
                _merge_tree(stage_out, out_dir)
    finally:
        for link in links:
            try:
                os.rmdir(link)      # junction 只删链接，不碰真实目录
            except OSError:
                pass
        shutil.rmtree(stage, ignore_errors=True)   # 硬链接树只删链接，原数据不动


def _bv_diag(bv):
    """包围盒/region/sphere 的对角线长度（米），用来标定 geometricError。"""
    if not isinstance(bv, dict):
        return 0.0
    if "box" in bv:
        box = bv["box"]
        if not isinstance(box, list) or len(box) != 12:
            return 0.0
        half = [math.sqrt(sum(box[3 + 3 * i + j] ** 2 for j in range(3))) for i in range(3)]
        return 2.0 * math.sqrt(sum(h * h for h in half))
    if "sphere" in bv:
        sph = bv["sphere"]
        return 2.0 * float(sph[3]) if isinstance(sph, list) and len(sph) == 4 else 0.0
    if "region" in bv:
        reg = bv["region"]
        if not isinstance(reg, list) or len(reg) != 6:
            return 0.0
        w, s, e, n = (math.degrees(reg[0]), math.degrees(reg[1]),
                      math.degrees(reg[2]), math.degrees(reg[3]))
        lat_c = 0.5 * (s + n)
        dx = (e - w) * 111320.0 * math.cos(math.radians(lat_c))
        dy = (n - s) * 110540.0
        dz = abs(reg[5] - reg[4])
        return math.sqrt(dx * dx + dy * dy + dz * dz)
    return 0.0


def _iter_tilesets(out_dir):
    for root, _, files in os.walk(out_dir):
        for name in files:
            if name.lower().endswith(".json"):
                yield os.path.join(root, name)


def _nodes(ts):
    """深度优先遍历 tileset 里所有节点（含 root）。"""
    stack = [ts.get("root")]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        yield node
        stack.extend(node.get("children") or [])


def apply_ge_scale(out_dir, factor, quiet=False):
    """把整个产物里所有 geometricError 乘同一个系数。

    为什么可以统一乘：工具的 GE 是按层递减的（354 → 177 → 85），乘一个常数不改
    层间比例、不改 LOD 跳转的相对顺序，只把「切到下一级」的距离一起推远。
    不改层间比例就不用动包围盒，也不会让远处白白多请求瓦片。
    """
    if abs(factor - 1.0) < 1e-6:
        return 0
    n = 0
    for path in _iter_tilesets(out_dir):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                ts = json.load(fh)
        except (OSError, ValueError):
            continue
        changed = False
        top = ts.get("geometricError")
        if isinstance(top, (int, float)) and top > 0:
            ts["geometricError"] = round(top * factor, 3)
            changed = True
        for node in _nodes(ts):
            ge = node.get("geometricError")
            if isinstance(ge, (int, float)) and ge > 0:
                node["geometricError"] = round(ge * factor, 3)
                changed = True
        if changed:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(ts, fh)
            n += 1
    if not quiet:
        # 应用后重新取「无 content 节点」的最小 GE，它决定了用户能感知的可见距离：
        # 打印结果（多少公里开始出图）而不是 ×64 这种内部系数
        mi = _min_empty_ge(out_dir)
        if mi:
            km = mi * M_PER_GE / 1000.0
            print(f"显示距离已标定：相机进入数据约 {km:g} km 范围开始出现瓦片")
        else:
            print(f"已调整 {n} 个 tileset.json 的显示距离")
    return n


# Cesium 屏幕误差模型：sse = ge*屏高/(距离*2tan(fov/2))，默认屏高 1080、
# 垂直 fov 60°、最大屏幕误差 16 像素，于是某级瓦片只在 ge*58.46 米 以内才被请求。
M_PER_GE = 1080.0 / (16.0 * 2.0 * math.tan(math.radians(30.0)))

# 自动标定的目标距离 = 数据对角线 × 这个系数。
# 1.0 表示「模型差不多充满视野时开始出图」；调大更早可见但也更卡，调小反之。
VISIBLE_RATIO = 1.0


def _min_empty_ge(out_dir):
    """所有「没有 content 的节点」里最小的 geometricError。

    这些节点不细化就什么都不画，它们才是「飞多远开始出图」的约束；有 content
    的叶子节点不被请求也只是少画一块，不会整片空白。
    """
    min_ge = None
    for path in _iter_tilesets(out_dir):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                other = json.load(fh)
        except (OSError, ValueError):
            continue
        for node in _nodes(other):
            if node.get("content"):
                continue
            ge = node.get("geometricError")
            if isinstance(ge, (int, float)) and ge > 0:
                min_ge = ge if min_ge is None else min(min_ge, ge)
    return min_ge


def ge_scale_for_distance(out_dir, meters):
    """让「无 content 节点」在 meters 米外就触发细化，返回需要的放大倍数。"""
    min_ge = _min_empty_ge(out_dir)
    if not min_ge or meters <= 0:
        return 1.0
    return max(0.1, min(1000.0, float(meters) / (float(min_ge) * M_PER_GE)))


def auto_ge_scale(out_dir, cap=64.0):
    """算出该把 geometricError 放大多少倍。

    Cesium 的规则是 sse = ge * 屏高 / (距离 * 2tan(fov/2))，默认屏高 1080、
    垂直 fov 60°（2tan30°≈1.155）、阈值 16，即某级只在 ge*58.4 米 以内才会被
    请求。关键约束落在「没有 content 的中间节点」上：它们不细化就什么都不画，
    因此这些节点的 ge 必须跟数据范围相称，否则远处整片空白（典型现象：必须
    放大到几公里内才看到楼）。

    目标：相机距离≈VISIBLE_RATIO 倍数据对角线时开始出图。1.0 表示「模型
    差不多充满视野时就该出来」；再远只是屏幕上一个点，继续请求瓦片只会
    白花带宽和帧数（表现就是卡）。
    """
    entry = os.path.join(out_dir, "tileset.json")
    try:
        with open(entry, "r", encoding="utf-8") as fh:
            ts = json.load(fh)
    except (OSError, ValueError):
        return 1.0
    diag = _bv_diag((ts.get("root") or {}).get("boundingVolume"))
    if diag <= 0:
        return 1.0
    target = diag * VISIBLE_RATIO / M_PER_GE
    min_ge = _min_empty_ge(out_dir)
    if not min_ge:
        return 1.0
    return max(1.0, min(cap, target / float(min_ge)))


def patch(tileset_json, info):
    with open(tileset_json, "r", encoding="utf-8") as fh:
        ts = json.load(fh)
    root = ts.get("root")
    if not isinstance(root, dict):
        raise SystemExit(f"{tileset_json} 结构异常：没有 root 节点")
    t = root.get("transform")
    if not isinstance(t, list) or len(t) != 16:
        raise SystemExit(
            f"{tileset_json} 的 root 没有 16 元 transform：转换工具这次没写根节点锚点。"
            "最常见的原因就是路径含中文/特殊字符（工具内部 SQLite 建不出 attributes.db，"
            "日志报 Failed to open attribute database，但退出码仍是 0）。\n"
            "处理：把输入 SHP 和输出目录都放到纯英文路径下重跑（如 D:\\tiles\\shenzhen），"
            "或用 --engine native 绕过这个工具。")
    got_lon, got_lat, got_h = ecef_to_geodetic(t[12], t[13], t[14])
    d = math.hypot((got_lon - info["lon0"]) * math.cos(math.radians(info["lat0"])), got_lat - info["lat0"]) * 111320.0
    print(f"工具实际原点 lon={got_lon:.8f} lat={got_lat:.8f} h={got_h:.3f}  与假设差 {d:.3f} m")
    if d > 1.0:
        raise SystemExit("原点不自洽，检查预畸变或 bbox 是否被工具改写")

    lon0, lat0, c_shift = info["lon0"], info["lat0"], info["C"]
    h = -c_shift
    old = [t[12], t[13], t[14]]
    # 平移必须与 ecef() 同源：内联重算漏过 z 分量的 +h 项，整组瓦片会被抬高 C·sin²φ
    t[12], t[13], t[14] = ecef(lon0, lat0, h)
    with open(tileset_json, "w", encoding="utf-8") as fh:
        json.dump(ts, fh)
    chk_lon, chk_lat, chk_h = ecef_to_geodetic(t[12], t[13], t[14])
    print(f"根 transform 平移: {[round(float(v), 3) for v in old]} -> "
          f"{[round(float(v), 3) for v in (t[12], t[13], t[14])]}")
    print(f"改写后原点 h={chk_h:.3f} m（目标 {-c_shift:.3f}）")
    if abs(chk_h + c_shift) > 0.01:
        raise SystemExit("改写后原点高度不自洽")


# ------------------------------------------------------------------ OSGB 路线


def _nums(text):
    return [float(v) for v in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text or "")]


def read_osgb_metadata(dir_path, srs=None, origin=None):
    """解析 OSGB 成果根目录的 metadata.xml，给出 SRS、平面原点与对应的 WGS84 原点。

    kind = projected：SRS 是投影坐标系（CGCS2000 高斯、UTM 等），瓦片顶点是相对原点的平面
                     偏移，需要逐瓦片纠偏；
    kind = enu      ：SRS 写成 ENU:xx,yy，顶点本来就在切平面上，没有投影畸变；
    kind = geographic：SRS 是经纬度系，工具按度数直接处理，纠偏逻辑不适用；
    kind = None     ：没有 metadata.xml 也读不出坐标系，只能沿用工具结果。
    """
    meta = {"kind": None, "crs": None, "origin": [0.0, 0.0, 0.0],
            "lon0": None, "lat0": None, "h0": None, "source": "", "srs": ""}
    path = os.path.join(dir_path, "metadata.xml")
    if os.path.exists(path):
        try:
            node = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise SystemExit(f"{path} 解析失败：{exc}")
        srs_text = (node.findtext("SRS") or "").strip()
        origin = _nums(node.findtext("SRSOrigin")) or origin
        meta["source"] = os.path.basename(path)
    else:
        srs_text = (srs or "").strip()
        meta["source"] = "--srs/--origin" if srs_text else ""
    if not srs_text:
        if os.path.exists(path):
            raise SystemExit(f"{path} 里没有 SRS 标签")
        raise SystemExit(f"{dir_path} 下没有 metadata.xml；如确需转换，用 --srs EPSG:4548 "
                         f"--origin x,y,z 指定坐标系与原点（产物位置不做纠偏）")
    if origin is None or len(origin) < 2:
        raise SystemExit("SRSOrigin 缺失或格式不对，应为 x,y,z")
    origin = (origin + [0.0])[:3]
    meta["origin"] = origin
    meta["srs"] = srs_text

    head, _, tail = srs_text.partition(":")
    if head.strip().upper() == "ENU":
        meta.update(kind="enu", lon0=origin[0], lat0=origin[1], h0=origin[2])
        print(f"OSGB SRS=ENU（{tail.strip()}），顶点已是切平面坐标，不做纠偏；"
              f"原点 lon={origin[0]:.6f} lat={origin[1]:.6f} h={origin[2]:.3f}")
        return meta
    crs = ("EPSG:" + tail.strip()) if head.strip().upper() == "EPSG" else srs_text
    try:
        from pyproj import CRS

        crs_obj = CRS.from_user_input(crs)
    except Exception as exc:
        raise SystemExit(f"无法识别 SRS={srs_text}（pyproj: {exc}）")
    if crs_obj.is_geographic:
        meta.update(kind="geographic", lon0=origin[0], lat0=origin[1], h0=origin[2], crs=crs)
        print(f"OSGB SRS={srs_text} 是经纬度坐标系，不做纠偏；"
              f"原点 lon={origin[0]:.6f} lat={origin[1]:.6f} h={origin[2]:.3f}")
        return meta
    from pyproj import Transformer

    lon, lat = Transformer.from_crs(crs_obj, "EPSG:4326", always_xy=True).transform(origin[0], origin[1])
    meta.update(kind="projected", crs=crs, lon0=lon, lat0=lat, h0=origin[2])
    print(f"OSGB 原点：{srs_text} ({origin[0]:.3f}, {origin[1]:.3f}, {origin[2]:.3f}) "
          f"-> lon={lon:.8f} lat={lat:.8f} h={origin[2]:.3f}")
    return meta


def _mat4(rot, trans):
    m = np.eye(4)
    m[:3, :3] = rot
    m[:3, 3] = trans
    return m


def _mat_json(m):
    return [float(v) for v in m.T.reshape(16)]


def _mat_load(v):
    return np.array(v, dtype=float).reshape(4, 4).T


def _bv_center(bv):
    for key in ("box", "sphere"):
        if key in bv:
            return np.array(bv[key][:3], dtype=float)
    return None


def _bv_corners(bv):
    """包围盒 8 个角点。工具的空产物会写半轴 1e+38 的“无界”占位盒，
    角点送进 pyproj 会变 inf，必须排除。"""
    box = bv.get("box")
    if not box or len(box) != 12:
        return []
    c = np.array(box[:3], dtype=float)
    axis = np.array(box[3:12], dtype=float).reshape(3, 3)
    if not (np.all(np.isfinite(c)) and np.all(np.isfinite(axis))):
        return []
    if np.abs(box[3:12]).max() > 1.0e9:   # 半轴超过一千公里：占位/无界盒，没有物理意义
        return []
    return [c + s[0] * axis[0] + s[1] * axis[1] + s[2] * axis[2]
            for s in itertools.product((1.0, -1.0), repeat=3)]


def patch_osgb(out_dir, meta, geoid_offset=0.0, sample=400):
    """给每个瓦片节点写入以其自身中心为锚点的 transform，消掉平面偏移带来的三类误差。"""
    from pyproj import Transformer

    tr = Transformer.from_crs(meta["crs"], "EPSG:4326", always_xy=True)
    e0, n0, z0 = meta["origin"]

    def geo(p):
        lon, lat = tr.transform(e0 + p[0], n0 + p[1])
        return lon, lat, z0 + p[2] + geoid_offset

    def anchor(p):
        # 旋转取「平面偏移 -> ECEF」雅可比的正交因子，把子午线收敛角一并带进瓦片内部，
        # 只用中心点的 ENU 姿态会在百米级瓦片上留下十分之一米量级的误差。
        lon, lat, h = geo(p)
        q = ecef(lon, lat, h)
        step = np.eye(3)
        jac = np.column_stack([(ecef(*geo(p + step[:, k])) - q) for k in range(3)])
        u, _, vt = np.linalg.svd(jac)
        rot = u @ vt
        if np.linalg.det(rot) < 0:
            rot = u @ np.diag([1.0, 1.0, -1.0]) @ vt
        return _mat4(rot, q - rot @ p)

    root_json = os.path.join(out_dir, "tileset.json")
    if not os.path.exists(root_json):
        raise SystemExit(f"没找到 {root_json}")
    tool_mat = None
    stack = [(root_json, np.eye(4))]
    seen, files, nodes, corners, region_only = set(), 0, 0, [], 0
    while stack:
        path, abs_in = stack.pop()
        real = os.path.normcase(os.path.realpath(path))
        if real in seen:
            continue
        seen.add(real)
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        root = doc.get("root")
        if not isinstance(root, dict):
            continue
        files += 1
        if tool_mat is None:
            tool_mat = _mat_load(root.get("transform") or _mat_json(np.eye(4)))
        touched = [False]

        def visit(node, abs_parent):
            nonlocal nodes, region_only
            bv = node.get("boundingVolume") or {}
            center = _bv_center(bv)
            bad = (center is None
                   or not np.all(np.isfinite(center))
                   or np.abs(center).max() > 1.0e9)
            if bad:
                # region / 异常中心 / 占位盒：没有可用锚点，沿用父级变换
                region_only += 1
                mat = abs_parent
            else:
                nodes += 1
                mat = anchor(center)
                if not np.all(np.isfinite(mat)):
                    region_only += 1
                    mat = abs_parent
                else:
                    rel = np.linalg.inv(abs_parent) @ mat
                    if not np.allclose(rel, np.eye(4), atol=1e-10):
                        node["transform"] = _mat_json(rel)
                        touched[0] = True
                    if len(corners) < sample:
                        corners.extend((p, mat) for p in _bv_corners(bv))
            for child in node.get("children") or []:
                visit(child, mat)
            uri = str((node.get("content") or {}).get("uri") or "")
            if uri.lower().endswith(".json"):
                stack.append((os.path.normpath(os.path.join(os.path.dirname(path), uri.replace("\\", "/"))), mat))

        visit(root, abs_in)
        if touched[0]:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)

    if tool_mat is None:
        raise SystemExit(f"{root_json} 里没有 root 节点")
    before_h, before_v, after_h, after_v = [], [], [], []
    for p, mat in corners:
        lon, lat, h = geo(p)
        if not (math.isfinite(lon) and math.isfinite(lat) and math.isfinite(h)):
            continue
        truth = ecef(lon, lat, h)
        east, north, up = enu_basis(lon, lat)
        for m, hs, vs in ((tool_mat, before_h, before_v), (mat, after_h, after_v)):
            d = (m @ np.append(p, 1.0))[:3] - truth
            hs.append(math.hypot(d @ east, d @ north))
            vs.append(abs(d @ up))
    if not before_h:
        raise SystemExit("瓦片包围盒里没取到任何角点，检查产物结构")
    print(f"纠偏 {files} 个 tileset.json / {nodes} 个节点"
          + (f"，{region_only} 个 region 包围盒节点沿用父级" if region_only else ""))
    print(f"采样 {len(corners) // 8} 个瓦片角点：纠偏前水平最大 {max(before_h):.2f} m、"
          f"垂直最大 {max(before_v):.2f} m")
    print(f"纠偏后残差：水平最大 {max(after_h):.4f} m、垂直最大 {max(after_v):.4f} m")
    if max(after_h) > 0.5 or max(after_v) > 0.5:
        raise SystemExit("纠偏后残差超过 0.5 m，检查 SRS 与高程基准是否正确")
    return {"files": files, "nodes": nodes,
            "before_max_m": max(before_h + before_v), "after_max_m": max(after_h + after_v)}


SHP_TOOL_ARGS = "--height Height --enable-lod --enable-simplify"
OSGB_TOOL_ARGS = "--enable-simplify"


def report(out_dir):
    tiles = [f for _, _, fs in os.walk(out_dir) for f in fs
             if f.lower().endswith((".b3dm", ".glb"))]
    fmt = "glb / 3D Tiles 1.1" if any(f.lower().endswith(".glb") for f in tiles) \
        else "b3dm / 3D Tiles 1.0"
    if not _self_check(out_dir):
        # 自检失败必须以非零退出码结束，否则 GUI/Web 会把坏产物当成「完成」
        raise SystemExit(
            f"自检未通过：产物缺失或异常（{len(tiles)} 个瓦片内容，输出 {out_dir}）。"
            "这些问题会让 Cesium 只请求 tileset.json 而不加载瓦片；"
            "可单独运行 python check_tileset.py \"输出目录\" 看完整报告")
    print(f"完成：{len(tiles)} 个瓦片内容（{fmt}），输出 {out_dir}")
    print("把输出目录放进任意静态服务，图层地址就是该目录下的 tileset.json")


def _self_check(out_dir):
    """收尾自检：JSON 可解析、包围盒非退化、所有 content.uri 都指向存在的文件。"""
    ts = os.path.join(out_dir, "tileset.json")
    if not os.path.isfile(ts):
        print(f"自检：缺少 {ts}，转换没有真正产出瓦片集")
        return False
    try:
        import check_tileset
    except Exception:
        print("自检：check_tileset 模块不可用，跳过结构检查")
        return True
    problems, stats = [], {"tilesets": 0, "nodes": 0, "contents": 0, "missing": 0,
                           "versions": set(), "ext": set()}
    check_tileset.walk(ts, problems, stats)
    uniq = list(dict.fromkeys(problems))
    print(f"自检：{stats['tilesets']} 个 tileset.json / {stats['contents']} 个内容文件"
          + (f"，{len(uniq)} 处异常" if uniq else "，缺失 0，结构正常"))
    for p in uniq[:5]:
        print("  - " + p)
    return not uniq


def _assert_tool_output(out_dir):
    """工具「退出码 0 但一个瓦片都没转出来」的兜底自检。

    _3dtile.exe 读不了输入时不报错也不给非零码：建一堆空目录骨架、写一个
    半轴 1e+38 的占位根节点就收工。放任下去，纠偏阶段会在 enu_basis() 炸出
    math domain error，报错位置与真实原因隔着一整层。这里提前把话说清楚。
    """
    problems = []
    root_json = os.path.join(out_dir, "tileset.json")
    if not os.path.isfile(root_json):
        problems.append(f"缺 {root_json}")
    else:
        try:
            with open(root_json, "r", encoding="utf-8") as fh:
                root = json.load(fh).get("root") or {}
        except ValueError as exc:
            problems.append(f"tileset.json 解析失败：{exc}")
        else:
            if not (root.get("children") or (root.get("content") or {}).get("uri")):
                problems.append("根节点既没有 children 也没有 content")
    tiles = [f for _, _, fs in os.walk(out_dir) for f in fs
             if f.lower().endswith((".b3dm", ".glb"))]
    if problems or not tiles:
        detail = "；".join(problems) or f"只找到 {len(tiles)} 个瓦片内容文件"
        raise SystemExit(
            f"转换器返回了 0（没报错），但一个瓦片都没写出来（{detail}）。\n"
            "往上翻日志找它的实际输出，按行内关键词判断：\n"
            "  - 大量「Error reading file …: file not found」= 输入文件没读成\n"
            "    （路径含中文时本脚本已自动做硬链接镜像规避；仍出现请回贴日志）\n"
            "  - 「Failed to open attribute database」= 输出路径含中文致 SQLite 建库失败\n"
            "  - 其他报错按具体内容排查")


def main_osgb(args):
    if not os.path.isdir(args.osgb):
        raise SystemExit(f"找不到 OSGB 目录 {args.osgb}")
    if not os.path.isdir(os.path.join(args.osgb, "Data")):
        raise SystemExit(f"{args.osgb} 下没有 Data\\ 目录，不是标准 OSGB 成果结构")
    if os.name != "nt":
        # 上游只发 Windows 二进制，容器/Linux 里连累读取数据的 osgb2glb 都没有
        raise SystemExit("OSGB 只能用 Windows 的 _3dtile.exe，当前系统没有这套二进制；"
                         "容器镜像只做 SHP 白模，OSGB 请在 Windows 便携包里转")
    meta = read_osgb_metadata(args.osgb, args.srs, _nums(args.origin) if args.origin else None)
    convert(args.bat, "osgb", args.osgb, args.out, (args.tool_args or OSGB_TOOL_ARGS).split())
    _assert_tool_output(args.out)
    if args.no_geo_fix:
        print("--no-geo-fix：跳过瓦片锚点纠偏")
    elif meta["kind"] != "projected":
        print(f"SRS 类型 {meta['kind'] or '未知'}，无需纠偏")
    else:
        print("纠偏：逐瓦片写回锚点 transform…")
        patch_osgb(args.out, meta, args.geoid_offset)
    _finish_ge(args, args.out)
    report(args.out)


def _finish_ge(args, out_dir):
    """收尾把 geometricError 标定到与数据范围相称，否则要拉到很近才开始出瓦片。

    优先级：--visible-km（直接给「多远开始出图」）> --ge-scale > 自动（按数据范围）。
    """
    if getattr(args, "visible_km", 0) > 0:
        factor = ge_scale_for_distance(out_dir, args.visible_km * 1000.0)
    else:
        factor = args.ge_scale if args.ge_scale > 0 else auto_ge_scale(out_dir)
    # factor 就是「乘到 geometricError 上的系数」，直接应用；
    # 取倒数会把「看得更远」错做成「看得更近」
    if abs(factor - 1.0) > 1e-6:
        apply_ge_scale(out_dir, factor)


def main():
    ap = argparse.ArgumentParser(description="SHP / OSGB -> 3D Tiles，带坐标自动纠偏")
    ap.add_argument("--shp", help="输入建筑轮廓 SHP（WGS84，高度字段为米）")
    ap.add_argument("--osgb", help="输入 OSGB 成果目录（含 Data\\ 与 metadata.xml）")
    ap.add_argument("--out", default=None, help="3D Tiles 输出目录")
    ap.add_argument("--height-field", default="Height", help="楼高字段名，默认 Height（SHP）")
    ap.add_argument("--dem", default=None, help="DEM GeoTIFF；不传则楼底贴椭球面（SHP）")
    ap.add_argument("--geoid-offset", type=float, default=0.0,
                    help="正常高（1985 国家高程基准/黄海高程）转椭球高要加的偏移，"
                         "SHP 用于 DEM，OSGB 用于整个模型的高程基准；可用 geoid_offset.py 查，太原约 -19.6 m")
    ap.add_argument("--bbox", default=None, help="只处理该范围 minx,miny,maxx,maxy（SHP 试跑用）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个要素（SHP 试跑用）")
    ap.add_argument("--margin", type=float, default=5.0, help="z 非负的安全余量米数（SHP）")
    ap.add_argument("--srs", default=None, help="OSGB 缺 metadata.xml 时指定坐标系，如 EPSG:4548")
    ap.add_argument("--origin", default=None, help="OSGB 缺 metadata.xml 时指定原点 x,y,z（该坐标系下）")
    ap.add_argument("--no-geo-fix", action="store_true", help="OSGB 只转换，不写回瓦片锚点纠偏")
    ap.add_argument("--bat",
                    default=default_bat(),
                    help="convert-shp.bat 或 _3dtile.exe 路径，默认依次找脚本旁的 bin/、脚本目录、旧安装位置")
    ap.add_argument("--engine", choices=("auto", "tool", "native"), default="auto",
                    help="SHP 转换引擎：tool 用 Windows 的 _3dtile.exe，native 用内置纯 Python 写出器"
                         "（跨平台、容器里用这个），auto 按转换器是否可用自动选")
    ap.add_argument("--building-style", choices=SHP_BUILDING_STYLES, default="white",
                    help="建筑外观：白模、冷白玻璃、暗黑玻璃")
    ap.add_argument("--type-field", default="type", help="玻璃风格的类型字段；留空时全部按 1 处理")
    ap.add_argument("--texture-rule", choices=("1", "2"), default="1", help="建筑纹理分类规则")
    ap.add_argument("--workers", type=int, default=0,
                    help="native 瓦片进程数：0 自动（大任务最多4进程），1 串行，正整数指定进程数")
    ap.add_argument("--tile-size", type=float, default=256.0,
                    help="native 引擎按切平面米数网格分瓦片的边长，默认 256")
    ap.add_argument("--out-format", choices=("b3dm", "glb"), default="b3dm",
                    help="native 引擎的瓦片格式：b3dm（3D Tiles 1.0，默认）或 glb"
                         "（3D Tiles 1.1，逐要素属性走 EXT_mesh_features/EXT_structural_metadata）。"
                         "Windows 转换器只能写 b3dm")
    ap.add_argument("--list-fields", nargs="?", const="", default=None, metavar="SHP",
                    help="只列出 SHP 的 DBF 字段名后退出，用来挑高度字段")
    ap.add_argument("--auto-height-field", action="store_true",
                    help="height-field 未指定时按字段名自动猜一个高度字段")
    ap.add_argument("--tool-args", default=None,
                    help=f"传给转换工具的附加参数，默认 SHP 用 {SHP_TOOL_ARGS}，OSGB 用 {OSGB_TOOL_ARGS}")
    ap.add_argument("--work", default=None, help="中间 SHP 与 info.json 目录，默认输出目录旁的 _prep")
    ap.add_argument("--name", default=None, help="中间 SHP 的主文件名，默认取输入文件名")
    ap.add_argument("--no-convert", action="store_true", help="只做预处理，不调用转换工具（SHP）")
    ap.add_argument("--ge-scale", type=float, default=0.0,
                    help="把产物里所有 geometricError 乘这个系数；0（默认）按数据范围自动标定，"
                         "1 保持转换工具原值。数值太小会让 Cesium 必须凑得很近才开始加载瓦片")
    ap.add_argument("--visible-km", type=float, default=0.0,
                    help="直接指定「相机在多少公里内开始出瓦片」（如 10），比 --ge-scale 直观；"
                         "优先于 --ge-scale，0 表示不指定")
    args = ap.parse_args()

    if args.list_fields is not None:
        target = args.list_fields or args.shp
        if not target:
            raise SystemExit("--list-fields 需要 SHP 路径")
        if not os.path.exists(target):
            raise SystemExit(f"找不到 {target}")
        fields = read_fields(target)
        guess = guess_height_field(fields)
        print("FIELDS=" + json.dumps(fields, ensure_ascii=False))
        print("GUESS=" + guess)
        for name in fields:
            print(("* " if name == guess else "  ") + name)
        return

    if bool(args.shp) == bool(args.osgb):
        raise SystemExit("--shp 与 --osgb 必须且只能指定一个")
    if not args.out:
        raise SystemExit("缺少 --out 输出目录")
    if args.osgb and args.engine == "native":
        raise SystemExit("--engine native 只作用于 SHP 白模；OSGB 实景网格要用 Windows 转换器")
    # 先把 auto 解析成实际引擎，再校验输出格式：否则 Windows 上 auto+glb
    # 会静默走 tool 路线写出 b3dm，与用户选择不符
    engine = args.engine
    if engine == "auto":
        engine = resolve_engine("auto", args.out_format, args.bat,
                                building_style=args.building_style if args.shp else "white")
    if args.building_style != "white" and (args.osgb or engine == "tool"):
        raise SystemExit("建筑外观需要 SHP 和纯 Python 引擎，请使用 --engine native")
    if args.out_format == "glb" and (args.osgb or engine == "tool"):
        raise SystemExit("glb（3D Tiles 1.1）只有纯 Python 引擎能写；"
                         "Windows 转换器与 OSGB 路线都只出 b3dm（3D Tiles 1.0）")
    if args.osgb:
        ignored = [n for n, on in (("--dem", args.dem), ("--bbox", args.bbox),
                                   ("--limit", args.limit), ("--name", args.name),
                                   ("--work", args.work), ("--no-convert", args.no_convert),
                                   ("--height-field", args.height_field != "Height")) if on]
        if ignored:
            print("OSGB 是实景网格，参数只作用于 SHP 路线，已忽略：" + " ".join(ignored))
        return main_osgb(args)

    if not os.path.exists(args.shp):
        raise SystemExit(f"找不到 {args.shp}")
    fields = read_fields(args.shp)
    if args.auto_height_field and args.height_field not in fields:
        guess = guess_height_field(fields)
        if guess:
            print(f"高度字段自动识别为 {guess}（可用字段：{', '.join(fields)}）")
            args.height_field = guess
        else:
            raise SystemExit(f"猜不出高度字段，请用 --height-field 指定；可用字段：{', '.join(fields)}")
    bbox = tuple(float(v) for v in args.bbox.split(",")) if args.bbox else None
    if bbox and len(bbox) != 4:
        raise SystemExit("--bbox 需要 4 个数")

    if engine == "native":
        if args.no_convert:
            raise SystemExit("--engine native 一步写出瓦片，没有「只预处理」阶段；"
                             "要只生成中间 SHP 请用 --engine tool --no-convert")
        ignored = [n for n, on in (("--margin", args.margin != 5.0),
                                   ("--tool-args", bool(args.tool_args))) if on]
        if ignored:
            print("native 引擎不使用这些参数，已忽略：" + " ".join(ignored))
        print("引擎：native（纯 Python 写出，不调用 _3dtile.exe；顶点直接落 ECEF，无预扭曲）"
              f"，内容格式 {args.out_format}")
        import shp_tiles
        shp_tiles.build(args.shp, args.out, args.height_field, args.dem,
                        args.geoid_offset, bbox, args.limit, args.tile_size,
                        out_format=args.out_format, building_style=args.building_style, workers=args.workers,
                        texture_rule=args.texture_rule)
        _finish_ge(args, args.out)
        report(args.out)
        return

    stem = os.path.splitext(os.path.basename(args.shp))[0]
    work = args.work or os.path.join(os.path.dirname(os.path.abspath(args.out)), stem + "_prep")
    os.makedirs(work, exist_ok=True)
    out_base = os.path.join(work, args.name or stem + "_enu")

    in_shp, info = prep(args.shp, out_base, args.height_field, args.dem,
                       args.geoid_offset, bbox, args.limit, args.margin)
    with open(os.path.join(work, "info.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)

    if args.no_convert:
        print("--no-convert：跳过转换")
        return

    extra = (args.tool_args or SHP_TOOL_ARGS).split()
    # --height 必须始终存在：工具没有它直接报
    # "you must set the height field by --height xxx" 并退出。
    # 所以只要 --tool-args 里没写，哪怕字段名就是默认的 Height 也要补上。
    if "--height" in extra:
        extra[extra.index("--height") + 1] = args.height_field
    else:
        extra += ["--height", args.height_field]
    convert(args.bat, "shape", in_shp, args.out, extra)

    ts_json = os.path.join(args.out, "tileset.json")
    if not os.path.exists(ts_json):
        raise SystemExit(f"没找到 {ts_json}：转换工具没真正跑成功。若日志里有 "
                         "Failed to open attribute database / Unable to open 之类，"
                         "把路径改成纯英文再试")
    patch(ts_json, info)
    _finish_ge(args, args.out)
    report(args.out)


if __name__ == "__main__":
    sys.exit(main())
