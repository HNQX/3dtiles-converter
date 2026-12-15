# SHP / OSGB 转纠偏 3D Tiles 便携包（附 GCJ-02 影像纠偏、DEM 转 Cesium 地形）

[![Latest Release](https://img.shields.io/github/v/release/HNQX/3dtiles-converter)](https://github.com/HNQX/3dtiles-converter/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/HNQX/3dtiles-converter/total)](https://github.com/HNQX/3dtiles-converter/releases)

一套 Cesium 离线数据生产线：四个页签对应四条转换链路，桌面 GUI / Web 界面 / 命令行
三套入口共用同一套参数与自检，Windows 便携包解压即用。

## 功能一览

| # | 页签 | 链路 | 输出 | 可用性 |
| --- | --- | --- | --- | --- |
| 1 | 建筑轮廓 SHP | SHP → 3D Tiles，自动纠偏 | b3dm / glb + tileset.json | 全平台（LOD 仅 Windows） |
| 2 | 倾斜摄影 OSGB | OSGB → 3D Tiles，逐瓦片锚点纠偏 | b3dm + tileset.json | 仅 Windows |
| 3 | GCJ-02 影像纠偏 | 火星坐标影像 → 真实坐标 | WGS84 / Web 墨卡托 GeoTIFF | Windows / 源码运行 |
| 4 | DEM 转 Cesium 地形 | DEM GeoTIFF → quantized-mesh 地形 | .terrain 金字塔 + layer.json / mbtiles | Windows / 源码运行 |

### 1 建筑轮廓 SHP → 3D Tiles

用 `bin\_3dtile.exe`（fanvanzh/3dtiles，带 LOD / 网格简化 / 可选 Draco 压缩）转换后，
自动纠正其水平偏移、悬空与高斯投影畸变。

**能做到**：自动识别高度字段（`--list-fields` / `--auto-height-field`）；
中文路径自动换 ASCII junction 转换再搬回；可选 DEM 贴地；EGM2008 高程异常一键查询；
b3dm 与 glb（3D Tiles 1.1）两种输出；纯 Python 引擎（Linux / Docker 可用，可出 glb）；
几何误差按数据范围自动标定；生成后自动自检瓦片结构。

**限制**：纯 Python 引擎无 LOD；转换器引擎仅 Windows；glb 仅纯 Python 引擎；
SHP 需 WGS84（EPSG:4326），其他坐标系请先重投影。

### 2 倾斜摄影 OSGB → 3D Tiles

**能做到**：原点与坐标系从 metadata.xml 自动读取；转换后逐瓦片写回锚点 transform，
消子午线收敛角、投影比例尺与切平面曲率带来的米级偏差；EGM2008 偏移一键查询；
高度异常自动补齐。

**限制**：仅 Windows 转换器一条路（实景网格暂无纯 Python 实现）；仅 b3dm；
metadata.xml 缺失或 SRS 不对时不纠偏，需 `--srs` / `--origin` 手动指定。

### 3 GCJ-02 影像纠偏

**能做到**：自动识别 GCJ-02 经纬度或墨卡托米坐标；grid×grid 控制点 + TPS 薄板样条
warp（算法与原 osgeo 版 gcj_tool.py 一致，不新增依赖）；输出 WGS84（EPSG:4326）或
Web 墨卡托（EPSG:3857）的 LZW 压缩 GeoTIFF，可直接配准 Cesium / QGIS 真实底图；
境外坐标原样返回。

**限制**：精度为米级残差（GDAL TPS 规则网格 + gcj2wgs 一次迭代近似，加密网格
改善有限）；只做栅格影像，矢量（SHP）纠偏不做。详见使用手册第六节。

### 4 DEM 转 Cesium 地形

**能做到**：任意坐标系 DEM 自动重投影（rasterio + pyproj，无需预先转 4326）；
quantized-mesh（推荐）与 heightmap 两种编码；散列目录 / SQLite mbtiles / 双输出；
33 / 65 / 129 三档网格、5 种采样算法、自适应层级；NoData 平滑填充与有效范围裁剪；
高程基准偏移一键填：1985 高程基准 DEM 加 EGM2008 高程异常（与白膜贴地同值，楼与地形才对齐）；
z0-z3 全球根级填充（Cesium 全球视图无缝洞）；可选 GZIP 压缩；生成离线 Cesium
测试页 terrain.html；逐瓦片自检。

**限制**：整幅读入内存（约 4 字节/像元），超大数据需先分块；带旋转的 GeoTIFF
不支持，请先转正；mbtiles 为文件输出，不含发布服务（目录模式可直接 nginx / IIS
静态发布）。

## 三套入口与平台支持

| 入口 | 覆盖范围 |
| --- | --- |
| 桌面 GUI（`启动界面.bat`） | 四条链路全可用（Windows 便携包，解压即用） |
| Web 界面（`启动Web服务.bat`） | 与桌面同款全功能，本机 `http://127.0.0.1:8765/`，无鉴权仅绑定本机 |
| Docker（Alpine） | **仅 SHP 白模**（native 引擎）：镜像未含 `_3dtile.exe`，也未打包
  gcj_raster / dem_terrain 与 pyproj（见 TODO） |
| 命令行 | 任意平台自备 Python 3 + `requirements.txt`（Linux / macOS 路线 1/3/4 可用） |

工程能力：任务子进程不弹控制台黑窗、随时取消、实时日志与进度；参数全部校验、
错误中文提示；103 项回归测试；CI 自动出 win64 便携包。

## TODO

- [ ] 大 DEM 分块处理（当前整幅进内存，30000×30000 约 3.6 GB）
- [ ] 纯 Python 引擎（SHP）LOD
- [ ] OSGB 的非 Windows 转换路线
- [ ] GCJ-02 矢量（SHP）纠偏
- [ ] mbtiles 地形发布服务示例
- [ ] Docker 镜像补 pyproj 与 gcj_raster / dem_terrain，让容器也能跑纠偏与地形切片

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
# SHP 贴地：另加 --dem "D:\path\dem.tif"；EGM2008 偏移用 geoid_offset.py 查后填 --geoid-offset
```

SHP 白模默认走 `bin\_3dtile.exe`（`--enable-lod --enable-simplify`）。`--visible-km` 控制
「相机进入多少公里内开始出瓦片」，留空自动按数据范围标定。
界面「转换引擎」还可选 `native`（纯 Python，**无 LOD**，但能出 `glb` / 3D Tiles 1.1，
也是 Docker/Linux 下唯一可用的路线）。

不知道高度字段叫什么时：`python build_3dtiles.py --list-fields 建筑.shp` 会列出全部 DBF 字段
并标出猜的高度字段；也可以直接加 `--auto-height-field` 让它自己选。图形界面与 Web
界面就是把这个列表做成下拉框。

完整参数、自检输出说明、接入 Cesium 步骤与常见问题见 [使用手册.md](./使用手册.md)。

## 来源说明

四条链路逐功能标注上游来源：

| # | 功能 | 上游来源 | 本包自研部分 |
| --- | --- | --- | --- |
| 1 | 建筑轮廓 SHP → 3D Tiles | 转换引擎 [fanvanzh/3dtiles](https://github.com/fanvanzh/3dtiles)（MIT，`bin\_3dtile.exe`） | 水平偏移 / 悬空 / 高斯投影畸变自动纠偏；`native` 纯 Python 引擎（shp_tiles.py，可出 glb） |
| 2 | 倾斜摄影 OSGB → 3D Tiles | 同上，转换引擎 [fanvanzh/3dtiles](https://github.com/fanvanzh/3dtiles)（MIT，`bin\_3dtile.exe`） | metadata.xml 原点读取、逐瓦片锚点 transform 纠偏、EGM2008 偏移查询 |
| 3 | GCJ-02 影像纠偏 | 无上游，本项目自研（算法移植自自家旧版 osgeo 版 gcj_tool.py） | 全部：grid×grid 控制点 + TPS 薄板样条 warp，改用 rasterio 不新增依赖 |
| 4 | DEM 转 Cesium 地形 | [ZhuXiaojian-hun/TerrainTool](https://github.com/ZhuXiaojian-hun/TerrainTool/)（思路参考；其无 LICENSE，故未复制代码，按公开 quantized-mesh-1.0 规范自研重写） | dem_terrain.py 全部实现：rasterio 重投影采样、33/65/129 三档网格、NoData 处理、mbtiles、z0-z3 全球根级填充、测试页 |

`bin\` 内的 `_3dtile.exe` 与依赖 DLL 为 [fanvanzh/3dtiles](https://github.com/fanvanzh/3dtiles)（MIT）
及 GDAL、PROJ、OpenSceneGraph 等开源组件的编译产物，版权归原作者所有；
纠偏脚本、图形界面、Web 界面、geoid_offset.py 为本包新增。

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
