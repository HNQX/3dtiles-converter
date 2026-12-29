"""Stream OSM building areas, fuse optional surveyed footprints, write native 3D Tiles."""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import os
import sys
import time

import osmium
from pyproj import CRS, Transformer
import shapefile
from shapely import make_valid, transform as transform_geometry
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box, mapping, shape
from shapely.ops import unary_union
from shapely.strtree import STRtree

from tree_styles import (TREE_COLOR_MODES, TREE_MODES, TREE_SEASONS,
                         resolve_tree_color, resolve_tree_season, resolve_tree_types,
                         resolve_plant_style, resolve_plant_types, resolve_grass_style,
                         PLANT_STYLES, PLANT_TYPES, GRASS_STYLES)
from scene_run import SceneRun, check_cancelled, cli_cancellation, is_link, scene_durations, scene_stage
from task_spec import CITY_BUILDING_STYLES
from shp_tiles import build_features, _futuristic_morphology
from osm_scene_elements import (CITY_LAYERS, STREET_LAYERS, WATER_SURFACE_MATERIAL,
                                build_elements, is_underground, load_primary_ground_road_footprints)
from osm_water_lod import build_water_lod


def transform(function, geometry):
    return transform_geometry(geometry, function, interleaved=False)


def parse_height(value):
    """Parse a positive OSM height expressed in metres or feet."""
    text = str(value or "").strip().lower().replace(",", ".")
    match = re.fullmatch(r"([+]?(?:\d+(?:\.\d*)?|\.\d+))\s*(m|metres?|meters?|ft|feet|')?", text)
    if not match:
        return None
    height = float(match[1]) * (0.3048 if match[2] in ("ft", "feet", "'") else 1.0)
    return height if math.isfinite(height) and height > 0 else None


def classify_function(tags):
    """Classify building use, preferring tags attached to the building itself."""
    building = tags.get("building", "")
    amenity = tags.get("amenity", "")
    healthcare = tags.get("healthcare", "")
    office = tags.get("office", "")
    landuse = tags.get("landuse", "")

    if building in ("school", "university", "kindergarten"):
        return "school"
    if building == "office":
        return "office"
    if building == "hospital":
        return "hospital"
    if building in ("industrial", "factory"):
        return "industrial"
    if building == "warehouse":
        return "warehouse"
    if building in ("retail", "commercial", "supermarket", "shop"):
        return "commercial"
    if building in ("apartments", "residential", "house", "detached", "terrace", "dormitory"):
        return "residential"
    if amenity in ("school", "college", "university", "kindergarten"):
        return "school"
    if amenity in ("hospital", "clinic") or healthcare in ("hospital", "clinic"):
        return "hospital"
    if landuse in ("industrial", "warehouse") or tags.get("industrial"):
        return "warehouse" if landuse == "warehouse" else "industrial"
    if tags.get("shop"):
        return "commercial"
    if office or building == "office":
        return "office"
    if landuse == "residential":
        return "residential"
    return "unknown"


def _polygonal(geometry):
    if geometry.is_empty:
        return GeometryCollection()
    geometry = make_valid(geometry) if not geometry.is_valid else geometry
    if isinstance(geometry, (Polygon, MultiPolygon)):
        return geometry
    polygons = [part for part in getattr(geometry, "geoms", []) if isinstance(part, (Polygon, MultiPolygon))]
    return unary_union(polygons) if polygons else GeometryCollection()


def _rings(geometry):
    polygons = [geometry] if isinstance(geometry, Polygon) else list(geometry.geoms)
    return [[(float(x), float(y)) for x, y, *unused in ring.coords]
            for polygon in polygons for ring in [polygon.exterior, *polygon.interiors]]


