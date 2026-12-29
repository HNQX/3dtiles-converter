"""Build a side-by-side regional LOD for an existing SHP city scene (no detail re-encoding)."""
import argparse
from collections import Counter, defaultdict
from itertools import product
import json
import math
import os
from pathlib import Path

from tempfile import TemporaryDirectory
from urllib.parse import quote

import numpy as np
from pyproj import CRS, Transformer
import shapefile
from shapely import box, get_parts, make_valid, segmentize, transform, union_all
from shapely.geometry import Point, Polygon
from shapely.strtree import STRtree

import osm_scene_elements as mesh
from scene_run import check_cancelled
from shp_scene_elements import _dbf_encoding, _emit_tile, _role_style, _shape_2d, _source_crs
CELL = 30_000
BLOCK = 6_000
BLOCKS_PER_CELL = CELL // BLOCK
DETAIL_ERROR = 140.0
BLOCK_ERROR = 140.0
OVERVIEW_WATER_COLOR = (.16, .36, .45)


def _dump(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")


def _tileset(root, version="1.0"):
    return {"asset": {"version": version}, "geometricError": root["geometricError"], "root": root}


def _uri(base, file):
    return quote(Path(os.path.relpath(file, base)).as_posix(), safe="/.-_~")


def _node(volume, error, children=None, uri=None, refine="REPLACE"):
    result = {"boundingVolume": volume, "geometricError": error, "refine": refine}
    if children:
        result["children"] = children
    if uri is not None:
        result["content"] = {"uri": uri}
    return result


def _union_bounds(nodes):
    """Conservative world-space boxes, including rotated input boxes."""
    lows, highs = [], []
    for node in nodes:
        value = np.asarray(node["boundingVolume"]["box"], dtype=float)
        half = abs(value[3:].reshape(3, 3)).sum(axis=0)
        lows.append(value[:3] - half)
        highs.append(value[:3] + half)
    lo, hi = np.min(lows, axis=0), np.max(highs, axis=0)
    x, y, z = (hi - lo) / 2
    return {"box": [*((hi + lo) / 2), x, 0, 0, 0, y, 0, 0, 0, z]}


def _region_samples(region, geo_to_xyz):
    w, s, e, n, low, high = region
    # Input detail extents here are local. Pad enough for curvature between
    # corner, edge midpoint and center samples (no node transform applied).
    lon, lat, h = zip(*product((w, (w + e) / 2, e), (s, (s + n) / 2, n), (low, high)))
    xyz = np.array(geo_to_xyz.transform(lon, lat, h, radians=True)).T
    pad = 1 + 6_400_000 * ((e - w)**2 + (n - s)**2) / 8
    return xyz, pad


def _region_box(region, geo_to_xyz):
    xyz, pad = _region_samples(region, geo_to_xyz)
    lo, hi = xyz.min(axis=0) - pad, xyz.max(axis=0) + pad
    x, y, z = (hi - lo) / 2
    return {"box": [*((hi + lo) / 2), x, 0, 0, 0, y, 0, 0, 0, z]}


def _linear_cells(geometry, size):
    w, s, e, n = geometry.bounds
    for x in range(math.floor(w / size), math.floor(e / size) + 1):
        for y in range(math.floor(s / size), math.floor(n / size) + 1):
            part = geometry.intersection(box(x * size, y * size, (x + 1) * size, (y + 1) * size))
            if part.area > 0:
                yield x, y, part


def _polygons(part):
    if part.geom_type == "Polygon":
        yield part
    elif part.geom_type in ("MultiPolygon", "GeometryCollection"):
        for child in get_parts(part):
            yield from _polygons(child)


def _overview_inputs(layers, metric, bbox):
    polygons = defaultdict(list)
    counts = Counter()
    clip = None if bbox is None else transform(segmentize(box(*bbox), .01),
        Transformer.from_crs(4326, metric, always_xy=True).transform, interleaved=False)
    for role, path in layers:
        if role != "water_area":
            continue
        projection = Transformer.from_crs(_source_crs(path), metric, always_xy=True).transform
        encoding, errors = _dbf_encoding(path, None)
        with shapefile.Reader(str(path), encoding=encoding, encodingErrors=errors) as reader:
            fields = [f[0] for f in reader.fields[1:] if f[0].lower() in {
                "name", "名称", "fclass", "waterway", "water", "natural",
                "class", "classification", "type", "category", "分类", "类别", "rteg"}]
            for item in reader.iterShapeRecords(fields=fields):
                check_cancelled()
                attrs = {key.lower(): value for key, value in zip(fields, item.record)}
                kind = _role_style(role, attrs, path, "auto")
                if kind == "wetland":
                    continue
                geom = transform(_shape_2d(item.shape), projection, interleaved=False)
                if geom.is_empty or geom.area < (35_000 if kind == "riverbank" else 350_000):
                    continue
                geom = make_valid(geom).simplify(7, preserve_topology=True)
                if clip is not None:
                    geom = geom.intersection(clip)
                if geom.is_empty or geom.area == 0:
                    continue
                counts[role] += 1
                for x, y, piece in _linear_cells(geom, BLOCK):
                    polygons[x, y].append(piece)
    return polygons, counts


def _append_overview_water(buffers, geometry):
    verts, faces, colors, features = buffers
    for polygon in _polygons(geometry):
        start = len(verts)
        mesh._append_overview_water_surface(verts, faces, polygon)
        if len(verts) != start:
            colors.extend([OVERVIEW_WATER_COLOR] * (len(verts) - start))
            features.append(("water", start, len(verts)))


def _build_overviews(output, layers, metric, inverse, geo_to_xyz, bbox, out_format):
    polygons, counts = _overview_inputs(layers, metric, bbox)
    data = defaultdict(lambda: ([], [], [], []))
    for (bx, by), pieces in sorted(polygons.items()):
        check_cancelled()
        patch = box(bx * BLOCK, by * BLOCK, (bx + 1) * BLOCK, (by + 1) * BLOCK)
        combined = union_all([p for item in pieces for p in _polygons(item)], grid_size=1)
        combined = combined.simplify(4, preserve_topology=True)
        _append_overview_water(data[bx // BLOCKS_PER_CELL, by // BLOCKS_PER_CELL], combined.intersection(patch))
    tiles = {}
    for key, (verts, faces, colors, features) in sorted(data.items()):
        check_cancelled()
        if not faces:
            continue
        name = f"overview_{key[0]}_{key[1]}.{out_format}"
        tile = _emit_tile(output, name, out_format, inverse, verts, faces, colors, [], features, water_surface=True)
        tiles[key] = {"content": tile["content"], "boundingVolume": _region_box(tile["boundingVolume"]["region"], geo_to_xyz)}
    return tiles, counts


def _prepare_details(scene, metric, version, out_format):
    ecef_to_metric = Transformer.from_crs(4978, metric, always_xy=True)
    geo_to_metric = Transformer.from_crs(4326, metric, always_xy=True)
    geo_to_xyz = Transformer.from_crs(4979, 4978, always_xy=True)
    groups = defaultdict(lambda: defaultdict(list))
    counts = Counter()
    for ref in json.loads((scene / "tileset.json").read_bytes())["root"]["children"]:
        src = (scene / ref["content"]["uri"]).resolve(strict=True)
        data = json.loads(src.read_bytes())
        if data["asset"]["version"] != version:
            raise ValueError(f"与场景不一致的瓦片版本：{src}")
        stack = [data["root"]]
        while stack:
            check_cancelled()
            n = stack.pop()
            if "transform" in n:
                raise ValueError(f"Unsupported tile transform in {src}")
            stack.extend(n.get("children", ()))
            if "content" not in n:
                continue
            if n.get("children"):
                raise ValueError(f"Expected content only on detailed leaves: {src}")
            target = (src.parent / n["content"]["uri"]).absolute()
            if not target.is_relative_to(scene) or target.suffix.lower() != f".{out_format}":
                raise ValueError(f"Unexpected detail reference: {target}")
            volume = n["boundingVolume"]
            if "region" in volume:
                w, s, e, north, _, _ = volume["region"]
                x, y = geo_to_metric.transform(math.degrees((w + e) / 2), math.degrees((s + north) / 2))
                bounds = _region_box(volume["region"], geo_to_xyz)
            else:
                x, y, _ = ecef_to_metric.transform(*volume["box"][:3])
                bounds = volume
            bx, by = math.floor(x / BLOCK), math.floor(y / BLOCK)
            groups[bx // BLOCKS_PER_CELL, by // BLOCKS_PER_CELL][bx, by].append((n, bounds, target))
            counts[src.parent.name] += 1
        print(f"Indexed {src.parent.name}: {counts[src.parent.name]:,}", flush=True)
    return groups, counts


def _write_index(output, published, groups, overview, root_region, version="1.0"):
    cell_details = defaultdict(list)
    chunks = 0
    for cx, cy in sorted(groups):
        check_cancelled()
        cell = (cx, cy)
        directory = output / "detail" / f"{cx}_{cy}"
        final_directory = published / directory.relative_to(output)
        for (bx, by), entries in sorted(groups.get((cx, cy), {}).items()):
            directory.mkdir(parents=True, exist_ok=True)
            name = f"{bx}_{by}.json"
            # LOD1 is water only; every original model belongs to LOD2.
            leaves = [{**leaf, "content": {**leaf["content"], "uri": _uri(final_directory, target)}}
                      for leaf, _, target in entries]
            volumes = [{"boundingVolume": entry[1]} for entry in entries]
            bounds = _union_bounds(volumes)
            _dump(directory / name, _tileset(_node(bounds, BLOCK_ERROR, leaves), version))
            cell_details[cell].append(_node(bounds, BLOCK_ERROR, uri=f"detail/{cx}_{cy}/{name}"))
            chunks += 1
    _dump(output / "tileset.json", _assemble_lod_index(cell_details, overview, root_region, version))
    return chunks


def _assemble_lod_index(cell_details, overview, root_region, version="1.0"):
    """Build the top-level LOD from existing detail references and water tiles."""
    grouped = defaultdict(list)
    water_keys = sorted(overview)
    water_tree = STRtree([Point(key) for key in water_keys]) if water_keys else None
    for cell in sorted(cell_details):
        check_cancelled()
        owner = cell
        if water_tree is not None and cell not in overview:
            # Empty-content tiles can be traversed even at globe scale. Route
            # dry cells below the nearest real water tile, not an empty LOD1 sibling.
            owner = water_keys[min(water_tree.query_nearest(Point(cell)))]
        grouped[owner].extend(cell_details[cell])
    children = []
    for cell in sorted(grouped.keys() | overview.keys()):
        check_cancelled()
        regions = grouped.get(cell, [])
        coarse = overview.get(cell)
        volume = _union_bounds([*regions, *([coarse] if coarse else [])])
        child = _node(volume, DETAIL_ERROR if regions else 0, regions,
                      coarse["content"]["uri"] if coarse else None)
        if coarse:
            child["content"]["boundingVolume"] = coarse["boundingVolume"]
        children.append(child)
    # With water, every direct child renders water; dry-only scenes keep
    # their spatially grouped original detail without fabricating an overview.
    root = _node({"region": root_region}, 650_000.0, children)
    return _tileset(root, version)


def build_scene_lod(scene, layers, *, bbox=None, height_field="Height", target_name="lod", cesium_dir=None,
                    published_dir=None):
    """Generate the LOD alongside the existing indexes, using only relative model URIs."""
    scene = scene.resolve(strict=True)
    layers = tuple((role, Path(path)) for role, path in layers)
    if not target_name or Path(target_name).name != target_name or target_name in (".", ".."):
        raise ValueError("LOD output must be a new direct subdirectory of the scene")
    target = scene / target_name
    if target.exists():
        raise FileExistsError(target)
    original = json.loads((scene / "tileset.json").read_bytes())
    version = original["asset"]["version"]
    out_format = {"1.0": "b3dm", "1.1": "glb"}[version]
    region = original["root"]["boundingVolume"]["region"]
    w, s, e, n, _, top = region
    padding = 0.00015  # allow for overview geometry reprojection and snapping
    lon, lat = math.degrees((w+e)/2), math.degrees((s+n)/2)
    region = [max(-math.pi, w-padding), max(-math.pi/2, s-padding),
              min(math.pi, e+padding), min(math.pi/2, n+padding), min(-1, region[4]), max(7, top)]
    metric = CRS.from_proj4(f"+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m")
    inverse = Transformer.from_crs(metric, 4326, always_xy=True)
    geo_to_xyz = Transformer.from_crs(4979, 4978, always_xy=True)
    with TemporaryDirectory(prefix=".lod-stage-", dir=scene) as temp:
        draft = Path(temp) / "output"
        draft.mkdir()
        coarse, overview_counts = _build_overviews(draft, layers, metric, inverse, geo_to_xyz, bbox, out_format)
        print(f"LOD 远景（水面）：{len(coarse)} 个区块", flush=True)
        groups, detail_counts = _prepare_details(scene, metric, version, out_format)
        chunks = _write_index(draft, target, groups, coarse, region, version)
        report = {"uri": f"{target_name}/tileset.json", "preview": f"{target_name}/index.html",
                  "mode": "water_only" if coarse else "detail_only",
                  "overview_tiles": len(coarse), "overview_sources": dict(overview_counts),
                  "building_proxy_tiles": 0, "building_proxy_sources": 0,
                  "building_proxy_instances": 0,
                  "detail_indexes": chunks, "detail_sources": dict(detail_counts),
                  "entry_bytes": (draft / "tileset.json").stat().st_size}
        _dump(draft / "lod_report.json", report)
        _write_preview(draft, (Path(published_dir) / target_name) if published_dir else target,
                       cesium_dir, lon, lat, max(5000, math.degrees(max(e-w, n-s))*125000),
                       has_water_overview=bool(coarse))
        check_cancelled()
        if target.exists():
            raise FileExistsError(target)
        draft.rename(target)
    return report


def _write_preview(output, published, cesium_dir, lon, lat, height, building_center=None, *, has_water_overview=False):
    template = Path(__file__).with_name("shp_scene_lod_preview.html").read_text(encoding="utf-8")
    cesium_url = (_uri(published, Path(cesium_dir).resolve()) + "/" if cesium_dir else
                  "https://cesium.com/downloads/cesiumjs/releases/1.124/Build/Cesium/")
    html = (template.replace("__CESIUM_BASE__", cesium_url)
            .replace("__SCENE_CAMERA__", json.dumps([lon, lat, height]))
            .replace("__BUILDING_CAMERA__", json.dumps(building_center))
            .replace("__HAS_WATER_OVERVIEW__", json.dumps(has_water_overview)))
    (output / "index.html").write_text(html, encoding="utf-8")


def build(scene, config, target_name="lod"):
    from shp_city_scene import parse_bbox

    config = json.loads(config.read_bytes())
    layers = [(item["role"], Path(item["path"]).resolve(strict=True))
              for item in config["shp_city_layers"]
              if item["enabled"] and item["role"] in {"water_area", "building"}]
    variables = config.get("vars", {})
    bbox = parse_bbox(variables.get("shp_city_bbox") or None)
    height_field = str(variables.get("shp_city_height_field") or "Height").strip() or "Height"
    return build_scene_lod(scene, layers, bbox=bbox, height_field=height_field, target_name=target_name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scene", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--name", default="lod")
    args = parser.parse_args()
    from scene_run import cli_cancellation

    try:
        with cli_cancellation():
            print(json.dumps(build(args.scene, args.config, args.name), ensure_ascii=False, indent=2))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
