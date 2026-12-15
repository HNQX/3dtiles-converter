"""GCJ-02 影像纠偏：把火星坐标 GeoTIFF 转成 WGS84(EPSG:4326) 或 Web 墨卡托(EPSG:3857)。

算法移植自 gcj_tool.py（原 osgeo.gdal 实现），改用项目已有的 rasterio，不新增依赖：
在影像上按 grid×grid 网格生成控制点（像素 -> GCJ 经纬度 -> gcj2wgs -> 目标坐标），
再用 TPS（薄板样条） warp + 双线性重采样写出 LZW 压缩的 tiled GeoTIFF。
源影像的地理参考按原点经度判断：|x|>180 视为 GCJ-02 墨卡托米，否则为 GCJ-02 经纬度。

用法: python gcj_raster.py --input in.tif --output out.tif [--epsg 4326|3857] [--grid 12]

精度说明：与原工具一致，残差为米级（GDAL TPS 在规则控制点网格上的数值行为，
加密网格改善有限）；gcj2wgs 本身是一次迭代近似，境外坐标原样返回。

性能说明：与原工具一致，使用 GDAL 默认的近似变换（0.125 源像素容差）和
双线程；多波段并成一次 warp 调用，避免整幅变换按波段重复计算。
"""

import argparse
import math
import os
import sys
import traceback

import numpy as np
import rasterio
from rasterio.control import GroundControlPoint
from rasterio.crs import CRS
from rasterio.io import MemoryFile
from rasterio.warp import Resampling, calculate_default_transform, reproject

PI = math.pi
A = 6378245.0
EE = 0.00669342162296594323
MERC = 20037508.34  # Web 墨卡托半周长（米），与原工具一致