def load_osm(pbf_path, clip_geometry, stats):
    """Build multipolygon areas with libosmium's two-pass relation assembler."""
    features = []
    factory = osmium.geom.WKBFactory()
    relation_outer_ways = {}
    assembled_relations = set()
    from shapely import from_wkb

    class Handler(osmium.SimpleHandler):
        areas = 0

        def node(self, node):
            if stats["osm_nodes"] % 1024 == 0:
                check_cancelled()
            stats["osm_nodes"] += 1

        def way(self, way):
            if stats["osm_ways"] % 256 == 0:
                check_cancelled()
            stats["osm_ways"] += 1
            if way.tags.get("building") or way.tags.get("building:part"):
                if not all(node.location.valid() for node in way.nodes):
                    stats["missing_building_node_locations"] += 1

        def relation(self, relation):
            if stats["osm_relations"] % 128 == 0:
                check_cancelled()
            stats["osm_relations"] += 1
            if relation.tags.get("building") not in (None, "no") or relation.tags.get("building:part") not in (None, "no"):
                relation_outer_ways[relation.id] = [member.ref for member in relation.members
                    if member.type == "w" and member.role in ("outer", "")]

        def area(self, area):
            self.areas += 1
            if self.areas % 128 == 0:
                check_cancelled()
            tags = dict(area.tags)
            building = tags.get("building") not in (None, "no") or tags.get("building:part") not in (None, "no")
            context = classify_function(tags) != "unknown"
            if not building and not context:
                return
            try:
                geometry = _polygonal(from_wkb(factory.create_multipolygon(area)))
            except (RuntimeError, ValueError):
                stats["invalid_osm_areas"] += 1
                return
            if not area.from_way():
                assembled_relations.add(area.orig_id())
            if geometry.is_empty or not geometry.intersects(clip_geometry):
                return
            geometry = _polygonal(geometry.intersection(clip_geometry))
            if geometry.is_empty:
                return
            source_id = ("way/" if area.from_way() else "relation/") + str(area.orig_id())
            features.append({"geometry": geometry, "osm_id": source_id, "tags": tags,
                             "is_building": building,
                             "is_part": tags.get("building:part") not in (None, "no")})

    Handler().apply_file(str(pbf_path), locations=True, idx="flex_mem")
    # A relation and its tagged outer way can describe the same footprint.
    relations = [f for f in features if f["is_building"] and f["osm_id"].startswith("relation/")]
    relation_tree = STRtree([f["geometry"] for f in relations])
    suppressed_ways = {f"way/{way}" for relation in assembled_relations
                       for way in relation_outer_ways.get(relation, [])}
    stats["unassembled_building_relations"] = len(set(relation_outer_ways) - assembled_relations)
    kept = []
    for index, feature in enumerate(features):
        if index % 128 == 0:
            check_cancelled()
        if feature["osm_id"] in suppressed_ways and feature["is_building"]:
            stats["osm_relation_way_duplicates"] += 1
            continue
        duplicate = False
        if feature["osm_id"].startswith("way/") and feature["is_building"]:
            geometry = feature["geometry"]
            for index in relation_tree.query(geometry):
                other = relations[int(index)]
                if feature["is_part"] == other["is_part"] and geometry.intersection(other["geometry"]).area / max(geometry.union(other["geometry"]).area, 1e-20) > 0.98:
                    duplicate = True
                    stats["osm_relation_way_duplicates"] += 1
                    break
        if not duplicate:
            kept.append(feature)
    stats["osm_building_areas_in_clip"] = sum(f["is_building"] for f in kept)
    stats["osm_context_areas_in_clip"] = sum(not f["is_building"] for f in kept)
    stats["osm_parts_in_clip"] = sum(f["is_part"] for f in kept)
    return kept


def load_shp(shp_path, height_field, clip_geometry, stats):
    if not shp_path:
        return []
    prj_path = Path(shp_path).with_suffix(".prj")
    if not prj_path.exists():
        raise ValueError("建筑 SHP 缺少 .prj，无法确认坐标系")
    crs = CRS.from_wkt(prj_path.read_text(encoding="utf-8-sig"))
    project = Transformer.from_crs(crs, 4326, always_xy=True).transform
    stats["shp_source_crs"] = crs.to_string()
    results = []
    with shapefile.Reader(str(shp_path)) as reader:
        fields = [field[0] for field in reader.fields[1:]]
        if height_field not in fields:
            raise ValueError(f"高度字段 {height_field} 不存在，可用字段 {fields}")
        stats["shp_total_records"] = len(reader)
        for index, record in enumerate(reader.iterShapeRecords()):
            if index % 128 == 0:
                check_cancelled()
            if record.shape.shapeType not in (5, 15, 25):
                stats["shp_nonpolygon_records"] += 1
                continue
            geometry = _polygonal(transform(project, shape(record.shape.__geo_interface__)))
            if geometry.is_empty or not geometry.intersects(clip_geometry):
                continue
            geometry = _polygonal(geometry.intersection(clip_geometry))
            if geometry.is_empty:
                continue
            height = parse_height(record.record[height_field])
            if height is None:
                stats["shp_missing_heights"] += 1
            results.append({"geometry": geometry, "height": height, "source_id": f"shp/{record.record.oid}"})
    stats["shp_buildings_in_clip"] = len(results)
    return results


