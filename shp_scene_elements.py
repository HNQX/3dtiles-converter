"""Render standalone shapefile layers into a city scene, without reading a PBF.

Geometry styles and the glTF writers are shared with the native renderers. Only
explicit clipping applies to a layer: building extents do not enter this module.
"""
from __future__ import annotations

import codecs
import json
import math
import multiprocessing
import os
import time
import zlib
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor, wait
from contextlib import closing
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import numpy as np
import shapefile
from pyproj import CRS, Transformer
from shapely import STRtree, union_all
from shapely.errors import GEOSException
from shapely.geometry import LineString, MultiLineString, MultiPoint, Point, Polygon, box, shape

import osm_scene_elements as mesh
from tree_styles import resolve_grass_style
from build_3dtiles import ecef
from scene_run import check_cancelled, init_worker_cancellation
from shp_scene_taxonomy import STYLE_TO_SUBTYPE
from shp_tiles import _vertex_normals, write_b3dm, write_glb

DEFAULT_PACK_CELLS = 4
MAX_TILE_VERTICES = 100_000
MAX_TILE_TRIANGLES = 200_000

LINE_TYPES = {3, 13, 23}
AREA_TYPES = {5, 15, 25}
POINT_TYPES = {1, 8, 11, 18, 21, 28}
ROLE_SHAPES = {"road": LINE_TYPES, "rail": LINE_TYPES, "water_line": LINE_TYPES,
               "water_area": AREA_TYPES, "green": AREA_TYPES, "poi": POINT_TYPES}
FACILITIES = {"street_lamp", "bus_stop", "bus_station", "shelter", "station", "platform",
              "subway_entrance", "parking", "sport"}
# Point symbols, not inferred building footprints or facility geometry.
POI_MARKERS = {
    "hospital": (.88, .16, .21), "school": (.12, .44, .92),
    "library": (.10, .62, .67), "museum": (.65, .26, .81),
    "park": (.17, .69, .28), "attraction": (.97, .51, .10),
    "airport": (.31, .40, .82), "ferry_terminal": (.08, .62, .90),
}
POI_STYLES = frozenset({"auto", "marker", "tree", *FACILITIES, *mesh.CITY_POINTS, *POI_MARKERS})
POI_ALIASES = {"公交车站": "bus_stop", "公交站": "bus_stop", "公交站点": "bus_stop",
               "地铁站出入口": "subway_entrance", "地铁出入口": "subway_entrance",
               "地铁口": "subway_entrance", "metro_entrance": "subway_entrance",
               "railway_station": "station", "rail_station": "station",
               "综合医院": "hospital", "专科医院": "hospital", "医院": "hospital",
               "学校": "school", "图书馆": "library", "博物馆": "museum",
               "公园广场": "park", "风景名胜": "attraction",
               "机场": "airport", "飞机场": "airport", "aerodrome": "airport",
               "轮渡码头": "ferry_terminal", "客运码头": "ferry_terminal", "渡口": "ferry_terminal"}
ROAD_ALIASES = {"expressway": "motorway", "高速": "motorway", "高速公路": "motorway",
                "一级": "trunk", "二级": "primary", "三级": "secondary", "四级": "tertiary",
                "等外": "unclassified", "bridleway": "path", "road": "unclassified"}
ROAD_WIDTHS = {**mesh.ROAD_WIDTH, "living_street": 3.5, "unclassified": 3.5, "pedestrian": 2.5,
               "steps": 1.6, **{f"{k}_link": min(5.5, w * .75) for k, w in mesh.ROAD_WIDTH.items()
                                 if k in {"motorway", "trunk", "primary", "secondary", "tertiary"}}}
GREEN_STYLES = {"park": ((.83, .97, .78), "grass"), "grass": ((.97, .99, .91), "grass"),
                "grassland": ((.91, .99, .83), "grass"), "meadow": ((.88, .92, .69), "grass"),
                "garden": ((.64, .86, .70), "grass"), "village_green": ((.79, .96, .76), "grass"),
                "recreation_ground": ((.85, .93, .74), "grass"), "pitch": ((.72, .93, .74), "grass"),
                "forest": ((.63, .82, .62), "grass"), "wood": ((.65, .83, .62), "grass"),
                "scrub": ((.38, .49, .24), None), "farmland": ((.48, .43, .24), None),
                "orchard": ((.33, .47, .22), None), "wetland": ((.34, .42, .31), None),
                "golf_course": ((.32, .51, .24), None), "allotments": ((.42, .48, .24), None),
                "green": ((.88, .96, .82), "grass")}
NON_GREEN = {"industrial", "commercial", "residential", "retail", "brownfield", "quarry",
             "construction", "railway", "military", "landfill", "water", "reservoir"}
GREEN_ALIASES = {"公园": "park", "草地": "grass", "农田": "farmland", "耕地": "farmland", "林地": "forest",
                 "果园": "orchard", "湿地": "wetland", "花园": "garden", "灌木地": "scrub", "草甸": "meadow"}
# (square meters per instance, maximum instances per source record). Unlisted
# classes (including cultivated land, sports turf and unknown classes) stay flat.
GREEN_PLANTING = {
    "park": {"tree": (600, 48), "shrub": (350, 60), "flowers": (300, 72), "rock": (900, 18)},
    "garden": {"tree": (750, 32), "shrub": (160, 72), "flowers": (100, 96), "rock": (650, 20)},
    "village_green": {"tree": (1400, 24), "shrub": (750, 32), "flowers": (700, 36)},
    "forest": {"tree": (260, 96), "shrub": (1250, 24)},
    "wood": {"tree": (260, 96), "shrub": (1250, 24)},
    "scrub": {"shrub": (330, 72), "rock": (1000, 24)},
    "meadow": {"flowers": (850, 36)},
}
# Clearance encompasses the horizontal extents of the shared OSM models.
PLANT_CLEARANCE = {"tree": 2., "shrub": 1.3, "flowers": .6, "rock": .85}
WATER_WIDTHS = {"river": 8.0, "canal": 5.0, "stream": 2.5, "ditch": 1.4, "drain": 1.2}
FIELDS = {"fclass", "class", "classification", "type", "typecode", "category", "highway", "railway", "waterway",
          "natural", "leisure", "landuse", "water", "water_style", "water_styl", "amenity", "subtype", "sub_type", "rteg", "gb", "width", "lanes",
          "oneway", "layer", "bridge", "tunnel", "location", "gauge", "min_height", "junction", "sport", "分类", "类别"}


class _Part(NamedTuple):
    source: int
    style: str
    geom: object
    height: float
    tags: dict
    line: object = None
    profile: object = None
    plants: tuple = ()
    marking_mask: object = None
    road_walls: object = None


class _Plant(NamedTuple):
    kind: str
    point: Point
    seed: int


def _sidecar(path, suffix):
    lower = path.with_suffix(suffix)
    upper = path.with_suffix(suffix.upper())
    return lower if lower.is_file() or not upper.is_file() else upper


def _source_crs(path):
    prj = _sidecar(path, ".prj")
    if not prj.is_file():
        raise ValueError(f"{path.name}: missing .prj; cannot determine the source CRS")
    try:
        return CRS.from_user_input(prj.read_text(encoding="utf-8-sig").strip())
    except (ValueError, OSError, UnicodeError) as exc:
        raise ValueError(f"{path.name}: invalid .prj: {exc}") from exc


def _dbf_encoding(path, requested):
    if requested:
        return codecs.lookup(requested).name, "strict"
    cpg = _sidecar(path, ".cpg")
    if cpg.is_file():
        value = cpg.read_text(encoding="utf-8-sig").strip().strip('"')
        upper = value.upper()
        value = {"65001": "utf-8", "ANSI 936": "cp936", "GB2312": "gb18030"}.get(upper, value)
        if value.isdecimal():
            value = f"cp{value}"
        elif value.upper().startswith("ANSI "):
            value = f"cp{value[5:]}"
        try:
            return codecs.lookup(value).name, "strict"
        except LookupError as exc:
            raise ValueError(f"{path.name}: unknown .cpg encoding {value!r}; set an explicit encoding") from exc
    # Geometry and ASCII schema/classes remain usable in legacy unlabelled DBFs.
    return "utf-8", "replace"


def _text(value):
    return str(value).strip().lower() if value is not None else ""


def _first(attrs, *names):
    return next((attrs[k] for k in names if k in attrs and _text(attrs[k])), None)


def _normal(value):
    return _text(value).replace(" ", "_").replace("-", "_")


def _class(attrs, primary):
    return _normal(_first(attrs, primary, "fclass", "class", "classification", "subtype", "sub_type",
                          "type", "category", "分类", "类别"))


def _flag(value):
    text = _text(value)
    if text in {"", "f", "n", "no", "false", "0", "0.0", "否", "无"}:
        return "no"
    return "boardwalk" if text == "boardwalk" else "yes"


def _line_tags(attrs):
    tags = {k: _normal(attrs[k]) for k in ("junction", "location") if _text(attrs.get(k))}
    tags.update({k: attrs[k] for k in ("gauge", "min_height") if _text(attrs.get(k))})
    tags["bridge"] = _flag(attrs.get("bridge"))
    tags["tunnel"] = _flag(attrs.get("tunnel"))
    if _normal(attrs.get("type")) in {"高架", "elevated", "overpass"}:
        tags["location"] = "elevated"
    layer = mesh._number(attrs.get("layer"))
    if layer is not None:
        tags["layer"] = layer
    for field, limit in (("width", 500), ("lanes", 40)):
        value = mesh._positive(attrs.get(field))
        if value is not None and value <= limit:
            tags[field] = value
    return tags


