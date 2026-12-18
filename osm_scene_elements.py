"""Build clipped non-building OSM geometry as per-category 3D Tiles."""
from collections import Counter, defaultdict
import json
import math
import struct
from pathlib import Path

import numpy as np
import osmium
from pyproj import CRS, Transformer
from shapely import constrained_delaunay_triangles, from_wkb, get_parts, transform as transform_geometry
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon, mapping, box
from shapely.ops import substring, unary_union

from build_3dtiles import ecef
from shp_tiles import _vertex_normals, write_b3dm, write_glb

COLORS = {
    "road": (0.22, 0.24, 0.25), "rail": (0.26, 0.22, 0.19),
    "water": (0.12, 0.45, 0.72), "waterway": (0.12, 0.45, 0.72),
    "green": (0.24, 0.48, 0.22), "paved": (0.48, 0.47, 0.43),
    "transit": (0.16, 0.54, 0.72), "sport": (0.19, 0.53, 0.39),
    "parking": (0.36, 0.38, 0.41),
    "tree": (0.17, 0.42, 0.18), "facility": (0.76, 0.62, 0.34),
}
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


AREA_KINDS = {"water", "green", "paved", "sport", "parking", "transit"}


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
    if tags.get("highway"):
        return "road"
    if tags.get("natural") == "tree":
        return "tree"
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


def _height(tags, stats):
    layer = _number(tags.get("layer"))
    stats["bridge_height_estimates"] = stats.get("bridge_height_estimates", 0)
    if is_underground(tags):
        counter = ("below_ground_layer_segments_omitted" if layer is not None and layer < 0
                   else "underground_segments_omitted")
        stats[counter] += 1
        return None
    if tags.get("bridge") == "boardwalk":
        stats["bridge_height_estimates"] += 1
        return max(0.35, _number(tags.get("min_height")) or 0.0)
    bridge = tags.get("bridge") not in (None, "no", "false", "0")
    elevated = tags.get("location") in {"overground", "elevated"}
    if bridge or elevated:
        stats["bridge_height_estimates"] += 1
        return max(4.5, (layer or 1) * 4.0)
    return 0.15


def _metric_geometry(geometry, project):
    return transform_geometry(geometry, project.transform, interleaved=False)


def _feature_geometry(kind, geometry, tags, project, clip, stats):
    metric = _metric_geometry(geometry, project)
    if kind in {"road", "rail", "waterway"} or (kind == "transit" and metric.geom_type in {"LineString", "MultiLineString"}):
        width = _positive(tags.get("width"))
        lanes = _positive(tags.get("lanes"))
        if width is None:
            if kind == "road":
                width = lanes * 3.2 if lanes else ROAD_WIDTH.get(tags.get("highway"), 3.5)
                stats["width_estimates"] += int(lanes is None)
            else:
                width = {"waterway": 5.0, "rail": 3.2, "transit": 4.0}[kind]
                stats["width_estimates"] += 1
        result = metric.buffer(width / 2, cap_style="flat" if kind != "waterway" else "round")
    else:
        result = _polygonal(metric)
    return _polygonal(result.intersection(clip))


def _triangles(polygon):
    for triangle in constrained_delaunay_triangles(polygon).geoms:
        coords = list(triangle.exterior.coords)[:3]
        if len(coords) == 3:
            a, b, c = coords
            signed = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            yield coords if signed > 0 else [coords[0], coords[2], coords[1]]


def _input_extent(pbf_path):
    """Read source bounds and identify area relation outer ways before assembly."""
    relation_outers = set()
    bounds = [math.inf, math.inf, -math.inf, -math.inf]

    class Scan(osmium.SimpleHandler):
        def node(self, node):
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


def _attach_vertex_colors(path, colors):
    """Extend an existing writer result with untextured glTF vertex colors."""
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


def _append_polygon(vertices, triangles, polygon, height):
    for part in ([polygon] if isinstance(polygon, Polygon) else polygon.geoms):
        for coords in _triangles(part):
            base = len(vertices)
            vertices.extend((x, y, height) for x, y in coords)
            triangles.append((base, base + 1, base + 2))


def _append_solid(vertices, triangles, polygon, bottom, top, colors, color):
    """Extrude clipped polygonal components with side faces and vertex colors."""
    polygon = _polygonal(polygon)
    start = len(vertices)
    _append_polygon(vertices, triangles, polygon, top)
    for part in ([polygon] if isinstance(polygon, Polygon) else polygon.geoms):
        for ring in (part.exterior, *part.interiors):
            coords = list(ring.coords)
            for a, b in zip(coords, coords[1:]):
                base = len(vertices)
                vertices.extend([(a[0], a[1], bottom), (b[0], b[1], bottom),
                                 (b[0], b[1], top), (a[0], a[1], top)])
                triangles.extend([(base, base + 1, base + 2), (base, base + 2, base + 3)])
    colors.extend([color] * (len(vertices) - start))


