"""纯 Python 的 SHP 建筑轮廓 -> 3D Tiles 白模生成器（不依赖 _3dtile.exe）。

容器镜像里没有 Windows 转换器，走这条路：顶点直接按 ecef(lon, lat, h) 落进 ECEF，
每个瓦片以自身中心为 featureTable.RTC_CENTER，float32 只存相对量，所以既不需要
预扭曲、也没有切平面曲率误差，残差只剩浮点舍入。

朝向约定：按包含关系把环分成若干组（多部件面每组一个外环），被奇数个环包住的
是空洞、归入包含它的最小外环；外环归一为逆时针、空洞顺时针，这样沿
环行进时左手边始终是楼体，墙面索引统一按 (b-a)×up 朝外。屋顶用耳切三角化，带空洞时
先桥接成单环；每组用「三角面积和 == 多边形面积」加「三角形重心落在多边形内」自
检，不通过就退化成只拉外环（汇总里计数）。
"""

import hashlib
import multiprocessing
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from functools import lru_cache
import json
import math
import os
import struct
import time
import zlib

import numpy as np
import shapefile

from scene_run import cancellation_enabled, check_cancelled, init_worker_cancellation
from task_spec import CITY_BUILDING_STYLES
from build_3dtiles import D2R, dem_sampler, ecef, enu_basis, read_shapes

GEN = "3dtiles-converter native"


def _area(items):
    """items 为 [(x, y, slot), ...]，返回带符号面积。"""
    s = 0.0
    n = len(items)
    for i in range(n):
        x0, y0 = items[i][0], items[i][1]
        x1, y1 = items[(i + 1) % n][0], items[(i + 1) % n][1]
        s += x0 * y1 - x1 * y0
    return 0.5 * s


def _cross(ax, ay, bx, by):
    return ax * by - ay * bx


def _inside(x, y, rings):
    """even-odd 法：点是否在带空洞的多边形内。"""
    hit = False
    for ring in rings:
        n = len(ring)
        for i in range(n):
            x0, y0 = ring[i][0], ring[i][1]
            x1, y1 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
            if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
                hit = not hit
    return hit


def _in_tri(x, y, tri):
    """严格内部：落在边或顶点上的点不算遮挡，否则桥接产生的重合点会让耳切卡死。"""
    return all(_cross(tri[(i + 1) % 3][0] - tri[i][0], tri[(i + 1) % 3][1] - tri[i][1],
                      x - tri[i][0], y - tri[i][1]) > 0 for i in range(3))


def _clean(poly):
    """去掉连续重复点与共线中间点，返回 (新环, 新下标 -> 原下标)。"""
    pairs = [(p, i) for i, p in enumerate(poly)
             if p[:2] != poly[(i - 1) % len(poly)][:2]]
    if not pairs:
        return [], []
    scale = max(max(abs(p[0]), abs(p[1])) for p, _i in pairs) or 1.0
    eps = 1e-9 * scale * scale
    guard = 0
    while len(pairs) > 3 and guard < 4 * len(poly):
        guard += 1
        cut = None
        for i in range(len(pairs)):
            (ax, ay, _s), _ia = pairs[i - 1]
            (bx, by, _s), _ib = pairs[i]
            (cx, cy, _s), _ic = pairs[(i + 1) % len(pairs)]
            if abs(_cross(bx - ax, by - ay, cx - bx, cy - by)) < eps:
                cut = i
                break
        if cut is None:
            break
        pairs = pairs[:cut] + pairs[cut + 1:]
    return [p for p, _i in pairs], [i for _p, i in pairs]


def _ear_clip(poly):
    """逆时针简单多边形的耳切，返回 poly 的下标三元组；失败返回空。"""
    items, back = _clean(poly)
    tris = _clip(items)
    return [(back[a], back[b], back[c]) for a, b, c in tris]


def _clip(poly):
    n = len(poly)
    if n < 3:
        return []
    if n == 3:
        return [(0, 1, 2)]
    if all(_cross(poly[(i + 1) % n][0] - poly[i][0], poly[(i + 1) % n][1] - poly[i][1],
                  poly[(i + 2) % n][0] - poly[i][0], poly[(i + 2) % n][1] - poly[i][1]) > 0
           for i in range(n)):
        return [(0, i, i + 1) for i in range(1, n - 1)]

    rest = list(range(n))
    tris = []
    guard = 0
    while len(rest) > 3 and guard < 8 * n * n:
        guard += 1
        m = len(rest)
        for k in range(m):
            a, b, c = rest[(k - 1) % m], rest[k], rest[(k + 1) % m]
            ax, ay = poly[a][0], poly[a][1]
            if _cross(poly[b][0] - ax, poly[b][1] - ay, poly[c][0] - ax, poly[c][1] - ay) <= 0:
                continue
            tri = (poly[a], poly[b], poly[c])
            if any(_in_tri(poly[j][0], poly[j][1], tri) for j in rest if j not in (a, b, c)):
                continue
            tris.append((a, b, c))
            del rest[k]
            break
        else:
            # 卡住说明碰到桥接处的重合顶点这类退化结构。强行摘一个重心仍在多边形
            # 内的最大角，让循环继续；整圈面积校验会兜底，摘错了就退化成不认空洞。
            ring_now = [poly[i] for i in rest]
            forced = None
            for k in range(m):
                a, b, c = rest[(k - 1) % m], rest[k], rest[(k + 1) % m]
                area = _cross(poly[b][0] - poly[a][0], poly[b][1] - poly[a][1],
                              poly[c][0] - poly[a][0], poly[c][1] - poly[a][1])
                if area <= 0:
                    continue
                cx = (poly[a][0] + poly[b][0] + poly[c][0]) / 3.0
                cy = (poly[a][1] + poly[b][1] + poly[c][1]) / 3.0
                if not _inside(cx, cy, [ring_now]):
                    continue
                if forced is None or area > forced[0]:
                    forced = (area, k, (a, b, c))
            if forced is None:
                break
            tris.append(forced[2])
            del rest[forced[1]]
    if len(rest) == 3:
        tris.append(tuple(rest))
    return tris if len(tris) == n - 2 else []


def _crosses_any(p, q, ring):
    """线段 pq 是否与 ring 的某条边真相交（共享端点不算）。"""
    n = len(ring)
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        if a[:2] == p[:2] or b[:2] == p[:2] or a[:2] == q[:2] or b[:2] == q[:2]:
            continue
        d1 = _cross(b[0] - a[0], b[1] - a[1], p[0] - a[0], p[1] - a[1])
        d2 = _cross(b[0] - a[0], b[1] - a[1], q[0] - a[0], q[1] - a[1])
        d3 = _cross(q[0] - p[0], q[1] - p[1], a[0] - p[0], a[1] - p[1])
        d4 = _cross(q[0] - p[0], q[1] - p[1], b[0] - p[0], b[1] - p[1])
        if d1 * d2 < 0 and d3 * d4 < 0:
            return True
    return False


