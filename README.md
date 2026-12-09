# SHP 转纠偏 3D Tiles 便携包

[![Latest Release](https://img.shields.io/github/v/release/HNQX/3dtiles-converter)](https://github.com/HNQX/3dtiles-converter/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/HNQX/3dtiles-converter/total)](https://github.com/HNQX/3dtiles-converter/releases)

建筑轮廓 SHP → Cesium 3D Tiles 白模，自动纠正 fanvanzh/3dtiles 的水平偏移与浮空问题。

## 快速开始

图形界面（推荐）：双击 `启动界面.bat`，选 SHP、填输出目录，有 DEM 就选上，点「开始转换」。

命令行方式：

```bash
pip install numpy rasterio pyshp   # 首次使用
python build_3dtiles.py --shp "D:\path\建筑.shp" --out "D:\tiles\输出目录" --name 输出目录名
```

带地形：加 `--dem "D:\path\dem.tif"`，偏移量先用 `python geoid_offset.py --shp 输入.shp` 查
（1985 高程基准的 DEM 必需；太原 EGM2008 约 -19.6）。

完整参数、自检输出说明、接入 Cesium 步骤与常见问题见 [使用手册.md](./使用手册.md)。

## 来源说明

`bin\` 内的 `_3dtile.exe` 与依赖 DLL 为 [fanvanzh/3dtiles](https://github.com/fanvanzh/3dtiles)（MIT）
及 GDAL、PROJ、OpenSceneGraph 等开源组件的编译产物，版权归原作者所有；
纠偏脚本、图形界面与 geoid_offset.py 为本包新增。

## 更新发布

推送代码只更新仓库；需要发新版时打 tag 并推送，GitHub Actions 会自动打包并发布 Release：

```bash
git tag v1.0.1
git push origin v1.0.1
```

打包逻辑见 [.github/workflows/release.yml](.github/workflows/release.yml)（排除 .git、
input/output 内容等仓库文件，产出 `3dtiles-converter-<tag>-win64.zip` 附加到 Release）。