def _role_style(role, attrs, path, poi_style):
    if role == "road":
        style = _class(attrs, "highway")
        if not style or style in {"highway", "高架", "unknown"}:
            style = _normal(attrs.get("rteg")) or style
        if style.startswith("track_grade"):
            style = "track"
        return ROAD_ALIASES.get(style, style) or "unclassified"
    if role == "rail":
        style = _class(attrs, "railway") or "rail"
        return {"metro": "subway", "underground": "subway", "单轨": "monorail", "地铁": "subway"}.get(style, style)
    if role == "water_line":
        return _class(attrs, "waterway") or "waterway"
    if role == "water_area":
        style = _normal(_first(attrs, 'water', 'waterway')) or _class(attrs, 'natural') or 'water'
        return {"湿地": "wetland", "水库": "reservoir", "水域": "water"}.get(style, style)
    if role == "green":
        style = _normal(_first(attrs, "fclass", "landuse", "leisure", "natural", "type", "category",
                               "class", "classification", "subtype", "sub_type", "分类", "类别")) or "green"
        return GREEN_ALIASES.get(style, style)
    if poi_style != "auto":
        return poi_style
    code = mesh._number(attrs.get("typecode"))
    if code == 150501:
        return "subway_entrance"
    if code == 150700:
        return "bus_stop"
    hints = [_normal(attrs.get(k)) for k in ("fclass", "highway", "railway", "amenity", "natural", "type",
                                          "category", "subtype", "sub_type", "分类", "类别")]
    for hint in hints:
        model = POI_ALIASES.get(hint, hint)
        if model in POI_STYLES - {"auto", "marker"}:
            return model
    for hint in [*hints, _normal(path.stem)]:
        for value, model in POI_ALIASES.items():
            if value in hint:
                return model
        for model in ("bus_stop", "subway_entrance"):
            if model in hint:
                return model
    return "marker"


def _shape_2d(raw):
    if raw.shapeType in (1, 11, 21):
        return Point(tuple(raw.points[0][:2])) if raw.points else Point()
    if raw.shapeType in (8, 18, 28):
        return MultiPoint([p[:2] for p in raw.points]) if raw.points else MultiPoint()
    if raw.shapeType in LINE_TYPES:
        bounds = [*raw.parts, len(raw.points)]
        lines = [[p[:2] for p in raw.points[i:j]] for i, j in zip(bounds, bounds[1:]) if j - i > 1]
        return LineString(lines[0]) if len(lines) == 1 else MultiLineString(lines)
    return shape(raw.__geo_interface__)