def _bridge(ring, hole):
    """把顺时针的 hole 桥接进 ring（ring 已含先前桥好的洞），返回新的单环点序列。

    只允许用已有的顶点做桥，不能新建点：环上的每个点都要回落到要素的顶点表里取
    高程，插入交点会让顶点索引与几何对不上。所以候选是「x 在 p 与射线交点之间」的
    顶点，加上被穿那条边的两端；判定要同时满足不相交和中点在多边形内，否则桥会
    飞出建筑物外面。
    """
    m = max(range(len(hole)), key=lambda i: hole[i][0])
    p = hole[m]
    hits = []
    for i in range(len(ring)):
        a, b = ring[i], ring[(i + 1) % len(ring)]
        if (a[1] > p[1]) == (b[1] > p[1]):
            continue
        x = a[0] + (p[1] - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
        if x > p[0]:
            hits.append((x, i))
    if not hits:
        return None
    x_int, edge = min(hits)
    cand = [j for j in range(len(ring)) if p[0] < ring[j][0] <= x_int]
    cand += [edge, (edge - 1) % len(ring)]
    best = None
    relaxed = None
    for j in cand:
        q = ring[j]
        if q[0] <= p[0]:
            continue
        if _crosses_any(p, q, ring):
            continue
        # 偏离射线越远的顶点越“绕”，桥更不容易切到别的洞
        key = abs(math.atan2(q[1] - p[1], q[0] - p[0]))
        mid_in = _inside(0.5 * (p[0] + q[0]), 0.5 * (p[1] + q[1]), [ring])
        if mid_in:
            if best is None or key > best[0]:
                best = (key, j)
        elif relaxed is None or key > relaxed[0]:
            relaxed = (key, j)
    # 星形这类极凹的轮廓常常找不到「中点在内部」的顶点，退一步只要求不相交，
    # 桥可能贴边出到外面一点，上层 build 的面积与重心自检会把它降级掉。
    if best is None:
        best = relaxed
    if best is None:
        return None
    j = best[1]
    walk = list(hole[m + 1:]) + list(hole[:m])
    return list(ring[:j + 1]) + [p] + walk + [p, ring[j]] + list(ring[j + 1:])


def _contour(rings):
    """rings 已归一朝向；返回桥接后的单环（点会重复出现），失败返回 None。

    空洞按最右 x 从大到小依次桥接：先处理的洞靠右，后处理的洞往右穿射线时能在
    ring 里撞到前面的洞并被可见性判定挡掉，反过来则会出现「桥从尚未入环的洞上
    面飞过去」的自交轮廓。
    """
    items = list(rings[0])
    holes = sorted(rings[1:], key=lambda h: -max(p[0] for p in h))
    for hole in holes:
        merged = _bridge(items, hole)
        if merged is None:
            return None
        items = merged
    if len(items) < 3:
        return None
    return items if _area(items) > 0 else items[::-1]


def _pad(buf, size):
    r = len(buf) % size
    return buf + b" " * (size - r) if r else buf



def _building_seed(rings):
    """Stable across feature order, tile extents, ring direction and starting vertex."""
    points = sorted({(round(float(p[0]), 9), round(float(p[1]), 9))
                     for ring in rings for p in ring})
    return hashlib.sha256(json.dumps(points, separators=(",", ":")).encode("ascii")).digest()


def _building_textures(style="textured"):
    """Return seamless facade/roof PNGs and optional emissive masks."""
    def png(pixels):
        def chunk(kind, data):
            return (struct.pack(">I", len(data)) + kind + data
                    + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
        channels = pixels.shape[2]
        color_type = 6 if channels == 4 else 2
        rows = b"".join(b"\x00" + row.tobytes() for row in pixels)
        return (b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">2I5B", 64, 64, 8, color_type, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))

    if style in ("futuristic", "dark"):
        # One repeat represents a floor and a 6 m facade bay. Keep the frame sparse
        # so distant buildings read as white ledges around pale-blue glass.
        facade = np.empty((64, 64, 4), dtype=np.uint8)
        for row in range(64):
            shade = 0.90 + 0.10 * row / 63.0
            facade[row, :, :3] = np.asarray((225, 239, 248)) * shade
            facade[row, :, 3] = 224
        facade[[0, 1, 62, 63], :] = (224, 237, 245, 226)
        facade[:, [0, 1, 62, 63]] = (224, 237, 245, 220)
        facade[1, :] = (208, 229, 241, 232)
        facade[0, :] = (239, 247, 251, 230)
        roof = np.full((64, 64, 3), (246, 249, 251), dtype=np.uint8)
        roof[[1, 2, 61, 62], :] = (226, 238, 245)
        roof[:, [1, 2, 61, 62]] = (226, 238, 245)
        roof[5:8, 20:44] = (238, 245, 249)
        roof[7:9, 22:42] = (245, 249, 251)
        roof[10:12, 27:37] = (232, 242, 248)
        emission = np.zeros((64, 64, 3), dtype=np.uint8)
        emission[0, :] = (48, 92, 122)
        emission[1, :] = (28, 60, 82)
        emission[62:64, :] = (20, 42, 58)
        emission[:, [0, 1, 62, 63]] = (14, 30, 42)
        return png(facade), png(roof), png(emission)

    if style == "ice":
        facade = np.zeros((64, 64, 4), dtype=np.uint8)
        facade[:, :, :3] = (147, 204, 226)
        facade[:, :, 3] = 116
        facade[::16, :, :3] = (224, 248, 255)
        facade[::16, :, 3] = 240
        facade[:, ::32, :3] = (205, 239, 255)
        facade[:, ::32, 3] = 220
        facade[16:49, 16:48, :3] = (116, 181, 210)
        facade[16:49, 16:48, 3] = 92
        facade[18:20, 18:46, :3] = facade[46:48, 18:46, :3] = (213, 247, 255)
        facade[18:20, 18:46, 3] = facade[46:48, 18:46, 3] = 250
        facade[20:46, 18:20, :3] = facade[20:46, 44:46, :3] = (213, 247, 255)
        facade[20:46, 18:20, 3] = facade[20:46, 44:46, 3] = 250
        roof = np.full((64, 64, 3), (248, 251, 252), dtype=np.uint8)
        emission = np.zeros((64, 64, 3), dtype=np.uint8)
        emission[::16, :] = (110, 205, 255)
        emission[:, ::32] = (110, 205, 255)
        emission[18:20, 18:46] = emission[46:48, 18:46] = (150, 222, 255)
        emission[20:46, 18:20] = emission[20:46, 44:46] = (150, 222, 255)
        return png(facade), png(roof), png(emission)

    if style == "neon":
        # Cool-white glass facade with a repeated floor band and a soft blue emissive edge.
        facade = np.full((64, 64, 4), (222, 239, 250, 186), dtype=np.uint8)
        facade[1:58, 2:62, :3] = (235, 246, 253)
        facade[1:58, 2:62, 3] = 154
        facade[2:56, 4:60, :3] = (222, 239, 250)
        facade[2:56, 4:60, 3] = 176
        facade[56:59, :, :3] = (198, 225, 244)
        facade[56:59, :, 3] = 226
        facade[59:64, :, :3] = (224, 241, 251)
        facade[59:64, :, 3] = 238
        facade[:, :2, :3] = facade[:, 62:, :3] = (211, 234, 249)
        facade[:, :2, 3] = facade[:, 62:, 3] = 220
        roof = np.full((64, 64, 3), (238, 247, 253), dtype=np.uint8)
        roof[[0, 1, 62, 63], :] = (200, 226, 245)
        roof[:, [0, 1, 62, 63]] = (200, 226, 245)
        roof[2:10, 24:40] = (221, 239, 251)
        emission = np.zeros((64, 64, 3), dtype=np.uint8)
        emission[52:64, :] = (34, 134, 220)
        emission[56:61, :] = (88, 194, 255)
        emission[58:60, :] = (175, 232, 255)
        emission[:, :2] = emission[:, 62:] = (28, 93, 158)
        return png(facade), png(roof), png(emission)

    if style == "textured":
        facade = np.full((64, 64, 3), (240, 237, 230), dtype=np.uint8)
        facade[62:64] = (220, 217, 210)
        facade[17:49, 17:47] = (188, 189, 183)
        facade[19:47, 19:45] = (119, 131, 135)
        facade[20:32, 20:31] = (143, 153, 155)
        facade[19:47, 31:33] = (207, 207, 199)
        roof = np.full((64, 64, 3), (222, 219, 214), dtype=np.uint8)
        roof[::16] = (204, 201, 196)
        roof[:, ::32] = (204, 201, 196)
        return png(facade), png(roof)

    palettes = {
        "civic": ((211, 216, 216), (183, 195, 198), (147, 164, 169)),
        "fresh": ((219, 232, 222), (202, 224, 226), (215, 224, 235)),
    }
    wall, window, roof_color = palettes[style]
    facade = np.full((64, 64, 3), wall, dtype=np.uint8)
    facade[62:64] = tuple(max(0, c - 20) for c in wall)
    facade[17:49, 17:47] = tuple(max(0, c - 34) for c in window)
    facade[19:47, 19:45] = (108, 137, 146)
    facade[20:32, 20:31] = (154, 176, 181)
    facade[19:47, 31:33] = tuple(min(255, c + 12) for c in wall)
    if style == "civic":
        facade[12:52, 8:56] = (91, 112, 124)
        facade[14:50, 10:54] = (124, 157, 175)
        facade[14:50, 23:25] = facade[14:50, 39:41] = (182, 198, 205)
        facade[25:27, 10:54] = (172, 193, 204)
    elif style == "fresh":
        facade[15:49, 15:49] = (190, 218, 207)
        facade[18:45, 18:46] = (133, 184, 192)
        facade[18:45, 31:33] = (242, 247, 233)
        facade[45:49, 12:52] = (245, 239, 218)
    roof = np.full((64, 64, 3), roof_color, dtype=np.uint8)
    roof[::16] = tuple(max(0, c - 20) for c in roof_color)
    roof[:, ::32] = tuple(max(0, c - 20) for c in roof_color)
    return png(facade), png(roof)


def _textured_mesh(xyz, triangles, roof_faces, batch, lon, lat, heights, feature_rings, style="textured", feature_functions=None):
    """Duplicate face vertices for sharp corners and independent UV seams."""
    m = len(lon)
    seeds, frames = [], []
    local = 0
    for i, rings in enumerate(feature_rings):
        if i % 128 == 0:
            check_cancelled()
        seeds.append(_building_seed(rings))
        points = np.asarray([p[:2] for ring in rings for p in ring])
        x, y = points.min(axis=0)
        east, north, _ = enu_basis(float(x), float(y))
        # Roof mapping uses the footprint's own frame, independent of tile/bbox.
        anchor = min(range(len(points)), key=lambda j: (points[j, 0], points[j, 1]))
        frames.append((east, north, xyz[m + local + anchor]))
        local += len(points)
    palette_sets = {
        "futuristic": ([(1.0, 1.0, 1.0)], [(1.0, 1.0, 1.0)]),
        "ice": ([(0.78, 0.91, 0.96)], [(0.98, 0.99, 1.0)]),
        "textured": (
            [(0.96, 0.94, 0.89), (0.89, 0.90, 0.88), (0.92, 0.88, 0.83),
             (0.95, 0.93, 0.88), (0.87, 0.88, 0.85), (0.91, 0.89, 0.85)],
            [(0.66, 0.43, 0.36), (0.72, 0.49, 0.40),
             (0.59, 0.58, 0.55), (0.66, 0.65, 0.62)],
        ),
        "civic": (
            [(0.80, 0.83, 0.83), (0.72, 0.77, 0.78), (0.64, 0.70, 0.72)],
            [(0.34, 0.40, 0.43), (0.42, 0.47, 0.49)],
        ),
        "fresh": (
            [(0.82, 0.90, 0.85), (0.76, 0.87, 0.88),
             (0.91, 0.82, 0.72), (0.79, 0.84, 0.93)],
            [(0.45, 0.59, 0.52), (0.48, 0.59, 0.64), (0.68, 0.53, 0.40)],
        ),
        "neon": ([(1.0, 1.0, 1.0)], [(1.0, 1.0, 1.0)]),
    }
    palette, roof_palette = palette_sets["futuristic" if style == "dark" else style]
    futuristic_tints = {
        "low": ((0.91, 0.91, 0.87), (0.97, 0.96, 0.92)),
        "residential": ((0.78, 0.88, 0.93), (0.88, 0.93, 0.96)),
        "office": ((0.84, 0.89, 0.90), (0.93, 0.96, 0.96)),
        "highrise": ((0.72, 0.83, 0.91), (0.84, 0.91, 0.96)),
    }
    morphologies = []
    if style in ("futuristic", "dark"):
        offset = 0
        for i, rings in enumerate(feature_rings):
            if i % 128 == 0:
                check_cancelled()
            vertex_count = sum(len(ring) for ring in rings)
            feature_height = float(np.max(heights[offset:offset + vertex_count]))
            morphologies.append(_futuristic_morphology(
                rings, feature_height, function=feature_functions[len(morphologies)] if feature_functions else "unknown"))
            offset += vertex_count
    roof_faces = np.asarray(roof_faces, dtype=bool)
    # Stable partition: serialized walls precede roofs, and each keeps its original order.
    walls, roofs = triangles[~roof_faces], triangles[roof_faces]
    ordered = np.concatenate((walls, roofs))
    features = batch[ordered[:, 0]].astype(np.intp)
    vertices = xyz[ordered]
    wall_count = walls.size
    wall_features = features[:len(walls)]
    roof_features = features[len(walls):]
    uvs = np.zeros((*ordered.shape, 2), dtype=np.float64)

    wall_base = walls % m
    a, b = wall_base[:, 0], wall_base[:, 1]
    width = np.linalg.norm(xyz[b] - xyz[a], axis=1)
    glass_style = style in ("futuristic", "dark")
    if glass_style:
        bay_width = np.asarray([profile["bay_width"] for profile in morphologies])[wall_features]
        floor_step = np.asarray([profile["floor_step"] for profile in morphologies])[wall_features, None]
    else:
        bay_width = 6.0 if style == "neon" else 3.0
        floor_step = 3.2
    wall_uv = uvs[:len(walls)]
    wall_uv[..., 0] = np.where(wall_base == b[:, None], (width / bay_width)[:, None], 0.0)
    wall_uv[..., 1] = np.where(walls >= m, heights[wall_base] / floor_step, 0.0)
    if style not in ("ice", "futuristic", "dark", "neon"):
        offsets = np.asarray([seed[2] / 255.0 for seed in seeds])
        wall_uv[..., 0] += offsets[wall_features, None]

    # Keep the individual frame matrix products, including their evaluation order.
    for i, (points, feature) in enumerate(zip(vertices[len(walls):], roof_features), start=len(walls)):
        if i % 128 == 0:
            check_cancelled()
        east, north, origin = frames[feature]
        delta = points - origin
        uvs[i, :, 0] = (delta @ east) / 6.0
        uvs[i, :, 1] = (delta @ north) / 6.0

    if glass_style:
        tints = np.asarray([profile.get("tints", futuristic_tints[profile["building_type"]])
                            for profile in morphologies])
        face_tints = tints[features, np.concatenate((np.zeros(len(walls), dtype=np.intp),
                                                    np.ones(len(roofs), dtype=np.intp)))]
        colors = face_tints[:, None, :] * np.where(ordered >= m, 1.0, 0.88)[..., None]
    else:
        wall_srgb = np.asarray([palette[seed[0] % len(palette)] for seed in seeds])
        roof_srgb = np.asarray([roof_palette[seed[1] % len(roof_palette)] for seed in seeds])

        def linear(srgb):
            return np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)

        colors = np.repeat(np.concatenate((linear(wall_srgb)[wall_features],
                                           linear(roof_srgb)[roof_features])), 3, axis=0)

    source_vertices = {}
    if style in ("ice", "futuristic", "dark", "neon"):
        sources, first_occurrence = np.unique(ordered.ravel(), return_index=True)
        source_vertices = dict(zip(sources.tolist(), first_occurrence.tolist()))
    indices = np.arange(ordered.size, dtype=np.uint32).reshape(-1, 3)
    return (vertices.reshape(-1, 3), indices, np.repeat(features, 3).astype(np.float32),
            uvs.reshape(-1, 2).astype(np.float32), colors.reshape(-1, 3).astype(np.float32), wall_count,
            source_vertices)