def _out_of_china(lng, lat):
    return not (73.66 < lng < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(lng, lat):
    ret = -100.0 + 2.0 * lng + 3.0 * lat + 0.2 * lat * lat + 0.1 * lng * lat + 0.2 * math.sqrt(abs(lng))
    ret += (20.0 * math.sin(6.0 * lng * PI) + 20.0 * math.sin(2.0 * lng * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lat * PI) + 40.0 * math.sin(lat / 3.0 * PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(lat / 12.0 * PI) + 320 * math.sin(lat * PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(lng, lat):
    ret = 300.0 + lng + 2.0 * lat + 0.1 * lng * lng + 0.1 * lng * lat + 0.1 * math.sqrt(abs(lng))
    ret += (20.0 * math.sin(6.0 * lng * PI) + 20.0 * math.sin(2.0 * lng * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lng * PI) + 40.0 * math.sin(lng / 3.0 * PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(lng / 12.0 * PI) + 300.0 * math.sin(lng / 30.0 * PI)) * 2.0 / 3.0
    return ret


def gcj2wgs(lng, lat):
    """GCJ-02 -> WGS84（一次迭代近似，与原工具完全一致）；境外原样返回。"""
    if _out_of_china(lng, lat):
        return lng, lat
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * PI
    magic = math.sin(radlat)
    magic = 1 - EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((A * (1 - EE)) / (magic * sqrtmagic) * PI)
    dlng = (dlng * 180.0) / (A / sqrtmagic * math.cos(radlat) * PI)
    mglat = lat + dlat
    mglng = lng + dlng
    return lng * 2 - mglng, lat * 2 - mglat


def lonlat_to_mercator(lon, lat):
    x = lon * MERC / 180.0
    y = math.log(math.tan((90.0 + lat) * PI / 360.0)) / (PI / 180.0)
    y = y * MERC / 180.0
    return x, y


def mercator_to_lonlat(x, y):
    lon = x / MERC * 180.0
    lat = y / MERC * 180.0
    lat = 180.0 / PI * (2.0 * math.atan(math.exp(lat * PI / 180.0)) - PI / 2.0)
    return lon, lat


def build_gcps(transform, width, height, target_epsg=4326, grid_size=12):
    """像素网格 -> 目标坐标系控制点。返回 (gcps, 源是否墨卡托)。"""
    is_mercator = abs(transform.c) > 180
    gcps = []
    for x in np.linspace(0, width, grid_size):
        for y in np.linspace(0, height, grid_size):
            gx = transform.c + x * transform.a + y * transform.b
            gy = transform.f + x * transform.d + y * transform.e
            if is_mercator:
                gcj_lon, gcj_lat = mercator_to_lonlat(gx, gy)
            else:
                gcj_lon, gcj_lat = gx, gy
            wgs_lon, wgs_lat = gcj2wgs(gcj_lon, gcj_lat)
            if target_epsg == 3857:
                dst_x, dst_y = lonlat_to_mercator(wgs_lon, wgs_lat)
            else:
                dst_x, dst_y = wgs_lon, wgs_lat
            gcps.append(GroundControlPoint(row=float(y), col=float(x),
                                           x=float(dst_x), y=float(dst_y), z=0.0))
    return gcps, is_mercator


# rasterio 的 dtype 名 -> VRT dataType 名
_VRT_DT = {"uint8": "Byte", "int8": "Int8", "int16": "Int16", "uint16": "UInt16",
           "int32": "Int32", "uint32": "UInt32", "int64": "Int64", "uint64": "UInt64",
           "float32": "Float32", "float64": "Float64",
           "complex64": "CFloat32", "complex128": "CFloat64"}


def _xml_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _gcp_vrt_xml(src, gcps, dst_crs):
    """给源影像套一层带 GCPList 的 VRT（不带仿射变换）。

    rasterio.reproject 的 Band 源不会把传入的 gcps 挂到数据集上，而 GDAL 的
    SRC_METHOD=GCP_TPS 只认数据集自带的 GCP，所以用 VRT 把控制点带上；
    VRT 按需开窗读源文件，大影像也不整幅进内存。
    """
    gcp_xml = "".join(
        f'<GCP Id="{i}" Info="" Pixel="{g.col:.6f}" Line="{g.row:.6f}" '
        f'X="{g.x:.9f}" Y="{g.y:.9f}" Z="0"/>'
        for i, g in enumerate(gcps))
    bands_xml = []
    for i in range(1, src.count + 1):
        nodata = src.nodatavals[i - 1]
        nd_xml = f"<NoDataValue>{nodata}</NoDataValue>" if nodata is not None else ""
        bands_xml.append(
            f'<VRTRasterBand dataType="{_VRT_DT[src.dtypes[i - 1]]}" band="{i}">'
            f"{nd_xml}"
            f"<SimpleSource>"
            f'<SourceFilename relativeToVRT="0">{_xml_escape(src.name)}</SourceFilename>'
            f"<SourceBand>{i}</SourceBand>"
            f'<SrcRect xOff="0" yOff="0" xSize="{src.width}" ySize="{src.height}"/>'
            f'<DstRect xOff="0" yOff="0" xSize="{src.width}" ySize="{src.height}"/>'
            f"</SimpleSource></VRTRasterBand>")
    return (f'<VRTDataset rasterXSize="{src.width}" rasterYSize="{src.height}">'
            f'<GCPList Projection="{_xml_escape(dst_crs.to_wkt())}">{gcp_xml}</GCPList>'
            + "".join(bands_xml) + "</VRTDataset>")


def convert_tif(input_tif, output_tif, target_epsg=4326, grid_size=12, log=print):
    """纠偏一张 GCJ-02 GeoTIFF；log 回调用于 GUI 实时回显。"""
    if target_epsg not in (4326, 3857):
        raise ValueError("目标坐标系只能是 EPSG:4326 或 EPSG:3857")
    if grid_size < 2:
        raise ValueError("控制点网格至少 2×2")
    if os.path.abspath(input_tif) == os.path.abspath(output_tif):
        raise ValueError("输出不能与输入是同一个文件")
    with rasterio.open(input_tif) as src:
        tr = src.transform
        if tr.is_identity:
            raise ValueError("输入没有地理参考（仿射变换为单位阵），无法纠偏")
        width, height = src.width, src.height
        gcps, is_mercator = build_gcps(tr, width, height, target_epsg, grid_size)
        src_kind = "GCJ-02 墨卡托米" if is_mercator else "GCJ-02 经纬度"
        log(f"GCJ 输入: {input_tif}（{width}x{height}，{src_kind}）")
        dst_crs = CRS.from_epsg(target_epsg)
        dst_name = "WGS84 经纬度" if target_epsg == 4326 else "Web 墨卡托"
        log(f"目标坐标系: EPSG:{target_epsg}（{dst_name}），控制点 {grid_size}x{grid_size}")
        dst_transform, dst_w, dst_h = calculate_default_transform(
            None, dst_crs, width, height, gcps=gcps)
        meta = src.meta.copy()
        meta.update(driver="GTiff", crs=dst_crs, transform=dst_transform,
                    width=dst_w, height=dst_h, compress="lzw", tiled=True,
                    BIGTIFF="IF_SAFER")
        out_dir = os.path.dirname(os.path.abspath(output_tif))
        os.makedirs(out_dir, exist_ok=True)
        log("运行: TPS 薄板样条 warp + 双线性重采样")
        vrt_xml = _gcp_vrt_xml(src, gcps, dst_crs).encode("utf-8")
        bands = list(range(1, src.count + 1))
        # 与原工具一致：使用 GDAL 默认近似容差（0.125 源像素），保留双线程；
        # 多波段一次 warp 只消除逐波段重复计算，不改变转换参数。
        with MemoryFile(vrt_xml) as mf:
            with mf.open() as vrt:
                with rasterio.open(output_tif, "w", **meta) as dst:
                    reproject(rasterio.band(vrt, bands), rasterio.band(dst, bands),
                              dst_crs=dst_crs, dst_transform=dst_transform,
                              src_nodata=src.nodata, dst_nodata=src.nodata,
                              resampling=Resampling.bilinear, num_threads=2,
                              **{"SRC_METHOD": "GCP_TPS"})
    log(f"完成: {output_tif}（{dst_w}x{dst_h}，EPSG:{target_epsg}）")
    return output_tif


def main(argv=None):
    ap = argparse.ArgumentParser(description="GCJ-02 影像纠偏（WGS84 / Web 墨卡托）")
    ap.add_argument("--input", required=True, help="输入 GeoTIFF（GCJ-02 经纬度或墨卡托）")
    ap.add_argument("--output", required=True, help="输出 GeoTIFF 路径")
    ap.add_argument("--epsg", type=int, default=4326, choices=(4326, 3857),
                    help="目标坐标系，默认 4326")
    ap.add_argument("--grid", type=int, default=12, help="控制点网格数，默认 12")
    args = ap.parse_args(argv)
    if not os.path.isfile(args.input):
        print(f"错误：找不到输入 TIF：{args.input}")
        return 1
    try:
        convert_tif(args.input, args.output, args.epsg, args.grid)
    except Exception as exc:
        print(f"错误：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())