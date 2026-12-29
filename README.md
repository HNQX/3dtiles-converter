# SHP / OSGB 转纠偏 3D Tiles 便携包（附 GCJ-02 影像纠偏、DEM 转 Cesium 地形）

[![Latest Release](https://img.shields.io/github/v/release/HNQX/3dtiles-converter)](https://github.com/HNQX/3dtiles-converter/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/HNQX/3dtiles-converter/total)](https://github.com/HNQX/3dtiles-converter/releases)

一套 Cesium 离线数据生产线，提供桌面 GUI、Web 界面和命令行。各链路支持的入口不同；Windows 便携包解压即用。

## 功能一览

> [转换器功能手册](转换器功能手册.md) 覆盖七个桌面页签及各功能的用法与限制；版本变更见[发布说明](RELEASE_NOTES.md)。

| 桌面页签 | 链路 | 输出 |
| --- | --- | --- |
| 建筑 SHP | 建筑轮廓生成 3D Tiles | B3DM 或 GLB |
| OSM 城市场景 | OSM PBF + 可选建筑 SHP | 城市场景、报告、预览 |
| SHP 城市场景 | 多用途 SHP 生成场景 | 总入口、源图层、分类与子类 |
| 倾斜摄影 OSGB | 逐瓦片锚点纠偏（Windows） | B3DM |
| 影像纠偏 | GCJ-02 栅格转真实坐标 | GeoTIFF |
| DEM 地形 | DEM 切片 | 地形目录 / MBTiles |
| OSMIUM 工具 | 裁剪、筛选等 OSM 文件处理 | 文件或日志 |

### SHP 城市场景

在桌面的 **SHP 城市场景** 页签批量添加 SHP，或扫描专门的解压数据目录。逐行确认用途（建筑、道路、轨道、水面、水系线、绿地、设施点），只生成启用的图层。建议在普通分类水面和 AI 解译水面中只启用一套；启用水面和水系线时，水系线仅补水面未覆盖的部分。保留 `.shp`、`.shx`、`.dbf`、`.prj`，若源数据提供 `.cpg` 也应保留。

**范围留空默认保留每个图层自己的全量范围**，不会按建筑范围裁剪其他层。建筑可预先裁成小块。场景使用椭球面作为地表，不是 DEM 贴地；缺少实测宽度、车道数或桥面高程时，样式和桥梁层级只作示意。道路仅在端点近乎重合、方向相接且接续关系唯一时为桥梁推断接坡；引坡可跨多个相接的短路段，不把平面相交的不同层级道路相连，也不补源数据中缺失的线段。对有明确接触的同层机动车道路，分配重复路面并在平交路口截断标线；高架、匝道和环岛不参与此清理。

```powershell
python shp_city_scene.py --layer building '建筑小范围.shp' --layer road '全市路网.shp' --out 'output/scene'
python -m http.server 8000 --directory 'output/scene'
```

白模建筑采用分面的墙面法线，保留清晰的墙角和屋顶轮廓。公园等适合布景的绿地复用 OSM 场景的树木、灌木、花丛和石头模型，按面积限量布置；这些是示意景观，并非真实树点普查。公交站和地铁出入口保留设施模型，并分别加蓝色和橙色的俯视识别标记；标记不是站点地面占地范围。

SHP 和 OSM 的水面、绿地使用独立于道路细节的加载阈值，默认是原始阈值的 3 倍。OSM 的铺装、停车面和运动场也使用这个规则；OSM 树木等独立模型仍保留原阈值。启用水面时，先扣除重叠绿地再种植，保留水面孔洞内的陆地。大片水面的切块只在原水面范围内小幅重叠，减少瓦片接缝，不外扩岸线。

SHP 和 OSM 的水面样式按数据中的水体类型匹配：浅水／泉水／未标深水的湖泊用清澈静水，池塘用圆形涟漪，溪流用方向性波纹和少量白沫，河道／水库／明确标为深水的区域用深蓝绿缓波；不明确的 `water` 用中性色，湿地不套水面材质。这是外观分类，不代表实测水深。可用 `water_style` 字段或标签明确覆盖为 `clear`、`ripple`、`stream`、`deep` 或 `neutral`。导出时只在水面网格写入 `_WATER` 属性；支持该属性的 Cesium 查看器用 Cesium 自带法线贴图做动态效果，其他查看器仍可显示不透明的静态底色。

局部出图时建议指定 WGS84 范围（命令行 `--bbox 西,南,东,北`）。WGS84 建筑图层会先按 SHP 记录的外包框跳过范围外要素，再精确裁剪跨边界建筑；生成报告中 `bbox_rejected` 是跳过的建筑记录数，`parse_seconds` 和 `mesh_seconds` 分别记录读取裁剪和网格生成耗时。

设施点 SHP 可在同一层用 `fclass` 区分 `hospital`、`school`、`library`、`museum`、`park`、`attraction`（不同颜色的点标志），未识别的类别保留通用标志；点标志不代表设施的实际建筑轮廓。

默认基础网格边长为 256 米，建筑仍按基础网格处理。道路、轨道、水面、水系线、绿地、设施点默认把相邻 4×4 个基础网格的网格模型合写（默认约 1024 米），不简化几何；密集区域按顶点数和三角面数再分文件。GUI 默认启用；命令行可加 `--pack-cells 2` 使用 2×2，或 `--pack-cells 1` 关闭相邻网格合写。

输出目录请选择新的或空的。通过本地 HTTP 打开 `index.html` 可独立开关图层，其他客户端可直接加载总 `tileset.json`。`scene_report.json` 记录源路径、基础网格、合写网格及输出数量。

道路生成时会尝试在有明确共用端点的桥面与引道之间接坡；同类主线与匝道形成明确分叉时，各支路在桥端采用同一高度。相邻分叉之间若有短连接段且两端要求同高，则保持其连续，不强行降到地面。仅在平面交叉的上下层道路不会被自动连接；无法可靠推断坡度的端点仍保留原状。更新此效果需要重新生成道路瓦片，仅重建 LOD 索引不会修改已有路面。

### 各生成路线的 LOD 支持

- **SHP 城市场景**：自动生成 `lod/tileset.json`。有合格面状水体时，LOD1 只显示水面，LOD2 显示完整建筑、道路和其他细节；无水面分区的细节也由水面层级控制，不提前出现。没有合格水面时，该入口仅索引原始细节（报告标记 `detail_only`），不造水面或建筑代理。B3DM / GLB 共用此逻辑。
- **OSM 城市场景（含 SHP 建筑融合）**：有合格水面时自动生成 `tileset.water-lod.json`，水面远景与全部完整细节共用 `REPLACE` 切换，不让建筑、道路从独立分支提前出现；无合格水面时保留普通完整细节入口（`lod.mode` 为 `detail_only`）。
- **场景预览**：优先加载上述 LOD 入口，不再同时加载分类细节图层绕过 LOD。需要单独查看分类时使用分类入口。
- **单独 SHP → 3D Tiles / native**：只有空间分块和完整建筑，没有几何简化 LOD，也没有水面输入，不生成虚假的河流远景或建筑代理。
- **单独 SHP / Windows tool**：LOD 和简化由外部转换器控制，不支持按水面/建筑分类的场景两级策略；需要此策略请使用 SHP 城市场景。
- **OSGB**：保留原成果及外部转换器的 LOD；无法可靠拆分河流与建筑。DEM 地形使用自身层级，影像纠偏和 PBF 裁剪不适用城市场景 LOD。

以上统一的是后续生成逻辑；已有产物需重建相应 LOD。不要同时加载普通总入口与 LOD 入口。

### 体积、并行与远近景 LOD

SHP 城市场景默认对建筑瓦片使用 **Meshopt 无损网格压缩**。只合并所有顶点属性按字节相同的顶点，不简化近景网格，也不改变坐标、材质、贴图或拾取编号。要求客户端支持 `EXT_meshopt_compression`；旧客户端可在桌面选 `none`，或命令行加 `--building-compression none`。较小且压缩后不会变小的瓦片保留原编码。此设置适用于 B3DM 和 GLB，不影响单独的 SHP 白模或 OSM 城市场景。

OSM / 多图层 SHP 城市场景会在产物根目录自动写入 `readme.md`：解释实际输出的目录、图层、LOD 入口，并附 Nginx 配置、上线验收与排障步骤。部署时请整目录发布，保持相对路径不变。

`--workers 0`（默认）自动分配进程；`--workers 1` 强制串行。建筑小瓦片按批派发，其他图层按打包区块并行生成。压缩在建筑工作进程内完成，不写一份未压缩的中间结果；小任务自动避免多进程启动成本。`scene_report.json` 记录分层耗时和建筑瓦片字节数。

地图建议只加载 `lod/tileset.json`：有合格水面时，高空只显示来自水面 SHP 的主要河湖，不生成远景道路或水系线，不生成中景简化建筑；LOD1 仅显示河流水面，LOD2 按区替换为完整建筑和其他细节，不重复存储近景文件。启用图层和裁剪范围仍按本次任务。`lod/index.html` 可用来预览；原总入口和分类入口仍可用，不要和 LOD 同时加载。部署时参见场景根目录自动生成的 `readme.md`。

### 分别加载 SHP 场景图层

同一次生成既保留全部图层的 `tileset.json`，也为有内容的分类输出固定入口。客户端只加载所需的 URL，不必先加载总场景。例如：

```javascript
const roads = await Cesium.Cesium3DTileset.fromUrl('/scene/tilesets/road/tileset.json');
viewer.scene.primitives.add(roads);
```

- 路网：`tilesets/road/tileset.json`；全部水系：`tilesets/water/tileset.json`；仅水面或仅水系线：分别使用 `tilesets/water_area/tileset.json` 或 `tilesets/water_line/tileset.json`。
- 建筑、轨道、绿地、设施点使用 `tilesets/building/tileset.json`、`tilesets/rail/tileset.json`、`tilesets/green/tileset.json`、`tilesets/poi/tileset.json`。
- `scene_layers.json` 的 `categories` 列出分类 URL 及实际存在的 `subtypes`（含名称、URL、来源和数量）；`layers` 仍列出每个有输出的原始 SHP。没有可输出要素的类别不创建目录。客户端可直接按这份清单生成开关，而不用猜 URL。
- 路网和设施点会按子类独立打包。只输入公交站时，设施点分类下只生成 `tilesets/poi/bus_stop/tileset.json` 这个子类入口；同时输入地铁口时才会增加 `tilesets/poi/subway_entrance/tileset.json`。`tilesets/poi/tileset.json` 仍可一次加载所有设施点。
- 子类规则集中维护在 `shp_scene_taxonomy.py`：道路包括高速及快速路、主次干道及支路、居住区道路、服务道路、步行道与台阶、骑行道等；设施点包括公交站、地铁出入口、轮渡码头、景点、公园点、学校、图书馆等。无法识别的要素归入对应的 `other`，不会丢弃；新类别可以扩充，已发布的子类 ID 保持不变。
- 分类入口只引用已有瓦片，不复制模型。部署时请一起保留输出下的 `tilesets/` 和 `layers/`；不要同时加载总场景与其中的分类，以免重复渲染。独立加载仍使用本次生成的几何，例如水系线已扣掉启用水面的覆盖区。

### 城市场景运行日志与清理（SHP / OSM）

- 输出目录下的 `scene_build.log` 每行是一条 JSON 记录。`timestamp` 含本地时区偏移，`run_id` 区分运行批次，`stage` 是阶段名，`duration_seconds` 记录该阶段耗时或任务总耗时，`status` 标记成功、失败或取消。同一目录的日志保留历次记录。
- 中间产物写入与输出同一磁盘上的专用应用缓存，以便最后原子切换。正常完成、失败或在桌面／Web 点击取消后，只清理本次任务的临时子目录，不清理 `venv`、输入文件或其他任务的缓存。共享缓存中的小型锁文件不是生成产物。
- 城市场景取消会等待程序退出并收尾。日志在任务收尾时写入；掉电或强制结束进程可能留下缓存，且本次日志可能未写入。若发布失败且自动回滚也失败，程序保留可恢复的旧场景并报告位置。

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

- 桌面 GUI：当前源码工作区提供七个页签；Windows 便携包以对应发布版本为准。
- 源码 Web：提供建筑 SHP、OSGB（需 Windows）、影像纠偏、DEM 地形及 OSMIUM 工具；不提供两种城市场景的页面入口。默认只绑定本机 `127.0.0.1:8765`，无内置鉴权。
- Docker：当前镜像配方包含纯 Python 建筑 SHP 路线和 OSMIUM 工具，不包含 OSGB、影像纠偏、地形和城市场景链路。
- 命令行：各链路另有脚本或外部工具入口，平台与依赖见[功能手册](转换器功能手册.md)。

## TODO

- [ ] 继续提速城市场景道路层：评估按合写网格做有界并行，比较单进程与多进程的耗时、峰值内存及逐文件输出一致性，避免全量数据的内存峰值失控。

- [ ] 大 DEM 分块处理（当前整幅进内存，30000×30000 约 3.6 GB）
- [ ] 纯 Python 引擎（SHP）LOD
- [ ] OSGB 的非 Windows 转换路线
- [ ] GCJ-02 矢量（SHP）纠偏
- [ ] mbtiles 地形发布服务示例
- [ ] Docker 镜像补 pyproj 与 gcj_raster / dem_terrain，让容器也能跑纠偏与地形切片

### 低优先级 TODO：城市场景视觉瑕疵

- [ ] 重庆全量场景：水面仍可见方格线，草地也曾出现较淡的同类线条。后续用固定视角区分几何接缝、深度冲突与贴图问题，暂不再调大纹理尺寸。
- [ ] 重庆全量场景：个别匝道和交汇处仍有路面、标线重叠。后续区分正常立体交叉与同高程异常重叠，保留合理的立交结构。
- [ ] 重庆河内仍有来源待确认的细线；后续从原始图层和要素属性核对，在确认前不删除。

### 城市场景桥隧道路（SHP / OSM）

两种城市场景把可确认的桥段接头按同一规则处理，并保留明确标注的道路隧道，不把整段隧道投影到地表。深度按层级估算（至少 6 m），不是实测高程。SHP 的 `tunnel_metadata.json` 和 OSM 的 `element_metadata.geojson` 记录示意深度、洞口和未解决的高程连接。地下部分可能被地球或地形遮挡，需要地下视角才能观察。

洞口只在唯一的地上道路续接处生成：OSM 要求共享源节点，SHP 要求端点近乎重合（0.05 m）；均要求同道路类别且方向相接。长度允许时采用 1:18 示意过渡；长度不足时保留地下洞口并标记 `connection_unresolved`，不制造陡坡或声称已经贯通。洞口只归属一个空间片段，避免瓦片边界重复。单独建筑 SHP 不读取路网，不适用此规则。

## 快速开始

图形界面（推荐）：双击 `启动界面.bat`，按所需功能选择页签，核对输入与输出后点「开始转换」。源码运行先安装依赖；便携包以发行版本说明为准。

Docker 一键部署（Alpine，建筑 SHP 与 OSMIUM）：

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