def _height(tags, function):
    height = parse_height(tags.get("height"))
    if height is not None:
        return height, "osm:height"
    levels = parse_height(tags.get("building:levels"))
    floor_height = {"school": 3.6, "hospital": 4.0, "office": 3.6,
                    "commercial": 4.0, "industrial": 5.0, "warehouse": 6.0}.get(function, 3.2)
    if levels is not None:
        return levels * floor_height, "osm:building:levels"
    return {"school": 12.0, "hospital": 16.0, "office": 24.0, "commercial": 12.0,
            "industrial": 10.0, "warehouse": 8.0, "residential": 12.8}.get(function, 9.6), "estimated:function_default"


def fuse_buildings(osm_features, shp_features, project, stats, ground_road_footprints=()):
    """Fuse authoritative footprints and reconcile small collisions with ground arterials."""
    inverse = Transformer.from_crs(project.target_crs, 4326, always_xy=True).transform
    osm_buildings = [f for f in osm_features if f["is_building"]]
    osm_geometries = [transform(project.transform, f["geometry"]) for f in osm_buildings]
    osm_tree = STRtree(osm_geometries)
    contexts = [f for f in osm_features
                if classify_function(f["tags"]) != "unknown" and not is_underground(f["tags"])]
    context_geometries = [transform(project.transform, f["geometry"]) for f in contexts]
    context_tree = STRtree(context_geometries)
    shp_geometries = [transform(project.transform, f["geometry"]) for f in shp_features]
    shp_tree = STRtree(shp_geometries)
    ground_roads = [item["geometry"] if isinstance(item, dict) else item
                    for item in ground_road_footprints]
    ground_road_tree = STRtree(ground_roads) if ground_roads else None
    results = []
    matched_counts = Counter()

    def clear_small_ground_road_collision(metric, properties):
        if properties.get("source") != "shp" or ground_road_tree is None:
            return metric
        candidates = [ground_roads[int(index)] for index in ground_road_tree.query(metric)
                      if metric.intersects(ground_roads[int(index)])]
        if not candidates:
            return metric
        clearance = unary_union(candidates).buffer(0.25)
        cut_area = metric.intersection(clearance).area
        if cut_area < 1.0 or cut_area > metric.area * 0.25:
            return metric
        reconciled = _polygonal(metric.difference(clearance))
        if reconciled.is_empty or reconciled.area < metric.area * 0.5:
            return metric
        stats["ground_road_clearance_buildings"] += 1
        stats["ground_road_clearance_area_m2"] += cut_area
        return reconciled

    def contextual_tags(metric, tags):
        if classify_function(tags) != "unknown":
            return tags
        candidates = []
        for index in context_tree.query(metric):
            context = context_geometries[int(index)]
            overlap = metric.intersection(context).area / max(metric.area, 1e-12)
            if overlap >= 0.5:
                candidates.append((context.area, contexts[int(index)]["tags"]))
        if candidates:
            context = min(candidates, key=lambda item: item[0])[1]
            return dict(context, **tags, **{"_context_function": classify_function(context)})
        return tags

    def append_feature(metric, tags, properties):
        if is_underground(tags):
            stats["underground_buildings_omitted"] += 1
            return
        metric = clear_small_ground_road_collision(metric, properties)
        if metric.is_empty or (metric.area < 1.0 and properties["source"] != "shp"):
            stats["subsquare_metre_fragments_skipped"] += 1
            return
        tags = contextual_tags(metric, tags)
        function = classify_function(tags)
        if function == "unknown":
            function = tags.get("_context_function", "unknown")
        height, height_source = _height(tags, function)
        if properties.get("shp_height") is not None:
            height, height_source = properties.pop("shp_height"), "shp:" + stats["height_field"]
        properties.pop("shp_height", None)
        base = 0.0 if properties["source"] == "shp" else (parse_height(tags.get("min_height")) or 0.0)
        if base >= height:
            stats["invalid_min_heights_reset"] += 1
            base = 0.0
        geometry = _polygonal(transform(inverse, metric))
        properties.update(feature_id=len(results), height_m=height, base_height_m=base,
                          height_source=height_source, function=function, osm_tags=tags)
        properties["morphology"] = _futuristic_morphology(_rings(geometry), height - base, function)["building_type"]
        results.append({"geometry": geometry, "properties": properties})

    for index, (source, metric) in enumerate(zip(shp_features, shp_geometries)):
        if index % 128 == 0:
            check_cancelled()
        matches = []
        for index in osm_tree.query(metric):
            index = int(index)
            other = osm_geometries[index]
            overlap = metric.intersection(other).area / max(min(metric.area, other.area), 1e-12)
            if overlap >= 0.5:
                matches.append((overlap, index))
                matched_counts[index] += 1
        matches.sort(reverse=True)
        tags = osm_buildings[matches[0][1]]["tags"] if matches else {}
        stats["shp_matched_buildings" if matches else "shp_unmatched_buildings"] += 1
        if len(matches) > 1:
            stats["shp_matching_multiple_osm"] += 1
        append_feature(metric, tags, {"source": "shp", "source_id": source["source_id"],
                       "shp_height": source["height"], "osm_id": osm_buildings[matches[0][1]]["osm_id"] if matches else None,
                       "matched_osm_ids": [osm_buildings[i]["osm_id"] for _, i in matches],
                       "match_overlap": matches[0][0] if matches else 0.0})
    stats["osm_matching_multiple_shp"] = sum(count > 1 for count in matched_counts.values())
    part_geometries = [g for f, g in zip(osm_buildings, osm_geometries)
                       if f["is_part"] and not is_underground(f["tags"])]
    part_tree = STRtree(part_geometries)
    for index, (feature, metric) in enumerate(zip(osm_buildings, osm_geometries)):
        if index % 128 == 0:
            check_cancelled()
        cuts = [shp_geometries[int(i)] for i in shp_tree.query(metric) if metric.intersects(shp_geometries[int(i)])]
        # OSM parts replace corresponding portions of their parent body only in
        # regions without authoritative SHP footprints.
        if not feature["is_part"]:
            cuts += [part_geometries[int(i)] for i in part_tree.query(metric) if metric.intersects(part_geometries[int(i)])]
        residual = _polygonal(metric.difference(unary_union(cuts))) if cuts else metric
        if residual.is_empty or residual.area < max(1.0, metric.area * 0.2):
            stats["osm_fully_covered_buildings"] += 1
            continue
        if residual.area < metric.area - 1.0:
            stats["osm_partial_residual_buildings"] += 1
        append_feature(residual, feature["tags"], {"source": "osm", "source_id": feature["osm_id"],
                        "osm_id": feature["osm_id"], "matched_osm_ids": [], "match_overlap": 0.0,
                        "is_part": feature["is_part"]})
    return results


