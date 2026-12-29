"""Build clipped non-building OSM geometry as per-category 3D Tiles."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
import json
import heapq
import math
import struct
import time
import zlib
from pathlib import Path

import numpy as np
import osmium
from pyproj import CRS, Transformer
from shapely import (
    STRtree, bounds, buffer, constrained_delaunay_triangles, contains, covers, from_wkb,
    get_coordinates, get_parts, intersection, intersects, line_interpolate_point, linestrings,
    point_on_surface, polygonize, prepare, transform as transform_geometry,
)
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon, mapping, box
from shapely.ops import unary_union

from build_3dtiles import ecef
from scene_run import check_cancelled
from tree_styles import (TREE_PALETTES, TREE_STYLES, PLANT_TYPES, resolve_tree_color,
                         resolve_tree_season, resolve_tree_types,
                         resolve_plant_style, resolve_plant_styles, resolve_plant_types, resolve_grass_style)
from vegetation_textures import plant_texture, grass_texture, asset_texture, _png
from shp_tiles import _vertex_normals, write_b3dm, write_glb

BARRIERS = {"retaining_wall": (.35, 1.2, (.48, .45, .40)),
            "fence": (.12, 1.15, (.32, .34, .35)),
            "hedge": (.65, .9, (.25, .40, .19))}
# Stable IDs used by the renderer and published layer selector catalog.
CITY_LAYERS = {
    "playground": ("\u513f\u7ae5\u6e38\u4e50\u573a", "leisure=playground", (.47, .40, .29)),
    "golf_course": ("\u9ad8\u5c14\u592b\u7403\u573a", "leisure=golf_course", (.28, .44, .20)),
    "bench": ("\u957f\u6905", "amenity=bench", (.46, .29, .16)),
    "waste_basket": ("\u5783\u573e\u6876", "amenity=waste_basket", (.26, .35, .29)),
    "bicycle_parking": ("\u81ea\u884c\u8f66\u505c\u653e\u70b9", "amenity=bicycle_parking", (.45, .48, .50)),
    "marina": ("\u6e38\u8247\u6cca\u4f4d\u533a", "leisure=marina", (.19, .37, .46)),
    "farmland": ("\u519c\u7530", "landuse=farmland", (.42, .38, .20)),
    "orchard": ("\u679c\u56ed", "landuse=orchard", (.30, .42, .23)),
    "wetland": ("\u6e7f\u5730", "natural=wetland", (.32, .40, .29)),
    "beach": ("\u6c99\u6ee9", "natural=beach", (.68, .59, .40)),
}
CITY_POINTS = {"playground": 2.2, "bench": 1.15, "waste_basket": .4, "bicycle_parking": 1.45}
STREET_LAYERS = {
    "tree_row": ("\u6811\u5217", ["natural=tree_row"]),
    "crossing": ("\u8fc7\u8857\u6807\u7ebf", ["highway=crossing", "footway=crossing", "cycleway=crossing"]),
    "traffic_signals": ("\u4ea4\u901a\u4fe1\u53f7\u706f", ["highway=traffic_signals"]),
}
CITY_POINTS["traffic_signals"] = .45
CITY_AREAS = set(CITY_LAYERS) - {"bench", "waste_basket"}
CITY_TAGS = {tuple(rule.split("=")): kind for kind, (_, rule, _) in CITY_LAYERS.items()}
COLORS = {
    **{kind: style[2] for kind, style in CITY_LAYERS.items()},
    "tree_row": (.30, .48, .23), "crossing": (.96, .95, .87), "traffic_signals": (.30, .33, .35),
    "pier": (.53, .43, .31), "barrier": (.48, .45, .40),
    "road": (0.22, 0.24, 0.25), "rail": (0.26, 0.22, 0.19),
    "water": (0.12, 0.45, 0.72), "waterway": (0.12, 0.45, 0.72),
    "green": (0.24, 0.48, 0.22), "paved": (0.48, 0.47, 0.43),
    "transit": (0.16, 0.54, 0.72), "sport": (0.19, 0.53, 0.39),
    "parking": (0.36, 0.38, 0.41),
    "tree": (0.17, 0.42, 0.18), "facility": (0.76, 0.62, 0.34),
}
SUBWAY_LINE = (85 / 255, 85 / 255, 1.0)
SUBWAY_GLOW = (0.48, 0.72, 1.0)
SUBWAY_BODY = (0.52, 0.86, 1.0)
SUBWAY_OUTLINE = (0.0, 221 / 255, 1.0)
SUBWAY_LEVEL = (0.55, 0.78, 1.0)
SUBWAY_WHITE = (0.97, 0.99, 1.0)
SUBWAY_MATERIALS = {SUBWAY_LINE: 1.0, SUBWAY_GLOW: 0.16,
                    SUBWAY_BODY: 0.38, SUBWAY_OUTLINE: 0.9,
                    SUBWAY_LEVEL: 0.22, SUBWAY_WHITE: 1.0}


def _subway_station(tags):
    return (_transit_type(tags) in {"station", "platform"}
            and (tags.get("station") == "subway" or tags.get("subway") == "yes"
                 or is_underground(tags)))


PATH_HIGHWAYS = {"footway", "path", "pedestrian", "cycleway", "track", "steps"}
ROAD_GROUND_TOP = 0.145
ROAD_WIDTH = {"motorway": 12, "trunk": 9, "primary": 7, "secondary": 6,
              "tertiary": 5, "residential": 4, "service": 3, "footway": 1.5,
              "path": 1.2, "cycleway": 2.0, "track": 2.5}
ROAD_COLORS = {
    "motorway": (0.24, 0.25, 0.27), "motorway_link": (0.27, 0.28, 0.30),
    "trunk": (0.29, 0.29, 0.27), "trunk_link": (0.31, 0.31, 0.29),
    "primary": (0.34, 0.32, 0.29), "primary_link": (0.35, 0.33, 0.30),
    "secondary": (0.37, 0.36, 0.33), "secondary_link": (0.38, 0.37, 0.34),
    "tertiary": (0.40, 0.40, 0.37), "tertiary_link": (0.41, 0.41, 0.38),
    "residential": (0.44, 0.44, 0.41), "unclassified": (0.43, 0.43, 0.40),
    "service": (0.39, 0.39, 0.37), "living_street": (0.46, 0.45, 0.42),
    "pedestrian": (0.49, 0.47, 0.43), "footway": (0.53, 0.51, 0.47),
    "path": (0.48, 0.46, 0.42), "cycleway": (0.25, 0.39, 0.35),
    "track": (0.43, 0.40, 0.34), "runway": (0.35, 0.36, 0.36),
}


def _polygonal(geometry):
    if geometry.is_empty:
        return GeometryCollection()
    geometry = geometry if geometry.is_valid else geometry.buffer(0)
    if isinstance(geometry, (Polygon, MultiPolygon)):
        return geometry
    parts = [part for part in getattr(geometry, "geoms", ()) if isinstance(part, (Polygon, MultiPolygon))]
    return unary_union(parts) if parts else GeometryCollection()


def subtract_area_mask(geometry, masks, index):
    """Subtract area coverage without filling holes or changing edge-only contacts."""
    if index is None:
        return geometry
    candidates = index.query(geometry, predicate="intersects")
    overlaps = [masks[i] for i in candidates if not geometry.touches(masks[i])]
    if not overlaps:
        return geometry
    mask = overlaps[0] if len(overlaps) == 1 else unary_union(overlaps)
    return _polygonal(geometry.difference(mask))


def _mask_osm_green_water(features, stats):
    water = [feature[1] for feature in features if feature[0] == "water"]
    if not water:
        return features
    index = STRtree(water)
    kept = []
    for kind, geom, *rest in features:
        if kind == "green":
            land = subtract_area_mask(geom, water, index)
            if land is not geom:
                stats["green_water_masked"] += 1
                if land.is_empty:
                    stats["green_water_fully_covered"] += 1
                    stats["green"] -= 1
                    continue
                geom = land
        kept.append((kind, geom, *rest))
    return kept


def _facility_type(tags):
    if tags.get("highway") == "street_lamp" or tags.get("barrier") == "street_lamp":
        return "street_lamp"
    if tags.get("highway") == "bus_stop":
        return "bus_stop"
    if tags.get("amenity") == "bus_station":
        return "bus_station"
    if tags.get("amenity") == "shelter":
        return "shelter"
    return None


def _facility_radius(facility_type):
    return {"street_lamp": 0.9, "bus_stop": 0.65, "bus_station": 2.2, "shelter": 2.4, "station": 1.0, "platform": 1.0,
            "subway_entrance": 3.0, "parking": 1.0, "sport": 2.5}[facility_type]


AREA_KINDS = {"water", "green", "paved", "sport", "parking", "transit", "pier"} | CITY_AREAS


def _transit_type(tags):
    railway = tags.get("railway")
    if railway == "subway_entrance":
        return "subway_entrance"
    if railway in {"station", "halt", "tram_stop"} or tags.get("public_transport") == "station":
        return "station"
    if railway == "platform" or tags.get("public_transport") == "platform":
        return "platform"
    return None


def _kind(tags):
    if tags.get("natural") == "tree_row":
        return "tree_row"
    if tags.get("highway") in {"traffic_signals", "crossing"}:
        return "traffic_signals" if tags["highway"] == "traffic_signals" else "crossing"
    for key in ("leisure", "amenity", "landuse", "natural"):
        kind = CITY_TAGS.get((key, tags.get(key)))
        if kind:
            return kind
    if _facility_type(tags):
        return "facility"
    if _transit_type(tags):
        return "transit"
    if tags.get("leisure") in {"pitch", "track", "stadium"}:
        return "sport"
    if tags.get("amenity") == "parking":
        return "parking"
    if tags.get("railway") in {"rail", "light_rail", "subway", "tram", "narrow_gauge"}:
        return "rail"
    if tags.get("area") != "no" and (tags.get("area:highway") == "pedestrian"
            or (tags.get("highway") == "pedestrian" and tags.get("area") == "yes")):
        return "paved"
    if tags.get("man_made") == "pier":
        return "pier"
    if tags.get("barrier") in BARRIERS:
        return "barrier"
    if tags.get("highway"):
        return "road"
    if tags.get("natural") == "tree":
        return "tree"
    if tags.get('_water_line'):
        return 'waterway'
    if tags.get("natural") == "water" or tags.get("waterway") in {"riverbank", "dock", "canal"} or tags.get("landuse") == "reservoir":
        return "water"
    if tags.get("waterway"):
        return "waterway"
    if (tags.get("leisure") in {"park", "garden", "pitch", "golf_course", "playground"}
            or tags.get("landuse") in {"grass", "forest", "meadow", "village_green", "recreation_ground", "allotments"}
            or tags.get("natural") in {"wood", "scrub", "grassland"}):
        return "green"
    if tags.get("amenity") == "parking" or tags.get("leisure") == "stadium":
        return "paved"
    return None


def _number(value):
    try:
        parsed = float(str(value).split(";")[0].split(" ")[0])
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def _positive(value):
    parsed = _number(value)
    return parsed if parsed is not None and parsed > 0 else None


def is_underground(tags):
    """Identify buried features while keeping mapped surface subway entrances."""
    if tags.get("railway") == "subway_entrance":
        return False
    layer = _number(tags.get("layer"))
    if layer is not None and layer < 0:
        return True
    if (tags.get("location") == "underground" or tags.get("building") == "underground"
            or tags.get("parking") == "underground" or tags.get("underground") == "yes"):
        return True
    if tags.get("tunnel") not in (None, "no", "false", "0"):
        return True
    surface_station = tags.get("location") in {"aboveground", "overground", "surface", "elevated"}
    return (_transit_type(tags) == "station" and tags.get("station") == "subway"
            and not surface_station)


def _road_tunnel_depth(layer, stats):
    """Estimate burial only for an explicitly mapped tunnel."""
    stats["road_tunnel_depth_estimates"] = stats.get("road_tunnel_depth_estimates", 0) + 1
    return -max(6., abs(layer or 0.) * 4.)


def _height(tags, stats):
    layer = _number(tags.get("layer"))
    stats["bridge_height_estimates"] = stats.get("bridge_height_estimates", 0)
    if is_underground(tags):
        if _kind(tags) == "road" and tags.get("tunnel") not in (None, "no", "false", "0", "building_passage", "avalanche_protector"):
            return _road_tunnel_depth(layer, stats)
        if tags.get("railway") == "subway":
            stats["underground_subway_surface_projections"] += 1
            return 0.15
        if _subway_station(tags):
            return -0.45
        counter = ("below_ground_layer_segments_omitted" if layer is not None and layer < 0
                   else "underground_segments_omitted")
        stats[counter] += 1
        return None
    if tags.get("bridge") == "boardwalk":
        stats["bridge_height_estimates"] += 1
        return max(0.35, _number(tags.get("min_height")) or 0.0)
    bridge = tags.get("bridge") not in (None, "no", "false", "0")
    elevated = tags.get("location") in {"overground", "elevated"}
    pedestrian = tags.get("highway") in PATH_HIGHWAYS
    layered_road = bool(tags.get("highway")) and not pedestrian and layer is not None and layer > 0
    if bridge or elevated or layered_road:
        stats["bridge_height_estimates"] += 1
        return max(4.5, (layer or 1) * 4.0, _positive(tags.get("min_height")) or 0.)
    return 0.15


def _metric_geometry(geometry, project):
    return transform_geometry(geometry, project.transform, interleaved=False)


def _feature_geometry(kind, geometry, tags, project, clip, stats):
    metric = _metric_geometry(geometry, project)
    if kind == "tree_row":
        return _polygonal(metric.buffer(1.5, cap_style="round").intersection(clip))
    if kind in {"road", "rail", "waterway"} or (kind in {"transit", "pier", "barrier"} and metric.geom_type in {"LineString", "MultiLineString"}):
        width = _positive(tags.get("width"))
        lanes = _positive(tags.get("lanes"))
        if width is None:
            if kind == "road":
                width = lanes * 3.2 if lanes else ROAD_WIDTH.get(tags.get("highway"), 3.5)
                stats["width_estimates"] += int(lanes is None)
            else:
                width = (BARRIERS[tags["barrier"]][0] if kind == "barrier" else
                         {"waterway": 5.0, "rail": 3.2, "transit": 4.0, "pier": 2.5}[kind])
                stats["width_estimates"] += 1
        result = metric.buffer(width / 2, cap_style="round" if kind in {"road", "waterway"} else "flat")
    else:
        result = _polygonal(metric)
    return _polygonal(result.intersection(clip))


def load_primary_ground_road_footprints(pbf_path, clip_geometry, project, stats=None):
    """Return metric footprints for mapped primary roads at or near ground level."""
    stats = stats if stats is not None else Counter()
    metric_clip = _metric_geometry(clip_geometry, project)
    major_types = {"motorway", "motorway_link", "trunk", "trunk_link",
                   "primary", "primary_link", "secondary", "secondary_link"}
    factory = osmium.geom.WKBFactory()
    footprints = []

    class Handler(osmium.SimpleHandler):
        def way(self, way):
            tags = dict(way.tags)
            if _kind(tags) != "road" or tags.get("highway") not in major_types:
                return
            layer = _number(tags.get("layer"))
            if (tags.get("bridge") not in (None, "no", "false", "0")
                    or tags.get("location") in {"overground", "elevated"}
                    or is_underground(tags)
                    or (layer is not None and layer != 0)):
                return
            if not all(node.location.valid() for node in way.nodes):
                stats["road_clearance_missing_locations"] += 1
                return
            try:
                geometry = from_wkb(factory.create_linestring(way))
                footprint = _feature_geometry("road", geometry, tags, project, metric_clip, stats)
            except (RuntimeError, ValueError, TypeError):
                stats["road_clearance_geometry_failures"] += 1
                return
            if footprint.is_empty:
                return
            footprints.append({"geometry": footprint, "source": f"way/{way.id}",
                               "name": tags.get("name"), "highway": tags.get("highway")})
            stats["road_clearance_candidates"] += 1

    Handler().apply_file(str(pbf_path), locations=True, idx="flex_mem")
    return footprints


def _triangles(polygons):
    # GEOS returns closed triangular rings in component order. Read them in
    # bulk instead of constructing a Shapely polygon and ring for every face.
    triangulated = constrained_delaunay_triangles(polygons)
    coords = get_coordinates(triangulated).reshape(-1, 4, 2)
    for ring in coords[:, :3].tolist():
        a, b, c = map(tuple, ring)
        signed = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        yield [a, b, c] if signed > 0 else [a, c, b]


def _input_extent(pbf_path):
    """Read source bounds and identify area relation outer ways before assembly."""
    relation_outers = set()
    bounds = [math.inf, math.inf, -math.inf, -math.inf]

    class Scan(osmium.SimpleHandler):
        scanned = 0

        def node(self, node):
            self.scanned += 1
            if not self.scanned % 256:
                check_cancelled()
            if node.location.valid():
                x, y = node.location.lon, node.location.lat
                bounds[0] = min(bounds[0], x)
                bounds[1] = min(bounds[1], y)
                bounds[2] = max(bounds[2], x)
                bounds[3] = max(bounds[3], y)

        def relation(self, relation):
            tags = dict(relation.tags)
            if tags.get("type") == "multipolygon" and _kind(tags) in AREA_KINDS:
                relation_outers.update(member.ref for member in relation.members
                                      if member.type == "w" and member.role in {"outer", ""})

    Scan().apply_file(str(pbf_path))
    if not math.isfinite(bounds[0]):
        return GeometryCollection(), relation_outers
    # A margin accommodates point geometry and single-node input extents.
    return box(bounds[0] - 0.0001, bounds[1] - 0.0001,
               bounds[2] + 0.0001, bounds[3] + 0.0001), relation_outers


def grass_texture_kind(style="natural"):
    style = resolve_grass_style(style)
    return "green_realistic" if style == "realistic" else ("green" if style == "simple" else f"green_{style}")


# Water preset IDs are carried in the glTF _WATER attribute (0 is not water).
WATER_SURFACE_MATERIAL = 'cesium_water_normal_v1'
WATER_PRESETS = {
    'water_clear': (1, (.22, .47, .50)), 'water_ripple': (2, (.12, .29, .36)),
    'water_stream': (3, (.085, .24, .21)), 'water_deep': (4, (.035, .12, .15)),
    'water_neutral': (5, (.075, .21, .23)),
}


def water_texture_kind(tags, style=''):
    """Match explicit water classes; never infer measured depth or current."""
    def norm(value):
        return str(value or '').strip().lower().replace(' ', '_')

    named = norm(tags.get('water_style'))
    if named in {'clear', 'ripple', 'stream', 'deep', 'neutral'}:
        return 'water_' + named
    if named in {'water_' + key for key in ('clear', 'ripple', 'stream', 'deep', 'neutral')}:
        return named
    kind = next((value for key in ('water', 'waterway', 'landuse')
                 if (value := norm(tags.get(key))) not in {'', 'water', 'waterway'}), norm(style))
    if kind in {'stream', 'brook', 'creek', 'tidal_channel', '溪流', '小溪', '溪'}:
        return 'water_stream'
    if kind in {'pond', '池塘', '水塘', '鱼塘', 'fishpond'}:
        return 'water_ripple'
    if kind in {'shallow', 'shallow_water', 'spring', 'lake', '湖泊', '浅水', '浅水区'}:
        return 'water_clear'
    if kind in {'deep', 'deep_water', 'river', 'riverbank', 'reservoir', '深水', '深水区',
                '河流', '河道', '江河', '水库'}:
        return 'water_deep'
    return 'water_neutral'  # Generic water, canals, drains and unclassified lines.


def water_texture_spec(kind, axis=None):
    """Optionally carry a source-directed, projected flow vector with a water range."""
    if kind not in {'water_stream', 'water_deep'} or axis is None or axis.geom_type != 'LineString':
        return kind
    a, b = axis.coords[0], axis.coords[-1]
    distance = math.hypot(b[0] - a[0], b[1] - a[1])
    if distance <= 1e-6:
        return kind
    return (kind, (b[0] - a[0]) / distance, (b[1] - a[1]) / distance)


@lru_cache(maxsize=None)
def _ground_texture(kind):
    """Return an embedded vegetation surface for grass, water, or foliage."""
    if kind == "green_realistic":
        return asset_texture("grass004-natural-1k.png")
    if kind.startswith("green_"):
        return grass_texture(kind.removeprefix("green_"))
    if kind.startswith("plant_"):
        plant_kind = kind.removeprefix("plant_")
        if plant_kind == "flowers":
            return asset_texture("flowers-natural.png")
        if plant_kind == "shrub":
            return asset_texture("shrub-natural.png")
        if plant_kind == "rock":
            return asset_texture("rock-natural.png")
        return plant_texture(plant_kind)
    if kind == "rock_surface":
        rng = np.random.default_rng(8173)
        grain = rng.normal(0, 9, (64, 64))
        yy, xx = np.mgrid[:64, :64]
        grain += 7 * np.sin(2 * math.pi * (xx * 3 + yy * 2) / 64)
        rgba = np.full((64, 64, 4), 255, dtype=np.uint8)
        rgba[:, :, :3] = np.clip(np.array([148, 143, 132]) + grain[:, :, None], 0, 255)
        return _png(rgba)
    size = 128 if kind in {"foliage", "foliage_willow"} else 64
    pixels = bytearray()
    if kind == "foliage_willow":
        rng = np.random.default_rng(9417)
        yy, xx = np.mgrid[:size, :size]
        shade = np.full((size, size), 209.0)
        # Narrow, tapered leaves roughly follow V, which tracks crown height.
        # Keep the map neutral so the seasonal vertex palette controls color.
        for _ in range(310):
            cx, cy = rng.uniform(0, size, 2)
            angle = rng.uniform(-.55, .55)
            length, width = rng.uniform(3.5, 7), rng.uniform(.75, 1.55)
            dx = (xx - cx + size / 2) % size - size / 2
            dy = (yy - cy + size / 2) % size - size / 2
            sine, cosine = math.sin(angle), math.cos(angle)
            along = (dy * cosine + dx * sine) / length
            across = (dx * cosine - dy * sine) / width
            coverage = np.clip((1 - np.abs(along) - .8 * across ** 2) * 5, 0, 1)
            tone = rng.uniform(179, 254) - 18 * np.abs(across)
            shade += (tone - shade) * coverage
        rgba = np.full((size, size, 4), 255, dtype=np.uint8)
        rgba[:, :, :3] = np.clip(shade, 0, 255).astype(np.uint8)[:, :, None]
        return _png(rgba)
    if kind == "foliage":
        rng = np.random.default_rng(3827)
        yy, xx = np.mgrid[:size, :size]
        shade = np.full((size, size), 157.0)
        # Wrapped distances let leaves and their shadows continue across tile edges.
        for _ in range(150):
            cx, cy = rng.uniform(0, size, 2)
            angle = rng.uniform(0, 2 * math.pi)
            major, minor = rng.uniform(4.0, 9.5), rng.uniform(1.8, 3.6)
            cosine, sine = math.cos(angle), math.sin(angle)
            for offset, tone, opacity in ((1.6, 83, .68), (0, rng.uniform(195, 255), 1)):
                dx = (xx - cx - offset + size / 2) % size - size / 2
                dy = (yy - cy - offset + size / 2) % size - size / 2
                along = (dx * cosine + dy * sine) / major
                across = (-dx * sine + dy * cosine) / minor
                ellipse = along ** 2 + across ** 2
                coverage = np.clip((1 - ellipse) * 4, 0, 1) * opacity
                leaf_shade = tone - 27 * np.abs(across) + 10 * (1 - along)
                shade = shade * (1 - coverage) + leaf_shade * coverage
        rgba = np.empty((size, size, 4), dtype=np.uint8)
        # Keep the leaf detail close to white because vertex colors already
        # provide the canopy albedo. Strong baked shadows darken it twice.
        rgba[:, :, :3] = np.clip(225 + (shade - 157) * 1.8, 0, 255).astype(np.uint8)[:, :, None]
        rgba[:, :, 3] = 255
        for row in rgba:
            pixels.append(0)
            pixels.extend(row.tobytes())
    for y in range(size if kind != "foliage" else 0):
        pixels.append(0)
        for x in range(size):
            phase_x = 2 * math.pi * x / size
            phase_y = 2 * math.pi * y / size
            if kind == "green":
                wave = (math.sin(phase_x * 5 + math.sin(phase_y * 3) * 0.55) * 5
                        + math.sin((phase_x + phase_y) * 9) * 2)
                fleck = (math.sin(phase_x * 17 + phase_y * 11) * 5
                         + math.cos(phase_x * 23 - phase_y * 15) * 3)
                pixels.extend((max(0, min(255, int(75 + wave + fleck))),
                               max(0, min(255, int(116 + wave + fleck))),
                               max(0, min(255, int(55 + wave * 0.6 + fleck * 0.5))), 255))
            else:
                broad = math.sin(phase_x + phase_y * 2) * 2.0
                ripple = (math.sin(phase_x * 9 + phase_y * 4 + math.sin(phase_y * 3)) * 2.5
                          + math.sin(phase_x * 17 - phase_y * 11) * 1.4
                          + math.cos(phase_x * 23 + phase_y * 19) * .8)
                glint = max(0, ripple - 2.0) ** 2 * .7
                pixels.extend((int(48 + broad + ripple * .55 + glint),
                               int(98 + broad + ripple + glint),
                               int(108 + broad + ripple * 1.2 + glint), 255))
    def chunk(kind_code, payload):
        return (struct.pack(">I", len(payload)) + kind_code + payload
                + struct.pack(">I", zlib.crc32(kind_code + payload) & 0xffffffff))
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(pixels), 9)) + chunk(b"IEND", b""))


def _attach_vertex_colors(path, colors, texcoords=None, texture_ranges=()):
    """Attach vertex colors and optional embedded surface textures to a writer result."""
    data = path.read_bytes()
    offset = 0
    if data[:4] == b"b3dm":
        header = struct.unpack_from("<7I", data)
        offset = 28 + sum(header[3:7])
    glb = data[offset:]
    json_length = struct.unpack_from("<I", glb, 12)[0]
    document = json.loads(glb[20:20 + json_length])
    bin_offset = 20 + json_length
    bin_length = struct.unpack_from("<I", glb, bin_offset)[0]
    blob = bytearray(glb[bin_offset + 8:bin_offset + 8 + bin_length])
    blob.extend(b"\0" * (-len(blob) % 4))
    # Palette values are sRGB, while glTF COLOR_0 is linear RGB.
    srgb = np.asarray(colors, dtype=np.float64)
    linear = np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)
    color_data = np.asarray(linear, dtype="<f4").tobytes()
    view = len(document["bufferViews"])
    document["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                  "byteLength": len(color_data), "target": 34962})
    accessor = len(document["accessors"])
    document["accessors"].append({"bufferView": view, "componentType": 5126,
                                 "count": len(colors), "type": "VEC3"})
    for primitive in document["meshes"][0]["primitives"]:
        primitive["attributes"]["COLOR_0"] = accessor
    blob.extend(color_data)
    texture_materials = {}
    for normalized_kind in dict.fromkeys(item[2][0] if isinstance(item[2], tuple) else item[2]
                                        for item in texture_ranges):
        if normalized_kind in WATER_PRESETS:
            texture_materials[normalized_kind] = len(document['materials'])
            _, base = WATER_PRESETS[normalized_kind]
            document['materials'].append({'name': normalized_kind + '_surface', 'doubleSided': True,
                'extras': {'surface_material': WATER_SURFACE_MATERIAL},
                'pbrMetallicRoughness': {'baseColorFactor': [*base, 1.0], 'metallicFactor': 0,
                                         'roughnessFactor': .34}})
            continue
        image = _ground_texture(normalized_kind)
        blob.extend(b"\0" * (-len(blob) % 4))
        image_view = len(document["bufferViews"])
        document["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                        "byteLength": len(image)})
        blob.extend(image)
        sampler_id = len(document.setdefault("samplers", []))
        sprite = normalized_kind.startswith("plant_")
        document["samplers"].append({"magFilter": 9729, "minFilter": 9987,
                                     "wrapS": 33071 if sprite else 10497,
                                     "wrapT": 33071 if sprite else 10497})
        image_id = len(document.setdefault("images", []))
        document["images"].append({"bufferView": image_view, "mimeType": "image/png"})
        texture_id = len(document.setdefault("textures", []))
        document["textures"].append({"sampler": sampler_id, "source": image_id})
        texture_materials[normalized_kind] = len(document["materials"])
        matte = sprite or normalized_kind in {"green", "foliage", "foliage_willow"} or normalized_kind.startswith("green_")
        document["materials"].append({
            "name": normalized_kind + "_surface",
            "pbrMetallicRoughness": {
                "baseColorTexture": {"index": texture_id},
                "baseColorFactor": [1, 1, 1, 1], "metallicFactor": 0,
                "roughnessFactor": 0.88 if matte else 0.62},
            "doubleSided": True,
            **({"alphaMode": "MASK", "alphaCutoff": 0.35} if sprite else {})})
    uv_accessor = None
    if texture_ranges:
        uv_data = np.asarray(texcoords, dtype="<f4").tobytes()
        blob.extend(b"\0" * (-len(blob) % 4))
        uv_view = len(document["bufferViews"])
        document["bufferViews"].append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(uv_data), "target": 34962})
        uv_accessor = len(document["accessors"])
        document["accessors"].append({"bufferView": uv_view, "componentType": 5126, "count": len(texcoords), "type": "VEC2"})
        blob.extend(uv_data)
    # Separate transparent subway surfaces from opaque geometry in mixed tiles.
    styles = np.full(len(colors), -1, dtype=int)
    palette = list(SUBWAY_MATERIALS)
    for style, color in enumerate(palette):
        styles[np.all(np.isclose(srgb, color, atol=1e-7), axis=1)] = style
    vertex_texture_materials = np.full(len(colors), -1, dtype=int)
    water_data = None
    water_materials = {texture_materials[key] for key in texture_materials if key in WATER_PRESETS}
    if water_materials:
        water_data = np.zeros((len(colors), 3), dtype='<f4')
    for start, end, texture in texture_ranges:
        kind, dx, dy = texture if isinstance(texture, tuple) else (texture, 0., 0.)
        vertex_texture_materials[start:end] = texture_materials[kind]
        if kind in WATER_PRESETS:
            water_data[start:end] = (WATER_PRESETS[kind][0], dx, dy)
    if water_data is not None:
        blob.extend(b'\0' * (-len(blob) % 4))
        water_view = len(document['bufferViews'])
        document['bufferViews'].append({'buffer': 0, 'byteOffset': len(blob),
                                        'byteLength': water_data.nbytes, 'target': 34962})
        water_accessor = len(document['accessors'])
        document['accessors'].append({'bufferView': water_view, 'componentType': 5126,
                                      'count': len(colors), 'type': 'VEC3'})
        blob.extend(water_data.tobytes())
    primitives = []
    for primitive in document["meshes"][0]["primitives"]:
        index_accessor = document["accessors"][primitive["indices"]]
        index_view = document["bufferViews"][index_accessor["bufferView"]]
        index_offset = index_view.get("byteOffset", 0) + index_accessor.get("byteOffset", 0)
        dtype = {5125: "<u4", 5123: "<u2", 5121: "u1"}[index_accessor["componentType"]]
        faces = np.frombuffer(blob, dtype=dtype, count=index_accessor["count"],
                              offset=index_offset).reshape(-1, 3).copy()
        face_styles = styles[faces[:, 0]]
        face_vertex_materials = vertex_texture_materials[faces]
        face_materials = face_vertex_materials[:, 0].copy()
        face_materials[np.any(face_vertex_materials != face_materials[:, None], axis=1)] = -1
        textured_faces = face_materials >= 0
        face_styles[textured_faces] = -2 - face_materials[textured_faces]
        for style in np.unique(face_styles):
            selected = faces[face_styles == style].astype("<u4").ravel()
            blob.extend(b"\0" * (-len(blob) % 4))
            index_view_id = len(document["bufferViews"])
            document["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                           "byteLength": selected.nbytes, "target": 34963})
            blob.extend(selected.tobytes())
            index_id = len(document["accessors"])
            document["accessors"].append({"bufferView": index_view_id, "componentType": 5125,
                                          "count": len(selected), "type": "SCALAR",
                                          "min": [int(selected.min())], "max": [int(selected.max())]})
            material_id = primitive.get("material", 0)
            if style <= -2:
                material_id = -2 - int(style)
                primitive_for_style = {**primitive,
                    "attributes": {**primitive["attributes"], "TEXCOORD_0": uv_accessor}}
                if material_id in water_materials:
                    primitive_for_style['attributes']['_WATER'] = water_accessor
            else:
                primitive_for_style = primitive
            if style >= 0:
                alpha = SUBWAY_MATERIALS[palette[style]]
                material_id = len(document["materials"])
                document["materials"].append({"name": "subway_" + str(style),
                    "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, alpha],
                                             "metallicFactor": 0, "roughnessFactor": 1},
                    "alphaMode": "BLEND" if alpha < 1 else "OPAQUE", "doubleSided": True,
                    "extensions": {"KHR_materials_unlit": {}}})
                document.setdefault("extensionsUsed", [])
                if "KHR_materials_unlit" not in document["extensionsUsed"]:
                    document["extensionsUsed"].append("KHR_materials_unlit")
            primitives.append({**primitive_for_style, "indices": index_id, "material": material_id})
    document["meshes"][0]["primitives"] = primitives
    document["buffers"][0]["byteLength"] = len(blob)
    encoded = json.dumps(document, separators=(",", ":")).encode("utf-8")
    encoded += b" " * (-len(encoded) % 4)
    blob.extend(b"\0" * (-len(blob) % 4))
    length = 12 + 8 + len(encoded) + 8 + len(blob)
    result = struct.pack("<3I", 0x46546C67, 2, length)
    result += struct.pack("<2I", len(encoded), 0x4E4F534A) + encoded
    result += struct.pack("<2I", len(blob), 0x004E4942) + blob
    if offset:
        prefix = bytearray(data[:offset])
        result = prefix + result
        result.extend(b"\0" * (-len(result) % 8))
        struct.pack_into("<I", result, 8, len(result))
    path.write_bytes(result)


# An empty parent must exceed the screen-space threshold before its surfaces
# can be drawn. Give ground coverage a longer range than buildings' details.
SURFACE_LOD_MULTIPLIER = 3
EARLY_SURFACE_KINDS = frozenset({"water", "green", "paved", "parking", "sport"})
SURFACE_GRID_M = 512.


def surface_grid_parts(polygon):
    """Cut large surfaces on one fixed lattice to avoid stepped/T-junction seams.

    Keep ordinary polygons intact. Fixed-size cells also limit ECEF chord sag
    on large, low-lying polygons without changing their height or shoreline.
    """
    west, south, east, north = polygon.bounds
    if max(east - west, north - south) <= SURFACE_GRID_M:
        yield polygon
        return
    pending = [polygon]
    while pending:
        geom = pending.pop()
        west, south, east, north = geom.bounds
        x0, x1 = math.floor(west / SURFACE_GRID_M), math.ceil(east / SURFACE_GRID_M) - 1
        y0, y1 = math.floor(south / SURFACE_GRID_M), math.ceil(north / SURFACE_GRID_M) - 1
        if x0 == x1 and y0 == y1:
            yield geom
            continue
        if x1 - x0 >= y1 - y0 and x1 > x0:
            mid = ((x0 + x1 + 1) // 2) * SURFACE_GRID_M
            bounds = [(west, south, mid, north), (mid, south, east, north)]
        else:
            mid = ((y0 + y1 + 1) // 2) * SURFACE_GRID_M
            bounds = [(west, south, east, mid), (west, mid, east, north)]
        for extent in bounds:
            fragment = _polygonal(geom.intersection(box(*extent)))
            if not fragment.is_empty:
                pending.append(fragment)


# Independent ECEF tiles round their local positions separately, and a shared
# planar cut can also tessellate its ellipsoid chord differently on either side.
# A narrow overlap *inside* the original water footprint prevents visible gaps.
WATER_GRID_OVERLAP_M = 0.5


def water_grid_parts(polygon):
    """Split water on the fixed lattice with overlapping interior tile edges.

    Subdivide using unpadded cell ranges, but preserve an overlap on each split.
    Every emitted fragment is an intersection with the source, so the join does
    not expand the shoreline, fill islands, or extend beyond an input clip.
    """
    if polygon.is_empty:
        return
    west, south, east, north = polygon.bounds
    cell = SURFACE_GRID_M
    if max(east - west, north - south) <= cell:
        yield polygon
        return
    pending = [(polygon, math.floor(west / cell), math.floor(south / cell),
                math.ceil(east / cell) - 1, math.ceil(north / cell) - 1)]
    pad = WATER_GRID_OVERLAP_M
    while pending:
        geom, x0, y0, x1, y1 = pending.pop()
        if x0 == x1 and y0 == y1:
            yield geom
            continue
        w, s, e, n = geom.bounds
        if x1 - x0 >= y1 - y0 and x1 > x0:
            cut = (x0 + x1 + 1) // 2
            mid = cut * cell
            splits = (((w, s, mid + pad, n), (x0, y0, cut - 1, y1)),
                      ((mid - pad, s, e, n), (cut, y0, x1, y1)))
        else:
            cut = (y0 + y1 + 1) // 2
            mid = cut * cell
            splits = (((w, s, e, mid + pad), (x0, y0, x1, cut - 1)),
                      ((w, mid - pad, e, n), (x0, cut, x1, y1)))
        for extent, indices in splits:
            left, bottom, right, top = extent
            if right <= left or top <= bottom:
                continue
            fragment = _polygonal(geom.intersection(box(*extent)))
            if not fragment.is_empty:
                pending.append((fragment, *indices))


# Short chords keep the near-ground water above the WGS84 ellipsoid. A
# uniform subdivision depth makes adjacent triangles split each edge alike.
WATER_MAX_EDGE_M = 240.0
WATER_CONTINUOUS_TRIANGLES = 30_000


def _water_subdivision_depth(triangles):
    longest = max((math.dist(a, b) for tri in triangles for a, b in zip(tri, (*tri[1:], tri[0]))),
                  default=0.0)
    return max(0, math.ceil(math.log2(longest / WATER_MAX_EDGE_M))) if longest else 0


def water_mesh_parts(polygon):
    """Keep connected surfaces continuous; spatially split oversized parts."""
    for part in get_parts(polygon):
        if part.is_empty or not isinstance(part, Polygon):
            continue
        west, south, east, north = part.bounds
        if (math.hypot(east - west, north - south) <= WATER_MAX_EDGE_M
                and len(part.exterior.coords) + sum(len(ring.coords) + 2 for ring in part.interiors)
                <= WATER_CONTINUOUS_TRIANGLES):
            yield part
            continue
        coarse = list(_triangles(part))
        if len(coarse) * 4 ** _water_subdivision_depth(coarse) <= WATER_CONTINUOUS_TRIANGLES:
            yield part
        else:
            # Only very large or detailed surfaces need tiled joins. Retain
            # the previous interior overlap without expanding the shoreline.
            yield from water_grid_parts(part)


def _subdivide_water_triangle(a, b, c, depth):
    if not depth:
        yield a, b, c
        return

    def midpoint(p, q):
        return ((p[0] + q[0]) * .5, (p[1] + q[1]) * .5)

    ab, bc, ca = midpoint(a, b), midpoint(b, c), midpoint(c, a)
    for child in ((a, ab, ca), (ab, b, bc), (ca, bc, c), (ab, bc, ca)):
        yield from _subdivide_water_triangle(*child, depth - 1)


def _append_water_surface(vertices, triangles, polygon, height, colors, texture_kind, texture_ranges):
    """Tessellate a water fragment on the ellipsoid without internal T-junctions."""
    start = len(vertices)
    for part in get_parts(polygon):
        coarse = list(_triangles(part))
        depth = _water_subdivision_depth(coarse)
        for triangle in coarse:
            for coords in _subdivide_water_triangle(*triangle, depth):
                base = len(vertices)
                vertices.extend((x, y, height) for x, y in coords)
                triangles.append((base, base + 1, base + 2))
    if len(vertices) > start:
        colors.extend([(1., 1., 1.)] * (len(vertices) - start))
        if texture_kind is not None:
            texture_ranges.append((start, len(vertices), texture_kind))


WATER_OVERVIEW_HEIGHT_M = 0.08


def _overview_water_triangles(polygon):
    """Split long edges in projected space before converting to the ellipsoid.

    Split decisions depend only on the edge endpoints, so adjacent coarse
    triangles insert identical midpoints even with different lengths elsewhere.
    Unlike uniform subdivision, a long narrow river need not quadruple all faces.
    """
    pending = list(_triangles(polygon))
    limit2 = WATER_MAX_EDGE_M ** 2
    while pending:
        a, b, c = pending.pop()
        points = (a, b, c)
        split = [None] * 3
        for i, (p, q) in enumerate(zip(points, (b, c, a))):
            if (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 > limit2:
                split[i] = ((p[0] + q[0]) * .5, (p[1] + q[1]) * .5)
        count = sum(m is not None for m in split)
        if not count:
            yield a, b, c
        elif count == 3:
            ab, bc, ca = split
            pending.extend(((a, ab, ca), (ab, b, bc), (ca, bc, c), (ab, bc, ca)))
        elif count == 1:
            i = next(i for i, m in enumerate(split) if m is not None)
            p, q, r = points[i], points[(i + 1) % 3], points[(i + 2) % 3]
            m = split[i]
            pending.extend(((p, m, r), (m, q, r)))
        else:
            i = next(i for i, m in enumerate(split) if m is None)
            p, q, r = points[i], points[(i + 1) % 3], points[(i + 2) % 3]
            qr, rp = split[(i + 1) % 3], split[(i + 2) % 3]
            pending.extend(((r, rp, qr), (p, q, qr), (p, qr, rp)))


def _append_overview_water_surface(vertices, triangles, polygon):
    for part in get_parts(polygon):
        if not isinstance(part, Polygon) or part.is_empty:
            continue
        for coords in _overview_water_triangles(part):
            base = len(vertices)
            vertices.extend((x, y, WATER_OVERVIEW_HEIGHT_M) for x, y in coords)
            triangles.append((base, base + 1, base + 2))


def water_surface_normals(lon, lat):
    """Use the same geodetic normals on both sides of each opaque overlap."""
    lon, lat = np.radians(lon), np.radians(lat)
    lat_cos = np.cos(lat)
    return np.column_stack((lat_cos * np.cos(lon), lat_cos * np.sin(lon), np.sin(lat))).astype(np.float32)


def _append_polygon(vertices, triangles, polygon, height, colors=None, texture_kind=None, texture_ranges=None):
    color = (1.0, 1.0, 1.0) if texture_kind is not None else COLORS["green"]
    parts = polygon if isinstance(polygon, Polygon) else get_parts(polygon)
    for a, b, c in _triangles(parts):
        base = len(vertices)
        vertices.extend(((a[0], a[1], height), (b[0], b[1], height), (c[0], c[1], height)))
        triangles.append((base, base + 1, base + 2))
        if colors is not None and texture_kind is not None:
            colors.extend([color] * 3)
        if texture_ranges is not None and texture_kind is not None:
            texture_ranges.append((base, base + 3, texture_kind))


def _append_solid(vertices, triangles, polygon, bottom, top, colors, color, *, walls=None):
    """Extrude clipped polygonal components with side faces and vertex colors."""
    polygon = _polygonal(polygon)
    start = len(vertices)
    _append_polygon(vertices, triangles, polygon, top)
    if walls is None:
        walls = (ring for part in get_parts(polygon) for ring in (part.exterior, *part.interiors))
    for ring in walls:
        coords = list(ring.coords)
        for a, b in zip(coords, coords[1:]):
            base = len(vertices)
            vertices.extend([(a[0], a[1], bottom), (b[0], b[1], bottom),
                             (b[0], b[1], top), (a[0], a[1], top)])
            triangles.extend([(base, base + 1, base + 2), (base, base + 2, base + 3)])
    colors.extend([color] * (len(vertices) - start))


def _profile_value(centerline, point, profile):
    distance = centerline.project(Point(point[0], point[1]))
    if isinstance(profile, dict):
        if "samples" in profile:
            samples = profile["samples"]
            if not samples:
                return profile.get("ground", 0.0)
            if distance <= samples[0][0]:
                return samples[0][1]
            for (start, start_height), (end, end_height) in zip(samples, samples[1:]):
                if distance <= end:
                    if end <= start:
                        return max(start_height, end_height)
                    fraction = (distance - start) / (end - start)
                    if not profile.get("linear"):
                        fraction = fraction * fraction * (3.0 - 2.0 * fraction)
                    return start_height + (end_height - start_height) * fraction
            return samples[-1][1]
        elevation = profile["ground"]
        for offsets, node_distances, deck, ramp_length, targets in profile["ramps"]:
            along = min(node_distance + abs(distance - offset)
                        for offset, node_distance in zip(offsets, node_distances))
            fraction = max(0.0, min(1.0, along / ramp_length))
            smooth = fraction * fraction * (3.0 - 2.0 * fraction)
            contribution = deck + (profile["ground"] - deck) * smooth
            for target_deck, target_distance in targets:
                fraction = max(0.0, min(1.0, along / target_distance))
                smooth = fraction * fraction * (3.0 - 2.0 * fraction)
                cap = deck + (target_deck - deck) * smooth
                contribution = min(contribution, cap)
            elevation = max(elevation, contribution)
        return elevation
    start_ramp, end_ramp, ramp_length, ground_height, deck_height = profile[:5]
    approach = len(profile) > 5 and profile[5]
    elevation = ground_height if approach else deck_height
    if start_ramp and distance < ramp_length:
        fraction = distance / ramp_length
        smooth = fraction * fraction * (3.0 - 2.0 * fraction)
        ramp_value = ground_height + (deck_height - ground_height) * smooth
        elevation = (deck_height - (ramp_value - ground_height)) if approach else ramp_value
    from_end = centerline.length - distance
    if end_ramp and from_end < ramp_length:
        fraction = from_end / ramp_length
        smooth = fraction * fraction * (3.0 - 2.0 * fraction)
        ramp_value = ground_height + (deck_height - ground_height) * smooth
        end_elevation = (deck_height - (ramp_value - ground_height)) if approach else ramp_value
        elevation = max(elevation, end_elevation) if approach else min(elevation, end_elevation)
    return elevation


def _profile_cuts(centerline, profile, max_segment):
    length = centerline.length
    intervals = []
    if isinstance(profile, dict):
        if "samples" in profile:
            for (start, start_height), (end, end_height) in zip(
                    profile["samples"], profile["samples"][1:]):
                if abs(end_height - start_height) > 1e-6:
                    intervals.append((max(0.0, start), min(length, end)))
        else:
            for offsets, node_distances, _deck, ramp_length, targets in profile["ramps"]:
                for offset, node_distance in zip(offsets, node_distances):
                    if not math.isfinite(node_distance):
                        continue
                    radius = max(0.0, ramp_length - node_distance)
                    intervals.append((max(0.0, offset - radius), min(length, offset + radius)))
                    for _target_deck, target_distance in targets:
                        radius = max(0.0, target_distance - node_distance)
                        intervals.append((max(0.0, offset - radius), min(length, offset + radius)))
    else:
        start_ramp, end_ramp, ramp_length, _, _ = profile[:5]
        if start_ramp:
            intervals.append((0.0, min(length, ramp_length)))
        if end_ramp:
            intervals.append((max(0.0, length - ramp_length), length))

    if not intervals:
        return np.empty(0, dtype=object), np.empty((0, 4))

    merged_intervals = []
    for start, end in sorted(intervals):
        if merged_intervals and start <= merged_intervals[-1][1]:
            merged_intervals[-1] = (merged_intervals[-1][0], max(end, merged_intervals[-1][1]))
        else:
            merged_intervals.append((start, end))

    distances = sorted({value for start, end in merged_intervals
                        for value in (start, end, *np.arange(start + max_segment, end, max_segment))
                        if 0 < value < length})
    if not distances:
        return np.empty(0, dtype=object), np.empty((0, 4))
    measures = np.asarray(distances)
    points = get_coordinates(line_interpolate_point(centerline, measures)).tolist()
    before = get_coordinates(line_interpolate_point(centerline, np.maximum(0.0, measures - .1))).tolist()
    after = get_coordinates(line_interpolate_point(centerline, np.minimum(length, measures + .1))).tolist()
    cut_coords = []
    for (x, y), (ax, ay), (bx, by) in zip(points, before, after):
        dx, dy = bx - ax, by - ay
        tangent_length = math.hypot(dx, dy) or 1.0
        normal_x, normal_y = -dy / tangent_length, dx / tangent_length
        cut_coords.append(((x - normal_x * 100000, y - normal_y * 100000),
                           (x + normal_x * 100000, y + normal_y * 100000)))
    cuts = linestrings(cut_coords)
    return cuts, bounds(cuts)


def _profile_segments(polygon, centerline, profile, max_segment=2.0, *, cuts_and_bounds=None):
    """Split changing ramps using balanced cuts and prune disjoint pieces."""
    polygon = _polygonal(polygon)
    pieces = [polygon] if isinstance(polygon, Polygon) else list(polygon.geoms)
    cuts, cut_bounds = (_profile_cuts(centerline, profile, max_segment)
                        if cuts_and_bounds is None else cuts_and_bounds)
    if not len(cuts):
        return pieces
    result = []
    iterations = 0
    for part in pieces:
        min_x, min_y, max_x, max_y = part.bounds
        relevant = np.flatnonzero((cut_bounds[:, 2] >= min_x) & (cut_bounds[:, 0] <= max_x)
                                  & (cut_bounds[:, 3] >= min_y) & (cut_bounds[:, 1] <= max_y))
        pending = [(part, relevant)]
        while pending:
            iterations += 1
            if not iterations % 64:
                check_cancelled()
            section, candidates = pending.pop()
            if not len(candidates):
                result.append(section)
                continue
            min_x, min_y, max_x, max_y = section.bounds
            candidate_bounds = cut_bounds[candidates]
            overlaps = ((candidate_bounds[:, 2] >= min_x) & (candidate_bounds[:, 0] <= max_x)
                        & (candidate_bounds[:, 3] >= min_y) & (candidate_bounds[:, 1] <= max_y))
            candidates = candidates[overlaps]
            if not len(candidates):
                result.append(section)
                continue
            candidate_cuts = cuts[candidates]
            candidates = candidates[intersects(candidate_cuts, section)]
            if not len(candidates):
                result.append(section)
                continue
            middle = len(candidates) // 2
            cut_index = candidates[middle]
            remaining = np.delete(candidates, middle)
            # Same polygon-split construction as Shapely: node the boundary
            # with the cut, polygonize it, then keep faces in the source.
            # Avoid wrapping those faces in an intermediate collection.
            faces = get_parts(polygonize(get_parts(section.boundary.union(cuts[cut_index]))))
            prepare(section)
            for fragment in faces[contains(section, point_on_surface(faces))]:
                pending.append((fragment, remaining))
    return result


def _append_profile_solid(vertices, triangles, polygon, centerline, profile, colors, color, thickness=0.45,
                          *, cuts_and_bounds=None, clamp_bottom=True):
    """Triangulate ramp sections and extrude only their exterior boundary."""
    polygon = _polygonal(polygon)
    boundary = polygon.boundary

    @lru_cache(maxsize=None)
    def elevation(x, y):
        return _profile_value(centerline, (x, y), profile)

    start = len(vertices)
    for part in _profile_segments(polygon, centerline, profile, cuts_and_bounds=cuts_and_bounds):
        for coords in _triangles(part):
            base = len(vertices)
            vertices.extend((x, y, elevation(x, y)) for x, y in coords)
            triangles.append((base, base + 1, base + 2))
        for ring in (part.exterior, *part.interiors):
            coords = list(ring.coords)
            edges = list(zip(coords, coords[1:]))
            for (a, b), keep in zip(edges, covers(boundary, linestrings(edges))):
                if not keep:
                    continue
                top_a = elevation(a[0], a[1])
                top_b = elevation(b[0], b[1])
                base = len(vertices)
                vertices.extend([(a[0], a[1], (max(0.0, top_a - thickness) if clamp_bottom else top_a - thickness) if thickness is not None else 0.0),
                                 (b[0], b[1], (max(0.0, top_b - thickness) if clamp_bottom else top_b - thickness) if thickness is not None else 0.0),
                                 (b[0], b[1], top_b), (a[0], a[1], top_a)])
                triangles.extend([(base, base + 1, base + 2), (base, base + 2, base + 3)])
    colors.extend([color] * (len(vertices) - start))



def _osm_road_width(tags):
    lanes = _positive(tags.get("lanes"))
    return _positive(tags.get("width")) or (lanes * 3.2 if lanes else ROAD_WIDTH.get(tags.get("highway"), 3.5))


def _osm_road_continuity(features, road_records, stats, *, tunnels=False):
    """Feed exact OSM node incidence to the shared terminal continuity rules."""
    if not any(feature[0] == "road" and (feature[2] < 0 if tunnels else feature[2] > 1)
               for feature in features):
        return
    # SHP already imports this module for mesh support. Import only after that
    # module has initialized, and avoid a separate distribution dependency.
    from shp_scene_elements import _Part, _elevated_road_joins, _tunnel_road_profiles

    parts, feature_indexes, incidence, endpoints = [], [], defaultdict(list), {}
    for feature_index, (kind, geometry, height, source, _, tags, line, profile) in enumerate(features):
        if not feature_index % 64:
            check_cancelled()
        if kind != "road" or source not in road_records:
            continue
        refs = road_records[source][0]
        index = len(parts)
        part_tags = {**tags, "tunnel": "yes"} if height < 0 else tags
        parts.append(_Part(source, tags["highway"], geometry, height, part_tags, line, profile))
        feature_indexes.append(feature_index)
        for position, ref in enumerate(refs):
            end = 0 if position == 0 else 1 if position == len(refs) - 1 else -1
            incidence[ref].append((index, end))
            if end != -1 and refs[0] != refs[-1] and geometry.covers(Point(line.coords[-1 if end else 0])):
                endpoints[index, end] = ref

    def incident(index, end):
        ref = endpoints.get((index, end))
        if ref is None:
            return ()
        attached = incidence[ref]
        # A continuation through the middle of a way has two arms by itself.
        # Likewise, do not infer a portal/grade at a synthetic clipped end.
        if len(attached) != 2 or any(terminal not in endpoints for terminal in attached):
            return ()
        return tuple(attached)

    def road_width(part):
        return _osm_road_width(part.tags)

    if tunnels:
        _tunnel_road_profiles(parts, stats, incident=incident, road_width=road_width)
    else:
        _elevated_road_joins(parts, stats, incident=incident, road_width=road_width)
    for feature_index, part in zip(feature_indexes, parts):
        feature = features[feature_index]
        if part.profile is feature[7]:
            continue
        tags = feature[5]
        if tunnels:
            tags = {**part.tags, "tunnel": tags["tunnel"], "schematic_depth": True}
        features[feature_index] = (*feature[:5], tags, feature[6], part.profile)


def _append_tunnel_deck(vertices, triangles, geometry, line, profile, style, colors):
    _append_profile_solid(vertices, triangles, geometry, line, profile["ends"], colors,
                          ROAD_COLORS.get(style, COLORS["road"]), thickness=.45, clamp_bottom=False)


def _append_tunnel_portal(vertices, triangles, line, end, top, width, colors, *, clip=None):
    xy = line.coords[-1 if end else 0]
    distance = min(2., line.length)
    probe = line.interpolate(line.length - distance if end else distance)
    dx, dy = probe.x - xy[0], probe.y - xy[1]
    scale = math.hypot(dx, dy)
    if not scale:
        return
    dx, dy = dx / scale, dy / scale
    nx, ny = -dy, dx

    def solid(lo, hi, bottom, ceiling):
        strip = Polygon([(xy[0] + dx * along + nx * across, xy[1] + dy * along + ny * across)
                         for along, across in ((-.4, lo), (.4, lo), (.4, hi), (-.4, hi))])
        if clip is not None:
            strip = strip.intersection(clip)
        _append_solid(vertices, triangles, strip, bottom, ceiling, colors, (.42, .44, .46))

    half = width / 2
    solid(-half - .45, -half, top, top + 4.5)
    solid(half, half + .45, top, top + 4.5)
    solid(-half - .45, half + .45, top + 4.5, top + 4.95)


def _add_path_approaches(features, road_records, path_ends, path_bridge_ends,
                         path_bridge_refs, bridge_nodes, ramps):
    """Infer a short approach only on an unambiguous path continuing a footbridge."""
    node_ways = Counter(ref for refs, _, _ in road_records.values() for ref in set(refs))

    def inward(index, end):
        line = features[index][6]
        distance = min(5.0, line.length)
        endpoint, sample = ((0, distance) if end == 0 else (line.length, line.length - distance))
        a, b = line.interpolate(endpoint), line.interpolate(sample)
        return (b.x - a.x, b.y - a.y)

    for ref, bridge_ends in path_bridge_ends.items():
        # A node shared by multiple decks or by a motor road is not a known landing.
        if len(bridge_ends) != 1 or node_ways[ref] != 2 or len(path_ends[ref]) != 1:
            continue
        bridge_index, bridge_end = bridge_ends[0]
        index, end, other_ref = path_ends[ref][0]
        tags = features[index][5]
        if tags.get("footway") in {"crossing", "sidewalk"} or tags.get("cycleway") == "crossing":
            continue
        a, b = inward(bridge_index, bridge_end), inward(index, end)
        # From the junction the deck and its approach should point in opposite
        # directions, allowing bends but not perpendicular trails along the bank.
        if (tags.get("highway") != "steps"
                and a[0] * b[0] + a[1] * b[1] >= -0.25 * math.hypot(*a) * math.hypot(*b)):
            continue
        refs, offsets, _ = road_records[features[index][3]]
        origin = offsets[0 if end == 0 else -1]
        ordered = zip(refs[1:], offsets[1:]) if end == 0 else zip(refs[-2::-1], offsets[-2::-1])
        limit = abs(offsets[-1] - offsets[0])
        for node, offset in ordered:
            if node_ways[node] > 1:
                limit = abs(offset - origin)
                break
        if limit <= 0:
            continue
        deck = bridge_nodes[ref]
        length = min(limit, max(6.0, (deck - ROAD_GROUND_TOP) * 6.0))
        targets = ()
        if other_ref in path_bridge_refs and abs(offsets[-1] - offsets[0]) <= length:
            targets = ((bridge_nodes[other_ref], limit),)
        ramps[index].append(((origin,), (0.0,), deck, length, targets))


def _road_junction_masks(features, road_records):
    """Clear markings at shared-node junctions on the same road level."""
    nodes = defaultdict(list)
    for index, feature in enumerate(features):
        if not index % 64:
            check_cancelled()
        kind, geometry, height, source, _, tags, centerline, profile = feature
        if kind != "road" or source not in road_records:
            continue
        refs, offsets, _ = road_records[source]
        lanes = _positive(tags.get("lanes"))
        width = _positive(tags.get("width")) or (
            lanes * 3.2 if lanes else ROAD_WIDTH.get(tags.get("highway"), 3.5))
        for position, (ref, offset) in enumerate(zip(refs, offsets)):
            point = centerline.interpolate(offset)
            deck = (_profile_value(profile["line"], (point.x, point.y), profile["ends"])
                    if profile else height + (0.28 if height > 1 else 0.12))
            neighbors = set(refs[max(0, position - 1):position])
            neighbors.update(refs[position + 1:position + 2])
            nodes[(ref, tags.get("layer", "0"), round(deck * 2))].append(
                (index, neighbors, point, width))
    masks = defaultdict(list)
    for entries in nodes.values():
        neighbors = set().union(*(entry[1] for entry in entries))
        if len(neighbors) < 3:
            continue
        radius = max(entry[3] for entry in entries) / math.sqrt(2) + 0.5
        junction = entries[0][2].buffer(radius)
        for index, _, _, _ in entries:
            masks[index].append(junction)
    return {index: unary_union(parts) for index, parts in masks.items()}


def _append_bridge_supports(vertices, triangles, centerline, footprint, height, colors,
                            profile, pedestrian):
    # Short footbridges span between their banks; model supports for longer decks.
    if pedestrian:
        count = max(0, math.ceil(centerline.length / 30.0) - 1)
        distances = (centerline.length * (index + 1) / (count + 1) for index in range(count))
    else:
        distances = np.arange(14.0, centerline.length, 30.0)
    for distance in distances:
        point = centerline.interpolate(distance)
        pier = point.buffer(0.38 if pedestrian else 0.65, quad_segs=5).intersection(footprint)
        if not pier.is_empty:
            deck_top = (_profile_value(profile["line"], point.coords[0], profile["ends"])
                        if profile else height + 0.28)
            if deck_top > 0.6:
                _append_solid(vertices, triangles, pier, 0.0, deck_top - 0.44,
                              colors, (0.57, 0.58, 0.56))


def _lane_dashes(line, footprint):
    """Construct the legacy 3 m dashes at 12 m spacing without rescanning the line."""
    length = line.length
    starts = np.arange(3.0, length, 12.0)
    if not len(starts):
        return ()
    stops = np.minimum(starts + 3.0, length)
    start_xy = get_coordinates(line_interpolate_point(line, starts)).tolist()
    stop_xy = get_coordinates(line_interpolate_point(line, stops)).tolist()
    coords = list(line.coords)
    offsets = [0.0]
    for a, b in zip(coords, coords[1:]):
        # Match Shapely substring's accumulated distance and its strict tests
        # for intermediate vertices, including repeated or exact-cut vertices.
        offsets.append(offsets[-1] + ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5)
    last_interior = len(coords) - 1  # substring never visits the final coordinate in its pairwise scan
    dashes = [LineString([a, *coords[bisect_right(offsets, start, hi=last_interior):
                                     bisect_left(offsets, end, hi=last_interior)], b])
              for start, end, a, b in zip(starts, stops, start_xy, stop_xy)]
    # Geometry.buffer defaults to sixteen segments; the array API defaults to eight.
    return intersection(buffer(dashes, 0.075, cap_style="flat", quad_segs=16), footprint)


def _append_road(vertices, triangles, centerline, footprint, height, tags, colors,
                 profile=None, marking_mask=None, *, deck_walls=None):
    """Build a clipped road deck with metric lane markings and bridge supports."""
    vertex_start = len(vertices)
    if deck_walls is None:
        centerline = centerline.intersection(footprint.buffer(1.0))
        if centerline.geom_type != "LineString":
            tops = [_append_road(vertices, triangles, part,
                                 footprint.intersection(part.buffer(ROAD_WIDTH.get(tags.get("highway"), 3.5))),
                                 height, tags, colors, profile, marking_mask)
                    for part in getattr(centerline, "geoms", ()) if part.geom_type == "LineString"]
            return max(tops, default=height)
    # A partitioned SHP deck may have a junction-shaped gap with road on either
    # side. Keep its original axis for paint, and draw the deck only once.

    road_type = tags.get("highway", "road")
    surface = ROAD_COLORS.get(road_type, COLORS["road"])
    deck_top = height + (0.28 if height > 1 else 0.12)
    is_bridge = tags.get("bridge") not in (None, "no", "false", "0") or tags.get("location") in {"overground", "elevated"}
    if profile:
        # The paint and pavement use identical cuts, including on curved ramps.
        cuts_and_bounds = _profile_cuts(profile["line"], profile["ends"], 2.0)
        _append_profile_solid(vertices, triangles, footprint, profile["line"], profile["ends"],
                              colors, surface, thickness=None if profile.get("path_approach") else 0.45,
                              cuts_and_bounds=cuts_and_bounds)
    elif is_bridge:
        _append_solid(vertices, triangles, footprint, max(0.0, deck_top - 0.45), deck_top,
                      colors, surface)
    else:
        _append_solid(vertices, triangles, footprint, 0.0, deck_top, colors, surface, walls=deck_walls)

    if profile and len(vertices) > vertex_start:
        deck_top = max(vertex[2] for vertex in vertices[vertex_start:])
    if height > 1:
        _append_bridge_supports(vertices, triangles, centerline, footprint, height, colors,
                                profile, road_type in PATH_HIGHWAYS)
    if road_type in PATH_HIGHWAYS:
        return deck_top

    tagged_lanes = _positive(tags.get("lanes"))
    lane_count = tagged_lanes or (2 if road_type in {
        "motorway", "trunk", "primary", "secondary", "tertiary", "residential", "unclassified"
    } else 1)
    width = _positive(tags.get("width")) or (
        tagged_lanes * 3.2 if tagged_lanes else ROAD_WIDTH.get(road_type, 3.5))
    marking_color = (0.91, 0.90, 0.78)
    line_width = 0.12
    markings = []
    oneway = tags.get("oneway")
    single_direction = oneway in {"yes", "1", "true", "-1"} or (
        oneway not in {"no", "0", "false"}
        and (road_type == "motorway" or tags.get("junction") == "roundabout"))
    if lane_count >= 2 and width >= 5:
        if not single_direction:
            if road_type in {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link"}:
                for offset in (-0.09, 0.09):
                    markings.append(centerline.offset_curve(offset).buffer(0.055, cap_style="flat"))
            else:
                markings.append(centerline.buffer(line_width, cap_style="flat"))

        if single_direction or lane_count > 2:
            for lane_index in range(1, int(lane_count)):
                offset = -width / 2 + width * lane_index / lane_count
                if not single_direction and abs(offset) < line_width:
                    continue
                lane_line = centerline.offset_curve(offset).intersection(footprint)
                for part in get_parts(lane_line):
                    if not isinstance(part, LineString) or part.is_empty:
                        continue
                    markings.extend(_lane_dashes(part, footprint))

    edge_offset = max(0.15, width / 2 - 0.22)
    for offset in (-edge_offset, edge_offset):
        edge = centerline.offset_curve(offset).buffer(0.07, cap_style="flat").intersection(footprint)
        if not edge.is_empty:
            markings.append(edge)
    if markings:
        marking_geometry = unary_union(markings).intersection(footprint)
        if marking_mask is not None:
            marking_geometry = marking_geometry.difference(marking_mask)
        marking_geometry = _polygonal(marking_geometry)
        start = len(vertices)
        if profile:
            @lru_cache(maxsize=None)
            def marking_elevation(x, y):
                return _profile_value(profile["line"], (x, y), profile["ends"]) + 0.012

            parts = _profile_segments(marking_geometry, profile["line"], profile["ends"],
                                      cuts_and_bounds=cuts_and_bounds)
            if parts:
                for coords in _triangles(parts):
                    base = len(vertices)
                    vertices.extend((x, y, marking_elevation(x, y))
                                    for x, y in coords)
                    triangles.append((base, base + 1, base + 2))
        else:
            _append_polygon(vertices, triangles, marking_geometry, deck_top + 0.012)
        colors.extend([marking_color] * (len(vertices) - start))

    return deck_top


def _append_rail(vertices, triangles, centerline, footprint, height, tags, colors):
    centerline = centerline.intersection(footprint)
    lines = [part for part in get_parts(centerline)
             if part.geom_type == "LineString" and not part.is_empty]
    if not lines:
        return height
    return max(_append_rail_line(vertices, triangles, part,
                                 footprint.intersection(part.buffer(2.0)),
                                 height, tags, colors)
               for part in lines)


def _append_rail_line(vertices, triangles, centerline, footprint, height, tags, colors):
    if tags.get("railway") == "subway":
        # Keep the schematic visible above the map surface and below road decks.
        line_top = 0.09
        ribbon = centerline.buffer(0.45, cap_style="flat", join_style="round").intersection(footprint)
        glow = centerline.buffer(0.8, cap_style="flat", join_style="round").intersection(footprint).difference(ribbon)
        start = len(vertices)
        _append_polygon(vertices, triangles, glow, line_top - 0.02)
        colors.extend([SUBWAY_GLOW] * (len(vertices) - start))
        _append_solid(vertices, triangles, ribbon, line_top - 0.08, line_top, colors, SUBWAY_LINE)
        return line_top
    bed_top = height + 0.25
    _append_solid(vertices, triangles, footprint, height, bed_top, colors, (0.43, 0.42, 0.39))
    gauge = (_positive(tags.get("gauge")) or 1435) / 1000
    gauge = min(2.5, max(0.5, gauge))
    rail_color = (0.73, 0.77, 0.80)
    for offset in (-gauge / 2, gauge / 2):
        rail = centerline.offset_curve(offset).buffer(0.09, cap_style="flat").intersection(footprint)
        _append_solid(vertices, triangles, rail, bed_top + 0.14, bed_top + 0.31, colors, rail_color)
    for distance in np.arange(0.5, centerline.length, 1.2):
        point = centerline.interpolate(distance)
        before = centerline.interpolate(max(0, distance - 0.1))
        after = centerline.interpolate(min(centerline.length, distance + 0.1))
        angle = math.atan2(after.y - before.y, after.x - before.x)
        dx, dy = -math.sin(angle) * 1.22, math.cos(angle) * 1.22
        sleeper = LineString([(point.x - dx, point.y - dy),
                              (point.x + dx, point.y + dy)]).buffer(0.12, cap_style="flat")
        _append_solid(vertices, triangles, sleeper.intersection(footprint), bed_top, bed_top + 0.14,
                      colors, (0.29, 0.21, 0.15))
    if height > 1:
        _append_solid(vertices, triangles, footprint, height - 0.65, height, colors, (0.56, 0.58, 0.59))
        for distance in np.arange(12, centerline.length, 28):
            point = centerline.interpolate(distance)
            pier = point.buffer(0.6, quad_segs=4).intersection(footprint)
            _append_solid(vertices, triangles, pier, 0.15, height - 0.65, colors, (0.62, 0.63, 0.61))
    return bed_top + 0.31


def _append_subway_station(vertices, triangles, geometry, colors, surface_roads=(), surface_buildings=()):
    """Draw an underground station body and its subdued surface footprint projection."""
    if isinstance(geometry, Point):
        return -0.45

    road_cover = unary_union(surface_roads) if surface_roads else None
    building_cover = unary_union(surface_buildings) if surface_buildings else None
    footprint = geometry
    if road_cover is not None:
        footprint = footprint.difference(road_cover)
    if building_cover is not None:
        footprint = footprint.difference(building_cover)
    footprint = _polygonal(footprint)
    if footprint.is_empty:
        return -0.45

    _append_solid(vertices, triangles, footprint, -1.20, -0.45, colors, SUBWAY_BODY)
    # A thin translucent face marks the underground facility without using a
    # station icon or covering road/building surfaces.
    surface_top = 0.18
    _append_polygon(vertices, triangles, footprint, surface_top)
    colors.extend([SUBWAY_BODY] * (len(vertices) - len(colors)))
    for elevation, width, color in ((-0.44, 0.12, SUBWAY_OUTLINE),
                                     (-0.88, 0.05, SUBWAY_LEVEL),
                                     (-0.66, 0.05, SUBWAY_LEVEL),
                                     (surface_top + 0.015, 0.10, SUBWAY_OUTLINE)):
        border = footprint.boundary.buffer(width).intersection(footprint)
        start = len(vertices)
        _append_polygon(vertices, triangles, border, elevation)
        colors.extend([color] * (len(vertices) - start))
    return surface_top + 0.015


def _append_sport(vertices, triangles, geometry, height, colors):
    _append_polygon(vertices, triangles, geometry, height)
    colors.extend([COLORS["sport"]] * (len(vertices) - len(colors)))
    inset = geometry.buffer(-0.6)
    if inset.is_empty:
        return
    markings = inset.boundary.buffer(0.08).intersection(geometry)
    rectangle = geometry.minimum_rotated_rectangle
    corners = list(rectangle.exterior.coords)
    a = ((corners[0][0] + corners[1][0]) / 2, (corners[0][1] + corners[1][1]) / 2)
    b = ((corners[2][0] + corners[3][0]) / 2, (corners[2][1] + corners[3][1]) / 2)
    markings = markings.union(LineString([a, b]).buffer(0.08).intersection(inset))
    start = len(vertices)
    _append_polygon(vertices, triangles, markings, height + 0.015)
    colors.extend([(0.96, 0.96, 0.88)] * (len(vertices) - start))


def _append_cylinder(vertices, triangles, x, y, radius, height, segments=8):
    base_z = 0.15
    base = len(vertices)
    vertices.extend([(x, y, base_z), (x, y, base_z + height)])
    for index in range(segments):
        angle = 2 * math.pi * index / segments
        vertices.append((x + radius * math.cos(angle), y + radius * math.sin(angle), base_z))
        vertices.append((x + radius * math.cos(angle), y + radius * math.sin(angle), base_z + height))
    for index in range(segments):
        lower_a = base + 2 + 2 * index
        upper_a = lower_a + 1
        lower_b = base + 2 + 2 * ((index + 1) % segments)
        upper_b = lower_b + 1
        triangles.extend([(base, lower_b, lower_a), (base + 1, upper_a, upper_b),
                          (lower_a, lower_b, upper_b), (lower_a, upper_b, upper_a)])


def _append_box(vertices, triangles, x, y, z, length, width, height, angle=0.0):
    cosine, sine = math.cos(angle), math.sin(angle)
    corners = []
    for local_x, local_y in ((-length / 2, -width / 2), (length / 2, -width / 2),
                             (length / 2, width / 2), (-length / 2, width / 2)):
        corners.append((x + local_x * cosine - local_y * sine,
                        y + local_x * sine + local_y * cosine))
    base = len(vertices)
    vertices.extend((px, py, z) for px, py in corners)
    vertices.extend((px, py, z + height) for px, py in corners)
    triangles.extend((base + a, base + b, base + c) for a, b, c in
                     ((0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                      (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
                      (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)))


def _append_city_model(vertices, triangles, colors, kind, x, y):
    steel, wood, accent = (.35, .38, .40), (.55, .34, .18), (.82, .46, .19)
    top = 0.

    def part(dx, dy, z, length, width, height, color):
        nonlocal top
        start = len(vertices)
        _append_box(vertices, triangles, x + dx, y + dy, z, length, width, height)
        colors.extend([color] * (len(vertices) - start))
        top = max(top, z + height)

    if kind == "traffic_signals":
        part(0, 0, .08, .095, .095, 3.22, steel)
        part(0, 0, 2.55, .28, .22, .76, (.10, .11, .12))
        for index, color in enumerate(((.72, .12, .09), (.67, .47, .11), (.15, .54, .23))):
            part(0, -.115, 3.09 - index * .22, .17, .025, .14, color)
    elif kind == "bench":
        part(0, 0, .48, 1.8, .48, .08, wood)
        part(0, .20, .61, 1.8, .08, .32, wood)
        for dx in (-.65, .65):
            part(dx, 0, .10, .09, .44, .38, steel)
            part(dx, .20, .52, .09, .08, .35, steel)
    elif kind == "waste_basket":
        part(0, 0, .10, .43, .43, .68, (.23, .34, .28))
        part(0, 0, .78, .49, .49, .07, steel)
    elif kind == "bicycle_parking":
        for dx in (-.8, 0, .8):
            for dy in (-.30, .30):
                part(dx, dy, .10, .07, .07, .75, steel)
            part(dx, 0, .85, .07, .67, .07, steel)
    elif kind == "playground":
        for dx in (-1.4, 1.4):
            for dy in (-.6, .6):
                part(dx, dy, .10, .09, .09, 2.16, steel)
        part(0, 0, 2.22, 2.9, .10, .12, accent)
        for dx in (-.67, .67):
            for side in (-.19, .19):
                part(dx + side, 0, .57, .025, .025, 1.65, steel)
            part(dx, 0, .53, .44, .27, .07, wood)
    return top


def _marked_crossing(tags):
    marking = tags.get("crossing:markings")
    if marking in {"no", "none"} or tags.get("crossing") == "unmarked":
        return False
    return bool(marking or tags.get("crossing") in {"marked", "zebra"})


def _crossing_stripes(line, footprint):
    """Lay short, evenly spaced bars along a mapped across-road axis."""
    if line.length < .8:
        return Polygon()
    count = max(2, min(28, math.ceil(line.length / .65)))
    bars = []
    for i in range(count):
        d = line.length * (i + .5) / count
        a = line.interpolate(d - .16)
        b = line.interpolate(d + .16)
        bars.append(LineString([a, b]).buffer(1.15, cap_style="flat"))
    return _polygonal(unary_union(bars).intersection(footprint))


def _append_city_area(vertices, triangles, colors, kind, geometry):
    # Keep large area models bounded. Use only the clipped mapped footprint.
    surface = {"marina": .065, "playground": .105}.get(kind, .075)
    start = len(vertices)
    _append_polygon(vertices, triangles, geometry, surface)
    colors.extend([COLORS[kind]] * (len(vertices) - start))
    top = surface
    point = geometry.representative_point()
    if kind in CITY_POINTS and geometry.covers(point.buffer(CITY_POINTS[kind])):
        top = max(top, _append_city_model(vertices, triangles, colors, kind, point.x, point.y))
    if kind == "golf_course":
        # A stylized green and a bunker. Their positions are not surveyed.
        for offset, radius, color in ((0, 9, (.39, .57, .23)), (14, 4, (.72, .63, .43))):
            patch = Point(point.x + offset, point.y).buffer(radius, quad_segs=8).intersection(geometry)
            start = len(vertices)
            _append_polygon(vertices, triangles, patch, surface + .015)
            colors.extend([color] * (len(vertices) - start))
        top += .015
    return top


def _append_facility(vertices, triangles, x, y, facility_type, colors=None, sport_type=None):
    """Append recognizable street furniture, optionally coloring each solid part."""
    steel = (0.13, 0.19, 0.25)
    white = (0.96, 0.97, 0.90)
    blue = (0.02, 0.35, 0.92)
    red = (0.92, 0.12, 0.07)
    glass = (0.30, 0.72, 0.80)
    yellow = (1.0, 0.78, 0.12)

    def box(dx, dy, z, length, width, height, color):
        start = len(vertices)
        _append_box(vertices, triangles, x + dx, y + dy, z, length, width, height)
        if colors is not None:
            colors.extend([color] * (len(vertices) - start))

    def cylinder(dx, dy, radius, height, color):
        start = len(vertices)
        _append_cylinder(vertices, triangles, x + dx, y + dy, radius, height, 10)
        if colors is not None:
            colors.extend([color] * (len(vertices) - start))

    def bus_sign(dx, z, length, height):
        # Raised symbols on both faces stay legible without external textures.
        box(dx, 0, z, length, 0.18, height, blue)
        box(dx, 0, z + height * 0.25, length * 0.70, 0.20, height * 0.56, white)
        box(dx, 0, z + height * 0.52, length * 0.52, 0.22, height * 0.20, steel)
        for wheel_x in (-length * 0.22, length * 0.22):
            box(dx + wheel_x, 0, z + height * 0.17, length * 0.15, 0.22, height * 0.15, steel)

    if facility_type == "street_lamp":
        cylinder(0, 0, 0.22, 0.35, steel)
        cylinder(0, 0, 0.12, 5.85, steel)
        box(0.31, 0, 5.72, 0.68, 0.18, 0.18, steel)
        box(0.57, 0, 5.58, 0.58, 0.40, 0.16, steel)
        box(0.57, 0, 5.53, 0.51, 0.34, 0.06, yellow)
        return 6.0
    if facility_type == "bus_stop":
        cylinder(0, 0, 0.18, 0.22, steel)
        box(0, 0, 0.15, 0.16, 0.16, 3.10, steel)
        bus_sign(0, 2.30, 1.08, 1.05)
        box(0, 0, 1.15, 0.62, 0.16, 0.82, white)
        for z in (1.38, 1.58, 1.78):
            box(0, 0, z, 0.43, 0.18, 0.06, blue)
        return 3.35
    if facility_type == "bus_station":
        # A blue terminal canopy and elevated bus emblem distinguish the station.
        box(0, 0, 2.85, 3.60, 2.20, 0.32, blue)
        box(0, 0, 2.72, 3.35, 1.98, 0.13, white)
        for dx in (-1.42, 1.42):
            for dy in (-0.82, 0.82):
                box(dx, dy, 0.15, 0.20, 0.20, 2.70, steel)
        box(0, 0, 3.17, 0.14, 0.14, 0.33, steel)
        bus_sign(0, 3.32, 1.50, 0.90)
        box(0, -0.70, 0.60, 2.50, 0.48, 0.18, yellow)
        for dx in (-0.95, 0.95):
            box(dx, -0.70, 0.15, 0.16, 0.36, 0.45, steel)
        return 4.22
    if facility_type == "sport":
        # Compact equipment marks point-mapped pitches without inventing boundaries.
        if sport_type in {"soccer", "football", "tennis", "badminton", "volleyball"}:
            top = 2.2 if sport_type in {"soccer", "football", "volleyball"} else 1.15
            for dx in (-2.0, 2.0):
                box(dx, 0, 0.15, 0.14, 0.14, top, white)
            box(0, 0, top, 4.14, 0.14, 0.14, white)
            for dx in np.arange(-1.6, 1.8, 0.4):
                box(float(dx), 0, 0.3, 0.025, 0.06, top - 0.3, white)
            return top + 0.14
        box(0, 0, 0.15, 0.18, 0.18, 3.50, steel)
        box(0, 0, 2.70, 1.80, 0.16, 1.05, white)
        box(0, 0.12, 3.00, 0.60, 0.06, 0.40, red)
        box(0, 0.50, 2.96, 0.60, 0.70, 0.07, red)
        return 3.75
    if facility_type in {"station", "platform", "subway_entrance", "parking"}:
        box(0, 0, 0.15, 0.18, 0.18, 3.10, steel)
        sign_color = (0.95, 0.48, 0.08) if facility_type == "subway_entrance" else blue
        box(0, 0, 2.45, 1.35, 0.24, 0.85, sign_color)
        # Raised white bars form a transport emblem or parking P.
        box(-0.35, 0, 2.56, 0.16, 0.28, 0.60, white)
        box(0, 0, 3.00, 0.68, 0.28, 0.16, white)
        box(0.25, 0, 2.78, 0.16, 0.28, 0.34, white)
        box(0, 0, 2.73, 0.60, 0.28, 0.13, white)
        if facility_type == "subway_entrance":
            box(0, 1.1, 0.15, 3.8, 2.0, 0.18, steel)
            box(0, 1.1, 2.40, 3.8, 2.0, 0.18, sign_color)
            for dx in (-1.65, 1.65):
                box(dx, 1.85, 0.15, 0.15, 0.15, 2.25, steel)
            for step in range(5):
                box(0, 0.45 + step * 0.32, 0.33, 2.8, 0.12, 0.04, white)
        return 3.30
    # Open-front red shelter, cyan rear/side screens and a visible yellow bench.
    box(0, 0, 2.78, 4.0, 2.4, 0.30, red)
    box(0, 0, 2.68, 3.80, 2.20, 0.10, white)
    for dx in (-1.7, 1.7):
        for dy in (-0.95, 0.95):
            box(dx, dy, 0.15, 0.18, 0.18, 2.63, steel)
    box(0, -0.95, 0.45, 3.22, 0.09, 2.04, glass)
    box(-1.7, 0, 0.45, 0.09, 1.72, 2.04, glass)
    box(0, -0.60, 0.64, 2.90, 0.52, 0.18, yellow)
    box(0, -0.82, 0.82, 2.90, 0.12, 0.55, yellow)
    for dx in (-1.05, 1.05):
        box(dx, -0.60, 0.15, 0.18, 0.42, 0.49, steel)
    return 3.08


def _append_tree_crown(vertices, triangles, x, y, rx, ry, profile, color, colors, rng,
                       segments=12):
    """Append a closed crown from ascending (height, relative radius) rings."""
    start = len(vertices)
    vertices.append((x, y, profile[0][0]))
    cluster_phase = rng.uniform(0, 2 * math.pi)
    for z, radius in profile[1:-1]:
        for index in range(segments):
            angle = 2 * math.pi * index / segments
            # Correlated lobes follow the crown vertically, forming small leaf clusters.
            cluster = (0.9 + 0.075 * math.cos(3 * angle + cluster_phase)
                       + 0.025 * math.cos(5 * angle - cluster_phase))
            jitter = rng.uniform(0.94, 1.0) * cluster
            vertices.append((x + rx * radius * jitter * math.cos(angle),
                             y + ry * radius * jitter * math.sin(angle), z))
    top = len(vertices)
    vertices.append((x, y, profile[-1][0]))
    rings = len(profile) - 2
    for index in range(segments):
        following = (index + 1) % segments
        triangles.append((start, start + 1 + following, start + 1 + index))
        for ring in range(rings - 1):
            lower = start + 1 + ring * segments
            upper = lower + segments
            triangles.extend([(lower + index, lower + following, upper + following),
                              (lower + index, upper + following, upper + index)])
        last = start + 1 + (rings - 1) * segments
        triangles.append((last + index, last + following, top))
    if colors is not None:
        colors.extend([color] * (len(vertices) - start))


def _append_plant_sprite(vertices, triangles, x, y, colors, texture_ranges,
                         uv_overrides, seed=0, plant_type="tree",
                         season="summer", color_mode="season"):
    """Append a tree billboard or a compact closed volume for understory plants."""
    if plant_type not in {"tree", "shrub", "flowers", "rock"}:
        raise ValueError("Unknown plant type: " + str(plant_type))
    season = resolve_tree_season(season)
    color_mode = resolve_tree_color(color_mode)
    rng = np.random.default_rng(seed)
    scale = rng.uniform(.9, 1.1)
    palette_season = season
    if season == "random":
        mixed_seed = zlib.crc32(("season:" + str(seed)).encode("utf-8"))
        palette_season = ("spring", "summer", "autumn")[mixed_seed % 3]
    if color_mode != "season":
        palette_season = {"green": "summer", "yellow_green": "spring", "yellow": "autumn"}[color_mode]

    # Trees retain the inexpensive billboard representation used at city scale.
    if plant_type == "tree":
        width, height = 4.6 * scale, 7.2 * scale
        color = TREE_PALETTES["round"][palette_season][seed % len(TREE_PALETTES["round"][palette_season])]
        rotation = rng.uniform(0, math.pi)
        uv = ((0., 1.), (1., 1.), (1., 0.), (0., 0.))
        for card in range(3):
            angle = rotation + card * math.pi / 3
            dx, dy = math.cos(angle) * width / 2, math.sin(angle) * width / 2
            start = len(vertices)
            vertices.extend(((x - dx, y - dy, .16), (x + dx, y + dy, .16),
                             (x + dx, y + dy, height + .16),
                             (x - dx, y - dy, height + .16)))
            triangles.extend(((start, start + 1, start + 2), (start, start + 2, start + 3)))
            colors.extend([color] * 4)
            uv_overrides.append((start, uv))
            texture_ranges.append((start, start + 4, "plant_tree"))
        return height + .16

    # Closed low-poly crowns give shrubs, flowers, and rocks real top area and volume.
    # Opaque foliage and rock surfaces avoid the holes caused by side-view alpha cards.
    base = .16

    def crown(cx, cy, crown_rx, crown_ry, profiles, color, texture_kind, segments):
        start = len(vertices)
        _append_tree_crown(vertices, triangles, cx, cy, crown_rx, crown_ry,
                           profiles, color, colors, rng, segments=segments)
        texture_ranges.append((start, len(vertices), texture_kind))

    if plant_type == "shrub":
        height = 1.8 * scale
        profiles = ((base, 0.28), (base + height * .16, .78),
                    (base + height * .52, 1.0), (base + height * .84, .72),
                    (base + height, 0.08))
        # A middle-bright natural green remains legible against the foliage texture.
        crown(x, y, 1.15 * scale, .90 * scale, profiles,
              (0.28, 0.58, 0.22), "foliage", 8)
    elif plant_type == "flowers":
        height = .56 * scale
        base_profiles = ((base, .12), (base + height * .30, .72),
                         (base + height * .78, 1.0), (base + height, .12))
        crown(x, y, .48 * scale, .42 * scale, base_profiles,
              (0.28, 0.58, 0.22), "foliage", 6)
        # Three small closed flower heads keep the flower cluster inexpensive.
        head_profiles = ((base + height * .72, .14),
                         (base + height * .88, .78), (base + height + .12, .12))
        for dx, dy, color in (
                (-.22, -.08, (.98, .92, .68)),
                (.22, -.02, (.96, .96, .86)),
                (.02, .18, (.98, .88, .62))):
            crown(x + dx * scale, y + dy * scale, .16 * scale, .14 * scale,
                  head_profiles, color, "foliage", 4)
        height += .12
    else:
        height = .72 * scale
        profiles = ((base, .22), (base + height * .18, .82),
                    (base + height * .55, 1.0), (base + height * .86, .68),
                    (base + height, .18))
        crown(x, y, .72 * scale, .52 * scale, profiles,
              (1., 1., 1.), "rock_surface", 8)
    return base + height


def _append_tree(vertices, triangles, x, y, colors=None, seed=0, tree_type="round",
                 season="summer", color_mode="season", texture_ranges=None):
    """Build a stylized tree and return its actual height."""
    if tree_type not in TREE_STYLES:
        raise ValueError("未知树型：" + str(tree_type))
    season = resolve_tree_season(season)
    color_mode = resolve_tree_color(color_mode)
    rng = np.random.default_rng(seed)
    start = len(vertices)
    height_scale = rng.uniform(0.92, 1.08)
    width_scale = rng.uniform(0.9, 1.0)
    rotation = rng.uniform(0, 2 * math.pi)
    trunk_height = {"round": 3.4, "spreading": 3.6, "oval": 3.2,
                    "ginkgo": 3.6, "willow": 4.2, "pine": 2.6}[tree_type]
    _append_cylinder(vertices, triangles, 0, 0, 0.18, trunk_height, 8)
    if colors is not None:
        colors.extend([(0.36, 0.25, 0.15)] * (len(vertices) - start))

    mixed_seed = zlib.crc32(("season:" + str(seed)).encode("utf-8"))
    palette_season = season if season != "random" else ("spring", "summer", "autumn")[mixed_seed % 3]
    if color_mode == "season":
        palette = TREE_PALETTES[tree_type][palette_season]
    else:
        color_index = {"green": 1, "yellow_green": 0, "yellow": 2}[color_mode]
        if tree_type == "pine":
            color_index = 1
        palette = TREE_PALETTES[tree_type][("spring", "summer", "autumn")[color_index]]
    palette_index = 0

    def crown(dx, dy, rx, ry, bottom, top, profile=None, segments=12):
        nonlocal palette_index
        color = palette[palette_index % len(palette)]
        palette_index += 1
        profile = profile or ((0, 0), (.12, .55), (.32, .9), (.55, 1),
                              (.78, .84), (.94, .43), (1, 0))
        rings = [(bottom + (top - bottom) * level, radius) for level, radius in profile]
        crown_start = len(vertices)
        _append_tree_crown(vertices, triangles, dx, dy, rx, ry, rings,
                           color, colors, rng, segments=segments)
        if texture_ranges is not None:
            texture_ranges.append((crown_start, len(vertices),
                                   "foliage_willow" if tree_type == "willow" else "foliage"))


    if tree_type == "round":
        crown(0, 0, 1.65, 1.5, 2.3, 6.3)
        crown(-.8, .25, .95, 1.0, 2.7, 5.3)
        crown(.7, -.3, 1.0, 1.0, 2.6, 5.5)
    elif tree_type == "spreading":
        crown(0, 0, 1.9, 1.65, 3.0, 5.2)
        crown(-.85, .1, 1.0, 1.1, 2.9, 4.8)
        crown(.8, -.25, 1.05, 1.0, 3.0, 4.9)
    elif tree_type == "oval":
        crown(0, 0, 1.0, 1.05, 2.0, 8.0)
    elif tree_type == "ginkgo":
        crown(0, 0, 1.8, 1.2, 2.6, 6.8,
              profile=((0, 0), (.12, .2), (.4, .65), (.7, 1), (.9, .86), (1, 0)))
    elif tree_type == "willow":
        # A low, broad crown keeps the willow readable from above. The old
        # collection of 28 narrow crown strands looked like stiff rods.
        crown(0, 0, 1.85, 1.72, 3.2, 5.7,
              profile=((0, 0), (.12, .45), (.32, .82), (.55, 1),
                       (.78, .9), (.94, .48), (1, 0)))
        for index in range(16):
            angle = 2 * math.pi * index / 16 + rng.uniform(-.08, .08)
            radial = rng.uniform(1.35, 1.85)
            crown(radial * math.cos(angle), radial * math.sin(angle),
                  rng.uniform(.075, .12), rng.uniform(.075, .12),
                  rng.uniform(1.25, 2.1), rng.uniform(4.1, 4.85),
                  profile=((0, 0), (.15, .38), (.45, .7), (.78, 1), (1, 0)), segments=6)
    else:
        for radius, bottom, top in ((1.5, 1.9, 4.3), (1.2, 3.3, 5.6), (.85, 4.7, 7.0)):
            crown(0, 0, radius, radius, bottom, top,
                  profile=((0, 0), (.03, 1), (.4, .65), (.75, .3), (1, 0)))
    cosine, sine = math.cos(rotation), math.sin(rotation)
    for index in range(start, len(vertices)):
        vx, vy, vz = vertices[index]
        vertices[index] = (x + width_scale * (vx * cosine - vy * sine),
                           y + width_scale * (vx * sine + vy * cosine), vz * height_scale)
    return max(vertex[2] for vertex in vertices[start:])


def _scatter_green_trees(features, building_geometries, stats):
    green_features = [feature for feature in features if feature[0] == "green"]
    if not green_features:
        return features
    obstacles = list(building_geometries)
    obstacles.extend(feature[1] for feature in features
                     if feature[0] in {"road", "water", "waterway"})
    existing_trees = [feature[1] for feature in features if feature[0] == "tree"]
    obstacles.extend(tree.buffer(3.0) for tree in existing_trees)
    obstacle_tree = STRtree(obstacles) if obstacles else None
    occupied = set()
    for point in existing_trees:
        occupied.add((round(point.x / 3.0), round(point.y / 3.0)))

    generated = []
    for _, geometry, _, source, _, tags, _, _ in green_features:
        forest = (tags.get("natural") in {"wood", "scrub"}
                  or tags.get("landuse") == "forest")
        park = tags.get("leisure") in {"park", "garden", "golf_course"}
        spacing = 12.0 if forest else 20.0 if park else 27.0
        planting_area = geometry.buffer(-2.2)
        if planting_area.is_empty or planting_area.area < spacing * spacing * 2:
            continue
        min_x, min_y, max_x, max_y = planting_area.bounds
        first_x = math.ceil(min_x / spacing) * spacing
        first_y = math.ceil(min_y / spacing) * spacing
        planted = 0
        for column, x in enumerate(np.arange(first_x, max_x, spacing)):
            for row, y in enumerate(np.arange(first_y, max_y, spacing)):
                # Break the grid pattern while keeping a deterministic layout.
                seed = zlib.crc32(f"{source}:{column}:{row}".encode("utf-8"))
                rng = np.random.default_rng(seed)
                point = Point(float(x + rng.uniform(-spacing * 0.28, spacing * 0.28)),
                              float(y + rng.uniform(-spacing * 0.28, spacing * 0.28)))
                if not planting_area.covers(point):
                    continue
                cell = (round(point.x / 3.0), round(point.y / 3.0))
                if any((cell[0] + dx, cell[1] + dy) in occupied
                       for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                    continue
                footprint = point.buffer(2.0)
                if obstacle_tree is not None and len(obstacle_tree.query(footprint, predicate="intersects")):
                    continue
                occupied.add(cell)
                generated.append(("tree", point, 5.1,
                                  f"generated_tree/{source}/{planted}", None,
                                  {"natural": "tree", "geometry_estimated": "true"}, None, None))
                planted += 1
                if planted >= 350:
                    break
            if planted >= 350:
                break
    if generated:
        features.extend(generated)
        stats["tree"] += len(generated)
        stats["generated_tree_models"] += len(generated)
    return features


def _scatter_green_understory(features, building_geometries, stats, plant_pool):
    """Add offset clusters of flowers and shrubs inside green areas."""
    green_features = [feature for feature in features if feature[0] == "green"]
    understory_pool = tuple(kind for kind in plant_pool if kind in {"shrub", "flowers"})
    if not green_features or not understory_pool:
        return features
    obstacles = list(building_geometries)
    obstacles.extend(feature[1] for feature in features if feature[0] in {"road", "water", "waterway"})
    obstacle_tree = STRtree(obstacles) if obstacles else None
    generated = []
    for _, geometry, _, source, _, tags, _, _ in green_features:
        if tags.get("natural") in {"wood", "scrub"} or tags.get("landuse") == "forest":
            continue
        planting_area = geometry.buffer(-1.0)
        if planting_area.is_empty or planting_area.area < 80:
            continue
        min_x, min_y, max_x, max_y = planting_area.bounds
        spacing = 24.0
        first_x = math.ceil(min_x / spacing) * spacing
        first_y = math.ceil(min_y / spacing) * spacing
        for column, x in enumerate(np.arange(first_x, max_x, spacing)):
            for row, y in enumerate(np.arange(first_y, max_y, spacing)):
                seed = zlib.crc32(f"understory:{source}:{column}:{row}".encode("utf-8"))
                rng = np.random.default_rng(seed)
                center = Point(float(x + rng.uniform(-6.0, 6.0)), float(y + rng.uniform(-6.0, 6.0)))
                if not planting_area.covers(center):
                    continue
                cluster = center.buffer(float(rng.uniform(1.8, 3.0)))
                if obstacle_tree is not None and len(obstacle_tree.query(cluster, predicate="intersects")):
                    continue
                plant_type = understory_pool[seed % len(understory_pool)]
                offsets = []
                for _ in range(3 if plant_type == "shrub" else 5):
                    angle = rng.uniform(0, 2 * math.pi)
                    radius = math.sqrt(rng.uniform(0, 1)) * 2.2
                    dx, dy = math.cos(angle) * radius, math.sin(angle) * radius
                    footprint = Point(center.x + dx, center.y + dy).buffer(
                        1.27 if plant_type == "shrub" else .61)
                    if not planting_area.covers(footprint):
                        continue
                    if obstacle_tree is not None and len(obstacle_tree.query(footprint, predicate="intersects")):
                        continue
                    offsets.append((dx, dy))
                if len(offsets) < 2:
                    continue
                generated.append(("tree", center, 1.0,
                                  f"generated_understory/{source}/{column}_{row}", None,
                                  {"natural": plant_type, "geometry_estimated": "true",
                                   "plant_cluster": "true", "cluster_offsets": json.dumps(offsets)}, None, None))
    if generated:
        features.extend(generated)
        stats["tree"] += len(generated)
        stats["generated_understory_clusters"] += len(generated)
        stats["generated_understory_instances"] += sum(len(json.loads(feature[5]["cluster_offsets"])) for feature in generated)
    return features


def build_elements(pbf_path, out_dir, clip_geometry=None, tile_size=256, out_format="b3dm", building_footprints=None,
                   tree_mode="all", tree_types=None, tree_season="summer", tree_color="season",
                   plant_style="mesh", plant_types=None, grass_style="natural", *, export_water_areas=False):
    """Build per-category tilesets from OSM data clipped to WGS84 clip_geometry."""
    if out_format not in {"b3dm", "glb"}:
        raise ValueError("out_format must be b3dm or glb")
    if not math.isfinite(tile_size) or tile_size <= 0:
        raise ValueError("tile_size must be positive")
    tree_pool = resolve_tree_types(tree_mode, tree_types)
    tree_season = resolve_tree_season(tree_season)
    tree_color = resolve_tree_color(tree_color)
    plant_style = resolve_plant_style(plant_style)
    plant_styles = resolve_plant_styles(plant_style)
    plant_pool = resolve_plant_types(plant_types)
    grass_style = resolve_grass_style(grass_style)
    extent, relation_outer_ways = _input_extent(pbf_path)
    if clip_geometry is None:
        clip_geometry = extent
    else:
        clip_geometry = _polygonal(clip_geometry).intersection(extent)
    if clip_geometry.is_empty:
        return {"features": 0, "feature_count": 0, "tiles": 0, "category_counts": {},
                "metadata": None, "tileset": None, "category_tilesets": {},
                "estimated_widths": 0, "estimated_bridge_heights": 0,
                "plant_style": plant_style, "plant_types": list(plant_pool),
                "grass_style": grass_style}
    west, south, east, north = clip_geometry.bounds
    lon0, lat0 = (west + east) / 2, (south + north) / 2
    crs = CRS.from_proj4(f"+proj=aeqd +lat_0={lat0} +lon_0={lon0} +datum=WGS84 +units=m")
    project = Transformer.from_crs(4326, crs, always_xy=True)
    inverse = Transformer.from_crs(crs, 4326, always_xy=True)
    metric_clip = _metric_geometry(clip_geometry, project)
    building_geometries = [_polygonal(_metric_geometry(g, project)) for g in building_footprints or ()]
    building_geometries = [geometry for geometry in building_geometries if not geometry.is_empty]
    building_tree = STRtree(building_geometries) if building_geometries else None
    stats = Counter()
    features = []
    road_records = {}
    factory = osmium.geom.WKBFactory()
    relation_ids = set()
    subway_routes = defaultdict(set)
    subway_station_nodes = {}
    crossing_nodes = []

    class Handler(osmium.SimpleHandler):
        ways_scanned = 0

        def _add(self, tags, geometry, source):
            kind = _kind(tags)
            if kind is None:
                return
            height = _height(tags, stats)
            if height is None:
                return
            centerline = _metric_geometry(geometry, project) if kind in {"road", "rail", "barrier", "tree_row", "waterway"} else None
            point_model = isinstance(geometry, Point) and kind in ({"tree", "facility", "transit", "parking", "sport"} | CITY_POINTS.keys())
            if isinstance(geometry, Point):
                geom = _metric_geometry(geometry, project).intersection(metric_clip)
            else:
                geom = _feature_geometry(kind, geometry, tags, project, metric_clip, stats)
            if geom is None or geom.is_empty:
                return
            if building_tree is not None and not point_model and not _subway_station(tags) and (
                    kind in {"green", "paved", "sport", "parking", "transit"}
                    or kind in CITY_AREAS or (kind == "rail" and tags.get("railway") != "subway")):
                nearby_buildings = building_tree.query(geom)
                if len(nearby_buildings):
                    local_buildings = unary_union([building_geometries[index] for index in nearby_buildings])
                    geom = _polygonal(geom.difference(local_buildings))
                    if geom.is_empty:
                        return
            facility_type = (_facility_type(tags) if kind == "facility" else
                             _transit_type(tags) if kind == "transit" else kind if kind in {"parking", "sport"} else None)
            facility_buffer = CITY_POINTS.get(kind, 0) if not facility_type else _facility_radius(facility_type)
            if point_model and not metric_clip.covers(geom.buffer(2.0 if kind == "tree" else facility_buffer)):
                stats["boundary_points_omitted"] += 1
                return
            if building_tree is not None and point_model and not _subway_station(tags):
                point_footprint = geom.buffer(2.0 if kind == "tree" else facility_buffer)
                nearby_buildings = building_tree.query(point_footprint)
                if any(building_geometries[index].intersects(point_footprint)
                       for index in nearby_buildings):
                    stats["building_occluded_points"] += 1
                    return
            if height == 0.15:
                height = {"green": 0.04, "water": 0.06, "waterway": 0.06, "paved": 0.08, "road": 0.025, "rail": 0.16, "sport": 0.09, "parking": 0.10, "transit": 0.35}.get(kind, height)
            if kind == "pier" and height == .15:
                height = _positive(tags.get("min_height")) or .45
            if kind == "barrier":
                height += _positive(tags.get("height")) or BARRIERS[tags["barrier"]][1]
            if kind == "transit" and _subway_station(tags):
                height = -0.45
            if point_model and kind == "sport":
                stats["point_sport_models_estimated"] += 1
            features.append((kind, geom, height, source, facility_type, tags, centerline, None))
            stats[kind] += 1

        def relation(self, relation):
            tags = dict(relation.tags)
            if tags.get("type") == "route" and tags.get("route") == "subway":
                route = tags.get("ref") or tags.get("name") or str(relation.id)
                for member in relation.members:
                    subway_routes[f"{ {'n': 'node', 'w': 'way', 'r': 'relation'}.get(member.type, member.type)}/{member.ref}"].add(route)

        def way(self, way):
            self.ways_scanned += 1
            if not self.ways_scanned % 64:
                check_cancelled()
            if not all(node.location.valid() for node in way.nodes):
                stats["missing_node_locations"] += 1
                return
            tags = dict(way.tags)
            kind = _kind(tags)
            if kind is None or kind in {"tree", "facility"}:
                return
            polygonal_kind = kind in AREA_KINDS
            closed = len(way.nodes) >= 4 and way.nodes[0].ref == way.nodes[-1].ref
            if polygonal_kind and closed and not (kind == "pier" and tags.get("area") == "no"):
                return
            if kind == "water" and tags.get("waterway"):
                # An open legacy riverbank way can only supply a line. Keep
                # canals as canals rather than also labelling them as rivers.
                tags = {**tags, "natural": "", "waterway":
                        'river' if tags['waterway'] == 'riverbank' else tags['waterway'],
                        '_water_line': True}
            elif kind not in {"road", "rail", "waterway", "transit", "pier", "barrier", "tree_row"}:
                return
            try:
                geometry = from_wkb(factory.create_linestring(way))
                source = f"way/{way.id}"
                previous_count = len(features)
                self._add(tags, geometry, source)
                if kind == "road" and len(features) > previous_count:
                    refs = [node.ref for node in way.nodes]
                    centerline = features[-1][6]
                    offsets = []
                    for node in way.nodes:
                        x, y = project.transform(node.location.lon, node.location.lat)
                        offsets.append(centerline.project(Point(x, y)))
                    bridge = (tags.get("bridge") not in (None, "no", "false", "0")
                              or tags.get("location") in {"overground", "elevated"}
                              or (_number(tags.get("layer")) is not None
                                  and _number(tags.get("layer")) > 0
                                  and tags.get("highway") not in PATH_HIGHWAYS))
                    road_records[source] = (refs, offsets, bridge)
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

        def node(self, node):
            tags = dict(node.tags)
            if (_subway_station(tags) and tags.get("wikidata")
                    and node.location.valid()):
                subway_station_nodes[tags["wikidata"]] = (
                    tags.get("name"), Point(node.location.lon, node.location.lat))
            if node.location.valid() and _kind(tags) == "crossing" and _marked_crossing(tags):
                point = _metric_geometry(Point(node.location.lon, node.location.lat), project)
                if metric_clip.covers(point):
                    crossing_nodes.append((point, f"node/{node.id}", tags))
            if not node.location.valid() or _kind(tags) not in ({"tree", "facility", "transit", "sport", "parking"} | CITY_POINTS.keys()):
                return
            try:
                self._add(tags, Point(node.location.lon, node.location.lat), f"node/{node.id}")
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

        def area(self, area):
            tags = dict(area.tags)
            kind = _kind(tags)
            if kind not in AREA_KINDS or (kind == "pier" and tags.get("area") == "no"):
                return
            try:
                is_relation = not area.from_way()
                source_id = area.orig_id()
                if not is_relation and source_id in relation_outer_ways:
                    stats["relation_outer_ways_deduplicated"] += 1
                    return
                if is_relation and source_id in relation_ids:
                    return
                geometry = from_wkb(factory.create_multipolygon(area))
                if (kind == "transit" and _transit_type(tags) == "station"
                        and not _subway_station(tags)
                        and tags.get("location") not in {"surface", "aboveground", "overground", "elevated"}
                        and (_number(tags.get("layer")) is None or _number(tags.get("layer")) < 0)
                        and tags.get("wikidata") in subway_station_nodes):
                    linked_name, linked_point = subway_station_nodes[tags["wikidata"]]
                    if tags.get("name") == linked_name and geometry.covers(linked_point):
                        tags = {**tags, "station": "subway", "subway": "yes"}
                if is_relation:
                    relation_ids.add(source_id)
                self._add(tags, geometry, f"{'relation' if is_relation else 'way'}/{source_id}")
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

    phase_started = time.perf_counter()
    Handler().apply_file(str(pbf_path), locations=True, idx="flex_mem")
    stats["phase_osm_parse_seconds"] = round(time.perf_counter() - phase_started, 3)
    phase_started = time.perf_counter()
    features = _mask_osm_green_water(features, stats)
    features = _scatter_green_trees(features, building_geometries, stats)
    features = _scatter_green_understory(features, building_geometries, stats, plant_pool)
    stats["phase_vegetation_scatter_seconds"] = round(time.perf_counter() - phase_started, 3)
    # Keep motor-road ramp estimates out of paths and vice versa. Walking
    # approaches use endpoint continuations rather than flooding a junction.
    _osm_road_continuity(features, road_records, stats)
    road_graph = defaultdict(list)
    bridge_nodes = {}
    motor_bridge_nodes = {}
    road_features = {}
    path_ends = defaultdict(list)
    path_bridge_ends = defaultdict(list)
    path_bridge_refs = set()
    for index, feature in enumerate(features):
        kind, geometry, height, source, facility_type, tags, centerline, profile = feature
        if kind != "road" or source not in road_records or height < 0:
            continue
        refs, offsets, bridge = road_records[source]
        pedestrian = tags.get("highway") in PATH_HIGHWAYS
        if bridge:
            for ref, offset in zip(refs, offsets):
                deck = (_profile_value(centerline, centerline.interpolate(offset).coords[0], profile["ends"])
                        if profile else height + (0.28 if height > 1 else 0.12))
                bridge_nodes[ref] = max(bridge_nodes.get(ref, 0.0), deck)
                if not pedestrian:
                    motor_bridge_nodes[ref] = max(motor_bridge_nodes.get(ref, 0.0), deck)
            if pedestrian:
                path_bridge_refs.update(refs)
                for end, ref in enumerate((refs[0], refs[-1])):
                    path_bridge_ends[ref].append((index, end))
        elif pedestrian:
            if refs[0] != refs[-1]:
                for end, ref in enumerate((refs[0], refs[-1])):
                    path_ends[ref].append((index, end, refs[-1] if end == 0 else refs[0]))
        else:
            road_features[index] = (refs, offsets)
            for start_ref, end_ref, start_offset, end_offset in zip(
                    refs, refs[1:], offsets, offsets[1:]):
                length = abs(end_offset - start_offset)
                if length <= 0:
                    continue
                road_graph[start_ref].append((end_ref, length, index))
                road_graph[end_ref].append((start_ref, length, index))
    ramps = defaultdict(list)
    for origin in motor_bridge_nodes:
        check_cancelled()
        deck = motor_bridge_nodes[origin]
        ramp_length = max(35.0, (deck - ROAD_GROUND_TOP) * 25.0)
        distances = {origin: 0.0}
        targets = {}
        queue = [(0.0, origin)]
        touched = set()
        while queue:
            distance, ref = heapq.heappop(queue)
            if distance != distances[ref] or distance >= ramp_length:
                continue
            for other, length, index in road_graph[ref]:
                touched.add(index)
                candidate = distance + length
                if other in motor_bridge_nodes and other != origin:
                    if candidate < ramp_length:
                        targets[other] = min(targets.get(other, math.inf), candidate)
                    continue
                if candidate < distances.get(other, math.inf) and candidate < ramp_length:
                    distances[other] = candidate
                    heapq.heappush(queue, (candidate, other))
        target_heights = tuple((motor_bridge_nodes[ref], distance)
                               for ref, distance in targets.items()
                               if motor_bridge_nodes[ref] != deck and distance > 0)
        for index in touched:
            refs, offsets = road_features[index]
            reachable = [(offset, distances[ref]) for ref, offset in zip(refs, offsets)
                         if ref in distances]
            reachable_offsets, node_distances = zip(*reachable)
            ramps[index].append((reachable_offsets, node_distances, deck,
                                 ramp_length, target_heights))
    _add_path_approaches(features, road_records, path_ends, path_bridge_ends,
                         path_bridge_refs, bridge_nodes, ramps)
    for index, contributions in ramps.items():
        feature = features[index]
        features[index] = (*feature[:7], {
            "line": feature[6],
            "ends": {"ground": ROAD_GROUND_TOP, "ramps": contributions},
            "path_approach": feature[5].get("highway") in PATH_HIGHWAYS,
        })

    stats["bridge_level_transition_features"] = stats["road_elevated_join_features"]
    # Resolve the portal against the finished neighboring deck/approach.
    _osm_road_continuity(features, road_records, stats, tunnels=True)

    phase_started = time.perf_counter()
    junction_masks = _road_junction_masks(features, road_records)
    stats["phase_bridge_and_junction_seconds"] = round(time.perf_counter() - phase_started, 3)
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    if not features:
        return {**dict(stats), "features": 0, "feature_count": 0, "tiles": 0,
                "category_counts": {}, "metadata": None, "tileset": None, "category_tilesets": {},
                "crs": crs.to_string(), "estimated_widths": stats["width_estimates"],
                "estimated_bridge_heights": stats["bridge_height_estimates"],
                "plant_style": plant_style, "plant_types": list(plant_pool),
                "grass_style": grass_style}

    # Overlay crossing paint after road profiles are known. Keep the original
    # pedestrian paths in the road layer. Exclude bridges and approach ramps.
    street_roads = [f for f in features if f[0] == "road" and f[2] <= .15 and f[7] is None
                    and f[5].get("bridge") in (None, "no", "false", "0")
                    and f[5].get("highway") not in PATH_HIGHWAYS]
    street_tree = STRtree([f[1] for f in street_roads])
    crossing_axes = []
    explicit = []
    for f in features:
        if f[0] != "road" or not any(f[5].get(k) == "crossing" for k in ("footway", "cycleway")):
            continue
        if f[2] <= .15 and f[7] is None and f[5].get("bridge") in (None, "no", "false", "0"):
            clipped = f[6].intersection(metric_clip)
            if not clipped.is_empty:
                explicit.append(clipped)
            if _marked_crossing(f[5]):
                crossing_axes.append((f[6], f[3], f[5], f[1]))
    explicit_tree = STRtree(explicit)
    for point, source, tags in crossing_nodes:
        if len(explicit_tree.query(point.buffer(1.5), predicate="intersects")):
            continue
        candidates = [street_roads[i] for i in street_tree.query(point, predicate="intersects")]
        if not candidates:
            continue
        road = min(candidates, key=lambda f: (f[6].distance(point), f[3]))
        axis = road[6]
        d = axis.project(point)
        a, b = axis.interpolate(max(0, d - 1)), axis.interpolate(min(axis.length, d + 1))
        span = a.distance(b)
        if span < .01:
            continue
        dx, dy = 30 * (b.y - a.y) / span, 30 * (a.x - b.x) / span
        line = LineString([(point.x - dx, point.y - dy), (point.x + dx, point.y + dy)])
        crossing_axes.append((line, source, tags, road[1]))
    for line, source, tags, footprint in crossing_axes:
        roads = [street_roads[i][1] for i in street_tree.query(line, predicate="intersects")]
        if not roads:
            continue
        footprint = footprint.intersection(unary_union(roads)).intersection(metric_clip)
        for part in get_parts(line.intersection(footprint)):
            if part.geom_type != "LineString":
                continue
            stripes = _crossing_stripes(part, footprint)
            if not stripes.is_empty:
                features.append(("crossing", stripes, .158, source, None, tags, None, None))
                stats["crossing"] += 1

    grouped = defaultdict(list)
    for feature_index, (kind, geometry, _height_value, _source, _facility_type_value, _tags, _centerline, _profile) in enumerate(features):
        bounds = geometry.bounds
        key = (kind, math.floor(((bounds[0] + bounds[2]) / 2) / tile_size),
               math.floor(((bounds[1] + bounds[3]) / 2) / tile_size))
        grouped[key].append(feature_index)

    road_features = [feature for feature in features if feature[0] == "road" and feature[2] >= 0]
    road_geometries = [feature[1] for feature in road_features]
    road_tree = STRtree(road_geometries) if road_geometries else None

    category_children = defaultdict(list)
    metadata_features = []
    tile_number = 0
    phase_started = time.perf_counter()
    for (kind, _cell_x, _cell_y), indexes in sorted(grouped.items()):
        check_cancelled()
        vertices, triangles, vertex_colors, texture_ranges = [], [], [], []
        uv_overrides = []
        for local_index, feature_index in enumerate(indexes):
            if local_index and not local_index % 64:
                check_cancelled()
            feature_kind, geometry, height, source, facility_type, tags, centerline, profile = features[feature_index]
            subway_station = feature_kind == "transit" and _subway_station(tags)
            routes = set(subway_routes.get(source, ()))
            if subway_station:
                for candidate in features:
                    if candidate[0] == "rail" and candidate[5].get("railway") == "subway" and candidate[1].distance(geometry) <= 12:
                        routes.update(subway_routes.get(candidate[3], ()))
            interchange = len(routes) > 1
            if subway_station:
                nearby_roads = []
                nearby_buildings = []
                if not isinstance(geometry, Point):
                    if road_tree is not None:
                        road_indexes = road_tree.query(geometry, predicate="intersects")
                        nearby_roads = [road_geometries[int(index)] for index in road_indexes]
                    if building_tree is not None:
                        building_indexes = building_tree.query(geometry, predicate="intersects")
                        nearby_buildings = [building_geometries[int(index)]
                                            for index in building_indexes]
                covers = nearby_roads + nearby_buildings
                rendered_geometry = (geometry.difference(unary_union(covers))
                                     if covers else geometry)
                height = _append_subway_station(vertices, triangles, rendered_geometry,
                                                vertex_colors)
            elif isinstance(geometry, Point):
                point = geometry.representative_point()
                x, y = point.x, point.y
                if feature_kind == "tree":
                    tree_seed = zlib.crc32(source.encode("utf-8"))
                    tree_type = tree_pool[tree_seed % len(tree_pool)]
                    plant_type = "tree"
                    height = 0.0
                    is_understory = source.startswith("generated_understory/")
                    # Both styles may coexist in the scene, never on one instance.
                    instance_style = ("billboard" if is_understory else
                                      plant_styles[tree_seed % len(plant_styles)])
                    if instance_style == "billboard":
                        if is_understory:
                            plant_type = tags["natural"]
                        elif source.startswith("generated_tree/"):
                            plant_type = plant_pool[tree_seed % len(plant_pool)]
                    if instance_style == "billboard":
                        offsets = json.loads(tags["cluster_offsets"]) if is_understory else [(0.0, 0.0)]
                        rock_cluster = is_understory and plant_type == "shrub" and tree_seed % 5 == 0
                        height = max(_append_plant_sprite(
                            vertices, triangles, x + dx, y + dy, vertex_colors, texture_ranges,
                            uv_overrides, seed=(tree_seed + index) & 0xffffffff,
                            plant_type="rock" if rock_cluster and index == 0 else plant_type,
                            season=tree_season, color_mode=tree_color)
                            for index, (dx, dy) in enumerate(offsets))
                        if rock_cluster:
                            stats["generated_rock_instances"] += 1
                    if instance_style == "mesh":
                        mesh_height = _append_tree(vertices, triangles, x, y, vertex_colors,
                                                   seed=tree_seed, tree_type=tree_type,
                                                   season=tree_season, color_mode=tree_color,
                                                   texture_ranges=texture_ranges)
                        height = max(height, mesh_height)
                elif feature_kind in CITY_POINTS:
                    height = _append_city_model(vertices, triangles, vertex_colors, feature_kind, x, y)
                else:
                    height = _append_facility(vertices, triangles, x, y, facility_type, vertex_colors,
                                              sport_type=tags.get("sport"))
                radius = (2.0 if feature_kind == "tree" else CITY_POINTS[feature_kind]
                          if feature_kind in CITY_POINTS else _facility_radius(facility_type))
                if feature_kind == "tree" and instance_style == "billboard":
                    sprite_radius = {"tree": 2.53, "shrub": 1.27, "flowers": .61}[plant_type]
                    radius = sprite_radius + (2.2 if is_understory else 0.0)
                rendered_geometry = Point(x, y).buffer(radius)
            else:
                rendered_geometry = geometry
                if feature_kind == "road":
                    if height < 0:
                        _append_tunnel_deck(vertices, triangles, geometry, centerline, profile,
                                            tags["highway"], vertex_colors)
                        for end, top in tags["tunnel_portals"]:
                            _append_tunnel_portal(vertices, triangles, centerline, end, top,
                                                  _osm_road_width(tags), vertex_colors, clip=metric_clip)
                        height = max(top for _, top in profile["ends"]["samples"])
                    else:
                        height = _append_road(vertices, triangles, centerline, geometry, height, tags,
                                              vertex_colors, profile, junction_masks.get(feature_index))
                elif feature_kind == "rail":
                    height = _append_rail(vertices, triangles, centerline, geometry, height, tags, vertex_colors)
                elif feature_kind == "tree_row":
                    start_vertex = len(vertices)
                    for line in get_parts(centerline.intersection(geometry)):
                        if line.geom_type != "LineString" or line.length < .6:
                            continue
                        count = max(1, math.ceil(line.length / 7))
                        for index in range(count):
                            at = line.interpolate(line.length * (index + .5) / count)
                            footprint = at.buffer(1.4)
                            if not metric_clip.covers(footprint) or (building_tree is not None and
                                    len(building_tree.query(footprint, predicate="intersects"))):
                                continue
                            rng = np.random.default_rng(zlib.crc32(f"{source}/{index}".encode()))
                            _append_cylinder(vertices, triangles, at.x, at.y, .11, 2.4, 6)
                            vertex_colors.extend([(.35, .25, .17)] * 14)
                            _append_tree_crown(vertices, triangles, at.x, at.y, 1.3, 1.25,
                                               ((1.8, 0), (2.45, .9), (3.15, 1), (4.4, 0)),
                                               COLORS["tree_row"], vertex_colors, rng, segments=8)
                    if len(vertices) == start_vertex:
                        continue
                    height = 4.4
                elif feature_kind in CITY_AREAS:
                    height = _append_city_area(vertices, triangles, vertex_colors, feature_kind, geometry)
                elif feature_kind == "sport":
                    _append_sport(vertices, triangles, geometry, height, vertex_colors)
                elif feature_kind == "parking":
                    _append_polygon(vertices, triangles, geometry, height)
                    vertex_colors.extend([COLORS["parking"]] * (len(vertices) - len(vertex_colors)))
                    rectangle = geometry.minimum_rotated_rectangle
                    corners = list(rectangle.exterior.coords)[:4]
                    edge_lengths = [math.hypot(corners[(i + 1) % 4][0] - corners[i][0],
                                               corners[(i + 1) % 4][1] - corners[i][1])
                                    for i in range(4)]
                    axis_index = max(range(4), key=lambda i: edge_lengths[i])
                    origin = corners[axis_index]
                    next_corner = corners[(axis_index + 1) % 4]
                    angle = math.atan2(next_corner[1] - origin[1], next_corner[0] - origin[0])
                    cosine, sine = math.cos(angle), math.sin(angle)
                    local = transform_geometry(geometry, lambda x, y: (
                        x * cosine + y * sine, -x * sine + y * cosine), interleaved=False)
                    west, south, east, north = local.bounds
                    for row in np.arange(south + 1, north, 11):
                        for column in np.arange(west + 1, east, 2.5):
                            marking = LineString([(column, row), (column, row + 5)]).buffer(0.06)
                            marking = transform_geometry(marking, lambda x, y: (
                                x * cosine - y * sine, x * sine + y * cosine), interleaved=False)
                            marking = marking.intersection(geometry)
                            if marking.is_empty:
                                continue
                            start = len(vertices)
                            _append_polygon(vertices, triangles, marking, height + 0.015)
                            vertex_colors.extend([(0.93, 0.93, 0.86)] * (len(vertices) - start))
                elif feature_kind == "pier":
                    _append_solid(vertices, triangles, geometry, height - .22, height,
                                  vertex_colors, COLORS["pier"])
                elif feature_kind == "barrier":
                    subtype = tags["barrier"]
                    thickness = _positive(tags.get("height")) or BARRIERS[subtype][1]
                    bottom = height - thickness
                    color = BARRIERS[subtype][2]
                    if subtype == "fence":
                        rail_size = min(.08, thickness * .1)
                        for top in (bottom + thickness * .25, height):
                            _append_solid(vertices, triangles, geometry, top - rail_size, top,
                                          vertex_colors, color)
                        for line in get_parts(centerline.intersection(geometry)):
                            if line.geom_type != "LineString" or line.length <= 0:
                                continue
                            count = max(1, math.ceil(line.length / 2.5))
                            for index in range(count + 1):
                                point = line.interpolate(line.length * index / count)
                                post = geometry.intersection(point.buffer(.105, quad_segs=2))
                                _append_solid(vertices, triangles, post, bottom, height, vertex_colors, color)
                    else:
                        _append_solid(vertices, triangles, geometry, bottom, height, vertex_colors, color)
                elif feature_kind == "transit":
                    _append_solid(vertices, triangles, geometry, max(0.05, height - 0.3), height,
                                  vertex_colors, COLORS["transit"])
                elif isinstance(geometry, (Polygon, MultiPolygon)):
                    texture_kind = feature_kind if feature_kind in {"green", "water", "waterway"} else None
                    if texture_kind == "green":
                        texture_kind = grass_texture_kind(grass_style)
                    if feature_kind in {"water", "waterway"}:
                        preset = water_texture_kind(tags)
                        texture_kind = water_texture_spec(preset, centerline if feature_kind == 'waterway' else None)
                        for fragment in water_mesh_parts(geometry):
                            _append_water_surface(vertices, triangles, fragment, height, vertex_colors, texture_kind, texture_ranges)
                    else:
                        fragments = surface_grid_parts(geometry) if feature_kind in EARLY_SURFACE_KINDS else (geometry,)
                        for fragment in fragments:
                            _append_polygon(vertices, triangles, fragment, height, vertex_colors, texture_kind, texture_ranges)
            vertex_colors.extend([COLORS[kind]] * (len(vertices) - len(vertex_colors)))
            metadata_geom = _metric_geometry(rendered_geometry, inverse)
            source_type, source_id = source.split("/", 1)
            properties = {"source": source, "source_type": source_type,
                          "source_id": source_id, "category": feature_kind,
                          **{key: tags[key] for key in ("name", "ref", "railway", "sport", "parking", "bridge", "layer", "gauge", "highway", "lanes", "width", "surface", "oneway", "maxspeed", "man_made", "barrier", "area:highway", "leisure", "amenity", "natural", "landuse", "capacity", "crossing", "crossing:markings", "footway", "cycleway") if key in tags},
                          **({"geometry_estimated": True} if feature_kind == "sport" and source.startswith("node/") else {}),
                          **({"geometry_estimated": True, "tree_source": "park_scatter"} if source.startswith("generated_tree/") else {}),
                          **({"facility_type": facility_type} if facility_type else {}),
                          "height_m": float(height)}
            if feature_kind == "road" and tags.get("schematic_depth"):
                portals = []
                for end, top in tags["tunnel_portals"]:
                    lon, lat = inverse.transform(*centerline.coords[-1 if end else 0])
                    portals.append({"end": end, "longitude": lon, "latitude": lat, "deck_height_m": top})
                properties.update(tunnel=tags["tunnel"], location="underground", schematic_depth=True,
                                  estimated_base_height_m=features[feature_index][2],
                                  connection_unresolved=tags["tunnel_connection_unresolved"], portals=portals)
            if feature_kind in {'water', 'waterway'}:
                properties['water_style'] = water_texture_kind(tags).removeprefix('water_')
            if feature_kind in CITY_LAYERS or feature_kind in STREET_LAYERS:
                properties["model_estimated"] = True
            if feature_kind == "green":
                properties["grass_style"] = grass_style
            if feature_kind == "tree":
                if instance_style == "mesh":
                    properties.update(tree_type=tree_type, tree_type_name=TREE_STYLES[tree_type])
                else:
                    properties.update(tree_type=plant_type, tree_type_name=PLANT_TYPES[plant_type])
                if source.startswith("generated_understory/"):
                    properties.update(plant_cluster=True, cluster_size=len(offsets), geometry_estimated=True,
                                      rock_instances=int(rock_cluster))
                properties.update(plant_style=instance_style, plant_styles=[instance_style],
                                  selected_plant_styles=list(plant_styles),
                                  plant_type=plant_type, plant_types=list(plant_pool),
                                  grass_style=grass_style, tree_season=tree_season,
                                  tree_color="green" if instance_style == "mesh" and tree_type == "pine" and tree_color != "season" else tree_color)
            if subway_station:
                station_point = geometry.representative_point()
                station_lon, station_lat = inverse.transform(station_point.x, station_point.y)
                properties.update({"subway_station": True, "interchange": interchange,
                                   "station_center": [float(station_lon), float(station_lat)],
                                   "station_surface_projection_height_m": 0.18,
                                   "station_body_min_height_m": -1.20,
                                   "station_body_max_height_m": -0.45})
            metadata_features.append({"type": "Feature", "geometry": mapping(metadata_geom),
                                      "properties": properties})
        if not triangles:
            continue
        positions_metric = np.asarray(vertices, dtype=np.float64)
        lon, lat = inverse.transform(positions_metric[:, 0], positions_metric[:, 1])
        positions = ecef(np.asarray(lon), np.asarray(lat), positions_metric[:, 2])
        center_lon, center_lat = float(np.mean(lon)), float(np.mean(lat))
        center = ecef(center_lon, center_lat, 0.0)
        relative = (positions - center).astype(np.float32)
        indices = np.asarray(triangles, dtype=np.uint32)
        normals = (water_surface_normals(lon, lat) if kind in {"water", "waterway"}
                   else _vertex_normals(positions, indices).astype(np.float32))
        colors = np.asarray(vertex_colors, dtype=np.float32)
        texcoords = None
        if texture_ranges:
            texcoords = np.asarray(positions_metric[:, :2] / 8.0, dtype=np.float32)
            if kind == "tree":
                # Include height so vertical crown faces retain leaf detail. Subtract
                # a tile origin before casting to preserve precision in projected CRSs.
                local = positions_metric - positions_metric[0]
                texcoords = np.column_stack((local[:, 0] + .61 * local[:, 1],
                                             local[:, 2] + .23 * local[:, 0] - .37 * local[:, 1]))
                texcoords = np.asarray(texcoords / .7, dtype=np.float32)
            for start, sprite_uvs in uv_overrides:
                texcoords[start:start + len(sprite_uvs)] = sprite_uvs
        name = f"{kind}_{tile_number:05d}.{out_format}"
        content_path = output / name
        if out_format == "b3dm":
            write_b3dm(content_path, relative, normals, np.zeros(len(vertices), dtype=np.float32), indices,
                       center, [float(positions_metric[:, 2].max())], textures=None)
        else:
            write_glb(content_path, relative, normals, np.zeros(len(vertices), dtype=np.uint32), indices,
                      center, [float(positions_metric[:, 2].max())], textures=None)
        _attach_vertex_colors(content_path, colors, texcoords, texture_ranges)
        tile_region = [math.radians(float(np.min(lon))), math.radians(float(np.min(lat))),
                       math.radians(float(np.max(lon))), math.radians(float(np.max(lat))),
                       float(positions_metric[:, 2].min()) - 0.01,
                       float(positions_metric[:, 2].max()) + 0.01]
        child = {"boundingVolume": {"region": tile_region}, "geometricError": 0,
                 "refine": "ADD", "content": {"uri": name},
                 "extras": {"category": kind, "featureCount": len(indexes)}}
        category_children[kind].append(child)
        tile_number += 1

    stats["phase_tile_mesh_seconds"] = round(time.perf_counter() - phase_started, 3)
    asset = {"version": "1.1" if out_format == "glb" else "1.0", "generator": "osm_scene_elements"}

    def root_for(tiles, error):
        region = [(min if i in {0, 1, 4} else max)(tile["boundingVolume"]["region"][i] for tile in tiles)
                  for i in range(6)]
        return {"boundingVolume": {"region": region}, "geometricError": error, "refine": "ADD",
                "children": tiles}

    category_roots = []
    for kind, category_tiles in category_children.items():
        scale = SURFACE_LOD_MULTIPLIER if kind in EARLY_SURFACE_KINDS else 1
        error = max(1.0, tile_size) * scale
        root = root_for(category_tiles, error)
        category_roots.append({**root, "extras": {"category": kind}})
        category_tileset = {"asset": asset, "geometricError": error, "root": root}
        (output / f"{kind}.tileset.json").write_text(json.dumps(category_tileset, indent=2), encoding="utf-8")
    error = max(root["geometricError"] for root in category_roots)
    tileset = {"asset": asset, "geometricError": error, "root": root_for(category_roots, error)}
    root_region = tileset["root"]["boundingVolume"]["region"]
    (output / "tileset.json").write_text(json.dumps(tileset, indent=2), encoding="utf-8")
    (output / "element_metadata.geojson").write_text(json.dumps(
        {"type": "FeatureCollection", "features": metadata_features}, ensure_ascii=False), encoding="utf-8")
    counts = dict(Counter(kind for kind, *_ in features))
    tree_counts = dict(Counter(
        feature["properties"]["tree_type"]
        for feature in metadata_features
        if feature["properties"]["category"] == "tree"
        and "mesh" in feature["properties"].get(
            "plant_styles", [feature["properties"].get("plant_style")])
    ))
    if tree_counts:
        print("树木模型 " + "、".join(f"{TREE_STYLES[style]} {count} 株"
                                   for style, count in tree_counts.items()), flush=True)
    plant_counts = dict(Counter(feature["properties"]["plant_type"] for feature in metadata_features
                                if feature["properties"]["category"] == "tree"))
    dict.update(stats, {"plant_style": plant_style, "plant_types": list(plant_pool),
                  "plant_type_counts": plant_counts,
                  "grass_style": grass_style,
                  "tree_mode": tree_mode, "tree_types": list(tree_pool),
                  "tree_season": tree_season, "tree_color": tree_color,
                  "tree_type_counts": tree_counts,
                  "features": len(features), "feature_count": len(features), "tiles": tile_number,
                  "category_counts": counts, "extent": [math.degrees(v) for v in root_region[:4]],
                  "height_min_m": root_region[4], "height_max_m": root_region[5], "metadata": "element_metadata.geojson", "tileset": "tileset.json",
                  "category_tilesets": {kind: f"{kind}.tileset.json" for kind in category_children},
                  "crs": crs.to_string(), "ground_elevation": "WGS84 ellipsoid 0 m; category surface offsets 0.04 to 0.16 m",
                  "bridge_height_estimate_m": "max(4.5, layer * 4.0)",
                  "estimated_bridge_heights": stats["bridge_height_estimates"],
                  "dem_sampling_hook": "replace zero ellipsoid ground before ECEF conversion",
                  "estimated_widths": stats["width_estimates"],
                  "missing_assembly": stats["geometry_assembly_failures"],
                  "clip_geometry_area_m2": float(metric_clip.area),
                  "relation_outer_way_deduplication": "multipolygon outer way ids suppressed before area callbacks"})
    (output / "scene_report.json").write_text(json.dumps(dict(stats), ensure_ascii=False, indent=2), encoding="utf-8")
    result = dict(stats)
    if export_water_areas:
        result["water_area_geometries"] = [f["geometry"] for f in metadata_features
                                           if f["properties"]["category"] == "water"]
    return result