def _bbox_clip(bbox):
    if bbox is None:
        return None
    try:
        west, south, east, north = map(float, bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError("clip_bbox must be (west, south, east, north) in WGS84 degrees") from exc
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("clip_bbox must be a nonempty WGS84 bounding box")
    return box(west, south, east, north)


def _vertical(role, style, tags, stats):
    if role == "rail" and style == "subway" and mesh.is_underground(tags):
        stats["underground_subway_surface_projections"] += 1
        tags["schematic"] = True
        return .16
    layer = tags.get("layer") or 0
    if role == "road" and tags.get("tunnel") == "yes":
        # No surveyed Z in this SHP pipeline: preserve underground semantics
        # with an explicitly schematic depth, never a surface projection.
        tags["schematic_depth"] = True
        tags["location"] = "underground"
        return mesh._road_tunnel_depth(layer, stats)
    if layer > 0 and (role == "rail" or (role == "road" and style not in mesh.PATH_HIGHWAYS)):
        tags.setdefault("location", "elevated")
    height = mesh._height(tags, stats)
    if height is None:
        return None
    if height > 1 and mesh._positive(tags.get("min_height")):
        height = max(height, mesh._positive(tags.get("min_height")))
    if height != .15:
        stats["bridge_segments"] += 1
    return {"road": .025, "rail": .16, "water_line": .057}[role] if height == .15 else height


def _line_width(role, style, tags, water_width, stats):
    width = water_width if role == "water_line" and water_width is not None else tags.get("width")
    if width is None:
        lanes = tags.get("lanes") if role == "road" else None
        stats["width_estimates"] += int(lanes is None)
        if role == "road":
            width = lanes * 3.2 if lanes else ROAD_WIDTHS.get(style, 3.5)
        elif role == "rail":
            width = 1.7 if tags.get("schematic") else 2.1 if style == "monorail" else 3.2
        else:
            width = WATER_WIDTHS.get(style, 5.0)
    tags["width"] = width
    return width


def _area_index(water_masks, metric_crs, clip, stats):
    geometries = []
    wgs_to_metric = Transformer.from_crs(4326, metric_crs, always_xy=True)
    for source in water_masks:
        if isinstance(source, (str, Path)):
            path = Path(source)
            project = Transformer.from_crs(_source_crs(path), metric_crs, always_xy=True)
            with shapefile.Reader(str(path), encoding="utf-8", encodingErrors="replace") as reader:
                if reader.shapeType not in AREA_TYPES and reader.shapeType != 0:
                    raise ValueError(f"{path.name}: water mask must contain polygons")
                for raw in reader.iterShapes():
                    if raw.shapeType not in AREA_TYPES:
                        continue
                    try:
                        geom = mesh._polygonal(mesh._metric_geometry(_shape_2d(raw), project))
                        if not geom.is_empty and (clip is None or geom.intersects(clip)):
                            geometries.append(geom)
                    except (GEOSException, ValueError, TypeError, IndexError):
                        stats["invalid_water_masks"] += 1
        else:
            geom = mesh._polygonal(mesh._metric_geometry(source, wgs_to_metric))
            if not geom.is_empty and (clip is None or geom.intersects(clip)):
                geometries.append(geom)
    stats["water_mask_features"] = len(geometries)
    return geometries, STRtree(geometries) if geometries else None


def _spatial_parts(geometry, tile_size):
    """Keep ordinary features intact; split oversized areas/corridors on grid lines."""
    pending = [geometry]
    max_span = tile_size * 4
    while pending:
        geom = pending.pop()
        west, south, east, north = geom.bounds
        dx, dy = east - west, north - south
        if max(dx, dy) <= max_span:
            yield geom
            continue
        if dx >= dy:
            mid = math.floor((west + east) / 2 / tile_size) * tile_size
            bounds = [(west, south, mid, north), (mid, south, east, north)]
        else:
            mid = math.floor((south + north) / 2 / tile_size) * tile_size
            bounds = [(west, south, east, mid), (west, mid, east, north)]
        for bound in bounds:
            fragment = mesh._polygonal(geom.intersection(box(*bound)))
            if not fragment.is_empty:
                pending.append(fragment)


def _collect_record(role, source, attrs, raw, path, poi_style, project, clip, water_width, masks, stats):
    if raw.shapeType not in ROLE_SHAPES[role]:
        stats["empty_records" if raw.shapeType == 0 else "incompatible_records"] += 1
        return
    style = _role_style(role, attrs, path, poi_style)
    stats["source_classes"][style] += 1
    tags, z = {}, .048
    if role == "green" and style in NON_GREEN:
        stats["non_green_records_omitted"] += 1
        return
    if role in {"road", "rail", "water_line"}:
        tags = _line_tags(attrs)
        if role == "road":
            tags["highway"] = style
            one = _text(attrs.get("oneway"))
            if one in {"f", "t", "b"}:
                tags["oneway"] = {"f": "yes", "t": "-1", "b": "no"}[one]
            elif one:
                tags["oneway"] = one
        elif role == "rail":
            tags["railway"] = style
        z = _vertical(role, style, tags, stats)
        if z is None:
            return
        width = _line_width(role, style, tags, water_width, stats)
    geometry = mesh._metric_geometry(_shape_2d(raw), project)
    if geometry.is_empty or not all(math.isfinite(v) for v in geometry.bounds):
        stats["empty_records"] += 1
        return
    if role == "poi":
        points = geometry.geoms if isinstance(geometry, MultiPoint) else (geometry,)
        for point in points:
            if clip is None or clip.covers(point):
                yield _Part(source, style, point, 0, {"sport": _text(attrs.get("sport"))})
            else:
                stats["clipped_points"] += 1
        return
    if role == "road":
        clip_bounds = clip.bounds if clip is not None else None
        radius = width / 2
        for axis in mesh.get_parts(geometry):
            if axis.geom_type != "LineString" or axis.length <= 0:
                continue
            if clip_bounds is not None:
                # The round-buffered road cannot extend farther than its
                # radius. Reject provably outside axes without making a deck.
                a, b, c, d = axis.bounds
                west, south, east, north = clip_bounds
                if c + radius < west or a - radius > east or d + radius < south or b - radius > north:
                    continue
            footprint = axis.buffer(radius, quad_segs=5)
            if clip is not None and not clip.covers(footprint):
                footprint = mesh._polygonal(footprint.intersection(clip))
            if not footprint.is_empty:
                yield _Part(source, style, footprint, z, tags, axis)
        return
    line = None
    if role in {"rail", "water_line"}:
        line = geometry
        footprint = line.buffer(width / 2, quad_segs=5,
                                cap_style="flat" if role == "rail" else "round")
    else:
        footprint = mesh._polygonal(geometry)
    if clip is not None and not footprint.is_empty and not clip.covers(footprint):
        footprint = mesh._polygonal(footprint.intersection(clip))
    if footprint.is_empty:
        stats["empty_or_clipped_records"] += 1
        return
    if role in {"water_line", "green"} and masks[1] is not None:
        land = mesh.subtract_area_mask(footprint, *masks)
        prefix = "water_lines" if role == "water_line" else "green_water"
        if land is not footprint:
            stats[f"{prefix}_masked"] += 1
            if land.is_empty:
                stats[f"{prefix}_fully_covered"] += 1
                return
            if role == "green":
                stats["green_water_removed_m2"] += footprint.area - land.area
            footprint = land
    if role in {'water_area', 'water_line'}:
        # DBF field names are limited to ten characters.
        water_style = _text(attrs.get('water_style')) or _text(attrs.get('water_styl'))
        if water_style:
            tags['water_style'] = water_style
    if role == "water_area":
        z = .064 if style != "wetland" else .06
    yield _Part(source, style, footprint, z, tags, line)


def _partition_water_areas(parts, stats):
    """Render each covered point once; open water takes precedence over wetland."""
    ordered = sorted(parts, key=lambda part: (part.style == "wetland", part.source))
    geometries = [part.geom for part in ordered]
    index = STRtree(geometries) if geometries else None
    for i, part in enumerate(ordered):
        # Earlier original footprints are safe masks: any area removed from an
        # earlier feature is already owned by another feature ahead of it.
        neighbors = sorted(int(j) for j in index.query(part.geom, predicate="intersects") if j < i)
        prior = [geometries[j] for j in neighbors if not part.geom.touches(geometries[j])]
        if not prior:
            yield part
            continue
        geom = mesh._polygonal(part.geom.difference(prior[0] if len(prior) == 1 else union_all(prior)))
        stats["water_overlap_partitioned"] += 1
        stats["water_overlap_removed_m2"] += part.geom.area - geom.area
        if not geom.is_empty:
            yield part._replace(geom=geom)
        else:
            stats["water_overlap_fully_covered"] += 1


def _nearby_road_endpoints(parts):
    """SHP has no node IDs: derive terminal incidence from metric positions."""
    points, refs, indices = [], [], {}
    for i, part in enumerate(parts):
        if not i % 64:
            check_cancelled()
        if part.line.is_closed:
            continue
        for end, xy in enumerate((part.line.coords[0], part.line.coords[-1])):
            indices[i, end] = len(points)
            points.append(Point(xy))
            refs.append((i, end))
    tree = STRtree(points)

    def incident(i, end):
        index = indices.get((i, end))
        if index is None:
            return ()
        return tuple(refs[int(j)] for j in sorted(tree.query(
            points[index], predicate='dwithin', distance=ROAD_JOIN_TOLERANCE)))

    return incident


def _road_width(part):
    return mesh._positive(part.tags.get('width')) or ROAD_WIDTHS.get(part.style, 3.5)


def _tunnel_road_profiles(parts, stats, *, incident=None, road_width=_road_width):
    """Preserve buried road meshes and mark only proven source portals."""
    if not any(part.tags.get('tunnel') == 'yes' for part in parts):
        return
    if incident is None:
        incident = _nearby_road_endpoints(parts)
    for i, part in enumerate(parts):
        if not i % 64:
            check_cancelled()
        if part.tags.get('tunnel') != 'yes':
            continue
        length = part.line.length
        base = part.height + .12
        samples = {0.: base, length: base}
        portals = []
        for end, xy in enumerate((part.line.coords[0], part.line.coords[-1])):
            near = incident(i, end)
            if len(near) != 2:
                continue
            j, neighbor_end = next(item for item in near if item != (i, end))
            if j == i or incident(j, neighbor_end) != near:
                continue
            neighbor = parts[j]
            if (neighbor.height < 0 or neighbor.tags.get('tunnel') == 'yes'
                    or neighbor.style.removesuffix('_link') != part.style.removesuffix('_link')):
                continue
            probe = min(5., length, neighbor.line.length)
            q = part.line.interpolate(length - probe if end else probe)
            nxy = neighbor.line.coords[-1 if neighbor_end else 0]
            r = neighbor.line.interpolate(neighbor.line.length - probe if neighbor_end else probe)
            u, v = (q.x - xy[0], q.y - xy[1]), (r.x - nxy[0], r.y - nxy[1])
            if u[0] * v[0] + u[1] * v[1] >= -.45 * math.hypot(*u) * math.hypot(*v):
                continue
            top = (mesh._profile_value(neighbor.line, nxy, neighbor.profile['ends']) if neighbor.profile
                   else neighbor.height + (.28 if neighbor.height > 1 else .12))
            collar = road_width(neighbor) / 2
            span = collar + abs(top - base) * 18.
            portals.append((end, span, collar, top))
        unresolved = sum(p[1] for p in portals) > length
        if unresolved:
            # Keep a portal on the buried deck, not a fictitious steep surface ramp.
            stats['road_tunnel_portals_too_short'] += 1
            portals = [(end, 0., 0., base) for end, _, _, _ in portals]
        for end, span, collar, top in portals:
            if span > 0:
                samples[length if end else 0.] = top
                samples[length - collar if end else collar] = top
                samples[length - span if end else span] = base
        tags = {**part.tags, 'tunnel_portals': tuple((p[0], p[3]) for p in portals),
                'tunnel_connection_unresolved': unresolved}
        parts[i] = part._replace(tags=tags, profile={'line': part.line,
            'ends': {'samples': tuple(sorted(samples.items())), 'linear': True},
            'path_approach': part.style in mesh.PATH_HIGHWAYS})
        stats['road_tunnel_features'] += 1
        stats['road_tunnel_portals'] += len(portals)


def _append_tunnel_portals(part, vertices, triangles, colors):
    width = _road_width(part)
    for end, top in part.tags.get('tunnel_portals', ()):
        mesh._append_tunnel_portal(vertices, triangles, part.line, end, top, width, colors)


def _elevated_road_joins(parts, stats, *, incident=None, road_width=_road_width):
    """Grade inferred bridge heights only at proven two-arm continuations."""
    if incident is None:
        incident = _nearby_road_endpoints(parts)
    proposals = defaultdict(list)
    ends = ((i, end) for i, part in enumerate(parts) if part.height > 1 for end in range(2))
    for n, (i, end) in enumerate(ends):
        if not n % 64:
            check_cancelled()
        near = incident(i, end)
        if len(near) != 2 or near[0] != (i, end):
            continue
        j, other_end = near[1]
        if incident(j, other_end) != near:
            continue
        first, second = parts[i], parts[j]
        if (i == j or min(first.height, second.height) <= 1
                or first.style.removesuffix('_link') != second.style.removesuffix('_link')
                or first.style in mesh.PATH_HIGHWAYS or second.style in mesh.PATH_HIGHWAYS
                or first.tags.get('min_height') or second.tags.get('min_height')
                or first.profile or second.profile):
            continue
        def inward(part, terminal):
            probe = min(5., part.line.length)
            xy = part.line.coords[-1 if terminal else 0]
            p = part.line.interpolate(part.line.length - probe if terminal else probe)
            return p.x - xy[0], p.y - xy[1]
        u, v = inward(first, end), inward(second, other_end)
        if u[0] * v[0] + u[1] * v[1] >= -.45 * math.hypot(*u) * math.hypot(*v):
            continue
        if math.isclose(first.height, second.height):
            continue
        low_i, low_end, low, high = ((i, end, first, second) if first.height < second.height
                                     else (j, other_end, second, first))
        collar = max(road_width(low), road_width(high)) / 2
        extent = collar + (high.height - low.height) * 18.
        proposals[low_i].append((low_end, extent, collar, high.height + .28))
    for i, entries in proposals.items():
        part = parts[i]
        length = part.line.length
        if len({entry[0] for entry in entries}) != len(entries) or sum(entry[1] for entry in entries) > length:
            stats['road_elevated_joins_rejected'] += 1
            continue
        base = part.height + .28
        samples = {0.: base, length: base}
        for end, extent, collar, top in entries:
            samples[length if end else 0.] = top
            samples[length - collar if end else collar] = top
            samples[length - extent if end else extent] = base
        parts[i] = part._replace(profile={'line': part.line,
            'ends': {'samples': tuple(sorted(samples.items())), 'linear': True}, 'path_approach': False})
        stats['road_elevated_join_features'] += 1


def _road_approaches(parts, stats):
    """Fit a grade through an unambiguous chain of at-grade SHP road segments."""
    from functools import lru_cache

    ends, points, endpoint_id = [], [], {}
    for index, part in enumerate(parts):
        if not index % 64:
            check_cancelled()
        if part.line.is_ring:
            continue
        for end, xy in enumerate((part.line.coords[0], part.line.coords[-1])):
            endpoint_id[index, end] = len(ends)
            ends.append((index, end))
            points.append(Point(xy))
    if not points:
        return
    tree = STRtree(points)

    @lru_cache(maxsize=None)
    def incident(i):
        return tuple(sorted(map(int, tree.query(points[i], predicate="dwithin", distance=ROAD_JOIN_TOLERANCE))))

    def neighbor(i):
        near = incident(i)
        return next(j for j in near if j != i) if len(near) == 2 else None

    @lru_cache(maxsize=None)
    def direction(i):
        index, end = ends[i]
        line = parts[index].line
        probe = min(line.length, 5.)
        inward = line.interpolate(line.length - probe if end else probe)
        return inward.x - points[i].x, inward.y - points[i].y

    def aligned_ground(i, j, pedestrian):
        ground = parts[ends[j][0]]
        if (not 0 <= ground.height <= 1 or ground.tags.get("layer", 0) != 0
                or (ground.style in mesh.PATH_HIGHWAYS) != pedestrian
                or ground.tags.get("junction") in {"roundabout", "circular"}):
            return False
        u, v = direction(i), direction(j)
        return u[0] * v[0] + u[1] * v[1] < -.45 * math.hypot(*u) * math.hypot(*v)

    def continuation(i, pedestrian, seen):
        # Once off the bridge, don't carry an inferred slope through forks.
        j = neighbor(i)
        if j is None or neighbor(j) != i or ends[j][0] in seen:
            return None
        return j if aligned_ground(i, j, pedestrian) else None

    def starts(origin, pedestrian):
        index, _ = ends[origin]
        near = incident(origin)
        if len(near) <= 2:
            first = continuation(origin, pedestrian, {index})
            return () if first is None else (first,)
        # Only a three-arm bridge split/merge, not a crossing or a hub.
        # Require a common endpoint and a single elevated arm; all other arms
        # must be same-family continuations and at least one must be a link.
        if len(near) != 3 or pedestrian or any(incident(j) != near for j in near):
            return ()
        branches = tuple(j for j in near if j != origin)
        roads = [parts[ends[j][0]] for j in branches]
        bridge = parts[index]
        if (len({ends[j][0] for j in near}) != 3
                or not any(_is_road_link(road) for road in roads)
                or any(road.style.removesuffix('_link') != bridge.style.removesuffix('_link') for road in roads)
                or not all(aligned_ground(origin, j, False) for j in branches)):
            return ()
        return branches

    def fit_chain(index, j, pedestrian, deck):
        seen = {index}

        level = parts[ends[j][0]].height + .12
        span = max(8. if pedestrian else 20., (deck - level) * (6. if pedestrian else 18.))
        remaining = span
        near_z = deck
        chain = []
        while j is not None:
            segment, end = ends[j]
            part = parts[segment]
            if not math.isclose(part.height + .12, level, abs_tol=1e-6):
                break
            length = part.line.length
            extent = min(length, remaining)
            remaining -= extent
            far_z = level + (deck - level) * (remaining / span)
            chain.append((segment, end, extent, near_z, far_z))
            if remaining == 0.:
                return chain
            near_z = far_z
            seen.add(segment)
            j = continuation(endpoint_id[segment, 1 - end], pedestrian, seen)
        # A partial slope would only move the visible step downstream.
        return None

    proposals = defaultdict(list)
    chained_origins, fork_origins = set(), set()
    for origin, (index, _) in enumerate(ends):
        if not origin % 64:
            check_cancelled()
        bridge = parts[index]
        if bridge.height <= 1:
            continue
        pedestrian = bridge.style in mesh.PATH_HIGHWAYS
        branches = starts(origin, pedestrian)
        if not branches:
            continue
        chains = [fit_chain(index, first, pedestrian, bridge.height + .28) for first in branches]
        if any(chain is None for chain in chains):
            stats["road_approaches_too_short"] += 1
            continue
        if len(branches) > 1:
            fork_origins.add(origin)
        if any(len(chain) > 1 for chain in chains):
            chained_origins.add(origin)
        # A fork is atomic: a conflict on one arm must cancel both arms.
        for chain in chains:
            for segment, end, extent, near_z, far_z in chain:
                proposals[segment].append((origin, end, extent, near_z, far_z))

    blocked, level_connectors = set(), {}
    for segment, candidates in proposals.items():
        length = parts[segment].line.length
        if len({entry[1] for entry in candidates}) != len(candidates):
            blocked.update(entry[0] for entry in candidates)
        elif sum(entry[2] for entry in candidates) > length:
            # Two adjacent bridge forks can share a short ramp. If both ends
            # independently require the same deck, do not dip to ground in
            # between. Only direct fork arms qualify, never downstream grades.
            if (len(candidates) == 2 and all(entry[0] in fork_origins and entry[2] < length
                                              for entry in candidates)
                    and math.isclose(candidates[0][3], candidates[1][3], rel_tol=0., abs_tol=1e-8)
                    and all(math.isclose(entry[3], parts[ends[entry[0]][0]].height + .28,
                                         rel_tol=0., abs_tol=1e-8) for entry in candidates)):
                level_connectors[segment] = candidates[0][3]
            else:
                blocked.update(entry[0] for entry in candidates)
    # A rejected fork cannot leave its partner with overlapping assumptions.
    while True:
        coupled = {entry[0] for segment in level_connectors
                   if any(entry[0] in blocked for entry in proposals[segment])
                   for entry in proposals[segment]}
        if coupled <= blocked:
            break
        blocked.update(coupled)
    stats["road_approaches_conflicting"] += len(blocked)
    stats["road_approaches_chained"] += len(chained_origins - blocked)
    stats["road_approaches_forks"] += len(fork_origins - blocked)
    for segment, candidates in proposals.items():
        part = parts[segment]
        length = part.line.length
        level = part.height + .12
        samples = {0.: level, length: level}
        used = False
        for origin, end, extent, near_z, far_z in candidates:
            if origin in blocked:
                continue
            used = True
            samples[length - extent if end else extent] = far_z
            samples[length if end else 0.] = near_z
        if used:
            if segment in level_connectors:
                top = level_connectors[segment]
                samples = {0.: top, length: top}
                stats["road_approach_level_connectors"] += 1
            parts[segment] = part._replace(profile={"line": part.line,
                                                   "ends": {"samples": tuple(sorted(samples.items())), "linear": True},
                                                   "path_approach": part.style in mesh.PATH_HIGHWAYS})
            stats["road_approach_features"] += 1


# Shared endpoints rounded through different source records can differ by a
# few centimeters after projection. Do not snap or extend any pavement.
ROAD_JOIN_TOLERANCE = .05
ROAD_T_END_GAP = .75
ROAD_LINK_END_GAP = 2.
ROAD_JOIN_PROBE = 4.
ROAD_JOIN_CLASSES = {style: rank for rank, style in enumerate((
    "motorway", "trunk", "primary", "secondary", "tertiary", "residential",
    "unclassified", "living_street", "service"))}


def _junction_arms(line, point):
    distance = line.project(point)
    center = line.interpolate(distance)
    rays = []
    for offset in (max(0., distance - ROAD_JOIN_PROBE), min(line.length, distance + ROAD_JOIN_PROBE)):
        if abs(offset - distance) <= ROAD_JOIN_TOLERANCE:
            continue
        end = line.interpolate(offset)
        x, y = end.x - center.x, end.y - center.y
        length = math.hypot(x, y)
        if length > ROAD_JOIN_TOLERANCE:
            rays.append((x / length, y / length))
    return rays


def _distinct_road_arms(rays, min_angle_cos=.966):  # ~15 degrees by default
    unique = []
    for x, y in rays:
        if all(x * u + y * v < min_angle_cos for u, v in unique):
            unique.append((x, y))
    return len(unique)


def _is_road_link(road):
    return road.style.endswith("_link")


def _endpoint_approach(terminal, target, end, point, gap, target_width, *, crossing=None):
    """Require a local, converging end inside the other road's actual deck."""
    ramp = _is_road_link(terminal)
    limit = ROAD_LINK_END_GAP if ramp else ROAD_T_END_GAP
    if gap > min(limit, .4 * target_width) or not target.geom.covers(point):
        return False
    at = target.line.project(point)
    # Near an end, a round cap or deflected join can look like a T. Only
    # take relaxed evidence against the interior of the receiving axis.
    if gap > ROAD_JOIN_TOLERANCE and min(at, target.line.length - at) <= max(.75, gap):
        return False
    center = target.line.interpolate(at)
    depth = min(ROAD_JOIN_PROBE, terminal.line.length)
    probe = terminal.line.interpolate(terminal.line.length - depth if end else depth)
    dx, dy = probe.x - point.x, probe.y - point.y
    length = math.hypot(dx, dy)
    if length < 1.:
        return False
    if crossing is not None:
        # The cap can slightly overshoot the receiver. An actual crossing
        # near the source end still establishes a merge if the start of the
        # approach is on the opposite side from that short terminal stub.
        overshoot = terminal.line.project(crossing)
        if end:
            overshoot = terminal.line.length - overshoot
        if overshoot > min(1., .25 * target_width):
            return False
        if gap > ROAD_JOIN_TOLERANCE:
            radial = (dx * (point.x - center.x) + dy * (point.y - center.y)) / (length * gap)
            if radial > -.13:
                return False
        return probe.distance(target.line) >= .35
    if gap > ROAD_JOIN_TOLERANCE:
        # Viewed away from its endpoint, the branch must point away from
        # the receiver; a parallel frontage lane has no such component.
        radial = (dx * (point.x - center.x) + dy * (point.y - center.y)) / (length * gap)
        if radial < (.13 if ramp else .35):
            return False
    return probe.distance(target.line) >= gap + (.35 if ramp else .55)


def _road_contacts(first, second, first_ends, second_ends, first_width, second_width):
    intersection = first.line.intersection(second.line)
    hits = list(mesh.get_parts(intersection))
    # Coincident axes do not establish a junction (e.g. duplicated/geocoded
    # carriageways). Do not carve such roads based on endpoint proximity.
    if any(hit.geom_type == "LineString" and not hit.is_empty for hit in hits):
        return
    points = [(p, False) for p in hits if isinstance(p, Point) and not p.is_empty]
    for terminal, target, endpoints, width in ((first, second, first_ends, second_width),
                                               (second, first, second_ends, first_width)):
        for end, point in enumerate(endpoints):
            gap = point.distance(target.line)
            exact = gap <= ROAD_JOIN_TOLERANCE + 1e-9
            if not exact and not _endpoint_approach(terminal, target, end, point, gap, width):
                continue
            if all(point.distance(p) > ROAD_JOIN_TOLERANCE for p, _ in points):
                points.append((point, not exact))
    for point, inferred in points:
        a, b = _junction_arms(first.line, point), _junction_arms(second.line, point)
        if not a or not b:
            continue
        # For divided highways and ramps, a bare interior crossing could be
        # an untagged overpass. Require a terminating, converging link to
        # admit a merge into the interior of a motorway or another ramp.
        sensitive = ((len(a) > 1 and (first.style == "motorway" or _is_road_link(first))) or
                     (len(b) > 1 and (second.style == "motorway" or _is_road_link(second))))
        merge = False
        for terminal, target, endpoints, width, target_arms in ((first, second, first_ends, second_width, b),
                                                                 (second, first, second_ends, first_width, a)):
            if not _is_road_link(terminal) or len(target_arms) != 2:
                continue
            end = min(range(2), key=lambda n: point.distance(endpoints[n]))
            endpoint = endpoints[end]
            gap = endpoint.distance(target.line)
            if point.distance(endpoint) <= ROAD_JOIN_TOLERANCE + 1e-9:
                merge = _endpoint_approach(terminal, target, end, endpoint, gap, width)
            elif (not inferred and point.distance(endpoint) <= 1.
                  and point.distance(terminal.line) <= 1e-9 and point.distance(target.line) <= 1e-9):
                merge = _endpoint_approach(terminal, target, end, endpoint, gap, width, crossing=point)
            if merge:
                break
        if sensitive and not merge:
            continue
        arms = _distinct_road_arms((*a, *b))
        # When source records split the motorway at a ramp node, a shallow
        # divergence can look like one arm at the usual angular resolution.
        # Keep the overlap contact, but count all neighboring arms before
        # deciding whether the paint belongs to a merge or a simple bend.
        split_link = (not inferred and len(a) == len(b) == 1
                      and _is_road_link(first) != _is_road_link(second)
                      and _distinct_road_arms((*a, *b), .993) == 2)
        if merge or split_link or arms >= 3 or (not inferred and len(a) == len(b) == 1 and arms == 2):
            yield point, a, b, merge, split_link


def _clean_road_junctions(parts, stats):
    """Partition local same-level pavement overlaps before packing into tiles."""
    indices = [i for i, p in enumerate(parts)
               if p.profile is None and math.isclose(p.height + .12, mesh.ROAD_GROUND_TOP, abs_tol=1e-9)
               and not p.tags.get("layer") and not p.line.is_ring
               and p.tags.get("bridge") in {None, "no", "false", "0"}
               and p.tags.get("tunnel") in {None, "no", "false", "0"}
               and p.tags.get("location") not in {"elevated", "overground", "underground"}
               and p.tags.get("junction") not in {"roundabout", "circular"}
               and p.style not in mesh.PATH_HIGHWAYS]
    if len(indices) < 2:
        return
    roads = [parts[i] for i in indices]
    widths = [mesh._positive(p.tags.get("width")) or ROAD_WIDTHS.get(p.style, 3.5) for p in roads]
    priority = [(_is_road_link(p), ROAD_JOIN_CLASSES.get(p.style.removesuffix("_link"), len(ROAD_JOIN_CLASSES)),
                 -widths[i], p.source, i) for i, p in enumerate(roads)]
    ends = []
    for road in roads:
        coords = road.line.coords
        ends.append((Point(coords[0]), Point(coords[-1])))
    tree = STRtree([p.line for p in roads])
    dropped, paint_masks, buried_walls = defaultdict(list), defaultdict(list), defaultdict(list)
    contacts = []
    # Cache each inward buffer only if that road reaches the overlap stage.
    # Several junctions on the same road usually reuse exactly this polygon.
    interiors = {}
    # Look beyond the strict axis tolerance only at source endpoints; whole
    # parallel centerlines must not become relaxed join candidates.
    near_pairs = defaultdict(set)
    for i, road in enumerate(roads):
        if not i % 64:
            check_cancelled()
        limit = ROAD_LINK_END_GAP if _is_road_link(road) else ROAD_T_END_GAP
        for end in ends[i]:
            for raw in tree.query(end, predicate="dwithin", distance=limit):
                j = int(raw)
                if i != j:
                    # Pairs inside the strict radius will simply deduplicate
                    # against the centerline query below.
                    near_pairs[min(i, j)].add(max(i, j))
    for i, road in enumerate(roads):
        if not i % 64:
            check_cancelled()
        candidates = {int(j) for j in tree.query(road.line, predicate="dwithin", distance=ROAD_JOIN_TOLERANCE)
                      if j > i}
        candidates.update(near_pairs.get(i, ()))
        for j in sorted(candidates):
            if not road.geom.intersects(roads[j].geom):
                continue
            detections = list(_road_contacts(road, roads[j], ends[i], ends[j], widths[i], widths[j]))
            if not detections:
                continue
            overlap = road.geom.intersection(roads[j].geom)
            if overlap.area <= 0:
                continue
            for point, a, b, merge, split_link in detections:
                if point.distance(overlap) > ROAD_JOIN_TOLERANCE:
                    continue
                # Restrict the cut to the vicinity of the connection: a nearby
                # parallel stretch of the same records isn't part of this join.
                radius = max(widths[i], widths[j]) * (6. if merge or split_link else 4.) + .5
                zone = point.buffer(radius)
                patch = mesh._polygonal(overlap.intersection(zone))
                if patch.is_empty:
                    continue
                loser = j if priority[i] < priority[j] else i
                dropped[loser].append(patch)
                for owner, other in ((i, j), (j, i)):
                    # Any wall strictly inside the other deck is also a seam,
                    # including the winning road's original perimeter.
                    if other not in interiors:
                        interiors[other] = roads[other].geom.buffer(-1e-6)
                    interior = interiors[other].intersection(zone)
                    if not interior.is_empty:
                        buried_walls[owner].append(interior)
                contacts.append((point, i, j, a, b, patch, merge, split_link))
    if not contacts:
        return
    contact_tree = STRtree([contact[0] for contact in contacts])
    for n, (point, i, j, _, _, patch, merge, _) in enumerate(contacts):
        if not n % 64:
            check_cancelled()
        nearby = contact_tree.query(point, predicate="dwithin", distance=ROAD_JOIN_TOLERANCE)
        rays = [ray for n in nearby for local_rays in contacts[n][3:5] for ray in local_rays]
        # Two arms are usually consecutive segments. A shallow merge still
        # has a third physical arm, even when the direction test groups it.
        angle_cos = .993 if any(contacts[n][-1] for n in nearby) else .966  # ~7° for a split ramp
        if merge or _distinct_road_arms(rays, angle_cos) >= 3:
            mask = patch.buffer(.5)
            paint_masks[i].append(mask)
            paint_masks[j].append(mask)
    for n, i in enumerate(dropped.keys() | paint_masks.keys() | buried_walls.keys()):
        if not n % 64:
            check_cancelled()
        original = roads[i].geom
        cut = dropped.get(i)
        pavement = mesh._polygonal(original.difference(union_all(cut))) if cut else original
        # Use the source perimeter, not new ownership seams, for sidewalls.
        walls = original.boundary.intersection(pavement.buffer(1e-6)) if cut else original.boundary
        # Subtract a polygon from the source perimeter. Subtracting separately
        # overlaid lines can miss near-collinear edges at shallow ramp angles.
        if i in buried_walls:
            walls = walls.difference(union_all(buried_walls[i]))
        mask = union_all(paint_masks[i]) if i in paint_masks else None
        parts[indices[i]] = roads[i]._replace(geom=pavement, marking_mask=mask, road_walls=walls)
    stats["road_junction_overlap_pairs"] += len({(c[1], c[2]) for c in contacts})
    stats["road_junction_marking_features"] += len(paint_masks)
    stats["road_junction_partitioned_features"] += len(dropped)


def _append_rail(part, vertices, triangles, colors):
    style, geom, line, height, tags = part.style, part.geom, part.line, part.height, part.tags
    if style == "monorail":
        # A straddle-type monorail has a concrete beam, not ties and twin rails.
        mesh._append_solid(vertices, triangles, geom, max(.04, height - .36), height + .45,
                           colors, (.48, .50, .54))
        if height > 1:
            axis = line.intersection(geom)
            for component in mesh.get_parts(axis):
                if component.geom_type == "LineString":
                    for distance in np.arange(10., component.length, 26.):
                        pier = component.interpolate(distance).buffer(.56, quad_segs=4).intersection(geom)
                        mesh._append_solid(vertices, triangles, pier, 0, height - .36, colors, (.60, .61, .62))
    else:
        if style == "subway" and not tags.get("schematic"):
            tags = {**tags, "railway": "rail"}
        start = len(vertices)
        mesh._append_rail(vertices, triangles, line, geom, height, tags, colors)
        if len(vertices) == start:
            mesh._append_solid(vertices, triangles, geom, height, height + .25, colors, mesh.COLORS["rail"])


def _green_plants(part):
    """Sample a clipped source footprint once, independently of tile subdivision."""
    policy = GREEN_PLANTING.get(part.style)
    if not policy:
        return
    west, south, east, north = part.geom.bounds
    area = part.geom.area
    boundary = part.geom.boundary
    # A local index avoids overlapping plants in this record without quadratic
    # nearest-neighbor checks. Two crowns can extend at most one cell apart.
    cell_m = 2 * max(PLANT_CLEARANCE.values())
    occupied = defaultdict(list)
    for kind, (area_per_plant, cap) in policy.items():
        target = min(cap, int(area / area_per_plant))
        if not target:
            continue
        clearance = PLANT_CLEARANCE[kind]
        rng = np.random.default_rng(zlib.crc32(f"shp-green:{part.source}:{part.style}:{kind}".encode()))
        # Hard limit on attempts: sparse slivers and multipart footprints can
        # receive fewer models than the area estimate, but cannot stall meshing.
        for _ in range(24 * target):
            x, y = float(rng.uniform(west, east)), float(rng.uniform(south, north))
            point = Point(x, y)
            if not part.geom.contains(point) or boundary.distance(point) < clearance:
                continue
            i, j = math.floor(x / cell_m), math.floor(y / cell_m)
            if any((x - px) ** 2 + (y - py) ** 2 < (clearance + radius) ** 2
                   for di in (-1, 0, 1) for dj in (-1, 0, 1)
                   for px, py, radius in occupied.get((i + di, j + dj), ())):
                continue
            occupied[i, j].append((x, y, clearance))
            yield _Plant(kind, point, int(rng.integers(0, 2**32)))
            target -= 1
            if not target:
                break


def _green_parts(part, tile_size):
    plants = tuple(_green_plants(part))
    fragments = mesh.surface_grid_parts(part.geom)
    if not plants:
        for geom in fragments:
            yield part._replace(geom=geom)
        return
    fragments = list(fragments)
    if len(fragments) == 1:
        yield part._replace(geom=fragments[0], plants=plants)
        return
    index = STRtree(fragments)
    by_fragment = defaultdict(list)
    for plant in plants:
        matches = index.query(plant.point, predicate="covered_by")
        if len(matches):
            by_fragment[min(matches)].append(plant)
    for i, geom in enumerate(fragments):
        yield part._replace(geom=geom, plants=tuple(by_fragment[i]))


def _append_green(part, vertices, triangles, colors, textures, grass_style="natural"):
    start = len(vertices)
    color, texture = GREEN_STYLES.get(part.style, GREEN_STYLES["green"])
    mesh._append_polygon(vertices, triangles, part.geom, part.height, colors,
                         mesh.grass_texture_kind(grass_style) if texture else None, textures)
    if len(vertices) == start:
        return
    colors[start:] = [color] * (len(vertices) - start)
    tree_types = (("oval", "pine", "round") if part.style in {"forest", "wood"}
                  else ("round", "spreading", "oval", "ginkgo"))
    for kind, point, seed in part.plants:
        start = len(vertices)
        if kind == "tree":
            mesh._append_tree(vertices, triangles, point.x, point.y, colors, seed=seed,
                              tree_type=tree_types[seed % len(tree_types)], texture_ranges=textures)
            lift = part.height
        else:
            # Despite the helper's name, these three are closed, opaque meshes
            # using the same surface UVs as OSM (only tree cards override UVs).
            mesh._append_plant_sprite(vertices, triangles, point.x, point.y, colors, textures, [],
                                      seed=seed, plant_type=kind)
            lift = part.height - .16  # shared understory meshes start at .16 m
        for i in range(start, len(vertices)):
            x, y, height = vertices[i]
            vertices[i] = (x, y, height + lift)


def _append_transit_locator(vertices, triangles, colors, x, y, style, model_top):
    """Pin the modeled stop/entrance with a compact, map-facing color and glyph."""
    bus = style == "bus_stop"
    radius = 2.1 if bus else 2.5
    edge, white = (.11, .15, .20), (.98, .98, .95)
    fill = (.02, .29, .90) if bus else (.83, .25, .025)
    # Raised sign marker, not surveyed structure. The point is still anchored
    # by the physical model, and the wide top remains visible looking down.
    for r, z, height, color in ((.13, model_top - .18, .43, edge),
                                (radius, model_top + .25, .28, edge),
                                (radius * .89, model_top + .53, .10, fill)):
        start = len(vertices)
        mesh._append_cylinder(vertices, triangles, x, y, r, height, 8)
        offset = z - vertices[start][2]  # shared cylinder starts just above ground
        for i in range(start, len(vertices)):
            vx, vy, vz = vertices[i]
            vertices[i] = (vx, vy, vz + offset)
        colors.extend([color] * (len(vertices) - start))

    z = model_top + .638

    def flat(dx, dy, width, depth, color):
        start = len(vertices)
        vertices.extend((x + dx + sx * width / 2, y + dy + sy * depth / 2, z)
                        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)))
        triangles.extend(((start, start + 1, start + 2), (start, start + 2, start + 3)))
        colors.extend([color] * 4)

    if bus:
        # Four non-overlapping white panels leave a blue windshield between
        # them; there are no coplanar decals to cause depth fighting.
        flat(0, .53, 1.84, .37, white)
        flat(0, -.42, 1.84, .59, white)
        for dx in (-.81, .81):
            flat(dx, .11, .22, .47, white)
        for dx in (-.59, .59):
            flat(dx, -.815, .35, .20, white)
    else:
        # A descending staircase is distinct from the bus even without color.
        for dx, dy, width in ((-.56, .66, .72), (0., .22, .72),
                              (.56, -.22, .72), (.56, -.66, 1.84)):
            flat(dx, dy, width, .23, white)


