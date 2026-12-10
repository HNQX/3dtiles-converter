"""检查一个 3D Tiles 输出目录是否真的能被 Cesium 加载。

Cesium 只请求了顶层 tileset.json、一个 b3dm 都不请求时，原因通常只有三类：
  1. JSON 本身解析不了（NaN / Infinity / 语法错）——客户端直接放弃；
  2. content.uri 指到的文件不存在或为空——请求 404；
  3. 根节点包围盒在视锥外（模型被放到了别的位置，常见是几万米高空）。

本脚本把这三类都查一遍，并把根节点实际落点算成经纬度打印出来。

用法:
    python check_tileset.py "D:\\DATA\\...\\output\\深圳市_建筑"
    python check_tileset.py "D:\\...\\tileset.json"
"""

import json
import math
import os
import sys
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _bad_const(name):
    raise ValueError(f"JSON 里有非法常量 {name}（Cesium 会直接解析失败）")


def load(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.loads(fh.read(), parse_constant=_bad_const)


def is_external(uri):
    return uri.lower().split("?")[0].endswith(".json")


def resolve(base_file, uri):
    """按 RFC 3986 解析相对 URI；file:// 与 http(s):// 只取路径部分。"""
    parsed = urlparse(uri)
    if parsed.scheme in ("http", "https", "file"):
        uri = unquote(parsed.path)
        return uri if os.path.isabs(uri) else os.path.join(os.path.dirname(base_file), uri)
    return os.path.normpath(os.path.join(os.path.dirname(base_file), unquote(uri)))


def finite(values):
    return all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)


def check_bv(bv):
    """返回 (ok, 说明, 中心)。"""
    if not isinstance(bv, dict):
        return False, "boundingVolume 缺失", None
    if "box" in bv:
        box = bv["box"]
        if not isinstance(box, list) or len(box) != 12:
            return False, "box 不是 12 个数", None
        if not finite(box):
            return False, "box 里有 NaN/Inf", None
        half = box[3:]
        if all(abs(v) < 1e-9 for v in half):
            return False, "box 半轴全为 0（Cesium 会直接剔除）", box[:3]
        return True, "", box[:3]
    if "region" in bv:
        reg = bv["region"]
        if not isinstance(reg, list) or len(reg) != 6 or not finite(reg):
            return False, "region 不是 6 个有限数", None
        w, s, e, n = reg[0], reg[1], reg[2], reg[3]
        if not (-math.pi <= w <= math.pi and -math.pi / 2 <= s <= math.pi / 2):
            return False, "region 的经纬度不在弧度范围内（是不是写成了度？）", None
        if e <= w or n <= s:
            return False, "region 的 max 不大于 min", None
        if reg[5] <= reg[4]:
            return False, "region 的 maxHeight 不大于 minHeight", None
        return True, "", None
    if "sphere" in bv:
        sph = bv["sphere"]
        if not isinstance(sph, list) or len(sph) != 4 or not finite(sph):
            return False, "sphere 不是 4 个有限数", None
        if sph[3] <= 0:
            return False, "sphere 半径非正", sph[:3]
        return True, "", sph[:3]
    return False, "boundingVolume 里没有 box/region/sphere", None


def walk(root_file, problems, stats, depth=0, seen=None):
    seen = seen if seen is not None else set()
    key = os.path.normcase(os.path.abspath(root_file))
    if key in seen:
        return
    seen.add(key)
    if depth > 12:
        problems.append(f"{root_file}: 外部 tileset 嵌套超过 12 层，疑似循环引用")
        return
    try:
        ts = load(root_file)
    except Exception as exc:
        problems.append(f"{root_file}: 解析失败 —— {exc}")
        return
    stats["tilesets"] += 1

    asset = ts.get("asset") or {}
    ver = str(asset.get("version", ""))
    if ver not in ("1.0", "1.1"):
        problems.append(f"{root_file}: asset.version={ver!r}，应为 \"1.0\" 或 \"1.1\"")
    stats["versions"].add(ver)
    if asset.get("gltfUpAxis") not in (None, "Y", "Z"):
        problems.append(f"{root_file}: gltfUpAxis={asset.get('gltfUpAxis')!r} 非法")

    top_ge = ts.get("geometricError")
    if top_ge is None:
        problems.append(f"{root_file}: 缺少顶层 geometricError")
    elif not math.isfinite(top_ge) or top_ge < 0:
        problems.append(f"{root_file}: 顶层 geometricError={top_ge} 非法")

    root = ts.get("root")
    if not isinstance(root, dict):
        problems.append(f"{root_file}: 没有 root 节点")
        return

    # transform 只可能是 16 元数组
    t = root.get("transform")
    if t is not None and (not isinstance(t, list) or len(t) != 16 or not finite(t)):
        problems.append(f"{root_file}: root.transform 不是 16 个有限数")

    stack = [(root, 1)]
    while stack:
        node, lvl = stack.pop()
        stats["nodes"] += 1
        ok, why, center = check_bv(node.get("boundingVolume"))
        if not ok:
            problems.append(f"{root_file}: 第 {lvl} 层节点包围盒有问题 —— {why}")
        ge = node.get("geometricError")
        if ge is None:
            problems.append(f"{root_file}: 第 {lvl} 层节点缺 geometricError")
        elif not math.isfinite(ge) or ge < 0:
            problems.append(f"{root_file}: 第 {lvl} 层 geometricError={ge} 非法")
        elif ge > 0 and not node.get("content"):
            # 无 content 的节点不细化就什么都不画，它的 ge 决定「多远开始出图」
            cur = stats.get("min_empty_ge")
            stats["min_empty_ge"] = ge if cur is None else min(cur, ge)

        for c in node.get("children") or []:
            stack.append((c, lvl + 1))

        content = node.get("content")
        if not content:
            continue
        uri = content.get("uri") if isinstance(content, dict) else content
        if not isinstance(uri, str) or not uri:
            problems.append(f"{root_file}: content 没有 uri")
            continue
        target = resolve(root_file, uri)
        if is_external(uri):
            if not os.path.isfile(target):
                problems.append(f"{root_file}: 引用的子 tileset 不存在 —— {uri} → {target}")
                continue
            walk(target, problems, stats, depth + 1, seen)
            continue
        stats["contents"] += 1
        if not os.path.isfile(target):
            stats["missing"] += 1
            problems.append(f"{root_file}: 内容文件不存在 —— {uri} → {target}")
        elif os.path.getsize(target) == 0:
            stats["missing"] += 1
            problems.append(f"{root_file}: 内容文件是 0 字节 —— {target}")
        else:
            stats["ext"].add(os.path.splitext(target)[1].lower())


