"""Generate a portable delivery guide from the published city scene manifests."""
import json
from pathlib import Path, PurePosixPath


README_NAME = "readme.md"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _label(value):
    # Source layer names are data, not Markdown or HTML.
    text = " ".join(str(value).split())
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("`", "&#96;").replace("|", "&#124;").replace("[", "&#91;").replace("]", "&#93;"))


def write_scene_readme(output, *, kind, published_dir=None):
    """Write the standard readme into staging using the final folder name."""
    output = Path(output)
    title = {"shp": "多图层 SHP 城市场景", "osm": "OSM 城市场景"}[kind]
    manifest = _read(output / "scene_layers.json")
    lod = manifest["lod"]
    mode = lod["mode"]
    entry = lod["uri"] if mode == "water_only" else "tileset.json"
    if mode not in {"water_only", "detail_only"} or not (output / entry).is_file():
        raise ValueError(f"无效的城市场景 LOD 入口：{mode}, {entry}")
    name = _label(Path(published_dir if published_dir is not None else output).name)
    rows = []
    if kind == "shp":
        rows.extend([
            ("layers/", "各输入图层的独立索引和原始细节瓦片。建筑的 `tile/` 按网格目录分组；其他图层的模型可能直接放在图层目录内。"),
            ("tilesets/", "按建筑、道路、水系、设施等分类组织的索引。下级目录对应实际存在的子类；这里不复制模型。"),
            ("lod/", "LOD 索引、独立预览和 `lod_report.json`。有合格水面时同时包含 `overview_*` 水面瓦片。"),
            ("lod/detail/", "按区域和网格分组的近景索引，引用 `layers/` 中的原始瓦片，不复制模型。"),
        ])
    else:
        rows.extend([
            ("tile/", "建筑细节瓦片，按网格目录存放；由根目录的 `buildings.tileset.json` 索引。"),
            ("elements/", "道路、轨道、水面、绿地及设施等要素的模型、总索引、分类索引与 `element_metadata.geojson`。"),
        ])
    rows = [(name, purpose) for name, purpose in rows if (output / name).is_dir()]
    body = [f"# {title} · {name}", "", "## 使用哪个入口", "",
            f"- **地图推荐入口：[`{entry}`]({entry})**。当前模式：`{mode}`。",
            "- `tileset.json`：完整细节总入口。只需要完整细节、不需要远景切换时使用。",
            "- `index.html`：浏览器预览；先通过 HTTP(S) 服务访问，不要双击用 `file://` 打开。",
            ("- 远景 LOD1 只显示水面；拉近后由 `REPLACE` 切换到 LOD2 原始细节。"
             if mode == "water_only" else "- 当前没有合格的远景水面，仅输出或索引原始细节，不生成替代水面或建筑占位。"),
            "- 整体 LOD 入口与总入口、分类入口共享细节瓦片；不要同时加载同一批模型，以免叠画。",
            "", "## 目录与文件", "", "| 路径 | 用途 |", "| --- | --- |"]
    body.extend(f"| `{folder}` | {purpose} |" for folder, purpose in rows)
    body.extend([
        "| `scene_layers.json` | 实际图层、分类或标签选择器及 LOD 入口。客户端从这里读取分类与 URI，不要猜目录名。 |",
        "| `scene_report.json` | 生成参数、统计和已记录的限制；用于验收。 |",
        "| `scene_build.log` | 转换阶段、进度和错误信息；排障时查看。 |",
        "| `readme.md` | 本交付及部署说明。 |",
    ])
    if kind == "shp" and (output / "lod/index.html").is_file():
        body.append("| `lod/index.html` | SHP 场景的独立 LOD 预览；`lod/lod_report.json` 记录远景和细节索引统计。 |")
    if kind == "osm":
        body.append("| `osm_scene_manifest.json` | 转换器识别该 OSM 场景的生成器标记。 |")
        if (output / "building_metadata.geojson").is_file():
            body.append("| `building_metadata.geojson` | 建筑轮廓、来源和属性；不是瓦片入口。 |")
        if (output / "buildings.tileset.json").is_file():
            body.append("| `buildings.tileset.json` | 建筑独立索引。 |")
        if mode == "water_only":
            body.append("| `tileset.water-lod.json`、`water-overview.*` | OSM 的远近景入口与水面远景模型；如有 `elements/tileset.without-water.json`，它负责索引非水面要素。 |")
    if manifest.get("layers"):
        body.extend(["", "### 本次实际图层", "", "| 图层 | 入口 | 用途和元数据 |", "| --- | --- | --- |"])
        for layer in manifest["layers"]:
            uri = layer["uri"]
            folder = PurePosixPath(uri).parent.as_posix()
            note = f"`{_label(folder)}/` 下的图层。" if folder != "." else "根目录的独立图层。"
            if layer.get("metadata"):
                note += f" 元数据：`{_label(layer['metadata'])}`。"
            body.append(f"| {_label(layer.get('name', layer.get('id', '')))} | `{_label(uri)}` | {note} |")
    categories = manifest.get("categories", [])
    if categories:
        body.extend(["", "### 分类目录", "", "以下路径只用于按类加载；列出的子类各有自己的索引，仍复用原始图层瓦片。", ""])
        for category in categories:
            folder = PurePosixPath(category["uri"]).parent.as_posix()
            subs = "、".join(f"`{_label(sub['id'])}/`（{_label(sub.get('name', sub['id']))}）" for sub in category.get("subtypes", []))
            body.append(f"- `{_label(folder)}/`：{_label(category.get('name', category['id']))}。" + (f"子目录：{subs}。" if subs else ""))
    body.extend(["", NGINX.replace("__ENTRY__", entry)])
    path = output / README_NAME
    path.write_text("\n".join(body).rstrip() + "\n", encoding="utf-8")
    return path