def _attach_textures(gltf, blob, texcoords, colors, wall_index_count, textures, indices, emissive=False,
                     transparent_style=False, outline_indices=None, futuristic_style=False, detail_indices=None, glass_alpha=None, dark=False):
    """Append shared texture assets and split one index buffer into materials."""
    attributes = gltf["meshes"][0]["primitives"][0]["attributes"]
    for name, values, kind in (("TEXCOORD_0", texcoords, "VEC2"), ("COLOR_0", colors, "VEC3")):
        data = np.asarray(values, dtype=np.float32).tobytes()
        view = len(gltf["bufferViews"])
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data),
                                    "target": 34962})
        attributes[name] = len(gltf["accessors"])
        gltf["accessors"].append({"bufferView": view, "componentType": 5126,
                                   "count": len(values), "type": kind})
        blob += data
    gltf["images"] = []
    gltf["textures"] = []
    gltf["samplers"] = [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}]
    gltf["materials"] = []
    for i, png in enumerate(textures):
        view = len(gltf["bufferViews"])
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(png)})
        blob += png
        blob += b"\x00" * (-len(blob) % 4)
        gltf["images"].append({"bufferView": view, "mimeType": "image/png"})
        gltf["textures"].append({"source": i, "sampler": 0})
    for i, name in enumerate(("procedural_facade", "procedural_roof")):
        material = {"name": name, "pbrMetallicRoughness": {
            "baseColorTexture": {"index": i}, "metallicFactor": 0.0, "roughnessFactor": 0.9}}
        if transparent_style or (i == 0 and emissive):
            material["alphaMode"] = "BLEND" if i == 0 else "OPAQUE"
            material["doubleSided"] = True
            material["pbrMetallicRoughness"]["baseColorFactor"] = [1.0, 1.0, 1.0, 0.82 if i == 0 else 1.0]
            if i == 0:
                material["emissiveTexture"] = {"index": 2}
                material["emissiveFactor"] = [0.55, 0.8, 1.0]
        if futuristic_style:
            material["pbrMetallicRoughness"]["roughnessFactor"] = 0.55
            material["pbrMetallicRoughness"]["baseColorFactor"] = [1.0, 1.0, 1.0, 1.0]
            material["emissiveFactor"] = [0.12, 0.20, 0.27] if i == 0 else [0.08, 0.10, 0.12]
        if emissive and i == 0:
            material["pbrMetallicRoughness"]["roughnessFactor"] = 0.38
            material["pbrMetallicRoughness"]["baseColorFactor"] = [1.0, 1.0, 1.0, 0.9]
            material["emissiveTexture"] = {"index": 2}
            material["emissiveFactor"] = [1.0, 1.0, 1.0]
        if glass_alpha is not None and i == 0:
            material["alphaMode"] = "BLEND"
            material["doubleSided"] = True
            material["pbrMetallicRoughness"]["baseColorFactor"] = [1.0, 1.0, 1.0, glass_alpha]
        gltf["materials"].append(material)
    original = gltf["meshes"][0]["primitives"][0]
    primitives = []
    flat = indices.reshape(-1)
    detail_flat = np.asarray(detail_indices, dtype=np.uint32).reshape(-1) if detail_indices is not None else np.empty(0, dtype=np.uint32)
    main_end = len(flat) - len(detail_flat)
    for material, start, end in ((0, 0, wall_index_count), (1, wall_index_count, main_end)):
        if start == end:
            continue
        accessor = dict(gltf["accessors"][0], byteOffset=start * 4, count=end - start,
                        min=[int(flat[start:end].min())], max=[int(flat[start:end].max())])
        index = len(gltf["accessors"])
        gltf["accessors"].append(accessor)
        primitives.append(dict(original, indices=index, material=material))
    if outline_indices is not None and len(outline_indices):
        line_bytes = np.asarray(outline_indices, dtype=np.uint32).reshape(-1).tobytes()
        line_view = len(gltf["bufferViews"])
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                    "byteLength": len(line_bytes), "target": 34963})
        blob += line_bytes
        line_accessor = len(gltf["accessors"])
        gltf["accessors"].append({"bufferView": line_view, "componentType": 5125,
                                   "count": len(outline_indices), "type": "SCALAR",
                                   "min": [int(np.min(outline_indices))],
                                   "max": [int(np.max(outline_indices))]})
        line_material = {"name": "futuristic_perimeter" if futuristic_style else "ice_perimeter_emissive",
                         "emissiveFactor": [0.012, 0.022, 0.030] if futuristic_style else [0.45, 0.78, 1.0],
                         "pbrMetallicRoughness": {"baseColorFactor": [0.24, 0.32, 0.36, 0.34] if futuristic_style else [0.72, 0.9, 1.0, 1.0],
                                                    "metallicFactor": 0.0,
                                                    "roughnessFactor": 0.82 if futuristic_style else 0.35}}
        if futuristic_style:
            line_material["alphaMode"] = "BLEND"
        gltf["materials"].append(line_material)
        line_material = len(gltf["materials"]) - 1
        line_primitive = dict(original, indices=line_accessor, material=line_material, mode=1)
        line_primitive["attributes"] = {key: value for key, value in attributes.items()
                                         if key in ("POSITION", "_BATCHID", "_FEATURE_ID_0")}
        primitives.append(line_primitive)
    if futuristic_style and detail_indices is not None and len(detail_indices):
        detail_bytes = np.asarray(detail_indices, dtype=np.uint32).reshape(-1).tobytes()
        detail_view = len(gltf["bufferViews"])
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                    "byteLength": len(detail_bytes), "target": 34963})
        blob += detail_bytes
        detail_accessor = len(gltf["accessors"])
        gltf["accessors"].append({"bufferView": detail_view, "componentType": 5125,
                                   "count": len(detail_indices), "type": "SCALAR",
                                   "min": [int(np.min(detail_indices))],
                                   "max": [int(np.max(detail_indices))]})
        detail_material = len(gltf["materials"])
        gltf["materials"].append({"name": "futuristic_structural_details",
                                  "pbrMetallicRoughness": {"baseColorFactor": [1.0, 1.0, 1.0, 1.0],
                                                             "metallicFactor": 0.12,
                                                             "roughnessFactor": 0.34}})
        primitives.append(dict(original, indices=detail_accessor, material=detail_material))
    if dark:
        for material, tint in zip(gltf["materials"], (
                (0.075, 0.12, 0.19), (0.12, 0.17, 0.24),
                (0.18, 0.35, 0.55), (0.25, 0.38, 0.52))):
            factor = material["pbrMetallicRoughness"]["baseColorFactor"]
            factor[:3] = [a * b for a, b in zip(factor, tint)]
    gltf["meshes"][0]["primitives"] = primitives
    blob += b"\x00" * (-len(blob) % 8)
    gltf["buffers"][0]["byteLength"] = len(blob)
    return blob