def describe_origin(tileset_file):
    """把根 transform 的平移换算成经纬度，顺带报告根包围盒的规模与可见距离。"""
    try:
        from build_3dtiles import ecef_to_geodetic
    except Exception:
        return None
    ts = load(tileset_file)
    root = ts.get("root") or {}
    t = root.get("transform")
    info = {}
    if isinstance(t, list) and len(t) == 16:
        lon, lat, h = ecef_to_geodetic(t[12], t[13], t[14])
        info["origin"] = (lon, lat, h)
    bv = root.get("boundingVolume") or {}
    if "box" in bv and isinstance(bv["box"], list) and len(bv["box"]) == 12:
        box = bv["box"]
        # box 后 9 个数是三个半轴向量，取模长
        info["box_half"] = tuple(math.sqrt(sum(box[k + j] ** 2 for j in range(3)))
                                  for k in (3, 6, 9))
        info["box_center"] = tuple(box[:3])
    if "region" in bv and isinstance(bv["region"], list) and len(bv["region"]) == 6:
        r = bv["region"]
        info["region_deg"] = (math.degrees(r[0]), math.degrees(r[1]),
                              math.degrees(r[2]), math.degrees(r[3]))
        info["region_h"] = (r[4], r[5])
    info["root_ge"] = root.get("geometricError")
    try:
        from build_3dtiles import _bv_diag
        info["diag"] = _bv_diag(root.get("boundingVolume"))
    except Exception:
        info["diag"] = 0.0
    return info


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    target = os.path.abspath(args[0])
    ts_file = target if target.lower().endswith(".json") else os.path.join(target, "tileset.json")
    if not os.path.isfile(ts_file):
        print(f"找不到 {ts_file}")
        return 2

    problems, stats = [], {"tilesets": 0, "nodes": 0, "contents": 0, "missing": 0,
                           "versions": set(), "ext": set()}
    walk(ts_file, problems, stats)

    print(f"入口: {ts_file}")
    print(f"tileset.json {stats['tilesets']} 个 / 节点 {stats['nodes']} 个 / "
          f"内容文件引用 {stats['contents']} 个（缺失 {stats['missing']}）")
    print(f"asset.version: {', '.join(sorted(v or '(空)' for v in stats['versions']))}"
          f"  内容类型: {', '.join(sorted(stats['ext'])) or '(无)'}")
    blocked = stats.get("min_empty_ge")
    if blocked:
        far = blocked * 1080.0 / (16.0 * 2.0 * math.tan(math.radians(30.0)))
        print(f"可见距离：约 {far / 1000:.1f} km 内才会真正出瓦片"
              f"（受「无 content 节点」的最小 geometricError {blocked:.1f} m 限制）")

    info = describe_origin(ts_file) or {}
    if "origin" in info:
        lon, lat, h = info["origin"]
        print(f"根节点落点: lon={lon:.6f} lat={lat:.6f} 高={h:.2f} m")
    if "box_half" in info:
        hx, hy, hz = info["box_half"]
        print(f"根包围盒: 半宽 {hx:.1f} × {hy:.1f} × 高 {hz:.1f} m")
    if "region_deg" in info:
        w, s, e, n = info["region_deg"]
        print(f"根 region: 经度 {w:.6f}~{e:.6f} 纬度 {s:.6f}~{n:.6f} "
              f"高 {info['region_h'][0]:.1f}~{info['region_h'][1]:.1f} m")

    ge = info.get("root_ge")
    diag = info.get("diag")
    if ge and diag:
        # sse = ge*屏高/(距离*2tan(fov/2))，默认屏高 1080、垂直 fov 60°、阈值 16
        far = ge * 1080.0 / (16.0 * 2.0 * math.tan(math.radians(30.0)))
        print(f"根 geometricError: {ge:.1f} m  数据范围对角线: {diag:.0f} m")
        print(f"→ Cesium 默认设置下，相机约在 {far / 1000:.1f} km 内才开始请求瓦片")
        if far * 2 < diag:
            print("  警告：这个距离远小于数据范围，远处会看不到东西；"
                  "用 --ge-scale 0（自动）或更大的值重新生成")

    if problems:
        uniq = list(dict.fromkeys(problems))
        print(f"\n发现 {len(uniq)} 类问题（同类只列一次，最多 20 行）：")
        for p in uniq[:20]:
            print("  - " + p)
        if len(uniq) > 20:
            print(f"  … 另有 {len(uniq) - 20} 类")
        return 1
    print("\n结构检查通过：JSON 可解析、包围盒有限且非退化、所有内容文件都在。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