def _draw(role, part, vertices, triangles, colors, textures, *, grass_style="natural"):
    start = len(vertices)
    style, geometry, z, tags = part.style, part.geom, part.height, part.tags
    if role == "poi":
        x, y = geometry.x, geometry.y
        if style == "tree":
            mesh._append_tree(vertices, triangles, x, y, colors, seed=part.source, texture_ranges=textures)
        elif style in mesh.CITY_POINTS:
            mesh._append_city_model(vertices, triangles, colors, style, x, y)
        elif style in FACILITIES:
            model_top = mesh._append_facility(vertices, triangles, x, y, style, colors, sport_type=tags.get("sport"))
            if style in {"bus_stop", "subway_entrance"}:
                _append_transit_locator(vertices, triangles, colors, x, y, style, model_top)
        else:
            mesh._append_box(vertices, triangles, x, y, .04, .32, .32, 2.0)
            colors.extend([(.22, .25, .30)] * (len(vertices) - start))
            if style in POI_MARKERS:
                tip = geometry.buffer(2.2, quad_segs=2)
                mesh._append_solid(vertices, triangles, tip, 1.95, 2.40, colors, (.12, .15, .19))
                mesh._append_solid(vertices, triangles, geometry.buffer(1.93, quad_segs=2),
                                   2.40, 2.65, colors, POI_MARKERS[style])
            else:
                tip = geometry.buffer(.60, quad_segs=3)
                mesh._append_solid(vertices, triangles, tip, 1.95, 2.65, colors, (.95, .54, .13))
    elif role == "road":
        if tags.get('tunnel') == 'yes':
            mesh._append_tunnel_deck(vertices, triangles, geometry, part.line, part.profile, style, colors)
            # Portal tags have one-owner assignment before spatial bucketing.
            for end, top in tags.get('tunnel_portals', ()):
                point = Point(part.line.coords[-1 if end else 0])
                if geometry.covers(point):
                    _append_tunnel_portals(part._replace(tags={**tags, 'tunnel_portals': ((end, top),)}),
                                           vertices, triangles, colors)
            return
        walls = (None if part.road_walls is None else
                 tuple(w for w in mesh.get_parts(part.road_walls) if w.geom_type in {"LineString", "LinearRing"}))
        mesh._append_road(vertices, triangles, part.line, geometry, z, tags, colors, profile=part.profile,
                          marking_mask=part.marking_mask, deck_walls=walls)
        if len(vertices) == start and part.profile:
            mesh._append_profile_solid(vertices, triangles, geometry, part.line, part.profile["ends"],
                                       colors, mesh.ROAD_COLORS.get(style, mesh.COLORS["road"]),
                                       thickness=None if part.profile["path_approach"] else .45)
        elif len(vertices) == start:
            top = z + (.28 if z > 1 else .12)
            mesh._append_solid(vertices, triangles, geometry, max(0.0, top - .45) if z > 1 else 0.0,
                               top, colors, mesh.ROAD_COLORS.get(style, mesh.COLORS["road"]))
    elif role == "rail":
        _append_rail(part, vertices, triangles, colors)
    elif role == "green":
        _append_green(part, vertices, triangles, colors, textures, grass_style)
    else:
        if style == "wetland":
            color, texture = GREEN_STYLES["wetland"]
            mesh._append_polygon(vertices, triangles, geometry, z, colors, texture, textures)
            colors[start:len(vertices)] = [color] * (len(vertices) - start)
        else:
            preset = mesh.water_texture_kind(tags, style)
            texture = mesh.water_texture_spec(preset, part.line)
            mesh._append_water_surface(vertices, triangles, geometry, z, colors, texture, textures)