def _mesh_statistics(out_dir):
    import struct
    totals = Counter()
    for path in Path(out_dir).rglob("*"):
        check_cancelled()
        if path.suffix not in (".b3dm", ".glb"):
            continue
        data = path.read_bytes()
        if data[:4] == b"b3dm":
            header = struct.unpack_from("<7I", data)
            data = data[28 + sum(header[3:7]):]
        json_length = struct.unpack_from("<I", data, 12)[0]
        gltf = json.loads(data[20:20 + json_length])
        for mesh in gltf["meshes"]:
            for primitive in mesh["primitives"]:
                count = gltf["accessors"][primitive["indices"]]["count"]
                totals["triangles" if primitive.get("mode", 4) == 4 else "line_segments"] += count // (3 if primitive.get("mode", 4) == 4 else 2)
        totals["tile_bytes"] += path.stat().st_size
    return dict(totals)


def _build(pbf_path, out_dir, shp_path=None, height_field="Height", clip_path=None,
          bbox=None, tile_size=256.0, out_format="b3dm", building_style="futuristic", workers=0,
          cesium_dir=None, include_elements=True, tree_mode="all", tree_types=None,
          tree_season="summer", tree_color="season", plant_style="mesh", plant_types=None,
          grass_style="natural"):
    started = time.perf_counter()
    with scene_stage("clip_region"):
        if bbox is not None and (len(bbox) != 4 or not all(math.isfinite(float(v)) for v in bbox)
                                 or not -180 <= bbox[0] < bbox[2] <= 180 or not -90 <= bbox[1] < bbox[3] <= 90):
            raise ValueError("bbox 需为有效 WGS84 minlon,minlat,maxlon,maxlat")
        clip = box(*bbox) if bbox else box(-180, -90, 180, 90)
        if clip_path:
            data = json.loads(Path(clip_path).read_text(encoding="utf-8-sig"))
            geometries = [shape(feature["geometry"]) for feature in data["features"]] if data.get("type") == "FeatureCollection" else [shape(data.get("geometry", data))]
            clip = _polygonal(clip.intersection(unary_union(geometries)))
        if clip.is_empty:
            raise ValueError("裁剪范围为空")
    stats = Counter()
    stats["height_field"] = height_field
    stats["height_units"] = "metres (SHP source unit assumed)"
    with scene_stage("load_buildings"):
        print("读取 OSM 建筑面及功能范围", flush=True)
        osm_features = load_osm(pbf_path, clip, stats)
        shp_features = load_shp(shp_path, height_field, clip, stats)
    with scene_stage("fuse_buildings"):
        all_geometries = [f["geometry"] for f in osm_features + shp_features]
        extent = unary_union(all_geometries).bounds if all_geometries else clip.bounds
        center_lon, center_lat = (extent[0] + extent[2]) / 2, (extent[1] + extent[3]) / 2
        metric_crs = CRS.from_proj4(f"+proj=aeqd +lat_0={center_lat} +lon_0={center_lon} +datum=WGS84 +units=m")
        project = Transformer.from_crs(4326, metric_crs, always_xy=True)
        stats["matching_crs"] = metric_crs.to_string()
        ground_road_footprints = []
        if include_elements and shp_features:
            print("提取地面主干道用于建筑避让", flush=True)
            ground_road_footprints = load_primary_ground_road_footprints(
                pbf_path, clip, project, stats)
        features = fuse_buildings(osm_features, shp_features, project, stats,
                                  ground_road_footprints=ground_road_footprints)
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    props = [feature["properties"] for feature in features]
    layers = []
    children = []
    regions = []
    with scene_stage("building_tiles"):
        building_result = {}
        if features:
            print(f"融合后建筑 {len(features)}，开始生成差异化建筑网格", flush=True)
            building_result = build_features([_rings(f["geometry"]) for f in features],
                                    [p["height_m"] - p["base_height_m"] for p in props], str(output),
                                    tile_size=tile_size, out_format=out_format, building_style=building_style,
                                    workers=workers, base_heights=[p["base_height_m"] for p in props],
                                    feature_functions=[p["function"] for p in props],
                                    glass_alpha=0.82 if building_style in ("futuristic", "dark") else None)
            building_path = output / "buildings.tileset.json"
            (output / "tileset.json").rename(building_path)
            building_tileset = json.loads(building_path.read_text(encoding="utf-8"))
            building_root = building_tileset["root"]
            children.append({"boundingVolume": building_root["boundingVolume"],
                             "geometricError": building_tileset["geometricError"],
                             "content": {"uri": building_path.name}})
            regions.append(building_root["boundingVolume"]["region"])
            layers.append({"id": "buildings", "name": "建筑", "uri": building_path.name,
                           "count": len(features), "metadata": "building_metadata.geojson"})
        metadata = {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": mapping(f["geometry"]), "properties": f["properties"]} for f in features]}
        (output / "building_metadata.geojson").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    with scene_stage("element_tiles"):
        element_result = {}
        if include_elements:
            print("生成道路、轨道、水面、绿地与城市设施", flush=True)
            element_result = build_elements(pbf_path, output / "elements", clip,
                                            tile_size=tile_size, out_format=out_format,
                                            building_footprints=[f["geometry"] for f in features],
                                            tree_mode=tree_mode, tree_types=tree_types,
                                            tree_season=tree_season, tree_color=tree_color,
                                            plant_style=plant_style, plant_types=plant_types,
                                            grass_style=grass_style, export_water_areas=True)
            scene_durations(element_result, (name for name in element_result if name.startswith("phase_")
                                              and name.endswith("_seconds")), role="elements")
            element_path = output / "elements" / "tileset.json"
            if element_path.exists():
                element_tileset = json.loads(element_path.read_text(encoding="utf-8"))
                element_root = element_tileset["root"]
                if element_root.get("children") or element_root.get("content"):
                    children.append({"boundingVolume": element_root["boundingVolume"],
                                     "geometricError": element_tileset.get("geometricError", tile_size),
                                     "content": {"uri": "elements/tileset.json"}})
                    regions.append(element_root["boundingVolume"]["region"])
                    layers.extend(_element_layers(output, element_root, element_result))
    with scene_stage("scene_report"):
        if not children:
            raise ValueError("裁剪范围内没有可生成的建筑或城市要素")
        region = [min(r[0] for r in regions), min(r[1] for r in regions),
                  max(r[2] for r in regions), max(r[3] for r in regions),
                  min(r[4] for r in regions), max(r[5] for r in regions)]
        error = max(child["geometricError"] for child in children)
        root_tileset = {"asset": {"version": "1.1" if out_format == "glb" else "1.0"},
                        "geometricError": error, "root": {
                            "boundingVolume": {"region": region}, "geometricError": error,
                            "refine": "ADD", "children": children}}
        (output / "tileset.json").write_text(json.dumps(root_tileset, ensure_ascii=False, indent=2), encoding="utf-8")
        water_lod = build_water_lod(output, element_result.pop("water_area_geometries", ())) if include_elements else None
        if water_lod:
            stats["water_lod"] = water_lod  # legacy report key
        lod = ({"mode": "water_only", "uri": water_lod["entry"]} if water_lod
               else {"mode": "detail_only", "uri": "tileset.json"})
        stats["lod"] = lod
        selectors = {kind: {"name": name, "osm_tags": [rule]}
                     for kind, (name, rule, _) in CITY_LAYERS.items()}
        selectors.update({kind: {"name": name, "osm_tags": tags}
                          for kind, (name, tags) in STREET_LAYERS.items()})
        selectors.update({"pier": {"osm_tags": ["man_made=pier"]},
                          "barrier": {"osm_tags": ["barrier=retaining_wall", "barrier=fence", "barrier=hedge"]},
                          "paved": {"osm_tags": ["area:highway=pedestrian", "highway=pedestrian + area=yes"]}})
        for layer in layers:
            definition = selectors.setdefault(layer["id"], {})
            definition.setdefault("name", layer["name"])
            layer["default_visible"] = True
        (output / "scene_layers.json").write_text(json.dumps(
            {"schema_version": 1, "layers": layers, "selectors": selectors, "lod": lod},
            ensure_ascii=False, indent=2), encoding="utf-8")
        dict.update(stats, building_result)
        building_mesh_stats = _mesh_statistics(output / "tile")
        element_mesh_stats = _mesh_statistics(output / "elements") if (output / "elements").exists() else {}
        stats["buildings"] = {**building_result, **building_mesh_stats, "features": len(features)}
        stats["elements"] = element_result
        stats["building_features"] = len(features)
        stats["element_features"] = element_result.get("feature_count", element_result.get("features", 0))
        stats["features"] = len(features) + stats["element_features"]
        stats["tiles"] = sum(1 for path in output.rglob("*") if path.suffix in (".b3dm", ".glb"))
        stats.update({
            "triangles": (building_mesh_stats.get("triangles", 0) + element_mesh_stats.get("triangles", 0)
                          + (water_lod or {}).get("triangles", 0)),
            "line_segments": building_mesh_stats.get("line_segments", 0) + element_mesh_stats.get("line_segments", 0),
            "tile_bytes": (building_mesh_stats.get("tile_bytes", 0) + element_mesh_stats.get("tile_bytes", 0)
                           + (water_lod or {}).get("overview_bytes", 0)),
        })
        stats["height_sources"] = dict(Counter(p["height_source"] for p in props))
        stats["function_classes"] = dict(Counter(p["function"] for p in props))
        stats["morphology_classes"] = dict(Counter(p["morphology"] for p in props))
        stats["height_min_m"] = min((p["height_m"] for p in props), default=None)
        stats["height_max_m"] = max((p["height_m"] for p in props), default=None)
        stats["shp_match_rate"] = stats["shp_matched_buildings"] / len(shp_features) if shp_features else None
        stats["output_extent"] = [math.degrees(value) for value in region[:4]]
        stats["include_elements"] = include_elements
        stats["elapsed_seconds"] = time.perf_counter() - started
        stats["ground_elevation"] = "WGS84 ellipsoid 0 m, with tag-based building, bridge and tunnel offsets"
        stats["matching_rule"] = ("metric intersection/min(area) >= 0.5; SHP authoritative; uncovered OSM >=1 m2 and >=20% of original retained; building parts replace OSM parent area; small SHP collisions are cleared against mapped ground-level primary roads")
        stats["ground_road_clearance_rule"] = ("major mapped roads only; bridge/elevated/underground/nonzero-layer ways excluded; 0.25 m clearance; apply only when removed area is 1-25% of the SHP footprint and at least 50% of its area remains")
        stats["limitations"] = ["SHP Height unit assumed metres", "Terrain elevation is unavailable", "Ground-road widths use mapped width/lanes or estimated highway-class defaults", "Roads without bridge/layer tags may still use inferred elevation profiles", "Overlapping sibling OSM parts may coexist", "OSM coverage and estimated element dimensions vary by category", "Visual appearance requires Cesium review"]
        (output / "scene_report.json").write_text(json.dumps(dict(stats), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(dict(stats), ensure_ascii=False, indent=2), flush=True)
    return dict(stats)


def _element_layers(output, element_root, element_result=None):
    """Expose element category visibility and metadata in the preview."""
    element_result = element_result or {}
    element_path = output / "elements" / "tileset.json"
    asset = json.loads(element_path.read_text(encoding="utf-8"))["asset"] if element_path.exists() else {"version": "1.0"}
    layer_map = element_result.get("categories", element_result.get("category_counts", {}))
    layers = []
    if layer_map:
        names = {"road": "道路", "rail": "轨道", "water": "水面", "waterway": "河道",
                 "green": "绿地", "paved": "铺装场地", "tree": "树木", "facility": "城市设施",
                 "pier": "码头", "barrier": "护岸与围栏",
                 "transit": "轨道交通设施", "sport": "运动场地", "parking": "停车场"}
        for category, count in sorted(layer_map.items()):
            category_path = output / "elements" / f"{category}.tileset.json"
            if not category_path.is_file():
                # Compatibility with flat element tilesets that predate the
                # category-specific traversal thresholds.
                category_children = [child for child in element_root.get("children", [])
                                     if child.get("extras", {}).get("category") == category]
                if not category_children:
                    continue
                category_path.write_text(json.dumps({
                    "asset": asset,
                    "geometricError": element_root.get("geometricError", 0),
                    "root": {**element_root, "children": category_children}
                }, ensure_ascii=False, indent=2), encoding="utf-8")
            layers.append({"id": category, "name": names.get(category, CITY_LAYERS.get(category, STREET_LAYERS.get(category, (category,)))[0]),
                           "uri": f"elements/{category_path.name}", "count": count,
                           "metadata": "elements/element_metadata.geojson",
                           **({"surface_material": WATER_SURFACE_MATERIAL} if category in {"water", "waterway"} else {})})
        return layers
    uri = "elements/tileset.json"
    return [{"id": "elements", "name": "城市要素", "uri": uri,
             "count": element_result.get("feature_count", element_result.get("features", 0)),
             "metadata": "elements/element_metadata.geojson"}]


def _peak_memory_mb():
    if os.name != "nt":
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    import ctypes
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    memory_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    memory_info.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if not memory_info(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return counters.PeakWorkingSetSize / (1024 * 1024)


def _is_scene_directory(directory):
    marker_path = directory / "osm_scene_manifest.json"
    if is_link(marker_path):
        return False
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get("generator") == "osm_city_scene" and marker.get("version") == 1


def build(pbf_path, out_dir, shp_path=None, height_field="Height", clip_path=None,
          bbox=None, tile_size=256.0, out_format="b3dm", building_style="futuristic", workers=0,
          cesium_dir=None, include_elements=True, tree_mode="all", tree_types=None,
          tree_season="summer", tree_color="season", plant_style="mesh", plant_types=None,
          grass_style="natural"):
    from shp_tiles import _resolve_workers

    run = SceneRun(out_dir, "osm_city_scene", _is_scene_directory)
    with run.run():
        # Restore a known scene before honoring cancellation on a retry.
        with run.stage("recover", check=False):
            run.recover()
        with run.stage("validate"):
            run.validate_output()
            for source in (pbf_path, shp_path, clip_path, cesium_dir):
                if source is not None and Path(source).resolve().is_relative_to(run.output):
                    raise ValueError(f"输入不能位于将被替换的输出目录：{source}")
            tree_types = resolve_tree_types(tree_mode, tree_types)
            tree_season = resolve_tree_season(tree_season)
            tree_color = resolve_tree_color(tree_color)
            plant_style = resolve_plant_style(plant_style)
            plant_types = resolve_plant_types(plant_types)
            grass_style = resolve_grass_style(grass_style)
            if not math.isfinite(tile_size) or tile_size <= 0:
                raise ValueError("tile_size must be positive and finite")
            _resolve_workers(workers, 1, 0)
            if out_format not in ("b3dm", "glb") or building_style not in CITY_BUILDING_STYLES:
                raise ValueError("Unsupported output format or building style")
            if bbox is not None:
                try:
                    bbox = [float(value) for part in bbox for value in (
                            part.split(",") if isinstance(part, str) else (part,))]
                except (TypeError, ValueError) as error:
                    raise ValueError("bbox 需为有效 WGS84 minlon,minlat,maxlon,maxlat") from error
        with run.stage("build_scene"):
            staging = run.make_staging()
            result = _build(pbf_path, staging, shp_path, height_field, clip_path, bbox,
                            tile_size, out_format, building_style, workers, cesium_dir, include_elements,
                            tree_mode, tree_types, tree_season, tree_color,
                            plant_style, plant_types, grass_style)
        with run.stage("preview"):
            result["peak_working_set_mb"] = _peak_memory_mb()
            (staging / "scene_report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            (staging / "osm_scene_manifest.json").write_text(json.dumps({"generator": "osm_city_scene", "version": 1}), encoding="utf-8")
            from osm_preview import write_preview
            from scene_readme import write_scene_readme
            write_preview(str(staging), cesium_dir=cesium_dir, published_dir=run.output)
            write_scene_readme(staging, kind="osm", published_dir=run.output)
        run.publish()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pbf", required=True)
    parser.add_argument("--shp")
    parser.add_argument("--height-field", default="Height")
    parser.add_argument("--clip")
    parser.add_argument("--bbox", nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--tile-size", type=float, default=256.0)
    parser.add_argument("--out-format", choices=("b3dm", "glb"), default="b3dm")
    parser.add_argument("--building-style", default="futuristic", choices=tuple(CITY_BUILDING_STYLES))
    parser.add_argument("--tree-mode", choices=tuple(TREE_MODES), default="all")
    parser.add_argument("--tree-types")
    parser.add_argument("--tree-season", choices=tuple(TREE_SEASONS), default="summer")
    parser.add_argument("--tree-color", choices=tuple(TREE_COLOR_MODES), default="season")
    parser.add_argument("--plant-style", choices=tuple(PLANT_STYLES), default="mesh")
    parser.add_argument("--plant-types")
    parser.add_argument("--grass-style", choices=tuple(GRASS_STYLES), default="natural")
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--cesium-dir")
    parser.add_argument("--buildings-only", action="store_true",
                        help="仅生成建筑 tiles，用于调试")
    args = parser.parse_args()
    try:
        with cli_cancellation():
            build(args.pbf, args.out, shp_path=args.shp, height_field=args.height_field,
                  clip_path=args.clip, bbox=args.bbox, tile_size=args.tile_size,
                  out_format=args.out_format, building_style=args.building_style,
                  workers=args.workers, cesium_dir=args.cesium_dir,
                  include_elements=not args.buildings_only,
                  tree_mode=args.tree_mode, tree_types=args.tree_types,
                  tree_season=args.tree_season, tree_color=args.tree_color,
                  plant_style=args.plant_style, plant_types=args.plant_types,
                  grass_style=args.grass_style)
    except KeyboardInterrupt:
        print("转换已取消", file=sys.stderr, flush=True)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