def _append_road(vertices, triangles, centerline, footprint, height, tags, colors):
    """Build a clipped road deck with metric lane markings and bridge supports."""
    centerline = centerline.intersection(footprint.buffer(1.0))
    if centerline.geom_type != "LineString":
        tops = [_append_road(vertices, triangles, part,
                             footprint.intersection(part.buffer(ROAD_WIDTH.get(tags.get("highway"), 3.5))),
                             height, tags, colors)
                for part in getattr(centerline, "geoms", ()) if part.geom_type == "LineString"]
        return max(tops, default=height)

    road_type = tags.get("highway", "road")
    surface = ROAD_COLORS.get(road_type, COLORS["road"])
    deck_top = height + (0.28 if height > 1 else 0.12)
    _append_solid(vertices, triangles, footprint, 0.0,
                  deck_top, colors, surface)

    if road_type in {"footway", "path", "cycleway", "track", "pedestrian", "steps"}:
        return deck_top

    lane_count = _positive(tags.get("lanes")) or (2 if road_type in {
        "motorway", "trunk", "primary", "secondary", "tertiary", "residential", "unclassified"
    } else 1)
    width = _positive(tags.get("width")) or ROAD_WIDTH.get(road_type, 3.5)
    marking_color = (0.91, 0.90, 0.78)
    line_width = 0.12
    markings = []
    single_direction = tags.get("oneway") in {"yes", "1", "true"} or road_type.endswith("_link")
    if lane_count >= 2 and width >= 5:
        if not single_direction and road_type in {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link"}:
            for offset in (-0.09, 0.09):
                markings.append(centerline.offset_curve(offset).buffer(0.055, cap_style="flat"))
        else:
            markings.append(centerline.buffer(line_width, cap_style="flat"))

        if lane_count > 2 or road_type in {"motorway", "motorway_link", "trunk", "trunk_link"}:
            for lane_index in range(1, int(lane_count)):
                offset = -width / 2 + width * lane_index / lane_count
                lane_line = centerline.offset_curve(offset).intersection(footprint)
                for part in get_parts(lane_line):
                    if not isinstance(part, LineString) or part.is_empty:
                        continue
                    for distance in np.arange(3.0, part.length, 12.0):
                        dash = substring(part, distance, min(distance + 3.0, part.length))
                        markings.append(dash.buffer(0.075, cap_style="flat").intersection(footprint))


    edge_offset = max(0.15, width / 2 - 0.22)
    for offset in (-edge_offset, edge_offset):
        edge = centerline.offset_curve(offset).buffer(0.07, cap_style="flat").intersection(footprint)
        if not edge.is_empty:
            markings.append(edge)
    if markings:
        marking_geometry = _polygonal(unary_union(markings).intersection(footprint))
        start = len(vertices)
        _append_polygon(vertices, triangles, marking_geometry, deck_top + 0.012)
        colors.extend([marking_color] * (len(vertices) - start))

    if height > 1:
        for distance in np.arange(14.0, centerline.length, 30.0):
            point = centerline.interpolate(distance)
            pier = point.buffer(0.65, quad_segs=5).intersection(footprint)
            if not pier.is_empty:
                _append_solid(vertices, triangles, pier, 0.0, height - 0.28,
                              colors, (0.57, 0.58, 0.56))
    return deck_top


def _append_rail(vertices, triangles, centerline, footprint, height, tags, colors):
    centerline = centerline.intersection(footprint)
    if centerline.geom_type != "LineString":
        heights = [_append_rail(vertices, triangles, part, footprint.intersection(part.buffer(2.0)),
                                height, tags, colors)
                   for part in getattr(centerline, "geoms", ()) if part.geom_type == "LineString"]
        return max(heights, default=height)
    bed_top = height + 0.25
    _append_solid(vertices, triangles, footprint, height, bed_top, colors, (0.43, 0.42, 0.39))
    gauge = (_positive(tags.get("gauge")) or 1435) / 1000
    gauge = min(2.5, max(0.5, gauge))
    for offset in (-gauge / 2, gauge / 2):
        rail = centerline.offset_curve(offset).buffer(0.09, cap_style="flat").intersection(footprint)
        _append_solid(vertices, triangles, rail, bed_top + 0.14, bed_top + 0.31, colors, (0.73, 0.77, 0.80))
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
        box(0, 0, 2.45, 1.35, 0.24, 0.85, blue)
        # Raised white bars form a transport emblem or parking P.
        box(-0.35, 0, 2.56, 0.16, 0.28, 0.60, white)
        box(0, 0, 3.00, 0.68, 0.28, 0.16, white)
        box(0.25, 0, 2.78, 0.16, 0.28, 0.34, white)
        box(0, 0, 2.73, 0.60, 0.28, 0.13, white)
        if facility_type == "subway_entrance":
            box(0, 1.1, 0.15, 3.8, 2.0, 0.18, steel)
            box(0, 1.1, 2.40, 3.8, 2.0, 0.18, glass)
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


def _append_tree(vertices, triangles, x, y):
    _append_cylinder(vertices, triangles, x, y, 0.16, 2.0, 6)
    base_z = 2.0
    apex_z = 5.0
    base = len(vertices)
    segments = 8
    vertices.append((x, y, apex_z))
    for index in range(segments):
        angle = 2 * math.pi * index / segments
        vertices.append((x + 1.4 * math.cos(angle), y + 1.4 * math.sin(angle), base_z))
    bottom = len(vertices)
    vertices.append((x, y, base_z))
    for index in range(segments):
        current = base + 1 + index
        following = base + 1 + ((index + 1) % segments)
        triangles.extend([(base, current, following), (bottom, following, current)])


def build_elements(pbf_path, out_dir, clip_geometry=None, tile_size=256, out_format="b3dm", building_footprints=None):
    """Build per-category tilesets from OSM data clipped to WGS84 clip_geometry."""
    if out_format not in {"b3dm", "glb"}:
        raise ValueError("out_format must be b3dm or glb")
    if not math.isfinite(tile_size) or tile_size <= 0:
        raise ValueError("tile_size must be positive")
    extent, relation_outer_ways = _input_extent(pbf_path)
    if clip_geometry is None:
        clip_geometry = extent
    else:
        clip_geometry = _polygonal(clip_geometry).intersection(extent)
    if clip_geometry.is_empty:
        return {"features": 0, "feature_count": 0, "tiles": 0, "category_counts": {},
                "metadata": None, "tileset": None, "category_tilesets": {},
                "estimated_widths": 0, "estimated_bridge_heights": 0}
    west, south, east, north = clip_geometry.bounds
    lon0, lat0 = (west + east) / 2, (south + north) / 2
    crs = CRS.from_proj4(f"+proj=aeqd +lat_0={lat0} +lon_0={lon0} +datum=WGS84 +units=m")
    project = Transformer.from_crs(4326, crs, always_xy=True)
    inverse = Transformer.from_crs(crs, 4326, always_xy=True)
    metric_clip = _metric_geometry(clip_geometry, project)
    if building_footprints:
        buildings = unary_union([_polygonal(_metric_geometry(g, project)) for g in building_footprints])
    else:
        buildings = GeometryCollection()
    stats = Counter()
    features = []
    factory = osmium.geom.WKBFactory()
    relation_ids = set()

    class Handler(osmium.SimpleHandler):
        def _add(self, tags, geometry, source):
            kind = _kind(tags)
            if kind is None:
                return
            height = _height(tags, stats)
            if height is None:
                return
            centerline = _metric_geometry(geometry, project) if kind in {"road", "rail"} else None
            point_model = isinstance(geometry, Point) and kind in {"tree", "facility", "transit", "parking", "sport"}
            if isinstance(geometry, Point):
                geom = _metric_geometry(geometry, project).intersection(metric_clip)
            else:
                geom = _feature_geometry(kind, geometry, tags, project, metric_clip, stats)
            if geom is None or geom.is_empty:
                return
            if buildings and not point_model:
                geom = _polygonal(geom.difference(buildings))
                if geom.is_empty:
                    return
            facility_type = (_facility_type(tags) if kind == "facility" else
                             _transit_type(tags) if kind == "transit" else kind if kind in {"parking", "sport"} else None)
            facility_buffer = _facility_radius(facility_type) if point_model and facility_type else 0
            if point_model and not metric_clip.covers(geom.buffer(1.4 if kind == "tree" else facility_buffer)):
                stats["boundary_points_omitted"] += 1
                return
            if buildings and point_model and buildings.intersects(
                    geom.buffer(1.4 if kind == "tree" else facility_buffer)):
                stats["building_occluded_points"] += 1
                return
            if height == 0.15:
                height = {"green": 0.04, "water": 0.06, "waterway": 0.06, "paved": 0.08, "road": 0.025, "rail": 0.16, "sport": 0.09, "parking": 0.10, "transit": 0.35}.get(kind, height)
            if point_model and kind == "sport":
                stats["point_sport_models_estimated"] += 1
            features.append((kind, geom, height, source, facility_type, tags, centerline))
            stats[kind] += 1

        def way(self, way):
            if not all(node.location.valid() for node in way.nodes):
                stats["missing_node_locations"] += 1
                return
            tags = dict(way.tags)
            kind = _kind(tags)
            if kind is None or kind in {"tree", "facility"}:
                return
            polygonal_kind = kind in AREA_KINDS
            closed = len(way.nodes) >= 4 and way.nodes[0].ref == way.nodes[-1].ref
            if polygonal_kind and closed:
                return
            if kind == "water" and tags.get("waterway"):
                tags = {**tags, "natural": "", "waterway": "river"}
            elif kind not in {"road", "rail", "waterway", "transit"}:
                return
            try:
                geometry = from_wkb(factory.create_linestring(way))
                self._add(tags, geometry, f"way/{way.id}")
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

        def node(self, node):
            tags = dict(node.tags)
            if not node.location.valid() or _kind(tags) not in {"tree", "facility", "transit", "sport", "parking"}:
                return
            try:
                self._add(tags, Point(node.location.lon, node.location.lat), f"node/{node.id}")
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

        def area(self, area):
            tags = dict(area.tags)
            kind = _kind(tags)
            if kind not in AREA_KINDS:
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
                if is_relation:
                    relation_ids.add(source_id)
                self._add(tags, geometry, f"{'relation' if is_relation else 'way'}/{source_id}")
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

    Handler().apply_file(str(pbf_path), locations=True, idx="flex_mem")
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    if not features:
        return {**dict(stats), "features": 0, "feature_count": 0, "tiles": 0,
                "category_counts": {}, "metadata": None, "tileset": None, "category_tilesets": {},
                "crs": crs.to_string(), "estimated_widths": stats["width_estimates"],
                "estimated_bridge_heights": stats["bridge_height_estimates"]}

    grouped = defaultdict(list)
    for feature_index, (kind, geometry, _height_value, _source, _facility_type_value, _tags, _centerline) in enumerate(features):
        bounds = geometry.bounds
        key = (kind, math.floor(((bounds[0] + bounds[2]) / 2) / tile_size),
               math.floor(((bounds[1] + bounds[3]) / 2) / tile_size))
        grouped[key].append(feature_index)

    children = []
    category_children = defaultdict(list)
    metadata_features = []
    tile_number = 0
    for (kind, _cell_x, _cell_y), indexes in sorted(grouped.items()):
        vertices, triangles, vertex_colors = [], [], []
        for feature_index in indexes:
            feature_kind, geometry, height, source, facility_type, tags, centerline = features[feature_index]
            if isinstance(geometry, Point):
                point = geometry.representative_point()
                x, y = point.x, point.y
                if feature_kind == "tree":
                    _append_tree(vertices, triangles, x, y)
                    height = 5.0
                else:
                    height = _append_facility(vertices, triangles, x, y, facility_type, vertex_colors,
                                              sport_type=tags.get("sport"))
                radius = 1.4 if feature_kind == "tree" else _facility_radius(facility_type)
                rendered_geometry = Point(x, y).buffer(radius)
            else:
                rendered_geometry = geometry
                if feature_kind == "road":
                    height = _append_road(vertices, triangles, centerline, geometry, height, tags, vertex_colors)
                elif feature_kind == "rail":
                    height = _append_rail(vertices, triangles, centerline, geometry, height, tags, vertex_colors)
                elif feature_kind == "sport":
                    _append_sport(vertices, triangles, geometry, height, vertex_colors)
                elif feature_kind == "parking":
                    _append_polygon(vertices, triangles, geometry, height)
                    vertex_colors.extend([COLORS["parking"]] * (len(vertices) - len(vertex_colors)))
                    west, south, east, north = geometry.bounds
                    lines = []
                    for row in np.arange(south + 1, north, 11):
                        for column in np.arange(west + 1, east, 2.5):
                            lines.append(LineString([(column, row), (column, row + 5)]).buffer(0.06))
                    if lines:
                        start = len(vertices)
                        _append_polygon(vertices, triangles, unary_union(lines).intersection(geometry), height + 0.015)
                        vertex_colors.extend([(0.93, 0.93, 0.86)] * (len(vertices) - start))
                elif feature_kind == "transit":
                    _append_solid(vertices, triangles, geometry, max(0.05, height - 0.3), height,
                                  vertex_colors, COLORS["transit"])
                elif isinstance(geometry, (Polygon, MultiPolygon)):
                    _append_polygon(vertices, triangles, geometry, height)
            vertex_colors.extend([COLORS[kind]] * (len(vertices) - len(vertex_colors)))
            metadata_geom = _metric_geometry(rendered_geometry, inverse)
            source_type, source_id = source.split("/", 1)
            metadata_features.append({"type": "Feature", "geometry": mapping(metadata_geom),
                                     "properties": {"source": source, "source_type": source_type,
                                                    "source_id": source_id, "category": feature_kind,
                                                     **{key: tags[key] for key in ("name", "ref", "railway", "sport", "parking", "bridge", "layer", "gauge", "highway", "lanes", "width", "surface", "oneway", "maxspeed") if key in tags},
                                                     **({"geometry_estimated": True} if feature_kind == "sport" and source.startswith("node/") else {}),
                                                    **({"facility_type": facility_type} if facility_type else {}),
                                                    "height_m": float(height)}})
        if not triangles:
            continue
        positions_metric = np.asarray(vertices, dtype=np.float64)
        lon, lat = inverse.transform(positions_metric[:, 0], positions_metric[:, 1])
        positions = ecef(np.asarray(lon), np.asarray(lat), positions_metric[:, 2])
        center_lon, center_lat = float(np.mean(lon)), float(np.mean(lat))
        center = ecef(center_lon, center_lat, 0.0)
        relative = (positions - center).astype(np.float32)
        indices = np.asarray(triangles, dtype=np.uint32)
        normals = _vertex_normals(positions, indices).astype(np.float32)
        colors = np.asarray(vertex_colors, dtype=np.float32)
        name = f"{kind}_{tile_number:05d}.{out_format}"
        content_path = output / name
        if out_format == "b3dm":
            write_b3dm(content_path, relative, normals, np.zeros(len(vertices), dtype=np.float32), indices,
                       center, [float(positions_metric[:, 2].max())], textures=None)
        else:
            write_glb(content_path, relative, normals, np.zeros(len(vertices), dtype=np.uint32), indices,
                      center, [float(positions_metric[:, 2].max())], textures=None)
        _attach_vertex_colors(content_path, colors)
        tile_region = [math.radians(float(np.min(lon))), math.radians(float(np.min(lat))),
                       math.radians(float(np.max(lon))), math.radians(float(np.max(lat))),
                       float(positions_metric[:, 2].min()) - 0.01,
                       float(positions_metric[:, 2].max()) + 0.01]
        child = {"boundingVolume": {"region": tile_region}, "geometricError": max(1.0, tile_size / 2),
                 "refine": "ADD", "content": {"uri": name},
                 "extras": {"category": kind, "featureCount": len(indexes)}}
        children.append(child)
        category_children[kind].append(child)
        tile_number += 1

    root_region = [min(child["boundingVolume"]["region"][i] for child in children)
                   if i in {0, 1, 4} else max(child["boundingVolume"]["region"][i] for child in children)
                   for i in range(6)]
    tileset = {"asset": {"version": "1.1" if out_format == "glb" else "1.0", "generator": "osm_scene_elements"},
               "geometricError": max(1.0, tile_size),
               "root": {"boundingVolume": {"region": root_region}, "geometricError": max(1.0, tile_size),
                        "refine": "ADD", "children": children}}
    (output / "tileset.json").write_text(json.dumps(tileset, indent=2), encoding="utf-8")
    for kind, category_tiles in category_children.items():
        category_tileset = {"asset": tileset["asset"], "geometricError": tileset["geometricError"],
                            "root": {"boundingVolume": {"region": root_region},
                                     "geometricError": tileset["geometricError"], "refine": "ADD",
                                     "children": category_tiles}}
        (output / f"{kind}.tileset.json").write_text(json.dumps(category_tileset, indent=2), encoding="utf-8")
    (output / "element_metadata.geojson").write_text(json.dumps(
        {"type": "FeatureCollection", "features": metadata_features}, ensure_ascii=False), encoding="utf-8")
    counts = dict(Counter(kind for kind, *_ in features))
    dict.update(stats, {"features": len(features), "feature_count": len(features), "tiles": tile_number,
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
    return dict(stats)