def _emit_tile(output, filename, out_format, inverse, vertices, triangles, colors, textures, parts,
               *, water_surface=False):
    local = np.asarray(vertices, dtype=np.float64)
    lon, lat = inverse.transform(local[:, 0], local[:, 1])
    xyz = ecef(np.asarray(lon), np.asarray(lat), local[:, 2])
    # Center longitude between actual vertices; the region also encloses the
    # stylized model rather than only its source point or centerline.
    center = ecef(float(np.mean(lon)), float(np.mean(lat)), 0.0)
    pos = (xyz - center).astype(np.float32)
    faces = np.asarray(triangles, dtype=np.uint32)
    normals = (mesh.water_surface_normals(lon, lat) if water_surface
               else _vertex_normals(xyz, faces).astype(np.float32))
    height_min, height_max = float(local[:, 2].min()), float(local[:, 2].max())
    dtype = np.float32 if out_format == "b3dm" else np.uint32
    writer = write_b3dm if out_format == "b3dm" else write_glb
    content = output / filename
    # A source record can contribute multiple polygon fragments or point models.
    # Give each record one feature ID per tile instead of one ID for the mesh.
    ids = {}
    heights = []
    batches = np.empty(len(pos), dtype=dtype)
    for source, start, end in parts:
        feature_id = ids.setdefault(source, len(ids))
        peak = float(local[start:end, 2].max())
        if feature_id == len(heights):
            heights.append(peak)
        else:
            heights[feature_id] = max(heights[feature_id], peak)
        batches[start:end] = feature_id
    writer(content, pos, normals, batches, faces, center, heights)
    uv = np.asarray(local[:, :2] / 8., dtype=np.float32) if textures else None
    mesh._attach_vertex_colors(content, np.asarray(colors, dtype=np.float32), uv, textures)
    region = [math.radians(float(np.min(lon))), math.radians(float(np.min(lat))),
              math.radians(float(np.max(lon))), math.radians(float(np.max(lat))), height_min - .01, height_max + .01]
    return {"boundingVolume": {"region": region}, "geometricError": 0,
            "content": {"uri": filename}, "extras": {"featureCount": len(ids)}}