def _futuristic_morphology(rings, height, function="unknown"):
    """Stable facade and roof proportions derived from a building's own footprint."""
    points = np.asarray([(float(p[0]), float(p[1])) for ring in rings for p in ring])
    latitude = float(points[:, 1].mean())
    east_scale = 111320.0 * math.cos(math.radians(latitude))
    north_scale = 110540.0
    span_x = float(np.ptp(points[:, 0])) * east_scale
    span_y = float(np.ptp(points[:, 1])) * north_scale
    short_side, long_side = sorted((span_x, span_y))
    area = max(span_x * span_y, 0.0)
    aspect = long_side / short_side if short_side > 0 else 1.0
    seed = _building_seed(rings)
    preset = function.removeprefix("preset:") if function.startswith("preset:") else None
    if preset in ("low", "residential", "office", "highrise"):
        building_type = preset
        category = {"low": "low", "residential": "mid", "office": "large", "highrise": "large"}[preset]
    elif height < 12.0:
        building_type = "low"
        category = "low"
    elif height >= 80.0:
        building_type = "highrise"
        category = "large"
    elif area >= 12000.0 or (height >= 30.0 and area >= 3500.0 and aspect >= 2.0):
        building_type = "office"
        category = "large"
    else:
        building_type = "residential"
        category = "large" if height >= 60.0 else "mid"
    floor_step = 6.4 if building_type in ("office", "highrise") else 3.2
    if function in ("school", "hospital"):
        floor_step = 3.6 if function == "school" else 4.0
    podium_ranges = {"low": (1, 2), "residential": (2, 3),
                     "office": (3, 5), "highrise": (4, 6)}
    podium_start, podium_span = podium_ranges[building_type]
    roof_ranges = {"low": (0.58, 0.14), "residential": (0.66, 0.20),
                   "office": (0.80, 0.16), "highrise": (0.62, 0.18)}
    roof_base, roof_variation = roof_ranges[building_type]
    roof_scale = roof_base + seed[2] / 255.0 * roof_variation
    if aspect >= 2.4:
        roof_scale *= 0.82
    roof_heights = {"low": (0.34, 0.06), "residential": (0.46, 0.08),
                    "office": (0.62, 0.08), "highrise": (0.92, 0.16)}
    roof_base_height, roof_variation_height = roof_heights[building_type]
    roof_height = roof_base_height + (seed[3] % 4) * roof_variation_height / 3.0
    band_width = {"low": 0.28, "residential": 0.38,
                  "office": 0.68, "highrise": 0.52}[building_type]
    morphology = {"category": category, "building_type": building_type, "floor_step": floor_step,
                  "podium_floors": podium_start + seed[1] % podium_span,
                  "roof_scale": roof_scale, "roof_height": roof_height,
                  "band_width": band_width,
                  "bay_width": {"low": 3.6, "residential": 4.2,
                                "office": 8.0, "highrise": 5.2}[building_type],
                  "vertical_fins": False, "roof_aspect": 1.0,
                  "roof_units": 1, "intermediate_bands": True}
    # Function controls the facade rhythm independently of height/footprint form.
    # Unknown functions retain the established SHP appearance.
    profiles = {
        "residential": {"floor_step": 3.2, "bay_width": 3.6, "roof_aspect": 0.70,
                        "tints": ((0.68, 0.82, 0.89), (0.87, 0.93, 0.96))},
        "office": {"floor_step": 4.0, "bay_width": 6.8, "vertical_fins": True,
                   "roof_aspect": 0.85, "roof_units": 2,
                   "tints": ((0.46, 0.67, 0.79), (0.73, 0.86, 0.92))},
        "school": {"floor_step": 3.6, "bay_width": 2.8, "band_width": 0.60,
                   "roof_aspect": 0.72, "roof_height": 0.55, "roof_units": 3,
                   "roof_scale": 1.05, "intermediate_bands": False,
                   "tints": ((0.54, 0.19, 0.018), (0.86, 0.38, 0.025))},
        "hospital": {"floor_step": 4.0, "bay_width": 3.2, "vertical_fins": True,
                     "roof_aspect": 0.85, "roof_units": 2, "roof_height": 0.70,
                     "roof_scale": 1.0, "band_width": 0.72,
                     "tints": ((0.008, 0.27, 0.23), (0.035, 0.58, 0.48))},
        "commercial": {"floor_step": 4.8, "bay_width": 8.4, "band_width": 0.66,
                       "roof_aspect": 0.72, "roof_height": 0.60,
                       "tints": ((0.12, 0.075, 0.48), (0.32, 0.22, 0.78))},
        "industrial": {"floor_step": 6.0, "bay_width": 5.4, "roof_aspect": 0.35,
                       "roof_units": 3, "roof_height": 0.70, "intermediate_bands": False,
                       "tints": ((0.085, 0.16, 0.24), (0.24, 0.34, 0.43))},
        "warehouse": {"floor_step": 8.0, "bay_width": 10.8, "roof_aspect": 0.22,
                      "roof_height": 0.32, "intermediate_bands": False,
                      "tints": ((0.10, 0.18, 0.25), (0.31, 0.41, 0.49))},
    }
    profile_key = {"preset:residential": "residential", "preset:office": "office", "preset:low": "residential", "preset:highrise": "office"}.get(function, function)
    morphology.update(profiles.get(profile_key, {}))
    return morphology


