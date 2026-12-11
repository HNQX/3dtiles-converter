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

import json
import math
import os
import struct

import numpy as np
import shapefile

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


def write_b3dm(path, positions, normals, batch, indices, center, heights):
    """positions/normals 为 (V,3) 相对 center 的 float32，batch 为 (V,) float32，indices (T,3)。"""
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


def write_glb(path, positions, normals, batch, indices, center, heights):
    """3D Tiles 1.1 内容文件：直接写 glb（不再是 b3dm）。

    与 b3dm 的差异：
      * RTC_CENTER 换成节点 translation（glTF 里本来就该这么表达）；
      * BATCH_LENGTH / batchTable 换成 EXT_mesh_features（逐顶点 _FEATURE_ID_0）
        + EXT_structural_metadata（自包含 schema，属性表里存 height）。
        Cesium 据此仍能按要素样式化，但接口是 1.1 的标准扩展。
    """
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
                "height": {"type": "FLOAT32", "description": "楼高（米）"}}}}},
            "propertyTables": [{"name": "buildings", "class": "building", "count": nf,
                                 "properties": {"height": {"values": 4}}}]}},
    }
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


def build(shp_path, out_dir, height_field="Height", dem_path=None, geoid_offset=0.0,
          bbox=None, limit=0, tile_size=256.0, out_format="b3dm"):
    reader = shapefile.Reader(shp_path)
    fields = [f[0] for f in reader.fields[1:]]
    if height_field not in fields:
        raise SystemExit(f"字段 {height_field} 不存在，可用字段: {fields}")
    hi = fields.index(height_field)
    rings_list, heights = read_shapes(reader, bbox, limit, hi)
    if not rings_list:
        raise SystemExit("没有取到任何面要素")

    counts = [sum(len(s) for s in segs) for segs in rings_list]
    starts = np.cumsum([0] + counts[:-1])
    flat_lon = np.array([p[0] for r in rings_list for seg in r for p in seg], dtype=float)
    flat_lat = np.array([p[1] for r in rings_list for seg in r for p in seg], dtype=float)
    flat_h = np.repeat([max(0.0, float(h or 0.0)) for h in heights], counts)
    print(f"要素 {len(rings_list)} 个，顶点 {flat_lon.size} 个")

    ground = np.zeros(flat_lon.size)
    if dem_path:
        ground = dem_sampler(dem_path)(flat_lon, flat_lat) + geoid_offset
        print(f"DEM 采样（含基准偏移 {geoid_offset:+.1f}）：椭球高 min={ground.min():.1f} "
              f"max={ground.max():.1f}")

    lon_c = 0.5 * (float(flat_lon.min()) + float(flat_lon.max()))
    lat_c = 0.5 * (float(flat_lat.min()) + float(flat_lat.max()))
    span_x = ((float(flat_lon.max()) - float(flat_lon.min()))
              * 111320.0 * math.cos(math.radians(lat_c)))
    span_y = (float(flat_lat.max()) - float(flat_lat.min())) * 110540.0
    root_ge = max(1.0, math.hypot(span_x, span_y))
    east, north, _ = enu_basis(lon_c, lat_c)
    delta = ecef(flat_lon, flat_lat, ground) - ecef(lon_c, lat_c, 0.0)
    plane_e = delta @ east
    plane_n = delta @ north

    cells = {}
    for i, n in enumerate(counts):
        if n < 3:
            continue
        s = int(starts[i])
        key = (int(math.floor(float(plane_e[s:s + n].mean()) / tile_size)),
               int(math.floor(float(plane_n[s:s + n].mean()) / tile_size)))
        cells.setdefault(key, []).append(i)
    print(f"瓦片划分：{tile_size:.0f} m 网格，{len(cells)} 个非空单元")

    os.makedirs(os.path.join(out_dir, "tile"), exist_ok=True)
    children = []
    worst = 0.0
    degraded = 0
    z_min = float(ground.min())
    z_max = float((ground + flat_h).max())
    lon_min = lat_min = 1e30
    lon_max = lat_max = -1e30

    for (cx, cy), keys in sorted(cells.items()):
        os.makedirs(os.path.join(out_dir, "tile", str(cx)), exist_ok=True)
        t_lon = np.concatenate([flat_lon[int(starts[i]):int(starts[i]) + counts[i]] for i in keys])
        t_lat = np.concatenate([flat_lat[int(starts[i]):int(starts[i]) + counts[i]] for i in keys])
        t_gr = np.concatenate([ground[int(starts[i]):int(starts[i]) + counts[i]] for i in keys])
        t_h = np.concatenate([flat_h[int(starts[i]):int(starts[i]) + counts[i]] for i in keys])
        base = ecef(t_lon, t_lat, t_gr)
        top = ecef(t_lon, t_lat, t_gr + t_h)
        center = 0.5 * (base.min(axis=0) + base.max(axis=0))
        xyz = np.concatenate([base - center, top - center], axis=0)
        m = len(t_lon)

        idx = []
        batch = np.zeros(2 * m, dtype=np.float32)
        local = 0
        for bi, i in enumerate(keys):
            s, n = int(starts[i]), counts[i]
            batch[local:local + n] = bi
            batch[m + local:m + local + n] = bi
            groups = _feature_groups(rings_list[i], s, local, plane_e, plane_n)
            local += n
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
                contour = _contour(rings)
                tris = _ear_clip(contour) if contour else []
                if tris:
                    got = sum(abs(_area([contour[t[0]], contour[t[1]], contour[t[2]]])) for t in tris)
                    want = abs(_area(rings[0])) - sum(abs(_area(r)) for r in rings[1:])
                    good = all(_inside(sum(contour[t][0] for t in tri) / 3.0,
                                       sum(contour[t][1] for t in tri) / 3.0, rings) for tri in tris)
                    if not (abs(got - want) <= max(1e-6, 1e-6 * want) and good):
                        tris = []
                if not tris:
                    outer = rings[0]
                    tris = [(0, j, j + 1) for j in range(1, len(outer) - 1)]
                    contour = outer
                    degraded += 1
                for t in tris:
                    idx.append((m + contour[t[0]][2], m + contour[t[1]][2], m + contour[t[2]][2]))

        tri = np.asarray(idx, dtype=np.uint32).reshape(-1, 3)
        positions = xyz.astype(np.float32)
        uri = f"tile/{cx}/{cy}.{out_format}"
        hs = [float(flat_h[int(starts[i])]) for i in keys]
        if out_format == "glb":
            write_glb(os.path.join(out_dir, uri), positions, _vertex_normals(xyz, tri),
                      batch, tri, center, hs)
        else:
            write_b3dm(os.path.join(out_dir, uri), positions, _vertex_normals(xyz, tri), batch, tri,
                       center, hs)

        mid = (positions.max(axis=0) + positions.min(axis=0)) / 2.0
        half = (positions.max(axis=0) - positions.min(axis=0)) / 2.0
        children.append({
            "content": {"uri": uri},
            "boundingVolume": {"box": [float(center[i] + mid[i]) for i in range(3)]
                               + [float(half[0]), 0, 0, 0, float(half[1]), 0, 0, 0, float(half[2])]},
            "geometricError": 0.0,
            "refine": "REPLACE",
        })
        lon_min = min(lon_min, float(t_lon.min()))
        lon_max = max(lon_max, float(t_lon.max()))
        lat_min = min(lat_min, float(t_lat.min()))
        lat_max = max(lat_max, float(t_lat.max()))
        step = max(1, m // 200)
        for j in range(0, m, step):
            worst = max(worst, float(np.linalg.norm(positions[j] - (base[j] - center))))
            worst = max(worst, float(np.linalg.norm(positions[m + j] - (top[j] - center))))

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
            "residual_max_m": worst, "degraded": degraded, "format": out_format}