def _mesh_bucket(role, output, out_format, inverse, grass_style, cells, first_tile, prefix, limits):
    """Mesh complete cells in their original order; only return tile metadata."""
    check_cancelled()
    max_vertices, max_triangles = limits
    tiles, rendered = [], {}
    failures = oversized = 0
    plants = Counter()
    vertices, triangles, colors, textures, batch_parts = [], [], [], [], []
    buffers = vertices, triangles, colors, textures
    water_surface = role in {"water_area", "water_line"}

    def flush():
        if triangles:
            check_cancelled()
            filename = f"{prefix}{first_tile + len(tiles):05d}.{out_format}"
            tiles.append(_emit_tile(output, filename, out_format, inverse, *buffers, batch_parts,
                                    water_surface=water_surface))
        for buffer in (*buffers, batch_parts):
            buffer.clear()

    for parts in cells:
        check_cancelled()
        for local_index, part in enumerate(parts):
            if local_index and not local_index % 64:
                check_cancelled()
            offsets = tuple(map(len, buffers))
            try:
                _draw(role, part, *buffers, grass_style=grass_style)
            except (GEOSException, ValueError):
                for buffer, start in zip(buffers, offsets):
                    del buffer[start:]
                failures += 1
                continue
            if len(triangles) == offsets[1]:
                for buffer, start in zip(buffers, offsets):
                    del buffer[start:]
                continue
            base = offsets[0]
            if batch_parts and (len(vertices) > max_vertices or len(triangles) > max_triangles):
                # Retain the just-meshed fragment, flush the previous batch,
                # then rebase its indices and texture ranges to the new batch.
                tail_v, tail_f, tail_c, tail_t = (buffer[start:] for buffer, start in zip(buffers, offsets))
                for buffer, start in zip(buffers, offsets):
                    del buffer[start:]
                flush()
                vertices.extend(tail_v)
                triangles.extend((a - base, b - base, c - base) for a, b, c in tail_f)
                colors.extend(tail_c)
                textures.extend((a - base, b - base, kind) for a, b, kind in tail_t)
                base = 0
            batch_parts.append((part.source, base, len(vertices)))
            rendered[part.source] = part.style
            for plant in part.plants:
                plants[plant.kind] += 1
            if len(vertices) > max_vertices or len(triangles) > max_triangles:
                # An individual oversized fragment remains intact and alone.
                oversized += 1
            if len(vertices) >= max_vertices or len(triangles) >= max_triangles:
                flush()
    flush()
    return tiles, rendered, failures, oversized, plants


