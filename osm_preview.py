"""Write a token-free Cesium preview for a generated OSM city scene."""
from pathlib import Path
import html
import json
import os
from urllib.parse import quote


def write_preview(out_dir, cesium_dir=None, *, title="OSM 城市场景预览", published_dir=None):
    """Return index.html, using CDN Cesium or a local Build/Cesium directory.

    Local resources are referenced relative to the output folder, so serve a
    common ancestor of both directories when previewing over HTTP. A caller
    writing into staging can supply the final page directory separately.
    """
    output = Path(out_dir).resolve()
    if cesium_dir is None:
        resource_url = "https://cesium.com/downloads/cesiumjs/releases/1.124/Build/Cesium/"
    else:
        resources = Path(cesium_dir).resolve()
        if not (resources / "Cesium.js").is_file():
            raise ValueError(f"Cesium directory must contain Cesium.js: {resources}")
        page_directory = Path(published_dir).resolve() if published_dir is not None else output
        resource_url = quote(os.path.relpath(resources, page_directory).replace(os.sep, "/"), safe="/:") + "/"
    output.mkdir(parents=True, exist_ok=True)
    page = _PAGE.replace("__PREVIEW_TITLE__", html.escape(title))
    page = page.replace("__WATER_SHADER__", _WATER_SHADER)
    page = page.replace("__CESIUM_BASE_JSON__", json.dumps(resource_url))
    page = page.replace("__CESIUM_BASE_HTML__", html.escape(resource_url, quote=True))
    layer_file = output / "scene_layers.json"
    layers = json.loads(layer_file.read_text(encoding="utf-8"))["layers"] if layer_file.exists() else []
    report_file = output / "scene_report.json"
    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.exists() else {}
    lod = report.get("lod") or {}
    lod_entry = (lod.get("uri") or (report.get("water_lod") or {}).get("entry")
                 if lod.get("mode") != "detail_only" else None)
    lod_entry = lod_entry if lod_entry and (output / lod_entry).is_file() else None
    page = page.replace("__SCENE_ENTRY_JSON__", json.dumps(lod_entry or "tileset.json"))
    page = page.replace("__HAS_SCENE_LOD__", "true" if lod_entry else "false")
    page = page.replace("__LAYERS_JSON__", json.dumps(layers, ensure_ascii=False).replace("<", "\\u003c"))
    page = page.replace("__SUMMARY_JSON__", json.dumps({"buildings": report.get("building_features", report.get("features", 0)), "elements": report.get("element_features", 0)}, ensure_ascii=False))
    destination = output / "index.html"
    destination.write_text(page, encoding="utf-8")
    return destination


