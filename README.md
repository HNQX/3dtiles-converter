# SHP / OSGB 转纠偏 3D Tiles 便携包（附 GCJ-02 影像纠偏、DEM 转 Cesium 地形）

[![Latest Release](https://img.shields.io/github/v/release/HNQX/3dtiles-converter)](https://github.com/HNQX/3dtiles-converter/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/HNQX/3dtiles-converter/total)](https://github.com/HNQX/3dtiles-converter/releases)

建筑轮廓 SHP、OSGB 倾斜摄影成果 → Cesium 3D Tiles，自动纠正 fanvanzh/3dtiles 的水平偏移、
浮空与高斯投影畸变；另附 GCJ-02「火星坐标」影像纠偏（第三页签），输出 WGS84 / Web 墨卡托
GeoTIFF，可与真实底图配准；以及 DEM GeoTIFF → Cesium 地形瓦片（第四页签）：
quantized-mesh `.terrain` 金字塔 + layer.json / mbtiles，`CesiumTerrainProvider` 直接加载。

## 快速开始

图形界面（推荐）：双击 `启动界面.bat`，在四个页签（建筑轮廓 SHP / 倾斜摄影 OSGB /
GCJ-02 影像纠偏 / DEM 转 Cesium 地形）里选任务类型与输入，填输出，点「开始转换」。
从 Release 下载的 win64 包已内置便携 Python 与全部依赖，解压即用，无需安装任何东西；
克隆源码运行才需要自备 Python 3。

Docker 一键部署（Alpine，转 SHP 白模）：

```bash
git clone https://github.com/HNQX/3dtiles-converter.git
cd 3dtiles-converter
docker compose up -d --build     # 打开 http://127.0.0.1:8000/
```

只有一个挂载点 `./data` ↔ 容器 `/data`：SHP 丢进 `data\`，页面里填 `/data/建筑.shp`，
输出填 `/data/out/名字`，产物直接落在宿主机的 `data\out\名字`，托管方式随你。容器里没有
Windows 的 `_3dtile.exe`，走内置纯 Python 引擎，**只做 SHP 白模**；OSGB / GLB 请用
Windows 便携包。

网页界面不只有 Docker 能用：双击 `启动Web服务.bat`（或图形界面右下角「Web 界面」按钮）
在本机 `http://127.0.0.1:8765/` 起同一个页面。页面没有鉴权，默认只绑 127.0.0.1。

命令行方式：

```bash
pip install -r requirements.txt   # 或 pip install numpy rasterio pyshp pyproj
python build_3dtiles.py --shp "D:\path\建筑.shp" --out "D:\tiles\输出目录" --name 输出目录名 --visible-km 10
python build_3dtiles.py --osgb "D:\OSGB\成果目录" --out "D:\tiles\输出目录" --geoid-offset -4.58
python gcj_raster.py --input "D:\img\gcj.tif" --output "D:\img\gcj_wgs84.tif" --epsg 4326 --grid 12
python dem_terrain.py --input "D:\dem\地形.tif" --output "D:\tiles\terrain" --threads 4
```

SHP 白模默认走 `bin\_3dtile.exe`（`--enable-lod --enable-simplify`）。`--visible-km` 控制
「相机进入多少公里内开始出瓦片」，留空自动按数据范围标定。
界面「转换引擎」还可选 `native`（纯 Python，**无 LOD**，但能出 `glb` / 3D Tiles 1.1，
也是 Docker/Linux 下唯一可用的路线）。

不知道高度字段叫什么时：`python build_3dtiles.py --list-fields 建筑.shp` 会列出全部 DBF 字段
并标出猜的高度字段；也可以直接加 `--auto-height-field` 让它自己选。图形界面与 Web
界面就是把这个列表做成下拉框。

> [!IMPORTANT]
> 转换器（`bin\_3dtile.exe`）内部只认 ANSI 路径：输入或输出目录带中文时，它建不出
> `attributes.db`，日志报 `Failed to open attribute database` 但**退出码仍是 0**，
> 产物缺根节点 `transform`（脚本最后报 `KeyError: 'transform'`）。当前脚本会自动换到
> 同盘 ASCII 临时目录（目录 junction，不拷数据）里转换再搬回，不必改路径。

SHP 带地形：加 `--dem "D:\path\dem.tif"`；倾斜摄影的 z 多为 1985 正常高，用
`python geoid_offset.py --shp 输入.shp` 或 `--osgb 成果目录` 查 EGM2008 高程异常填给
`--geoid-offset`（太原约 -19.6，合肥约 -4.6）。OSGB 的原点与坐标系从成果根目录的
`metadata.xml` 读取，转换后逐瓦片写回锚点 transform，消掉子午线收敛角、投影比例尺与
切平面曲率带来的米级偏差。

## GCJ-02 影像纠偏

第三个页签（Web 界面同款）把 GCJ-02「火星坐标」影像纠偏到真实坐标：输入带地理参考的
GeoTIFF（GCJ-02 经纬度或墨卡托米，按原点经度自动识别），输出 WGS84（EPSG:4326）或
Web 墨卡托（EPSG:3857）的 LZW 压缩 GeoTIFF，可直接配准到 Cesium / QGIS 的真实底图。
算法与原 osgeo 版 gcj_tool.py 一致：grid×grid 控制点 + TPS 薄板样条 warp，只用项目已有的
numpy / rasterio，不新增依赖。精度为米级残差（GDAL TPS 在规则网格上的数值行为，加密网格
改善有限），gcj2wgs 本身是一次迭代近似；境外坐标原样返回。详见使用手册第六节。

完整参数、自检输出说明、接入 Cesium 步骤与常见问题见 [使用手册.md](./使用手册.md)。

## 来源说明

`bin\` 内的 `_3dtile.exe` 与依赖 DLL 为 [fanvanzh/3dtiles](https://github.com/fanvanzh/3dtiles)（MIT）
及 GDAL、PROJ、OpenSceneGraph 等开源组件的编译产物，版权归原作者所有；
纠偏脚本、图形界面、Web 界面、纯 Python 写出引擎、geoid_offset.py 与 gcj_raster.py
（GCJ-02 影像纠偏，算法移植自 osgeo 版 gcj_tool.py）为本包新增。

## 更新发布

双击 [`发布新版本.bat`](./发布新版本.bat)，按提示输版本号（如 `v1.0.4`）和 GitHub classic token，
脚本会：检查分支与工作区 → 推 main → 建附注 tag → 推 tag → 触发 Actions 打包。

- token 需要 `repo` 权限（<https://github.com/settings/tokens>），输入时不回显，
  只在本次命令里当一次性地址用，**不写进 `.git\config` 或任何文件**
- 连不上 GitHub 时会问代理地址（如 `http://127.0.0.1:10808`），留空则直连
- 也可以手动：

```bash
git tag v1.0.4
git push origin v1.0.4
```

打包逻辑见 [.github/workflows/release.yml](.github/workflows/release.yml)：Windows runner
用官方安装器铺出便携 Python 3.12（含 tkinter）并装齐 requirements，连同源码一起压成
`3dtiles-converter-<tag>-win64.zip` 附加到 Release（排除 .git、Docker 相关文件、
input/output 内容等）。启动器优先用包内 `python\`，找不到再找系统 Python。
镜像不进 zip，克隆仓库后 `docker compose up -d --build` 本地构建。

> AI生成