def _futuristic_details(rings_list, starts, keys, t_h, m, xyz, feature_geometry,
                        feature_functions=None):
    """Generate stable, footprint-scaled floor ledges and roof caps."""
    positions, normals, feature_ids, triangles = [], [], [], []

    corner_signs = np.asarray(((-1, -1, -1), (1, -1, -1), (-1, 1, -1), (1, 1, -1),
                               (-1, -1, 1), (1, -1, 1), (-1, 1, 1), (1, 1, 1)), dtype=np.float64)
    face_vertices = np.asarray(((0, 1, 3, 0, 3, 2), (4, 6, 7, 4, 7, 5),
                                (0, 4, 5, 0, 5, 1), (2, 3, 7, 2, 7, 6),
                                (0, 2, 6, 0, 6, 4), (1, 5, 7, 1, 7, 3)), dtype=np.intp)

    def add_boxes(centers, east_axes, north_axes, up_axes, sizes, features):
        if not centers:
            return
        centers = np.asarray(centers, dtype=np.float64)
        axes = np.stack((east_axes, north_axes, up_axes), axis=1) * np.asarray(sizes)[:, :, None] / 2
        corners = centers[:, None, :] + np.einsum("bak,va->bvk", axes, corner_signs)
        face_corners = corners[:, face_vertices[:, :3]]
        face_normals = np.cross(face_corners[:, :, 1] - face_corners[:, :, 0],
                                face_corners[:, :, 2] - face_corners[:, :, 0])
        normal_lengths = np.linalg.norm(face_normals, axis=2)
        valid_faces = normal_lengths >= 1e-8
        box_positions = corners[:, face_vertices, :][valid_faces].reshape(-1, 3)
        unit_normals = face_normals[valid_faces] / normal_lengths[valid_faces, None]
        box_normals = np.repeat(unit_normals, 6, axis=0)
        first = len(positions)
        positions.extend(box_positions)
        normals.extend(box_normals)
        face_features = np.broadcast_to(np.asarray(features, dtype=np.uint32)[:, None], valid_faces.shape)
        feature_ids.extend(np.repeat(face_features[valid_faces], 6))
        triangles.extend(range(first, first + len(box_positions)))

    box_centers, box_east, box_north, box_up, box_sizes, box_features = [], [], [], [], [], []

    def add_box(center, east, north, up, sx, sy, sz, feature):
        box_centers.append(center)
        box_east.append(east)
        box_north.append(north)
        box_up.append(up)
        box_sizes.append((sx, sy, sz))
        box_features.append(feature)

    for feature, feature_index in enumerate(keys):
        if feature % 32 == 0:
            check_cancelled()
        height = float(t_h[int(starts[feature_index])])
        if height < 0.5 or not feature_geometry[feature]:
            continue
        function = feature_functions[feature_index] if feature_functions else "unknown"
        morphology = _futuristic_morphology(rings_list[feature_index], height, function=function)
        floor_step = morphology["floor_step"]
        floor_count = max(0, int(math.ceil(height / floor_step)) - 1)
        # The facade texture carries individual floors. Keep at most two solid
        # intermediate bands, spaced by at least four texture floor intervals.
        band_stride = max(4, floor_count // 3 + 1)
        podium_height = max(0.18, min(height - 0.15, morphology["podium_floors"] * 3.2))
        edge_bands = ((0.09, 0.28, 0.12),
                      (podium_height, 0.40, 0.14),
                      (height + 0.08, morphology["band_width"], 0.14))
        if morphology["building_type"] == "office":
            edge_bands += ((min(height - 0.1, podium_height + 3.2), 0.68, 0.14),)
        band_levels = [floor * floor_step
                       for floor in range(band_stride, floor_count + 1, band_stride)
                       if morphology["intermediate_bands"]
                       and floor * floor_step > podium_height + 0.5
                       and floor * floor_step < height - 0.5]
        fin_count = 0
        for group, contour, roof_candidates_raw in feature_geometry[feature]:
            for ring_index, ring in enumerate(group):
                for j, point in enumerate(ring):
                    following = ring[(j + 1) % len(ring)]
                    a, b = xyz[point[2]], xyz[following[2]]
                    up = (xyz[m + point[2]] - a) + (xyz[m + following[2]] - b)
                    up /= np.linalg.norm(up)
                    tangent = b - a
                    tangent -= up * np.dot(tangent, up)
                    length = np.linalg.norm(tangent)
                    if length < 0.2:
                        continue
                    tangent /= length
                    outward = np.cross(tangent, up)
                    # Two fins per sufficiently long outer edge, capped per building.
                    if morphology["vertical_fins"] and ring_index == 0 and length >= 8 and fin_count < 8:
                        fin_height = max(0.1, height - podium_height)
                        for fraction in (1 / 3, 2 / 3):
                            center = a + (b - a) * fraction + up * (podium_height + fin_height / 2)
                            add_box(center + outward * 0.10, tangent, outward, up,
                                    0.26, 0.42, fin_height, feature)
                        fin_count += 2
                    for level in band_levels:
                        box_center = (a + b) / 2 + up * level + outward * 0.12
                        add_box(box_center, tangent, outward, up, length, 0.40, 0.22, feature)
                    for level, width, thickness in edge_bands:
                        box_center = (a + b) / 2 + up * level + outward * (width / 2 - 0.08)
                        add_box(box_center, tangent, outward, up, length, width, thickness, feature)
            # An inscribed square in a valid roof triangle stays within the solid footprint.
            roof_candidates = []
            for triangle in roof_candidates_raw:
                planar = [contour[j] for j in triangle]
                cx = sum(p[0] for p in planar) / 3
                cy = sum(p[1] for p in planar) / 3
                if not _inside(cx, cy, group):
                    continue
                roof = np.asarray([xyz[m + p[2]] for p in planar])
                equipment_center = roof.mean(axis=0)
                up = sum((xyz[m + p[2]] - xyz[p[2]] for p in planar))
                up /= np.linalg.norm(up)
                tangent = roof[1] - roof[0]
                tangent -= up * np.dot(tangent, up)
                tangent /= max(np.linalg.norm(tangent), 1e-12)
                across = np.cross(tangent, up)
                distances = []
                for j in range(3):
                    edge = roof[(j + 1) % 3] - roof[j]
                    distances.append(np.linalg.norm(np.cross(edge, equipment_center - roof[j])) /
                                     max(np.linalg.norm(edge), 1e-12))
                roof_limit = 8.0 if function in ("school", "hospital") else 2.0
                size = min(roof_limit, min(distances)) * morphology["roof_scale"]
                # Reject triangles whose edges cross a hole or concave boundary.
                if size < 0.5 or any(_crosses_any(planar[j], planar[(j + 1) % 3], ring)
                                     for j in range(3) for ring in group):
                    continue
                roof_candidates.append((size, equipment_center, up, tangent, across))
            if roof_candidates:
                size, equipment_center, up, tangent, across = max(roof_candidates, key=lambda item: item[0])
                roof_height = morphology["roof_height"]
                roof_center = equipment_center + up * (roof_height / 2)
                roof_units = morphology["roof_units"]
                if roof_units == 1:
                    add_box(roof_center, tangent, across, up,
                            size, size * morphology["roof_aspect"], roof_height, feature)
                else:
                    unit_width = size * (0.32 if roof_units == 3 else 0.40)
                    for unit_index in range(roof_units):
                        spacing = 0.32 if roof_units == 3 else 0.54
                        fraction = (unit_index - (roof_units - 1) / 2) * spacing
                        add_box(roof_center + tangent * size * fraction, tangent, across, up,
                                unit_width, size * morphology["roof_aspect"], roof_height, feature)
                if function == "school":
                    tower_height = min(4.0, max(1.2, height * 0.12))
                    tower_size = min(size * 0.26, 1.6)
                    add_box(equipment_center + up * (tower_height / 2), tangent, across, up,
                            tower_size, tower_size, tower_height, feature)
                elif function == "hospital":
                    marker_size = size * 0.85
                    marker_height = max(0.40, roof_height * 0.6)
                    marker_center = equipment_center + up * (roof_height + marker_height / 2)
                    add_box(marker_center, tangent, across, up,
                            marker_size, marker_size * 0.28, marker_height, feature)
                    add_box(marker_center, tangent, across, up,
                            marker_size * 0.28, marker_size, marker_height, feature)
    add_boxes(box_centers, box_east, box_north, box_up, box_sizes, box_features)
    if not triangles:
        return (np.empty((0, 3)), np.empty((0, 3)), np.empty(0, dtype=np.uint32),
                np.empty((0, 3), dtype=np.uint32))
    return (np.asarray(positions), np.asarray(normals), np.asarray(feature_ids, dtype=np.uint32),
            np.asarray(triangles, dtype=np.uint32).reshape(-1, 3))

def _gltf_y_up(vectors):
    """Inverse of the 3D Tiles glTF Y-up to Z-up rotation, for ECEF vectors."""
    return np.asarray(vectors)[..., [0, 2, 1]] * np.array([1, 1, -1])


def write_b3dm(path, positions, normals, batch, indices, center, heights,
               texcoords=None, colors=None, wall_index_count=0, textures=None, emissive=False,
               transparent_style=False, outline_indices=None, futuristic_style=False, detail_indices=None, glass_alpha=None, dark=False,
               compression="none"):
    """positions/normals 为 (V,3) 相对 center 的 float32，batch 为 (V,) float32，indices (T,3)。"""
    # Cesium rotates glTF Y-up into the tile's Z-up frame before RTC_CENTER.
    positions = _gltf_y_up(positions)
    normals = _gltf_y_up(normals)
    flat_idx = indices.reshape(-1)
    parts = [flat_idx.astype(np.uint32).tobytes(), positions.astype(np.float32).tobytes(),
             normals.astype(np.float32).tobytes(), batch.astype(np.float32).tobytes()]
    views, off = [], 0
    for k, data in enumerate(parts):
        views.append({"buffer": 0, "byteOffset": off, "byteLength": len(data),
                      "target": 34963 if k == 0 else 34962})
        off += len(data)
        off += (-off) % 4
    blob = b"".join(parts)
    blob += b"\x00" * ((-len(blob)) % 8)  # glTF 要求 BIN chunk 按 8 字节补齐
    acc = [
        {"bufferView": 0, "componentType": 5125, "count": int(flat_idx.size), "type": "SCALAR",
         "min": [int(flat_idx.min())], "max": [int(flat_idx.max())]},
        {"bufferView": 1, "componentType": 5126, "count": len(positions), "type": "VEC3",
         "min": [float(v) for v in positions.min(axis=0)],
         "max": [float(v) for v in positions.max(axis=0)]},
        {"bufferView": 2, "componentType": 5126, "count": len(normals), "type": "VEC3",
         "min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        {"bufferView": 3, "componentType": 5126, "count": len(batch), "type": "SCALAR",
         "min": [float(batch.min())], "max": [float(batch.max())]},
    ]
    gltf = {
        "asset": {"version": "2.0", "generator": GEN},
        "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"name": "merged_mesh", "primitives": [{
            "attributes": {"POSITION": 1, "NORMAL": 2, "_BATCHID": 3},
            "indices": 0, "material": 0, "mode": 4}]}],
        "materials": [{"name": "default_1.0_1.0_1.0",
                       "pbrMetallicRoughness": {"metallicFactor": 0.3, "roughnessFactor": 0.7}}],
        "accessors": acc, "bufferViews": views, "buffers": [{"byteLength": len(blob)}],
    }
    if textures is not None:
        blob = _attach_textures(gltf, blob, texcoords, colors, wall_index_count, textures, indices, emissive,
                                transparent_style, outline_indices, futuristic_style, detail_indices, glass_alpha, dark)
    if compression == "meshopt":
        from shp_meshopt import compress_building
        gltf, blob = compress_building(gltf, blob)
    gj = _pad(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), 4)
    glb = struct.pack("<3I", 0x46546C67, 2, 12 + 8 + len(gj) + 8 + len(blob)) + \
        struct.pack("<2I", len(gj), 0x4E4F534A) + gj + \
        struct.pack("<2I", len(blob), 0x004E4942) + blob
    ft = _pad(json.dumps({"BATCH_LENGTH": len(heights),
                          "RTC_CENTER": [float(v) for v in center]},
                         separators=(",", ":")).encode("utf-8"), 4)
    bt = _pad(json.dumps({"batchId": list(range(len(heights))),
                          "name": [f"mesh_{i}" for i in range(len(heights))],
                          "height": [round(float(h), 3) for h in heights]},
                         separators=(",", ":")).encode("utf-8"), 4)
    if (28 + len(ft) + len(bt)) % 8:
        bt += b"    "
    body = ft + bt + glb
    total = 28 + len(body)
    total += (-total) % 8
    with open(path, "wb") as fh:
        fh.write(b"b3dm" + struct.pack("<6I", 1, total, len(ft), 0, len(bt), 0))
        fh.write(body + b"\x00" * (total - 28 - len(body)))
    return total