# Matches the water shader used by the Cesium map client. Keep the _WATER
# vertex attribute and metric UV contract shared by both preview modes.
_WATER_SHADER = r'''
function createWaterSurfaceShader() {
    return new Cesium.CustomShader({
        uniforms: {
            u_waterNormal: {
                type: Cesium.UniformType.SAMPLER_2D,
                value: new Cesium.TextureUniform({
                    url: Cesium.buildModuleUrl('Assets/Textures/waterNormalsSmall.jpg'),
                    repeat: true,
                    minificationFilter: Cesium.TextureMinificationFilter.LINEAR_MIPMAP_LINEAR,
                }),
            },
        },
        fragmentShaderText: `
float waterHash(vec2 p) {
    return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453);
}

vec2 waterRings(vec2 uv, float time) {
    vec2 cell = floor(uv);
    vec2 ripple = vec2(0.0);
    for (int y = -1; y <= 1; ++y) {
        for (int x = -1; x <= 1; ++x) {
            vec2 key = cell + vec2(float(x), float(y));
            float seed = waterHash(key);
            vec2 center = key + vec2(seed, waterHash(key + 21.7));
            vec2 delta = uv - center;
            float distanceToCenter = length(delta);
            float age = fract(time * 0.24 + seed);
            float wave = distanceToCenter - age * 0.74;
            float envelope = (1.0 - smoothstep(0.0, 0.23, abs(wave))) * sin(age * 3.14159);
            ripple += delta / max(0.001, distanceToCenter) * sin(wave * 65.0) * envelope;
        }
    }
    return ripple;
}

void fragmentMain(FragmentInput fsInput, inout czm_modelMaterial material) {
    vec3 water = fsInput.attributes.water;
    vec2 uv = fsInput.attributes.texCoord_0;
    vec3 position = fsInput.attributes.positionEC;
    float distanceToEye = length(position);
    vec2 du = dFdx(uv);
    vec2 dv = dFdy(uv);
    vec3 dx = dFdx(position);
    vec3 dy = dFdy(position);
    float detail = (1.0 - smoothstep(220.0, 1000.0, distanceToEye)) *
                   (1.0 - smoothstep(0.13, 0.65, max(length(du), length(dv))));
    float time = czm_frameNumber / 60.0;
    bool clear = water.x < 1.5;
    bool ripple = water.x >= 1.5 && water.x < 2.5;
    bool stream = water.x >= 2.5 && water.x < 3.5;
    bool deep = water.x >= 3.5 && water.x < 4.5;
    // The default drift moves the wave detail, not a modelled current.
    vec2 drift = length(water.yz) > 0.5 ? water.yz : vec2(0.8, 0.35);
    float speed = stream ? 0.19 : deep ? 0.031 : 0.014;
    if (detail > 0.001) {
        vec2 n1 = textureGrad(u_waterNormal, uv - drift * time * speed, du, dv).rg * 2.0 - 1.0;
        vec2 n2 = textureGrad(u_waterNormal, vec2(-uv.y, uv.x) * 0.73 + vec2(time * 0.014, 0.39),
                              vec2(-du.y, du.x) * 0.73, vec2(-dv.y, dv.x) * 0.73).rg * 2.0 - 1.0;
        vec2 slope = (n1 * 0.68 + vec2(n2.y, -n2.x) * 0.32) * (clear ? 0.14 : stream ? 0.50 : 0.27);
        if (ripple) slope += waterRings(uv * 2.1, time) * 0.18;

        // UV metric derivatives establish the same east/north tangent frame
        // across independently centred RTC tiles, without altering geometry.
        vec3 N = normalize(material.normalEC);
        float det = du.x * dv.y - du.y * dv.x;
        if (abs(det) > 1e-10) {
            vec3 T = normalize((dx * dv.y - dy * du.y) * sign(det));
            vec3 B = normalize((dy * du.x - dx * dv.x) * sign(det));
            N = normalize(N + (T * slope.x + B * slope.y) * detail);
            material.normalEC = N;
        }
        float fresnel = pow(1.0 - clamp(dot(N, normalize(-position)), 0.0, 1.0), 4.0);
        material.diffuse += vec3(0.032, 0.05, 0.064) * fresnel * detail;
        if (stream) {
            float foam = smoothstep(0.54, 0.73, n1.x * 0.7 + n2.y * 0.3) * detail;
            material.diffuse = mix(material.diffuse, vec3(0.73, 0.83, 0.82), foam * 0.46);
        }
    }
    material.roughness = mix(0.47, clear ? 0.21 : stream ? 0.30 : deep ? 0.25 : 0.29, detail);
}
`,
    })
}
'''