NGINX = """## Nginx 部署

1. 把**整个场景目录**复制到静态目录下，示例统一使用 `/srv/3dtiles/my-city/`。Windows 可用 `D:/DATA/QGIS/tiles/3dtiles/my-city/`，Nginx 配置里的路径用正斜杠。示例中的 `my-city` 换成实际发布目录名。保持原有层级和文件名，确保 Nginx 用户可读；多瓦片场景还要检查可用空间和文件数限制。
2. 在 Nginx 的 `http {}` 中添加下面的示例 `server`；如果地图已由 Nginx 提供，优先把 `location` 合并到地图所在的 `server`，这样不需要跨域配置。若地图已约定 `/localtile/3dtiles/`，将示例的 URL 前缀一同替换为该前缀；它和 `alias` 路径都保留尾部 `/`。

```nginx
server {
    listen 8080;
    server_name localhost;

    location ^~ /3dtiles/ {
        alias /srv/3dtiles/;
        autoindex off;
        index index.html;
        types {
            application/json       json;
            application/geo+json   geojson;
            model/gltf-binary      glb;
            application/octet-stream b3dm;
            text/html              html;
            text/plain             md log;
            text/css               css;
            application/javascript js mjs;
            application/wasm       wasm;
            image/png              png;
            image/jpeg             jpg jpeg;
            image/svg+xml          svg;
            image/webp             webp;
        }
        default_type application/octet-stream;
    }
}
```

3. 检查后启动或重载：Linux 使用 `sudo nginx -t`，首次启动使用 `sudo systemctl start nginx`，已启动使用 `sudo systemctl reload nginx`；Windows 在 Nginx 目录用 `.\\nginx.exe -t`，首次启动 `Start-Process .\\nginx.exe`，已启动用 `.\\nginx.exe -s reload`。使用自定义配置时，测试与启动/重载应指向同一份配置。
4. 先核验入口，再打开预览。在 Windows PowerShell 可用 `curl.exe` 代替 `curl`：

```shell
curl -I http://localhost:8080/3dtiles/my-city/__ENTRY__
curl -I http://localhost:8080/3dtiles/my-city/index.html
```

地图加载 `http://localhost:8080/3dtiles/my-city/__ENTRY__`；同源项目可使用 `/3dtiles/my-city/__ENTRY__`。把 `localhost` 换成实际域名；HTTPS 地图应通过 HTTPS 或同源代理访问瓦片。只有确需跨域时才给位置块加 `add_header Access-Control-Allow-Origin "https://map.example.com" always;`，Origin 换成地图的实际来源。公共端点应按实际需求限制访问，并检查日志、报告和元数据是否允许对外公开。

## 上线验收与排障

- **检查网络请求**：主索引、外部子索引和至少一个 `.b3dm` 或 `.glb` 均应成功返回；不存在的瓦片应返回 404，不能由 SPA 回退成 HTML。否则检查 URL 前缀、`alias`、大小写、权限及文件是否完整。
- **缩放验收**：远景有水面时确认只显示水面；拉近后检查道路、建筑和水系细节出现。检查地图没有同时加载总入口或重复分类。洞口表现和高程受源数据与地形遮挡影响，不能当作实测地形。
- **预览依赖**：默认预览会从 Cesium CDN 加载资源。离线部署时，生成时指定本地 Cesium 目录，并将其按预览页引用的相对路径一并发布。若自行通过上述 Nginx 位置发布 Cesium 静态资源，应给 `.js`、`.css`、`.wasm` 和图片配置相应 MIME 类型。
- **客户端兼容**：GLB 输出使用 3D Tiles 1.1；建筑启用 Meshopt 时，需要支持 `EXT_meshopt_compression` 的客户端。若版本不支持，升级客户端，或在转换器关闭建筑压缩后重新导出。
- **更新大场景**：发布前保留原入口并在独立版本目录完整上传、抽查后再切换。不要在使用中的目录逐个覆盖大批模型；确认客户端缓存已更新后再清理旧版本。
"""