def write_glb(path, positions, normals, batch, indices, center, heights,
               texcoords=None, colors=None, wall_index_count=0, textures=None, emissive=False,
               transparent_style=False, outline_indices=None, futuristic_style=False, detail_indices=None, glass_alpha=None, dark=False,
               compression="none"):
    """3D Tiles 1.1 内容文件：直接写 glb（不再是 b3dm）。

    与 b3dm 的差异：
      * RTC_CENTER 换成节点 translation（glTF 里本来就该这么表达）；
      * BATCH_LENGTH / batchTable 换成 EXT_mesh_features（逐顶点 _FEATURE_ID_0）
        + EXT_structural_metadata（自包含 schema，属性表里存 height）。
        Cesium 据此仍能按要素样式化，但接口是 1.1 的标准扩展。
    """
    # The glTF node translation participates in the same axis conversion.
    positions = _gltf_y_up(positions)
    normals = _gltf_y_up(normals)
    center = _gltf_y_up(center)
    flat_idx = indices.reshape(-1)
    parts = [flat_idx.astype(np.uint32).tobytes(),
             positions.astype(np.float32).tobytes(),
             normals.astype(np.float32).tobytes(),
             batch.astype(np.uint32).tobytes()]
    views, off = [], 0
    for k, data in enumerate(parts):
        views.append({"buffer": 0, "byteOffset": off, "byteLength": len(data),
                      "target": 34963 if k == 0 else 34962})
        off += len(data)
        off += (-off) % 4
    # 属性表的值数组不能带 target（不是顶点属性），单独一段
    hvals = np.asarray([float(h) for h in heights], dtype=np.float32)
    if hvals.size == 0:
        hvals = np.zeros(1, dtype=np.float32)
    hv = hvals.tobytes()
    views.append({"buffer": 0, "byteOffset": off, "byteLength": len(hv)})
    off += len(hv)

    blob = b"".join(parts) + hv
    blob += b"\x00" * ((-len(blob)) % 8)
    nf = max(1, len(heights))
    acc = [
        {"bufferView": 0, "componentType": 5125, "count": int(flat_idx.size), "type": "SCALAR",
         "min": [int(flat_idx.min())], "max": [int(flat_idx.max())]},
        {"bufferView": 1, "componentType": 5126, "count": len(positions), "type": "VEC3",
         "min": [float(v) for v in positions.min(axis=0)],
         "max": [float(v) for v in positions.max(axis=0)]},
        {"bufferView": 2, "componentType": 5126, "count": len(normals), "type": "VEC3",
         "min": [-1.0, -1.0, -1.0], "max": [1.0, 1.0, 1.0]},
        {"bufferView": 3, "componentType": 5125, "count": len(batch), "type": "SCALAR",
         "min": [int(batch.min())], "max": [int(batch.max())]},
    ]
    gltf = {
        "asset": {"version": "2.0", "generator": GEN},
        "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "translation": [float(v) for v in center]}],
        "meshes": [{"name": "merged_mesh", "primitives": [{
            "attributes": {"POSITION": 1, "NORMAL": 2, "_FEATURE_ID_0": 3},
            "indices": 0, "material": 0, "mode": 4,
            "extensions": {"EXT_mesh_features": {"featureIds": [{
                "featureCount": nf, "attribute": 0, "propertyTable": 0}]}}}]}],
        "materials": [{"name": "default_1.0_1.0_1.0",
                       "pbrMetallicRoughness": {"metallicFactor": 0.3, "roughnessFactor": 0.7}}],
        "accessors": acc, "bufferViews": views, "buffers": [{"byteLength": len(blob)}],
        "extensionsUsed": ["EXT_mesh_features", "EXT_structural_metadata"],
        "extensions": {"EXT_structural_metadata": {
            "schema": {"id": "building", "classes": {"building": {"properties": {
                "height": {"type": "SCALAR", "componentType": "FLOAT32", "description": "楼高（米）"}}}}},
            "propertyTables": [{"name": "buildings", "class": "building", "count": nf,
                                 "properties": {"height": {"values": 4}}}]}},
    }
    if textures is not None:
        blob = _attach_textures(gltf, blob, texcoords, colors, wall_index_count, textures, indices, emissive,
                                transparent_style, outline_indices, futuristic_style, detail_indices, glass_alpha, dark)
    if compression == "meshopt":
        from shp_meshopt import compress_building
        gltf, blob = compress_building(gltf, blob)
    gj = _pad(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), 4)
    total = 12 + 8 + len(gj) + 8 + len(blob)
    with open(path, "wb") as fh:
        fh.write(struct.pack("<3I", 0x46546C67, 2, total))
        fh.write(struct.pack("<2I", len(gj), 0x4E4F534A))
        fh.write(gj)
        fh.write(struct.pack("<2I", len(blob), 0x004E4942))
        fh.write(blob)
    return total


def _vertex_normals(pos, tri):
    fn = np.cross(pos[tri[:, 1]] - pos[tri[:, 0]], pos[tri[:, 2]] - pos[tri[:, 0]])
    n = np.zeros((len(pos), 3))
    for k in range(3):
        np.add.at(n, tri[:, k], fn)
    ln = np.linalg.norm(n, axis=1)
    good = ln > 0
    n[good] /= ln[good][:, None]
    n[~good] = (0.0, 0.0, 1.0)
    return n.astype(np.float32)


def _white_mesh(pos, tri, roof_faces, batch):
    """Separate roof and façade normals, with one flat normal per wall quad."""
    roof_faces = np.asarray(roof_faces, dtype=bool)
    # Walls are emitted as (a, b, tb), (a, tb, ta) for each footprint edge.
    # Split at building corners but retain the shared diagonal of each façade.
    walls = tri[~roof_faces].reshape(-1, 2, 3)
    wall_src = np.column_stack((walls[:, 0], walls[:, 1, 2])).ravel()
    wall_pos = pos[wall_src].reshape(-1, 4, 3)
    a, b, tb, ta = wall_pos.transpose(1, 0, 2)
    wall_norm = np.cross(b - a, tb - a) + np.cross(tb - a, ta - a)
    lengths = np.linalg.norm(wall_norm, axis=1)
    good = lengths > 0
    wall_norm[good] /= lengths[good, None]
    wall_norm[~good] = (0.0, 0.0, 1.0)

    roof_src, roof_tri = np.unique(tri[roof_faces].ravel(), return_inverse=True)
    roof_tri = roof_tri.reshape(-1, 3)
    roof_norm = _vertex_normals(pos[roof_src], roof_tri)
    remapped = np.empty_like(tri)
    offsets = np.arange(0, len(wall_src), 4, dtype=tri.dtype)
    corners = np.array([[0, 1, 2], [0, 2, 3]], dtype=tri.dtype)
    remapped[~roof_faces] = (offsets[:, None, None] + corners).reshape(-1, 3)
    remapped[roof_faces] = roof_tri + len(wall_src)
    src = np.concatenate((wall_src, roof_src))
    normals = np.concatenate((np.repeat(wall_norm, 4, axis=0), roof_norm))
    return pos[src], remapped, batch[src], normals


def _feature_groups(segs, start, local_off, plane_e, plane_n):
    """要素的环 -> 分组列表，每组 [外环(逆时针)] + 空洞(顺时针)。

    顶点编号在要素内跨环连续推进（含被跳过的闭合重复点），与瓦片顶点表一致；
    多部件面按包含深度拆分：被偶数个环包住的是外环，奇数个的是空洞，
    空洞归入包含它的最小外环，不再把「最大环之外的全部」都当洞。
    """
    rings, cur, local = [], start, local_off
    for seg in segs:
        n = len(seg)
        pts = seg[:-1] if n > 3 and seg[0] == seg[-1] else seg
        ring = [(float(plane_e[cur + i]), float(plane_n[cur + i]), local + i)
                for i in range(len(pts))]
        cur += n
        local += n  # 闭合重复点不建顶点，但编号游标必须跟着原始点数走
        if len(ring) >= 3:
            rings.append(ring)
    if not rings:
        return []
    depth = [sum(1 for j, o in enumerate(rings)
                 if j != i and _inside(r[0][0], r[0][1], [o]))
             for i, r in enumerate(rings)]
    outers = [i for i in range(len(rings)) if depth[i] % 2 == 0]
    if not outers:  # 理论上不会发生；兑底取面积最大的环当外环
        outers = [max(range(len(rings)), key=lambda i: abs(_area(rings[i])))]
    groups = []
    for i in outers:
        outer = rings[i]
        if _area(outer) < 0:
            outer = outer[::-1]
        holes = []
        for j, r in enumerate(rings):
            if depth[j] % 2 != 1 or not _inside(r[0][0], r[0][1], [rings[i]]):
                continue
            # 嵌套时只归入最小的包含外环，避免岛中洞被重复算进外层
            if any(k != i and abs(_area(rings[k])) < abs(_area(rings[i]))
                   and _inside(r[0][0], r[0][1], [rings[k]]) for k in outers):
                continue
            holes.append(r[::-1] if _area(r) > 0 else r)
        groups.append([outer] + holes)
    return groups


@lru_cache(maxsize=7)
def _worker_textures(building_style):
    return _building_textures(building_style) if building_style != "white" else None