_worker_inverse = None


def _init_mesh_worker(inverse, stop):
    global _worker_inverse
    _worker_inverse = inverse
    init_worker_cancellation(stop)


def _worker_mesh_bucket(role, output, out_format, grass_style, cells, bucket_index, limits):
    return _mesh_bucket(role, output, out_format, _worker_inverse, grass_style, cells, 0,
                        f"{bucket_index}_", limits)


def _mesh_results(tasks, workers, role, output, out_format, inverse, grass_style):
    limits = MAX_TILE_VERTICES, MAX_TILE_TRIANGLES
    if workers == 1:
        first_tile = 0
        for key, cells in tasks:
            result = _mesh_bucket(role, output, out_format, inverse, grass_style, cells, first_tile,
                                  f"{role}_", limits)
            yield key, result, None
            first_tile += len(result[0])
        return

    # Workers write heavy binary payloads locally, not through IPC. The parent
    # assigns the original consecutive filenames when it consumes each bucket.
    with TemporaryDirectory(prefix=".mesh-", dir=output) as workspace:
        stage = Path(workspace)
        context = multiprocessing.get_context("spawn")
        stop = context.Event()
        executor = ProcessPoolExecutor(max_workers=workers, mp_context=context,
                                       initializer=_init_mesh_worker, initargs=(inverse, stop))
        pending = deque()
        indexed_tasks = enumerate(tasks)

        def submit_next():
            check_cancelled()
            item = next(indexed_tasks, None)
            if item is not None:
                bucket_index, (key, cells) = item
                future = executor.submit(_worker_mesh_bucket, role, stage, out_format, grass_style,
                                         cells, bucket_index, limits)
                pending.append((key, future))

        try:
            # Bounded prefetch keeps geometry copies and staged tiles bounded
            # even when a later bucket finishes before the next ordered result.
            for _ in range(workers * 2):
                submit_next()
            while pending:
                key, future = pending.popleft()
                while not wait((future,), timeout=.25).done:
                    check_cancelled()
                check_cancelled()
                yield key, future.result(), stage
                submit_next()
        finally:
            stop.set()
            executor.shutdown(wait=True, cancel_futures=True)


def _region(children):
    return [(min if i in (0, 1, 4) else max)(t["boundingVolume"]["region"][i] for t in children)
            for i in range(6)]


def _hierarchy(entries, tile_size, max_children=24, *, lod_factor=1):
    """Produce spatially coherent intermediate nodes with bounded fan-out."""
    if len(entries) <= max_children:
        children = [tile for _, tile in entries]
    else:
        xs, ys = zip(*(key for key, _ in entries))
        axis = int(max(ys) - min(ys) > max(xs) - min(xs))
        entries.sort(key=lambda entry: (entry[0][axis], entry[0][1 - axis]))
        # Split into two spatial slabs to keep the hierarchy shallow enough for
        # city-wide use while avoiding hundreds of thousands of root children.
        midpoint = len(entries) // 2
        children = [_hierarchy(half, tile_size, max_children, lod_factor=lod_factor)
                    for half in (entries[:midpoint], entries[midpoint:])]
    error = max(1.0, tile_size * lod_factor, 2 * max(t["geometricError"] for t in children))
    return {"boundingVolume": {"region": _region(children)},
            "geometricError": error,
            "refine": "ADD", "children": children}


def _mesh_worker_count(workers, bucket_count, part_count):
    # Avoid process startup on small layers. Auto mode limits memory and disk
    # contention with a conservative number of workers, like building meshes.
    available = os.cpu_count() or 1
    if workers:
        return min(workers, bucket_count, available, 61) if os.name == "nt" else min(workers, bucket_count, available)
    return min(4, available) if bucket_count >= 8 and part_count >= 1000 else 1


