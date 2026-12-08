"""按 SHP 中心位置查 EGM2008 高程异常，给出 --geoid-offset 建议值。

偏移的含义：Cesium 场景用椭球高，而国内 DEM 多为 1985 国家高程基准（正常高），
两者差一个高程异常 ζ（≈ EGM2008 大地水准面差距 N）。楼底椭球高 = DEM采样值 + ζ。

用法：python geoid_offset.py --shp <建筑SHP> [--lon x --lat y]
依赖：pyshp + rasterio（与 build_3dtiles.py 相同，无新增依赖）。
数据：data/egm2008_25_regional.tif —— 全球 EGM2008 2.5′ 网格裁剪出 60~140E / 15~55N，
      来源 https://cdn.proj.org/us_nga_egm08_25.tif。范围外的位置请重新下载全球文件替换。
"""

import argparse
import os
import sys

import numpy as np
import shapefile

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data", "egm2008_25_regional.tif")
BOUNDS = (60.0, 15.0, 140.0, 55.0)


def shp_center(path):
    reader = shapefile.Reader(path)
    lons, lats = [], []
    for shape_rec in reader.iterShapeRecords():
        for p in shape_rec.shape.points:
            lons.append(p[0])
            lats.append(p[1])
    if not lons:
        raise SystemExit("SHP 里没有读到任何顶点")
    return 0.5 * (min(lons) + max(lons)), 0.5 * (min(lats) + max(lats)), len(lons)


def egm_lookup(lon, lat):
    import rasterio

    if not os.path.exists(DATA):
        raise SystemExit(f"缺数据文件 {DATA}（见脚本头部说明，可从 cdn.proj.org 重新获取）")
    src = rasterio.open(DATA)
    t = src.transform
    fx = (lon - t.c) / t.a
    fy = (lat - t.f) / t.e
    c0, r0 = int(np.floor(fx)), int(np.floor(fy))
    if c0 < 0 or r0 < 0 or c0 + 1 >= src.width or r0 + 1 >= src.height:
        raise SystemExit(f"位置 ({lon:.4f}, {lat:.4f}) 超出数据范围 {BOUNDS}，"
                         f"请用全球网格替换 data\\egm2008_25_regional.tif")
    a = src.read(1)
    dx, dy = fx - c0, fy - r0
    v00, v01 = a[r0, c0], a[r0, c0 + 1]
    v10, v11 = a[r0 + 1, c0], a[r0 + 1, c0 + 1]
    return float(v00 * (1 - dx) * (1 - dy) + v01 * dx * (1 - dy)
                 + v10 * (1 - dx) * dy + v11 * dx * dy)


def main():
    ap = argparse.ArgumentParser(description="查询 SHP 中心处 EGM2008 高程异常，建议 --geoid-offset")
    ap.add_argument("--shp", required=True, help="建筑轮廓 SHP（WGS84）")
    ap.add_argument("--lon", type=float, default=None, help="手动指定经度（默认取 SHP 顶点 bbox 中心）")
    ap.add_argument("--lat", type=float, default=None, help="手动指定纬度")
    args = ap.parse_args()

    if not os.path.exists(args.shp):
        raise SystemExit(f"找不到 {args.shp}")
    if args.lon is None or args.lat is None:
        lon, lat, n = shp_center(args.shp)
        print(f"SHP 顶点 {n} 个，中心 lon={lon:.5f} lat={lat:.5f}")
    else:
        lon, lat = args.lon, args.lat
        print(f"指定位置 lon={lon:.5f} lat={lat:.5f}")
    zeta = egm_lookup(lon, lat)
    print(f"EGM2008 高程异常 ζ = {zeta:+.2f} m")
    print(f"建议参数：--geoid-offset {zeta:.2f}")
    print(f"OFFSET={zeta:.2f}")
    print("（仅当 DEM 为 1985 高程基准/正常高时使用；DEM 为椭球高则留 0。"
          "转换后可按楼底与影像的贴合情况微调）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
