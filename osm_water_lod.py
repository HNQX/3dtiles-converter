"""Polygon-only overview for OSM city scenes; reuse existing detailed tiles."""
import argparse
import json
from math import degrees
from pathlib import Path

from pyproj import CRS, Transformer
from shapely import get_parts, transform, union_all
from shapely.geometry import shape

import osm_scene_elements as mesh
from scene_run import check_cancelled
from shp_scene_elements import _emit_tile

ENTRY = "tileset.water-lod.json"
# Top-level traversal should reach the overview at globe scale; only the
# water REPLACE node uses the regional-to-detail threshold.
OVERVIEW_RANGE_ERROR = 10_000_000
WATER_DETAIL_ERROR = 900
MIN_AREA_M2 = 10_000
SIMPLIFY_M = 8
WATER_COLOR = (.075, .21, .23)


def _merge_regions(*regions):
    return [(min if i in (0, 1, 4) else max)(r[i] for r in regions) for i in range(6)]


def build_water_lod(scene_dir, water_areas=None):
    """Publish a side-by-side entry; metric source meshes and old JSON stay intact.

    Existing scenes can supply the same clipped water footprints through their
    element metadata; the converter passes the in-memory water area records.
    """
    scene_dir = Path(scene_dir)
    element_dir = scene_dir / "elements"
    detail_path = element_dir / "water.tileset.json"
    if not detail_path.is_file():
        return None
    detail = json.loads(detail_path.read_bytes())["root"]
    detail_leaves = detail.get("children", [])
    if not detail_leaves:
        return None
    scene = json.loads((scene_dir / "tileset.json").read_bytes())
    elements = json.loads((element_dir / "tileset.json").read_bytes())
    water_extent = detail["boundingVolume"]["region"]
    lon, lat = (degrees((water_extent[i] + water_extent[i + 2]) / 2) for i in range(2))
    metric = CRS.from_proj4(f"+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m")
    project = Transformer.from_crs(4326, metric, always_xy=True)
    inverse = Transformer.from_crs(metric, 4326, always_xy=True)
    if water_areas is None:
        metadata = json.loads((element_dir / "element_metadata.geojson").read_bytes())
        water_areas = [f["geometry"] for f in metadata["features"]
                       if f["properties"].get("category") == "water"]
        del metadata

    areas = []
    for geometry in water_areas:
        check_cancelled()
        if not geometry or geometry["type"] not in ("Polygon", "MultiPolygon"):
            continue
        area = mesh._polygonal(transform(shape(geometry), project.transform, interleaved=False))
        areas.extend(part for part in get_parts(area) if part.area > 0)
    coverage = union_all(areas)
    overview_polygons = [part.simplify(SIMPLIFY_M, preserve_topology=True)
                         for part in get_parts(coverage) if part.area >= MIN_AREA_M2]
    if not overview_polygons:
        return None

    vertices, triangles = [], []
    for polygon in overview_polygons:
        check_cancelled()
        # Bound chord sag without using the high-density near-water tessellation.
        # The narrow overlap at cuts is clipped to the simplified footprint.
        for part in mesh.water_grid_parts(polygon):
            mesh._append_overview_water_surface(vertices, triangles, part)
    if not triangles:
        return None

    fmt = "glb" if scene["asset"]["version"] == "1.1" else "b3dm"
    name = f"water-overview.{fmt}"
    overview = _emit_tile(scene_dir, name, fmt, inverse, vertices, triangles,
                          [WATER_COLOR] * len(vertices), [], [("water", 0, len(vertices))], water_surface=True)
    water = {
        **overview, "refine": "REPLACE", "geometricError": WATER_DETAIL_ERROR,
        "boundingVolume": {"region": _merge_regions(water_extent, overview["boundingVolume"]["region"])},
        "extras": {"category": "water", "lod": "overview", "polygonCount": len(overview_polygons)},
        "children": [{**leaf, "refine": "REPLACE", "content": {"uri": "elements/" + leaf["content"]["uri"]}}
                     for leaf in detail_leaves],
    }

    # All non-water models belong to LOD2, under the same REPLACE gate.
    # Keep original detail hierarchies and place water in only one branch.
    other_elements = [node for node in elements["root"]["children"]
                      if node.get("extras", {}).get("category") != "water"]
    detail_children = [node for node in scene["root"]["children"]
                       if node.get("content", {}).get("uri") != "elements/tileset.json"]
    if other_elements:
        other_root = {**elements["root"], "children": other_elements}
        # Keep this as an external tileset, in elements/, to preserve the
        # original traversal hierarchy and relative content URLs.
        subname = "tileset.without-water.json"
        _write(element_dir / subname, {**elements, "root": other_root})
        detail_children.append({"boundingVolume": other_root["boundingVolume"],
                                "geometricError": elements["geometricError"],
                                "content": {"uri": f"elements/{subname}"}})
    near_children = water.pop("children")
    if detail_children:
        near_children.append({**scene["root"], "children": detail_children})
    water["children"] = near_children
    water["content"]["boundingVolume"] = overview["boundingVolume"]
    water["boundingVolume"] = {"region": _merge_regions(
        scene["root"]["boundingVolume"]["region"], water["boundingVolume"]["region"])}
    root = {"boundingVolume": water["boundingVolume"],
            "geometricError": OVERVIEW_RANGE_ERROR, "refine": "REPLACE", "children": [water]}
    _write(scene_dir / ENTRY, {**scene, "geometricError": OVERVIEW_RANGE_ERROR, "root": root})
    return {"entry": ENTRY, "polygons": len(overview_polygons), "triangles": len(triangles),
            "overview_bytes": (scene_dir / name).stat().st_size}


def _write(path, value):
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                         encoding="utf-8")
    temporary.replace(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene_dir", type=Path)
    result = build_water_lod(parser.parse_args().scene_dir)
    print(json.dumps(result) if result else "No eligible OSM water polygons found")