def build_layer(path, role, out_dir, *, tile_size=256, out_format="b3dm", clip_bbox=None,
                water_masks=(), encoding=None, poi_style="auto", water_width=None,
                pack_cells=DEFAULT_PACK_CELLS, grass_style="natural", split_subtypes=False, workers=0):
    """Build one SHP layer and return counts and a relative tileset URI if rendered.

    ``clip_bbox`` is an optional WGS84 (west, south, east, north) box. Each
    ``water_masks`` item is a water-area SHP path or a Shapely WGS84 polygon;
    masks remove overlaps from water lines and from green ground before planting.
    ``water_width`` overrides the water-line ribbon width in meters. The returned
    ``region`` is a 3D Tiles region (radians/meters), or None for an empty layer.
    ``pack_cells`` combines that many base cells per axis for file output; 1
    disables neighbor packing. It does not change geometry subdivision.
    Green layers may include estimated vegetation; ``vegetation_counts`` tracks
    these models separately from the source feature counts.
    With ``split_subtypes`` the classified roles pack one subtype per tile and
    emit per-subtype indexes reusing the same tile files. ``workers`` controls
    packed-cell mesh processes; 0 selects automatically, and 1 runs serially.
    The caller should supply a fresh output directory when publishing a scene.
    """
    if type(workers) is not int or workers < 0:
        raise ValueError("workers must be a non-negative integer (0 selects automatically)")
    if role not in ROLE_SHAPES:
        raise ValueError(f"unknown SHP layer role: {role}")
    if out_format not in {"b3dm", "glb"}:
        raise ValueError("out_format must be b3dm or glb")
    if not math.isfinite(tile_size) or tile_size <= 0:
        raise ValueError("tile_size must be positive")
    if type(pack_cells) is not int or not 1 <= pack_cells <= 16:
        raise ValueError("pack_cells must be an integer from 1 to 16")
    if water_width is not None and (not math.isfinite(water_width) or water_width <= 0):
        raise ValueError("water_width must be positive")
    poi_style = POI_ALIASES.get(_normal(poi_style), _normal(poi_style))
    if poi_style not in POI_STYLES:
        raise ValueError(f"unknown POI style {poi_style!r}; choose from {', '.join(sorted(POI_STYLES))}")
    wgs_clip = _bbox_clip(clip_bbox)
    path, output = Path(path), Path(out_dir)
    source_crs = _source_crs(path)
    dbf_encoding, encoding_errors = _dbf_encoding(path, encoding)
    grass_style = resolve_grass_style(grass_style)
    stats = Counter()
    stats.update({"source_classes": Counter(), "category_counts": Counter(), "features": 0,
                  "feature_count": 0, "tiles": 0, "tileset": None, "region": None,
                  "source_crs": source_crs.to_string(), "dbf_encoding": dbf_encoding, "role": role,
                  "geometry_cell_m": tile_size, "pack_cells": pack_cells, "packing_cell_m": tile_size * pack_cells,
                  "geometry_cells": 0, "packing_cells": 0, "oversized_mesh_parts": 0})
    if role == "green":
        stats["grass_style"] = grass_style
        stats["vegetation_counts"] = dict.fromkeys(PLANT_CLEARANCE, 0)
    elif role in {"water_area", "water_line"}:
        stats["surface_material"] = mesh.WATER_SURFACE_MATERIAL
    started = time.perf_counter()
    grouped = defaultdict(list)
    subtype_map = STYLE_TO_SUBTYPE.get(role) if split_subtypes else None

    def group(part, x, y):
        subtype = subtype_map.get(part.style, "other") if subtype_map is not None else ""
        grouped[subtype, x, y].append(part)

    road_parts = []
    water_parts = []

    with shapefile.Reader(str(path), encoding=dbf_encoding, encodingErrors=encoding_errors) as reader:
        if reader.shapeType not in ROLE_SHAPES[role] and reader.shapeType != 0:
            expected = ", ".join(shapefile.SHAPETYPE_LOOKUP[key] for key in sorted(ROLE_SHAPES[role]))
            raise ValueError(f"{path.name}: role {role} requires {expected}; found {reader.shapeTypeName}")
        stats["source_records"] = getattr(reader, "numShapes", None) or len(reader)
        if not stats["source_records"]:
            return dict(stats)
        wgs = Transformer.from_crs(source_crs, 4326, always_xy=True)
        west, south, east, north = wgs.transform_bounds(*reader.bbox, densify_pts=21)
        if not all(math.isfinite(v) for v in (west, south, east, north)):
            raise ValueError(f"{path.name}: source CRS does not project the SHP extent to WGS84")
        if east < west:
            east += 360
        lon0, lat0 = ((west + east) / 2 + 180) % 360 - 180, (south + north) / 2
        metric_crs = CRS.from_proj4(f"+proj=aeqd +lat_0={lat0} +lon_0={lon0} +datum=WGS84 +units=m")
        project = Transformer.from_crs(source_crs, metric_crs, always_xy=True)
        inverse = Transformer.from_crs(metric_crs, 4326, always_xy=True)
        clip = (mesh._metric_geometry(wgs_clip, Transformer.from_crs(4326, metric_crs, always_xy=True))
                if wgs_clip is not None else None)
        masks = _area_index(water_masks, metric_crs, clip, stats) if role in {"water_line", "green"} else ([], None)
        fields = [field[0] for field in reader.fields[1:] if _text(field[0]) in FIELDS]
        if reader.dbf is None:
            records = ((raw, {}) for raw in reader.iterShapes())
        else:
            records = ((item.shape, {_text(k): v for k, v in item.record.as_dict().items()})
                       for item in reader.iterShapeRecords(fields=fields))
        print(f"[SHP {role}] {path.name}: {stats['source_records']:,} records", flush=True)
        for number, (raw, attrs) in enumerate(records, 1):
            if not number % 64:
                check_cancelled()
            if number % 20000 == 0:
                print(f"[SHP {role}] read {number:,}/{stats['source_records']:,} records", flush=True)
            try:
                for part in _collect_record(role, getattr(raw, "oid", number - 1), attrs, raw, path, poi_style,
                                            project, clip, water_width, masks, stats):
                    if role == "road":
                        road_parts.append(part)
                        continue
                    if role == "water_area":
                        water_parts.append(part)
                        continue
                    if role == "green":
                        fragments = _green_parts(part, tile_size)
                    elif role == "poi":
                        fragments = (part,)
                    elif role == "water_line":
                        fragments = (part._replace(geom=geom) for geom in mesh.water_mesh_parts(part.geom))
                    else:
                        fragments = (part._replace(geom=geom) for geom in _spatial_parts(part.geom, tile_size))
                    for fragment in fragments:
                        a, b, c, d = fragment.geom.bounds
                        group(fragment, math.floor((a + c) / (2 * tile_size)),
                              math.floor((b + d) / (2 * tile_size)))
            except (GEOSException, ValueError, IndexError, TypeError):
                stats["invalid_geometries"] += 1
    if role == "road":
        _road_approaches(road_parts, stats)
        incident = _nearby_road_endpoints(road_parts)
        _elevated_road_joins(road_parts, stats, incident=incident)
        _tunnel_road_profiles(road_parts, stats, incident=incident)
        stats.setdefault("road_approach_features", 0)
        stats.setdefault("road_approaches_too_short", 0)
        print(f"[SHP road] inferred {stats['road_approach_features']:,} bridge approaches "
              f"({stats.get('road_approaches_forks', 0):,} junctions, "
              f"{stats.get('road_approach_level_connectors', 0):,} level connectors)", flush=True)
        _clean_road_junctions(road_parts, stats)
        for key in ("road_junction_overlap_pairs", "road_junction_marking_features", "road_junction_partitioned_features"):
            stats.setdefault(key, 0)
        print(f"[SHP road] cleaned {stats['road_junction_overlap_pairs']:,} overlapping road pairs", flush=True)
        tunnel_metadata = []
        for part in road_parts:
            if part.tags.get('tunnel') == 'yes':
                tunnel_metadata.append({'source_record': part.source, 'tunnel': 'yes',
                    'location': 'underground', 'schematic_depth': True,
                    'estimated_base_height_m': part.height,
                    'connection_unresolved': part.tags.get('tunnel_connection_unresolved', False),
                    'portals': [{'end': end, 'longitude': inverse.transform(*part.line.coords[-1 if end else 0])[0],
                                 'latitude': inverse.transform(*part.line.coords[-1 if end else 0])[1],
                                 'deck_height_m': top}
                                for end, top in part.tags.get('tunnel_portals', ())]})
        if tunnel_metadata:
            output.mkdir(parents=True, exist_ok=True)
            (output / 'tunnel_metadata.json').write_text(json.dumps({
                'altitude': 'flat_ellipsoid', 'surveyed_elevations': False,
                'notice': 'Depths are schematic; buried geometry may be occluded by globe/terrain. '
                          'Unresolved connections retain buried portals without inventing steep ramps.',
                'tunnels': tunnel_metadata}, ensure_ascii=False, indent=2), encoding='utf-8')
            stats['metadata'] = 'tunnel_metadata.json'
        for n, part in enumerate(road_parts):
            if not n % 64:
                check_cancelled()
            if part.geom.is_empty:
                continue
            owned_portals = set()
            for geom in _spatial_parts(part.geom, tile_size):
                tags = part.tags
                if tags.get('tunnel_portals'):
                    portals = []
                    for end, top in tags['tunnel_portals']:
                        if end not in owned_portals and geom.covers(Point(part.line.coords[-1 if end else 0])):
                            portals.append((end, top))
                            owned_portals.add(end)
                    tags = {**tags, 'tunnel_portals': tuple(portals)}
                a, b, c, d = geom.bounds
                walls = part.road_walls
                if walls is not None and geom is not part.geom:
                    walls = walls.intersection(box(a, b, c, d))
                group(part._replace(geom=geom, road_walls=walls, tags=tags),
                      math.floor((a + c) / (2 * tile_size)), math.floor((b + d) / (2 * tile_size)))
        road_parts.clear()
    if role == "water_area":
        for part in _partition_water_areas(water_parts, stats):
            split = mesh.water_grid_parts if part.style == "wetland" else mesh.water_mesh_parts
            for geom in split(part.geom):
                a, b, c, d = geom.bounds
                group(part._replace(geom=geom), math.floor((a + c) / (2 * tile_size)),
                      math.floor((b + d) / (2 * tile_size)))
    stats["parse_seconds"] = round(time.perf_counter() - started, 3)
    if not grouped:
        return dict(stats)
    started = time.perf_counter()
    output.mkdir(parents=True, exist_ok=True)
    rendered = {}
    children = []
    subtype_children = defaultdict(list)

    def packed_key(cell):
        subtype, x, y = cell
        return subtype, x // pack_cells, y // pack_cells

    keys = sorted(grouped, key=lambda cell: (packed_key(cell), cell))
    stats["geometry_cells"] = len({cell[1:] for cell in keys}) if subtype_map is not None else len(keys)
    total_buckets = sum(1 for _ in groupby(keys, key=packed_key))
    workers = _mesh_worker_count(workers, total_buckets, sum(map(len, grouped.values())))

    def tasks():
        for key, cells in groupby(keys, key=packed_key):
            check_cancelled()
            yield key, tuple(grouped.pop(cell) for cell in cells)

    print(f"[SHP {role}] packing {len(keys):,} geometry cells into {tile_size * pack_cells:g} m buckets"
          f" ({total_buckets:,} total, {workers} mesh workers)", flush=True)
    with closing(_mesh_results(tasks(), workers, role, output, out_format, inverse, grass_style)) as results:
        for cell_index, ((subtype, x, y), result, workspace) in enumerate(results, 1):
            check_cancelled()
            stats["packing_cells"] += 1
            tiles, features, failures, oversized, plants = result
            if failures:
                stats["mesh_failures"] += failures
            stats["oversized_mesh_parts"] += oversized
            rendered.update(features)
            for kind, count in plants.items():
                stats["vegetation_counts"][kind] += count
            for tile in tiles:
                check_cancelled()
                if workspace is not None:
                    filename = f"{role}_{len(children):05d}.{out_format}"
                    (workspace / tile["content"]["uri"]).rename(output / filename)
                    tile["content"]["uri"] = filename
                entry = ((x, y), tile)
                children.append(entry)
                if subtype:
                    subtype_children[subtype].append(entry)
            if cell_index % 1000 == 0:
                print(f"[SHP {role}] meshed {cell_index:,}/{total_buckets:,} packing buckets", flush=True)
    stats["mesh_seconds"] = round(time.perf_counter() - started, 3)
    if not children:
        return dict(stats)
    # Keep frustum culling and the original hierarchy, but give surface
    # coverage and locators their own traversal distance.
    factor = mesh.SURFACE_LOD_MULTIPLIER if role in {"water_area", "green"} else 2 if role == "poi" else 1
    def write_index(filename, entries):
        root = _hierarchy(entries, tile_size, lod_factor=factor)
        tileset = {"asset": {"version": "1.1" if out_format == "glb" else "1.0", "generator": "shp_scene_elements"},
                   "geometricError": root["geometricError"], "root": root}
        (output / filename).write_text(json.dumps(tileset, ensure_ascii=False, separators=(",", ":")),
                                       encoding="utf-8")
        return root["boundingVolume"]["region"]

    region = write_index("tileset.json", children)
    if subtype_map is not None:
        counts = Counter(subtype_map.get(style, "other") for style in rendered.values())
        stats["subtypes"] = {}
        for subtype, entries in subtype_children.items():
            check_cancelled()
            filename = f"subtype-{subtype}.json"
            write_index(filename, entries)
            stats["subtypes"][subtype] = {"uri": filename, "count": counts[subtype]}
    dict.update(stats, {"features": len(rendered), "feature_count": len(rendered), "tiles": len(children),
                        "tileset": "tileset.json", "region": region, "category_counts": dict(Counter(rendered.values())),
                        "source_classes": dict(stats["source_classes"])})
    print(f"[SHP {role}] rendered {len(rendered):,} features in {len(children):,} tiles", flush=True)
    return dict(stats)
