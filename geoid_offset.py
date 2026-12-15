"""按 SHP 中心位置查 EGM2008 高程异常，给出 --geoid-offset 建议值。

偏移的含义：Cesium 场景用椭球高，而国内 DEM 多为 1985 国家高程基准（正常高），
两者差一个高程异常 ζ（≈ EGM2008 大地水准面差距 N）。楼底椭球高 = DEM采样值 + ζ。

用法：python geoid_offset.py --shp <建筑SHP> | --osgb <成果目录> | --tif <DEM GeoTIFF> | --lon x --lat y
依赖：pyshp + rasterio（与 build_3dtiles.py 相同）；--osgb 另需 pyproj（纠偏时本来就要用）。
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
    ap = argparse.ArgumentParser(description="查询 EGM2008 高程异常，建议 --geoid-offset")
    ap.add_argument("--shp", help="建筑轮廓 SHP（WGS84），取其顶点 bbox 中心")
    ap.add_argument("--osgb", help="OSGB 成果目录，读 metadata.xml 原点定位")
    ap.add_argument("--tif", help="DEM GeoTIFF，取其范围中心（任意坐标系自动转 WGS84）")
    ap.add_argument("--lon", type=float, default=None, help="手动指定经度（默认取上面两者算出的中心）")
    ap.add_argument("--lat", type=float, default=None, help="手动指定纬度")
    args = ap.parse_args()

    if args.lon is None or args.lat is None:
        if args.osgb:
            if not os.path.isdir(args.osgb):
                raise SystemExit(f"找不到 {args.osgb}")
            from build_3dtiles import read_osgb_metadata

            meta = read_osgb_metadata(args.osgb)
            if meta["lon0"] is None:
                raise SystemExit("metadata.xml 的 SRSOrigin 不是经纬度，请改用 --lon/--lat")
            lon, lat = meta["lon0"], meta["lat0"]
            print(f"OSGB 模型中心 lon={lon:.5f} lat={lat:.5f}")
        elif args.shp:
            if not os.path.exists(args.shp):
                raise SystemExit(f"找不到 {args.shp}")
            lon, lat, n = shp_center(args.shp)
            print(f"SHP 顶点 {n} 个，中心 lon={lon:.5f} lat={lat:.5f}")
        elif args.tif:
            if not os.path.isfile(args.tif):
                raise SystemExit(f"找不到 {args.tif}")
            import rasterio
            from rasterio.warp import transform_bounds
            with rasterio.open(args.tif) as src:
                crs = src.crs or rasterio.crs.CRS.from_epsg(4326)  # 无 CRS 时按经纬度理解
                b = transform_bounds(crs, "EPSG:4326", *src.bounds)
            lon, lat = 0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3])
            print(f"DEM 范围中心 lon={lon:.5f} lat={lat:.5f}")
        else:
            raise SystemExit("请用 --shp / --osgb / --tif 指定数据，或直接给 --lon 与 --lat")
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