def _build_tile(cell, rings_list, counts, flat_lon, flat_lat, ground, flat_h,
                plane_e, plane_n, out_dir, out_format, building_style, feature_functions=None,
                glass_alpha=None, compression="none"):
    """Build one tile using only its own features and sampled vertex data."""
    cx, cy = cell
    starts = np.cumsum([0] + counts[:-1])
    keys = range(len(rings_list))
    t_lon, t_lat, t_gr, t_h = flat_lon, flat_lat, ground, flat_h
    degraded = 0
    textures = _worker_textures(building_style)
    has_details = building_style in ("futuristic", "dark")
    has_outline = building_style in ("ice", "futuristic", "dark", "neon")
    feature_geometry = []
    base = ecef(t_lon, t_lat, t_gr)
    top = ecef(t_lon, t_lat, t_gr + t_h)
    center = 0.5 * (base.min(axis=0) + base.max(axis=0))
    xyz = np.concatenate([base - center, top - center], axis=0)
    m = len(t_lon)

    idx = []
    roof_faces = []
    outline_segments = []
    batch = np.zeros(2 * m, dtype=np.float32)
    local = 0
    for bi, i in enumerate(keys):
        if bi % 32 == 0:
            check_cancelled()
        s, n = int(starts[i]), counts[i]
        batch[local:local + n] = bi
        batch[m + local:m + local + n] = bi
        groups = _feature_groups(rings_list[i], s, local, plane_e, plane_n)
        local += n
        detail_geometry = []
        if has_details:
            feature_geometry.append(detail_geometry)
        for rings in groups:
            # 墙面：环已归一为「沿行进方向左手边是实体」（外环逆时针、空洞顺时针），
            # 于是外法线一律是 (b-a) × up，两种环用同一套索引顺序，翻转会让空洞内壁
            # 法线扎进楼体里。
            for ring in rings:
                ln = len(ring)
                for j in range(ln):
                    a, b = ring[j][2], ring[(j + 1) % ln][2]
                    ta, tb = a + m, b + m
                    idx += [(a, b, tb), (a, tb, ta)]
                    roof_faces.extend((False, False))
                    if has_outline:
                        outline_segments.append((a, b))
            contour = _contour(rings)
            tris = _ear_clip(contour) if contour else []
            if has_details:
                # Equipment tests the original candidates independently of roof fallback.
                detail_geometry.append((rings, contour, tuple(tris)))
            if tris:
                got = sum(abs(_area([contour[t[0]], contour[t[1]], contour[t[2]]])) for t in tris)
                want = abs(_area(rings[0])) - sum(abs(_area(r)) for r in rings[1:])
                good = all(_inside(sum(contour[t][0] for t in tri) / 3.0,
                                   sum(contour[t][1] for t in tri) / 3.0, rings) for tri in tris)
                if not (abs(got - want) <= max(1e-6, 1e-6 * want) and good):
                    tris = []
            if not tris and glass_alpha is not None:
                # OSM footprint subtraction can produce narrow concavities and holes.
                # GEOS constrained triangulation keeps every boundary segment intact.
                from shapely import constrained_delaunay_triangles
                from shapely.geometry import Polygon
                contour = [vertex for ring in rings for vertex in ring]
                vertex_indices = {(vertex[0], vertex[1]): index for index, vertex in enumerate(contour)}
                polygon = Polygon([(v[0], v[1]) for v in rings[0]],
                                  [[(v[0], v[1]) for v in ring] for ring in rings[1:]])
                from shapely.errors import GEOSException
                from shapely.ops import triangulate
                try:
                    triangles = list(constrained_delaunay_triangles(polygon).geoms)
                except GEOSException:
                    triangles = [triangle for triangle in triangulate(polygon) if polygon.covers(triangle)]
                for triangle in triangles:
                    vertices = list(triangle.exterior.coords)[:3]
                    if _area(vertices) < 0:
                        vertices.reverse()
                    tris.append(tuple(vertex_indices[vertex] for vertex in vertices))
            if not tris:
                outer = rings[0]
                tris = [(0, j, j + 1) for j in range(1, len(outer) - 1)]
                contour = outer
                degraded += 1
            for t in tris:
                idx.append((m + contour[t[0]][2], m + contour[t[1]][2], m + contour[t[2]][2]))
                roof_faces.append(True)

    tri = np.asarray(idx, dtype=np.uint32).reshape(-1, 3)
    # Keep the original ECEF arrays for residual checks after splitting seams.
    original_xyz = xyz
    normals = None
    texture_args = {}
    if building_style == "white":
        xyz, tri, batch, normals = _white_mesh(xyz, tri, roof_faces, batch)
    elif textures is not None:
        xyz, tri, batch, uv, colors, wall_count, source_vertices = _textured_mesh(
            xyz, tri, roof_faces, batch, t_lon, t_lat, t_h, rings_list, building_style, feature_functions)
        texture_args = dict(texcoords=uv, colors=colors, wall_index_count=wall_count, textures=textures,
                            emissive=building_style == "neon",
                            transparent_style=building_style in ("ice", "futuristic", "dark"),
                            futuristic_style=building_style in ("futuristic", "dark"), glass_alpha=glass_alpha,
                            dark=building_style == "dark")
        if has_outline:
            outline_edges = set()
            for a, b in outline_segments:
                roof_a = source_vertices[a + m]
                outline_edges.add((roof_a, source_vertices[b + m]))
                outline_edges.add((source_vertices[a], roof_a))
            texture_args["outline_indices"] = np.asarray(
                [vertex for edge in sorted(outline_edges) for vertex in edge], dtype=np.uint32)
        if has_details:
            detail_pos, detail_norm, detail_batch, detail_tri = _futuristic_details(
                rings_list, starts, keys, t_h, m, original_xyz, feature_geometry, feature_functions)
            if len(detail_tri):
                first = len(xyz)
                xyz = np.vstack((xyz, detail_pos))
                tri = np.vstack((tri, detail_tri + first))
                batch = np.concatenate((batch, detail_batch.astype(np.float32)))
                uv = np.vstack((uv, np.zeros((len(detail_pos), 2), dtype=np.float32)))
                detail_tints = []
                for feature_index in keys:
                    rings = rings_list[feature_index]
                    height = float(t_h[int(starts[feature_index])])
                    function = feature_functions[feature_index] if feature_functions else "unknown"
                    if function == "unknown":
                        detail_tints.append((0.91, 0.97, 1.0))
                    else:
                        morphology = _futuristic_morphology(rings, height, function=function)
                        detail_tints.append(morphology["tints"][1])
                colors = np.vstack((colors, np.asarray(detail_tints, dtype=np.float32)[detail_batch]))
                texture_args["texcoords"] = uv
                texture_args["colors"] = colors
                # Flat normals are retained as the normal attribute for detail vertices.
                texture_args["detail_indices"] = (detail_tri.reshape(-1) + first).astype(np.uint32)
                normals = np.vstack((_vertex_normals(xyz[:first], tri[:-len(detail_tri)]), detail_norm))

    positions = xyz.astype(np.float32)
    uri = f"tile/{cx}/{cy}.{out_format}"
    hs = [float(flat_h[int(starts[i])]) for i in keys]
    vertex_normals = normals if normals is not None else _vertex_normals(xyz, tri)
    check_cancelled()
    if out_format == "glb":
        tile_bytes = write_glb(os.path.join(out_dir, uri), positions, vertex_normals,
                               batch, tri, center, hs, compression=compression, **texture_args)
    else:
        tile_bytes = write_b3dm(os.path.join(out_dir, uri), positions, vertex_normals, batch, tri,
                                center, hs, compression=compression, **texture_args)

    bounds_min, bounds_max = positions.min(axis=0), positions.max(axis=0)
    mid = (bounds_max + bounds_min) / 2.0
    half = (bounds_max - bounds_min) / 2.0
    child = {
        "content": {"uri": uri},
        "boundingVolume": {"box": [float(center[i] + mid[i]) for i in range(3)]
                           + [float(half[0]), 0, 0, 0, float(half[1]), 0, 0, 0, float(half[2])]},
        "geometricError": 0.0,
        "refine": "REPLACE",
    }
    step = max(1, m // 200)
    deltas = np.concatenate((original_xyz[:m:step], original_xyz[m::step])) if step > 1 else original_xyz
    worst = float(np.linalg.norm(deltas.astype(np.float32) - deltas, axis=1).max())
    return (child, float(t_lon.min()), float(t_lat.min()), float(t_lon.max()),
            float(t_lat.max()), worst, degraded, tile_bytes)


def _tile_batches(tasks, max_tiles, max_vertices=4096):
    """Coalesce small tiles without bundling large tiles or taking all work at once."""
    batch, vertices = [], 0
    for index, task in enumerate(tasks):
        check_cancelled()
        size = len(task[3])  # flat_lon has one entry per input vertex
        if batch and vertices + size > max_vertices:
            yield batch
            batch, vertices = [], 0
        batch.append((index, task))
        vertices += size
        if len(batch) == max_tiles or vertices >= max_vertices:
            yield batch
            batch, vertices = [], 0
    if batch:
        yield batch


def _build_tile_batch(batch):
    results = []
    for index, task in batch:
        check_cancelled()
        results.append((index, _build_tile(*task)))
    return results


def _tile_results(tasks, workers, tile_count=None):
    """Bound outstanding tile batches and retain indices for stable output order."""
    if workers == 1:
        for index, task in enumerate(tasks):
            check_cancelled()
            yield index, _build_tile(*task)
        return
    context = multiprocessing.get_context("spawn")
    timeout = 0.25 if cancellation_enabled() else None
    stop_workers = context.Event()
    executor = ProcessPoolExecutor(max_workers=workers, mp_context=context,
                                   initializer=init_worker_cancellation, initargs=(stop_workers,))
    pending = set()
    # Keep at least a few scheduling rounds for small scenes. Large scenes use
    # fewer IPC calls, with at most 2 * workers batches in flight.
    max_tiles = min(8, max(1, math.ceil((tile_count or 0) / (workers * 3))))
    batches = _tile_batches(tasks, max_tiles)
    try:
        for _ in range(workers * 2):
            batch = next(batches, None)
            if batch is None:
                break
            pending.add(executor.submit(_build_tile_batch, batch))
        while pending:
            check_cancelled()
            completed, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for future in completed:
                pending.remove(future)
                yield from future.result()
                batch = next(batches, None)
                if batch is not None:
                    pending.add(executor.submit(_build_tile_batch, batch))
    finally:
        stop_workers.set()
        executor.shutdown(wait=True, cancel_futures=True)


def _resolve_workers(workers, tile_count, vertex_count):
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 0:
        raise ValueError("workers must be a non-negative integer (0 selects automatically)")
    if workers:
        return max(1, min(workers, tile_count))
    # Spawn/import overhead dominates small conversions. Limit automatic memory/CPU use.
    if tile_count < 8 or vertex_count < 20000:
        return 1
    return min(4, os.cpu_count() or 1, tile_count)


def build(shp_path, out_dir, height_field="Height", dem_path=None, geoid_offset=0.0,
          bbox=None, limit=0, tile_size=256.0, out_format="b3dm", building_style="white", workers=0,
          texture_rule="1", compression="none"):
    if building_style not in CITY_BUILDING_STYLES:
        raise ValueError("Unsupported building_style")
    _resolve_workers(workers, 1, 0)
    reader = shapefile.Reader(shp_path)
    fields = [f[0] for f in reader.fields[1:]]
    if height_field not in fields:
        reader.close()
        raise SystemExit(f"字段 {height_field} 不存在，可用字段: {fields}")
    hi = fields.index(height_field)
    functions = None
    try:
        glass = building_style in ("futuristic", "dark")
        if glass:
            if str(texture_rule) not in ("1", "2"):
                raise ValueError("texture_rule must be 1 or 2")
            functions = []

            def classify(record, outer):
                if str(texture_rule) == "1":
                    return "unknown"
                # Deterministic neighborhood patches. The coarse cell keeps nearby
                # buildings visually coherent while a second hash adds restrained variety.
                xs = [float(p[0]) for ring in outer for p in ring]
                ys = [float(p[1]) for ring in outer for p in ring]
                cx = (min(xs) + max(xs)) * 0.5
                cy = (min(ys) + max(ys)) * 0.5
                # Smooth, deterministic neighborhood field at roughly 300 m scale.
                scale = 0.003
                ux, uy = cx / scale, cy / scale
                x0, y0 = math.floor(ux), math.floor(uy)
                tx, ty = ux - x0, uy - y0
                def noise(ix, iy):
                    n = (ix * 73856093) ^ (iy * 19349663)
                    n = (n ^ (n >> 13)) * 1274126177
                    return ((n ^ (n >> 16)) & 0xFFFFFFFF) / 4294967295.0
                def smooth(v):
                    return v * v * (3.0 - 2.0 * v)
                sx, sy = smooth(tx), smooth(ty)
                a = noise(x0, y0) * (1 - sx) + noise(x0 + 1, y0) * sx
                b = noise(x0, y0 + 1) * (1 - sx) + noise(x0 + 1, y0 + 1) * sx
                score = a * (1 - sy) + b * sy
                return ("preset:highrise" if score > 0.94 else
                        "preset:office" if score > 0.78 else "preset:residential")
        rings_list, heights = read_shapes(reader, bbox, limit, hi,
                                          (functions, classify) if glass else None)
    finally:
        reader.close()
    if not rings_list:
        raise SystemExit("没有取到任何面要素")

    return build_features(rings_list, heights, out_dir, dem_path=dem_path,
                          geoid_offset=geoid_offset, tile_size=tile_size,
                          out_format=out_format, building_style=building_style, workers=workers,
                          feature_functions=functions, glass_alpha=0.82 if building_style == "dark" else None,
                          compression=compression)


def build_features(rings_list, heights, out_dir, dem_path=None, geoid_offset=0.0,
                   tile_size=256.0, out_format="b3dm", building_style="white", workers=0,
                   base_heights=None, feature_functions=None, glass_alpha=None, compression="none"):
    """Write WGS84 polygon rings and metre heights through the native tile pipeline."""
    if not rings_list or len(rings_list) != len(heights):
        raise ValueError("Polygon and height lists must be nonempty and have equal length")
    if not math.isfinite(tile_size) or tile_size <= 0:
        raise ValueError("tile_size must be positive and finite")
    if out_format not in ("b3dm", "glb"):
        raise ValueError("out_format must be b3dm or glb")
    if building_style not in CITY_BUILDING_STYLES:
        raise ValueError("Unsupported building_style")
    check_cancelled()
    counts = [sum(len(s) for s in segs) for segs in rings_list]
    starts = np.cumsum([0] + counts[:-1])
    flat_lon = np.array([p[0] for r in rings_list for seg in r for p in seg], dtype=float)
    flat_lat = np.array([p[1] for r in rings_list for seg in r for p in seg], dtype=float)
    flat_h = np.repeat([max(0.0, float(h or 0.0)) for h in heights], counts)
    print(f"要素 {len(rings_list)} 个，顶点 {flat_lon.size} 个")

    if base_heights is not None and len(base_heights) != len(heights):
        raise ValueError("base_heights must match heights")
    if feature_functions is not None and len(feature_functions) != len(heights):
        raise ValueError("feature_functions must match heights")
    ground = np.repeat(base_heights, counts).astype(float) if base_heights is not None else np.zeros(flat_lon.size)
    if dem_path:
        ground = dem_sampler(dem_path)(flat_lon, flat_lat) + geoid_offset
        print(f"DEM 采样（含基准偏移 {geoid_offset:+.1f}）：椭球高 min={ground.min():.1f} "
              f"max={ground.max():.1f}")

    lon_west, lon_east = float(flat_lon.min()), float(flat_lon.max())
    lat_south, lat_north = float(flat_lat.min()), float(flat_lat.max())
    lon_c = 0.5 * (lon_west + lon_east)
    lat_c = 0.5 * (lat_south + lat_north)
    span_x = (lon_east - lon_west) * 111320.0 * math.cos(math.radians(lat_c))
    span_y = (lat_north - lat_south) * 110540.0
    root_ge = max(1.0, math.hypot(span_x, span_y))
    east, north, _ = enu_basis(lon_c, lat_c)
    delta = ecef(flat_lon, flat_lat, ground) - ecef(lon_c, lat_c, 0.0)
    plane_e = delta @ east
    plane_n = delta @ north

    cells = {}
    for i, n in enumerate(counts):
        if i % 128 == 0:
            check_cancelled()
        if n < 3:
            continue
        s = int(starts[i])
        key = (int(math.floor(float(plane_e[s:s + n].mean()) / tile_size)),
               int(math.floor(float(plane_n[s:s + n].mean()) / tile_size)))
        cells.setdefault(key, []).append(i)
    print(f"瓦片划分：{tile_size:.0f} m 网格，{len(cells)} 个非空单元")

    tile_dir = os.path.join(out_dir, "tile")
    os.makedirs(tile_dir, exist_ok=True)
    for cx in sorted({cell[0] for cell in cells}):
        check_cancelled()
        os.makedirs(os.path.join(tile_dir, str(cx)), exist_ok=True)
    worst = 0.0
    degraded, tile_bytes = 0, 0
    z_min = float(ground.min())
    z_max = float((ground + flat_h).max()) + (2.0 if building_style in ("futuristic", "dark") else 0.0)
    lon_min = lat_min = 1e30
    lon_max = lat_max = -1e30

    ordered_cells = sorted(cells.items())
    tile_total = len(ordered_cells)
    progress_step = max(25, math.ceil(tile_total / 100 / 25) * 25)
    tile_started = time.perf_counter()
    worker_count = _resolve_workers(workers, tile_total, int(flat_lon.size))
    print(f"瓦片生成：{worker_count} 个进程", flush=True)

    def tasks():
        for cell, keys in ordered_cells:
            # SHPs are often spatially sorted. Adjacent feature spans can be
            # sliced together, and a contiguous tile needs no concatenate at all.
            slices = []
            for i in keys:
                start = int(starts[i])
                stop = start + counts[i]
                if slices and start == slices[-1].stop:
                    slices[-1] = slice(slices[-1].start, stop)
                else:
                    slices.append(slice(start, stop))
            columns = (flat_lon, flat_lat, ground, flat_h, plane_e, plane_n)
            if len(slices) == 1:
                arrays = [values[slices[0]] for values in columns]
            else:
                arrays = [np.concatenate([values[part] for part in slices]) for values in columns]
            yield (cell, [rings_list[i] for i in keys], [counts[i] for i in keys],
                   *arrays, out_dir, out_format, building_style,
                   [feature_functions[i] for i in keys] if feature_functions else None, glass_alpha, compression)

    children = [None] * tile_total
    for tile_number, (index, result) in enumerate(_tile_results(tasks(), worker_count, tile_total), start=1):
        child, west, south, east, north, residual, tile_degraded, content_bytes = result
        children[index] = child
        lon_min, lat_min = min(lon_min, west), min(lat_min, south)
        lon_max, lat_max = max(lon_max, east), max(lat_max, north)
        worst = max(worst, residual)
        degraded += tile_degraded
        tile_bytes += content_bytes
        if tile_number == 1 or tile_number % progress_step == 0 or tile_number == tile_total:
            elapsed = time.perf_counter() - tile_started
            print(f"进度: 已写入 {tile_number}/{tile_total} 个瓦片，用时 {elapsed:.1f} 秒", flush=True)

    if building_style in ("futuristic", "dark"):
        # Include the outward ledges in the geographic root volume as well.
        latitude_margin = 1.0 / 110000.0
        longitude_margin = latitude_margin / max(math.cos(max(abs(lat_min), abs(lat_max)) * D2R), 1e-6)
        lon_min -= longitude_margin
        lon_max += longitude_margin
        lat_min = max(-90.0, lat_min - latitude_margin)
        lat_max = min(90.0, lat_max + latitude_margin)

    check_cancelled()
    with open(os.path.join(out_dir, "tileset.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "asset": {"version": "1.1" if out_format == "glb" else "1.0", "generator": GEN},
            # 顶层 geometricError 是规范必填项：缺了它 Cesium 算不出屏幕误差，
            # 会停在顶层 tileset.json 不再请求任何瓦片。值按数据范围标定：写死
            # 4*tile_size 会让几十公里的城市要拉到几公里内才出图。
            "geometricError": root_ge,
            "root": {
                "boundingVolume": {"region": [lon_min * D2R, lat_min * D2R, lon_max * D2R,
                                              lat_max * D2R, z_min, z_max]},
                "geometricError": root_ge,
                "refine": "REPLACE",
                "children": children,
            },
        }, fh)
    print(f"三角化退化（忽略空洞）的环组 {degraded} 个，共 {len(children)} 个瓦片（{out_format}）")
    print(f"顶点级残差 max={worst:.6f} m")
    return {"tiles": len(children), "features": len(counts), "vertices": int(flat_lon.size),
            "residual_max_m": worst, "degraded": degraded, "format": out_format, "tile_bytes": tile_bytes}