_PAGE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__PREVIEW_TITLE__</title>
<link rel="stylesheet" href="__CESIUM_BASE_HTML__Widgets/widgets.css">
<style>
html,body,#cesiumContainer{width:100%;height:100%;margin:0;overflow:hidden;font-family:Inter,"Source Sans 3",system-ui,sans-serif}
#toolbar{position:absolute;top:14px;left:14px;max-width:calc(100% - 56px);display:flex;flex-wrap:wrap;gap:10px;align-items:center;padding:12px;background:#17202ded;color:#e8effa;border-radius:8px;z-index:2}
button,select{font:inherit;background:#edf3fa;color:#182737;border:0;border-radius:4px;padding:7px 10px;cursor:pointer}label{display:flex;gap:5px;align-items:center}
#status{position:absolute;bottom:32px;left:14px;max-width:70%;background:#17202ded;color:#e8effa;padding:8px 12px;border-radius:5px;z-index:2;white-space:pre-wrap}
#properties{position:absolute;right:14px;top:84px;max-width:min(420px,calc(100% - 48px));max-height:65%;overflow:auto;background:#17202df5;color:#e8effa;padding:14px;border-radius:6px;z-index:3}
#functionLegend{position:absolute;right:14px;bottom:40px;max-width:260px;background:#17202ded;color:#e8effa;padding:10px 12px;border-radius:6px;z-index:2;font-size:13px}
#functionLegend summary{cursor:pointer}#functionLegend ul{list-style:none;margin:8px 0 0;padding:0;display:grid;grid-template-columns:1fr 1fr;gap:8px 14px}#functionLegend li{display:flex;align-items:center;gap:6px}#functionLegend i{width:12px;height:12px;display:inline-block;border-radius:2px}
#properties h2{font-size:16px;margin:0 0 10px}#properties pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.5 ui-monospace,monospace}#properties button{float:right}
</style>
<script>window.CESIUM_BASE_URL = __CESIUM_BASE_JSON__;</script>
<script src="__CESIUM_BASE_HTML__Cesium.js"></script>
</head>
<body>
<div id="cesiumContainer"></div>
<div id="toolbar">
<button id="topView" disabled>俯视</button><button id="obliqueView" disabled>斜视</button>
<label>背景 <select id="background"><option value="dark">深色</option><option value="light">浅色</option></select></label>
<label>建筑材质 <select id="material"><option value="default">默认材质</option><option value="opaque">不透明展示</option></select></label>
</div>
<div id="layers" style="position:absolute;left:14px;top:80px;max-height:55%;overflow:auto;background:#17202ded;color:#e8effa;padding:10px;z-index:2"></div>
<div id="status" role="status">正在初始化场景…</div>
<details id="functionLegend" open><summary>科技风格建筑与设施</summary><ul>
<li><i style="background:#C87822"></i>学校 · 塔楼</li><li><i style="background:#168F86"></i>医院 · 十字</li>
<li><i style="background:#6654C8"></i>商业</li><li><i style="background:#536B80"></i>工业</li>
<li><i style="background:#526879"></i>仓储</li><li><i style="background:#0559EB"></i>公交设施</li>
<li><i style="background:#EB1F12"></i>候车亭</li>
</ul></details>
<section id="properties" hidden><button id="closeProperties" aria-label="关闭属性">关闭</button><h2>场景要素属性</h2><pre id="propertyText"></pre></section>
<script>
(async function () {
    const status = document.getElementById('status');
    function fail(message) {
        status.textContent = '加载失败 · ' + message + '\n请通过 HTTP 服务打开此页面，并检查资源路径。';
        status.dataset.state = 'error';
    }
    if (!window.Cesium) { fail('Cesium.js 未能加载'); return; }
    try {
        Cesium.Ion.defaultAccessToken = '';
        const viewer = new Cesium.Viewer('cesiumContainer', {
            baseLayer: false,
            baseLayerPicker: false,
            terrainProvider: new Cesium.EllipsoidTerrainProvider(),
            geocoder: false,
            animation: false,
            timeline: false,
            homeButton: false,
            sceneModePicker: false,
            navigationHelpButton: false,
            infoBox: false,
            selectionIndicator: false,
            skyBox: false,
            skyAtmosphere: false,
            requestRenderMode: true
        });
        window.sceneViewer = viewer;
        viewer.scene.globe.baseColor = Cesium.Color.fromCssColorString('#1d2935');
        viewer.scene.backgroundColor = Cesium.Color.fromCssColorString('#0e1724');
        viewer.scene.globe.enableLighting = false;
        viewer.scene.globe.depthTestAgainstTerrain = false;
        viewer.scene.renderError.addEventListener((_scene, error) => fail(String(error.message || error)));
        status.textContent = '正在加载 3D Tiles…';
        const layers = __LAYERS_JSON__;
        const summary = __SUMMARY_JSON__;
        __WATER_SHADER__
        const waterRoles = new Set(['water', 'waterway', 'water_area', 'water_line']);
        function isWaterLayer(layer) {
            return layer?.surface_material === 'cesium_water_normal_v1' ||
                waterRoles.has(layer?.role || layer?.id);
        }
        let waterShader;
        const layerTilesets = [];
        const updateWaterAnimation = () => {
            viewer.scene.requestRenderMode = !layerTilesets.some(({layer, tileset}) =>
                tileset.show && isWaterLayer(layer));
        };
        const locateButtons = [];
        const loadStates = new Map();
        let metadataError = '';
        let metadataLoaded = false;
        let rootTileset;
        function refreshLoading() {
            if (status.dataset.state === 'error') { return; }
            const remaining = [...loadStates.values()].reduce((sum, value) => sum + value, 0);
            if (remaining) {
                status.dataset.state = 'loading';
                status.textContent = `正在加载场景 · 待处理 ${remaining}`;
                return;
            }
            if (metadataLoaded) { loadedStatus(); }
        }
        function loadedStatus() {
            status.dataset.state = 'ready';
            status.textContent = `场景已加载 · 建筑 ${summary.buildings} · 城市要素 ${summary.elements} · 点击查看属性` + metadataError;
        }
        async function loadTileset(url, id, layer) {
            loadStates.set(id, 1);
            const item = await Cesium.Cesium3DTileset.fromUrl(url, {maximumScreenSpaceError: 8});
            item.loadProgress.addEventListener((pending, processing) => {
                loadStates.set(id, pending + processing);
                refreshLoading();
            });
            item.tileFailed.addEventListener(error => fail(`${layer?.name || id} · ${error.message || error}`));
            if (isWaterLayer(layer)) {
                waterShader ??= createWaterSurfaceShader();
                item.customShader = waterShader;
            }
            viewer.scene.primitives.add(item);
            layerTilesets.push({layer: layer || {id: id, name: id}, tileset: item});
            loadStates.set(id, 0);
            refreshLoading();
            return item;
        }
        const panel = document.getElementById('properties');
        rootTileset = await loadTileset(__SCENE_ENTRY_JSON__, 'scene', {id: 'scene', name: '综合场景'});
        window.sceneTileset = rootTileset;
        if (layers.length && !__HAS_SCENE_LOD__) {
            rootTileset.show = false;
            await Promise.all(layers.map(async layer => {
                const item = await loadTileset(layer.uri, layer.id, layer);
                const label = document.createElement('label');
                const toggle = document.createElement('input');
                const key = `osm-layers:${location.pathname}:${layer.id}`;
                toggle.type = 'checkbox';
                toggle.dataset.layerId = layer.id;
                toggle.checked = layer.default_visible !== false;
                try {
                    const saved = localStorage.getItem(key);
                    if (saved !== null) toggle.checked = saved === 'true';
                } catch (error) { /* Storage is optional. */ }
                item.show = toggle.checked;
                updateWaterAnimation();
                toggle.onchange = () => {
                    item.show = toggle.checked;
                    updateWaterAnimation();
                    try { localStorage.setItem(key, String(toggle.checked)); } catch (error) { /* Storage is optional. */ }
                    viewer.scene.requestRender();
                };
                label.append(toggle, document.createTextNode(`${layer.name} (${layer.count})`));
                const locate = document.createElement('button');
                locate.textContent = '定位';
                locate.disabled = true;
                locateButtons.push(locate);
                locate.title = `依次查看${layer.name}中的要素`;
                let featureIndex = 0;
                locate.onclick = async () => {
                    await metadataReady;
                    const features = (metadataByLayer.get(layer.id) || []).filter(feature =>
                        !feature.properties?.category || feature.properties.category === layer.id);
                    item.show = true;
                    updateWaterAnimation();
                    toggle.checked = true;
                    if (!features.length) {
                        viewer.camera.viewBoundingSphere(item.boundingSphere,
                            new Cesium.HeadingPitchRange(0, Cesium.Math.toRadians(-35), 0));
                        viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
                        viewer.scene.requestRender();
                        return;
                    }
                    const feature = features[featureIndex % features.length];
                    featureIndex += 1;
                    focusFeature(feature);
                    panel.hidden = false;
                    document.getElementById('propertyText').textContent = JSON.stringify(feature.properties || {}, null, 2);
                };
                label.append(locate);
                document.getElementById('layers').appendChild(label);
            }));
        }
        window.sceneLayers = layerTilesets;
        function view(pitch, preferred = []) {
            const visibleTilesets = layerTilesets.filter(entry => entry.layer.id !== 'scene' && entry.tileset.show !== false);
            const targets = preferred.length ? preferred : visibleTilesets;
            const spheres = targets.length ? targets.map(entry => entry.tileset.boundingSphere) : [rootTileset.boundingSphere];
            const bounds = Cesium.BoundingSphere.fromBoundingSpheres(spheres);
            viewer.camera.viewBoundingSphere(bounds,
                new Cesium.HeadingPitchRange(0, Cesium.Math.toRadians(pitch), 0));
            viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
            viewer.scene.requestRender();
        }
        document.getElementById('topView').disabled = false;
        document.getElementById('obliqueView').disabled = false;
        document.getElementById('topView').onclick = () => view(-90);
        document.getElementById('obliqueView').onclick = () => view(-35);
        document.getElementById('background').onchange = event => {
            const light = event.target.value === 'light';
            viewer.scene.globe.baseColor = Cesium.Color.fromCssColorString(light ? '#d5dce3' : '#1d2935');
            viewer.scene.backgroundColor = Cesium.Color.fromCssColorString(light ? '#ebeff5' : '#0e1724');
            viewer.scene.requestRender();
        };
        document.getElementById('material').onchange = event => {
            const buildings = layerTilesets.filter(entry => entry.layer.id === 'buildings' || entry.layer.role === 'building');
            for (const entry of buildings.length ? buildings : [{tileset: rootTileset}]) {
                entry.tileset.customShader = event.target.value === 'opaque' ? new Cesium.CustomShader({
                    translucencyMode: Cesium.CustomShaderTranslucencyMode.OPAQUE,
                    fragmentShaderText: 'void fragmentMain(FragmentInput fsInput, inout czm_modelMaterial material) { material.alpha = 1.0; }'
                }) : undefined;
            }
            viewer.scene.requestRender();
        };
        const metadataByLayer = new Map();
        const metadataFiles = [...new Set([...(layers.some(layer => layer.id === 'buildings') ? ['building_metadata.geojson'] : []), ...layers.map(layer => layer.metadata).filter(Boolean)])];
        const metadataReady = Promise.all(metadataFiles.map(async file => {
            try {
                const response = await fetch(file);
                if (!response.ok) { throw new Error(`HTTP ${response.status}`); }
                const collection = await response.json();
                const features = collection.features || [];
                for (const layer of layers) {
                    if (layer.metadata && file === layer.metadata) { metadataByLayer.set(layer.id, features); }
                }
                if (file === 'building_metadata.geojson') { metadataByLayer.set('buildings', features); }
            } catch (error) {
                metadataError += ` · 属性文件 ${file} 加载失败 (${error.message})`;
            }
        })).finally(() => {
            metadataLoaded = true;
            refreshLoading();
        });
        function focusFeature(feature) {
            const points = [];
            const height = Number(feature.properties?.height_m || 0);
            function visit(coordinates) {
                if (Array.isArray(coordinates) && coordinates.length >= 2 && typeof coordinates[0] === 'number') {
                    points.push(Cesium.Cartesian3.fromDegrees(coordinates[0], coordinates[1], height));
                } else if (Array.isArray(coordinates)) { coordinates.forEach(visit); }
            }
            visit(feature.geometry?.coordinates);
            if (!points.length) { return; }
            const bounds = Cesium.BoundingSphere.fromPoints(points);
            viewer.camera.viewBoundingSphere(bounds, new Cesium.HeadingPitchRange(
                0, Cesium.Math.toRadians(-45), Math.max(100, bounds.radius * 3)));
            viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY);
            viewer.scene.requestRender();
        }
        function featureMatches(feature, x, y) {
            const geometry = feature.geometry || {};
            const coordinates = geometry.coordinates || [];
            if (geometry.type === 'Point') {
                const properties = feature.properties || {};
                const radius = Number(properties.pick_radius_m || properties.radius_m || 12);
                const dx = (x - coordinates[0]) * 111320 * Math.cos(y * Math.PI / 180);
                const dy = (y - coordinates[1]) * 110540;
                return Math.hypot(dx, dy) <= radius;
            }
            let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
            function visit(value) {
                if (Array.isArray(value) && value.length >= 2 && typeof value[0] === 'number') {
                    minX = Math.min(minX, value[0]); minY = Math.min(minY, value[1]);
                    maxX = Math.max(maxX, value[0]); maxY = Math.max(maxY, value[1]);
                } else if (Array.isArray(value)) { value.forEach(visit); }
            }
            visit(coordinates);
            if (minX === Infinity || x < minX || y < minY || x > maxX || y > maxY) { return false; }
            const polygons = geometry.type === 'Polygon' ? [coordinates] : geometry.type === 'MultiPolygon' ? coordinates : [];
            return polygons.some(polygon => inRing(x, y, polygon[0]) && !polygon.slice(1).some(hole => inRing(x, y, hole)));
        }
        function inRing(x, y, ring) {
            let inside = false;
            for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
                const a = ring[i], b = ring[j];
                if ((a[1] > y) !== (b[1] > y) && x < (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]) { inside = !inside; }
            }
            return inside;
        }
        document.getElementById('closeProperties').onclick = () => { panel.hidden = true; };
        let clickSequence = 0;
        viewer.screenSpaceEventHandler.setInputAction(async click => {
            const sequence = ++clickSequence;
            const picked = viewer.scene.pick(click.position);
            let properties;
            if (picked && typeof picked.getPropertyIds === 'function') {
                properties = {};
                for (const name of picked.getPropertyIds()) { properties[name] = picked.getProperty(name); }
            }
            {
                let position;
                if (viewer.scene.pickPositionSupported && picked) { position = viewer.scene.pickPosition(click.position); }
                if (!position) { position = viewer.camera.pickEllipsoid(click.position, viewer.scene.globe.ellipsoid); }
                if (position) {
                    const cartographic = Cesium.Cartographic.fromCartesian(position);
                    const x = Cesium.Math.toDegrees(cartographic.longitude), y = Cesium.Math.toDegrees(cartographic.latitude);
                    await metadataReady;
                    const pickedPrimitive = picked?.id?.properties ? null : (picked?.primitive || picked);
                    const pickedTileset = pickedPrimitive?.tileset || pickedPrimitive?._tileset;
                    const pickedLayer = layerTilesets.find(entry => entry.tileset === pickedTileset || entry.tileset === pickedPrimitive);
                    const visibleLayers = layers.filter(layer => layer.id !== 'scene' &&
                        layerTilesets.find(entry => entry.layer.id === layer.id)?.tileset.show !== false);
                    const candidateLayers = pickedLayer && pickedLayer.layer.id !== 'scene' && pickedLayer.tileset.show !== false ?
                        [pickedLayer.layer] : visibleLayers;
                    const matches = candidateLayers.flatMap(layer => (metadataByLayer.get(layer.id) || [])
                        .filter(feature => (!feature.properties?.category || feature.properties.category === layer.id) && featureMatches(feature, x, y))
                        .map(feature => ({layer, feature, properties: feature.properties || {}})));
                    if (matches.length) {
                        const match = matches[0];
                        properties = Object.assign({}, properties || {}, matches[0].properties);
                    }
                }
            }
            if (sequence !== clickSequence) { return; }
            panel.hidden = false;
            document.getElementById('propertyText').textContent = properties && Object.keys(properties).length ?
                JSON.stringify(properties, null, 2) : '此处没有可查询的场景要素属性。';
        }, Cesium.ScreenSpaceEventType.LEFT_CLICK);
        view(-35, layerTilesets.filter(entry => entry.layer.role === 'building' && entry.tileset.show !== false));
        await metadataReady;
        locateButtons.forEach(button => { button.disabled = false; });
        refreshLoading();
    } catch (error) { fail(String(error.message || error)); }
})();
</script>
</body>
</html>
'''
