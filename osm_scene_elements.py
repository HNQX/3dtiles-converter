"""Build clipped non-building OSM geometry as per-category 3D Tiles."""
from collections import Counter, defaultdict
from functools import lru_cache
import json
import heapq
import math
import struct
import zlib
from pathlib import Path

import numpy as np
import osmium
from pyproj import CRS, Transformer
from shapely import intersects, constrained_delaunay_triangles, from_wkb, get_parts, transform as transform_geometry, STRtree
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon, mapping, box
from shapely.ops import split, substring, unary_union

from build_3dtiles import ecef
from tree_styles import (TREE_PALETTES, TREE_STYLES, PLANT_TYPES, resolve_tree_color,
                         resolve_tree_season, resolve_tree_types,
                         resolve_plant_style, resolve_plant_styles, resolve_plant_types, resolve_grass_style)
from vegetation_textures import plant_texture, grass_texture
from shp_tiles import _vertex_normals, write_b3dm, write_glb

COLORS = {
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
    layered_road = bool(tags.get("highway")) and layer is not None and layer > 0
    if bridge or elevated or layered_road:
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


@lru_cache(maxsize=8)
def _ground_texture(kind):
    """Return a seamless procedural PNG for grass, water, or tinted foliage."""
    if kind == "green_natural":
        return grass_texture()
    if kind.startswith("plant_"):
        return plant_texture(kind.removeprefix("plant_"))
    size = 128 if kind == "foliage" else 64
    pixels = bytearray()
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
        rgba[:, :, :3] = np.clip(shade, 0, 255).astype(np.uint8)[:, :, None]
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
                ripple = (math.sin(phase_x * 3 + math.sin(phase_y * 2) * 0.5) * 10
                          + math.sin(phase_y * 7 + phase_x * 2) * 3)
                glint = max(0, math.sin(phase_x * 5 + phase_y * 2)) * 12
                pixels.extend((max(0, min(255, int(37 + ripple * 0.35))),
                               max(0, min(255, int(113 + ripple + glint))),
                               max(0, min(255, int(158 + ripple + glint))), 255))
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
    for texture_kind in dict.fromkeys(item[2] for item in texture_ranges):
        normalized_kind = "water" if texture_kind == "waterway" else texture_kind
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
        texture_materials[texture_kind] = len(document["materials"])
        document["materials"].append({
            "name": normalized_kind + "_surface",
            "pbrMetallicRoughness": {
                "baseColorTexture": {"index": texture_id},
                "baseColorFactor": [1, 1, 1, 1], "metallicFactor": 0,
                "roughnessFactor": 0.88 if sprite or normalized_kind in {"green", "green_natural", "foliage"} else 0.32},
            "doubleSided": True,
            **({"alphaMode": "MASK", "alphaCutoff": 0.45} if sprite else {})})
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
    for start, end, texture_kind in texture_ranges:
        vertex_texture_materials[start:end] = texture_materials[texture_kind]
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


def _append_polygon(vertices, triangles, polygon, height, colors=None, texture_kind=None, texture_ranges=None):
    color = (1.0, 1.0, 1.0) if texture_kind is not None else COLORS["green"]
    for part in ([polygon] if isinstance(polygon, Polygon) else polygon.geoms):
        for coords in _triangles(part):
            base = len(vertices)
            vertices.extend((x, y, height) for x, y in coords)
            triangles.append((base, base + 1, base + 2))
            if colors is not None and texture_kind is not None:
                colors.extend([color] * len(coords))
            if texture_ranges is not None and texture_kind is not None:
                texture_ranges.append((base, base + len(coords), texture_kind))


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
                    smooth = fraction * fraction * (3.0 - 2.0 * fraction)
                    return start_height + (end_height - start_height) * smooth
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


def _profile_segments(polygon, centerline, profile, max_segment=2.0):
    """Split changing ramps using balanced cuts and prune disjoint pieces."""
    polygon = _polygonal(polygon)
    pieces = [polygon] if isinstance(polygon, Polygon) else list(polygon.geoms)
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
        return pieces

    merged_intervals = []
    for start, end in sorted(intervals):
        if merged_intervals and start <= merged_intervals[-1][1]:
            merged_intervals[-1] = (merged_intervals[-1][0], max(end, merged_intervals[-1][1]))
        else:
            merged_intervals.append((start, end))

    distances = sorted({value for start, end in merged_intervals
                        for value in (start, end, *np.arange(start + max_segment, end, max_segment))
                        if 0 < value < length})
    cuts = []
    cut_bounds = []
    for distance in distances:
        point = centerline.interpolate(distance)
        before = centerline.interpolate(max(0.0, distance - 0.1))
        after = centerline.interpolate(min(length, distance + 0.1))
        dx, dy = after.x - before.x, after.y - before.y
        tangent_length = math.hypot(dx, dy) or 1.0
        normal_x, normal_y = -dy / tangent_length, dx / tangent_length
        cut = LineString([(point.x - normal_x * 100000, point.y - normal_y * 100000),
                          (point.x + normal_x * 100000, point.y + normal_y * 100000)])
        cuts.append(cut)
        cut_bounds.append(cut.bounds)

    cut_bounds = np.asarray(cut_bounds, dtype=float).reshape(-1, 4)
    cuts = np.asarray(cuts, dtype=object)
    result = []
    for part in pieces:
        min_x, min_y, max_x, max_y = part.bounds
        relevant = [index for index, bounds in enumerate(cut_bounds)
                    if bounds[2] >= min_x and bounds[0] <= max_x
                    and bounds[3] >= min_y and bounds[1] <= max_y]
        pending = [(part, np.asarray(relevant, dtype=np.intp))]
        while pending:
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
            for fragment in split(section, cuts[cut_index]).geoms:
                if isinstance(fragment, Polygon) and not fragment.is_empty:
                    pending.append((fragment, remaining))
    return result


def _append_profile_solid(vertices, triangles, polygon, centerline, profile, colors, color, thickness=0.45):
    """Triangulate ramp sections and extrude only their exterior boundary."""
    polygon = _polygonal(polygon)
    boundary = polygon.boundary

    @lru_cache(maxsize=None)
    def elevation(x, y):
        return _profile_value(centerline, (x, y), profile)

    start = len(vertices)
    for part in _profile_segments(polygon, centerline, profile):
        for coords in _triangles(part):
            base = len(vertices)
            vertices.extend((x, y, elevation(x, y)) for x, y in coords)
            triangles.append((base, base + 1, base + 2))
        for ring in (part.exterior, *part.interiors):
            coords = list(ring.coords)
            for a, b in zip(coords, coords[1:]):
                if not boundary.covers(LineString([a, b])):
                    continue
                top_a = elevation(a[0], a[1])
                top_b = elevation(b[0], b[1])
                base = len(vertices)
                vertices.extend([(a[0], a[1], max(0.0, top_a - thickness)),
                                 (b[0], b[1], max(0.0, top_b - thickness)),
                                 (b[0], b[1], top_b), (a[0], a[1], top_a)])
                triangles.extend([(base, base + 1, base + 2), (base, base + 2, base + 3)])
    colors.extend([color] * (len(vertices) - start))



def _road_junction_masks(features, road_records):
    """Clear markings at shared-node junctions on the same road level."""
    nodes = defaultdict(list)
    for index, feature in enumerate(features):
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


def _append_road(vertices, triangles, centerline, footprint, height, tags, colors,
                 profile=None, marking_mask=None):
    """Build a clipped road deck with metric lane markings and bridge supports."""
    vertex_start = len(vertices)
    centerline = centerline.intersection(footprint.buffer(1.0))
    if centerline.geom_type != "LineString":
        tops = [_append_road(vertices, triangles, part,
                             footprint.intersection(part.buffer(ROAD_WIDTH.get(tags.get("highway"), 3.5))),
                             height, tags, colors, profile, marking_mask)
                for part in getattr(centerline, "geoms", ()) if part.geom_type == "LineString"]
        return max(tops, default=height)

    road_type = tags.get("highway", "road")
    surface = ROAD_COLORS.get(road_type, COLORS["road"])
    deck_top = height + (0.28 if height > 1 else 0.12)
    is_bridge = tags.get("bridge") not in (None, "no", "false", "0") or tags.get("location") in {"overground", "elevated"}
    if profile:
        _append_profile_solid(vertices, triangles, footprint, profile["line"], profile["ends"],
                              colors, surface)
    elif is_bridge:
        _append_solid(vertices, triangles, footprint, max(0.0, deck_top - 0.45), deck_top,
                      colors, surface)
    else:
        _append_solid(vertices, triangles, footprint, 0.0, deck_top, colors, surface)

    if profile and len(vertices) > vertex_start:
        deck_top = max(vertex[2] for vertex in vertices[vertex_start:])
    if road_type in {"footway", "path", "cycleway", "track", "pedestrian", "steps"}:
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
                    for distance in np.arange(3.0, part.length, 12.0):
                        dash = substring(part, distance, min(distance + 3.0, part.length))
                        markings.append(dash.buffer(0.075, cap_style="flat").intersection(footprint))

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

            for part in _profile_segments(marking_geometry, profile["line"], profile["ends"]):
                for coords in _triangles(part):
                    base = len(vertices)
                    vertices.extend((x, y, marking_elevation(x, y))
                                    for x, y in coords)
                    triangles.append((base, base + 1, base + 2))
        else:
            _append_polygon(vertices, triangles, marking_geometry, deck_top + 0.012)
        colors.extend([marking_color] * (len(vertices) - start))

    if height > 1:
        for distance in np.arange(14.0, centerline.length, 30.0):
            point = centerline.interpolate(distance)
            pier = point.buffer(0.65, quad_segs=5).intersection(footprint)
            if not pier.is_empty:
                pier_top = (_profile_value(profile["line"], point.coords[0], profile["ends"]) - 0.28
                            if profile else height - 0.28)
                if pier_top > 0.15:
                    _append_solid(vertices, triangles, pier, 0.0, pier_top,
                                  colors, (0.57, 0.58, 0.56))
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


def _append_tree_crown(vertices, triangles, x, y, rx, ry, profile, color, colors, rng):
    """Append a closed crown from ascending (height, relative radius) rings."""
    segments = 12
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
    """Append three crossed cards, with glTF double-sided material and exact UVs."""
    if plant_type not in {"tree", "shrub", "flowers"}:
        raise ValueError("Unknown plant type: " + str(plant_type))
    season = resolve_tree_season(season)
    color_mode = resolve_tree_color(color_mode)
    rng = np.random.default_rng(seed)
    scale = rng.uniform(.9, 1.1)
    width, height = {"tree": (4.6, 7.2), "shrub": (2.3, 1.8),
                     "flowers": (1.1, .85)}[plant_type]
    width, height = width * scale, height * scale
    palette_season = season
    if season == "random":
        mixed_seed = zlib.crc32(("season:" + str(seed)).encode("utf-8"))
        palette_season = ("spring", "summer", "autumn")[mixed_seed % 3]
    if color_mode != "season":
        palette_season = {"green": "summer", "yellow_green": "spring", "yellow": "autumn"}[color_mode]
    # A broadleaf sprite uses the same seasonal colors for every mesh-tree selection.
    palette = TREE_PALETTES["round"][palette_season]
    color = (1., 1., 1.) if plant_type == "flowers" else palette[seed % len(palette)]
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
        texture_ranges.append((start, start + 4, "plant_" + plant_type))
    return height + .16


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

    def crown(dx, dy, rx, ry, bottom, top, profile=None):
        nonlocal palette_index
        color = palette[palette_index % len(palette)]
        palette_index += 1
        profile = profile or ((0, 0), (.12, .55), (.32, .9), (.55, 1),
                              (.78, .84), (.94, .43), (1, 0))
        rings = [(bottom + (top - bottom) * level, radius) for level, radius in profile]
        crown_start = len(vertices)
        _append_tree_crown(vertices, triangles, dx, dy, rx, ry, rings,
                           color, colors, rng)
        if texture_ranges is not None:
            texture_ranges.append((crown_start, len(vertices), "foliage"))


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
        crown(0, 0, 1.65, 1.55, 3.2, 6.0)
        for index in range(7):
            angle = 2 * math.pi * index / 7
            crown(1.28 * math.cos(angle), 1.28 * math.sin(angle), .6, .6,
                  1.3 + rng.uniform(0, .3), 5.1)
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
        spacing = 7.5
        first_x = math.ceil(min_x / spacing) * spacing
        first_y = math.ceil(min_y / spacing) * spacing
        for column, x in enumerate(np.arange(first_x, max_x, spacing)):
            for row, y in enumerate(np.arange(first_y, max_y, spacing)):
                seed = zlib.crc32(f"understory:{source}:{column}:{row}".encode("utf-8"))
                rng = np.random.default_rng(seed)
                center = Point(float(x + rng.uniform(-2.0, 2.0)), float(y + rng.uniform(-2.0, 2.0)))
                if not planting_area.covers(center):
                    continue
                cluster = center.buffer(float(rng.uniform(1.8, 3.0)))
                if obstacle_tree is not None and len(obstacle_tree.query(cluster, predicate="intersects")):
                    continue
                plant_type = understory_pool[seed % len(understory_pool)]
                offsets = []
                for _ in range(12 if plant_type == "shrub" else 24):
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
                if len(offsets) < 3:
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
                   plant_style="mesh", plant_types=None, grass_style="natural"):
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
            if building_tree is not None and not point_model and not _subway_station(tags) and (
                    kind in {"green", "paved", "sport", "parking", "transit"}
                    or (kind == "rail" and tags.get("railway") != "subway")):
                nearby_buildings = building_tree.query(geom)
                if len(nearby_buildings):
                    local_buildings = unary_union([building_geometries[index] for index in nearby_buildings])
                    geom = _polygonal(geom.difference(local_buildings))
                    if geom.is_empty:
                        return
            facility_type = (_facility_type(tags) if kind == "facility" else
                             _transit_type(tags) if kind == "transit" else kind if kind in {"parking", "sport"} else None)
            facility_buffer = _facility_radius(facility_type) if point_model and facility_type else 0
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
                                  and _number(tags.get("layer")) > 0))
                    road_records[source] = (refs, offsets, bridge)
            except (RuntimeError, ValueError, TypeError):
                stats["geometry_assembly_failures"] += 1

        def node(self, node):
            tags = dict(node.tags)
            if (_subway_station(tags) and tags.get("wikidata")
                    and node.location.valid()):
                subway_station_nodes[tags["wikidata"]] = (
                    tags.get("name"), Point(node.location.lon, node.location.lat))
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

    Handler().apply_file(str(pbf_path), locations=True, idx="flex_mem")
    features = _scatter_green_trees(features, building_geometries, stats)
    features = _scatter_green_understory(features, building_geometries, stats, plant_pool)
    # Carry bridge approaches over the complete OSM road-node graph.
    road_graph = defaultdict(list)
    bridge_nodes = {}
    bridge_features = {}
    road_features = {}
    for index, feature in enumerate(features):
        kind, geometry, height, source, facility_type, tags, centerline, _ = feature
        if kind != "road" or source not in road_records:
            continue
        refs, offsets, bridge = road_records[source]
        if bridge:
            deck = height + (0.28 if height > 1 else 0.12)
            bridge_features[index] = (refs, offsets, deck)
            for ref, offset in zip(refs, offsets):
                bridge_nodes[ref] = max(bridge_nodes.get(ref, 0.0), deck)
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
    for origin, deck in bridge_nodes.items():
        ramp_length = max(35.0, (deck - 0.145) * 25.0)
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
                if other in bridge_nodes and other != origin:
                    if candidate < ramp_length:
                        targets[other] = min(targets.get(other, math.inf), candidate)
                    continue
                if candidate < distances.get(other, math.inf) and candidate < ramp_length:
                    distances[other] = candidate
                    heapq.heappush(queue, (candidate, other))
        target_heights = tuple((bridge_nodes[ref], distance)
                               for ref, distance in targets.items()
                               if bridge_nodes[ref] != deck and distance > 0)
        for index in touched:
            refs, offsets = road_features[index]
            reachable = [(offset, distances[ref]) for ref, offset in zip(refs, offsets)
                         if ref in distances]
            reachable_offsets, node_distances = zip(*reachable)
            ramps[index].append((reachable_offsets, node_distances, deck,
                                 ramp_length, target_heights))
    for index, contributions in ramps.items():
        feature = features[index]
        features[index] = (*feature[:7], {
            "line": feature[6],
            "ends": {"ground": 0.145, "ramps": contributions},
        })

    bridge_transition_features = 0
    for index, (refs, offsets, deck) in bridge_features.items():
        samples = {}
        for ref, offset in zip(refs, offsets):
            node_deck = bridge_nodes[ref]
            samples[offset] = max(samples.get(offset, -math.inf), node_deck)
        ordered_samples = tuple(sorted((float(offset), float(node_deck))
                                       for offset, node_deck in samples.items()))
        if any(node_deck > deck + 0.05 for _, node_deck in ordered_samples):
            feature = features[index]
            features[index] = (*feature[:7], {
                "line": feature[6],
                "ends": {"samples": ordered_samples},
            })
            bridge_transition_features += 1
    stats["bridge_level_transition_features"] = bridge_transition_features

    junction_masks = _road_junction_masks(features, road_records)
    output = Path(out_dir)
    output.mkdir(parents=True, exist_ok=True)
    if not features:
        return {**dict(stats), "features": 0, "feature_count": 0, "tiles": 0,
                "category_counts": {}, "metadata": None, "tileset": None, "category_tilesets": {},
                "crs": crs.to_string(), "estimated_widths": stats["width_estimates"],
                "estimated_bridge_heights": stats["bridge_height_estimates"],
                "plant_style": plant_style, "plant_types": list(plant_pool),
                "grass_style": grass_style}

    grouped = defaultdict(list)
    for feature_index, (kind, geometry, _height_value, _source, _facility_type_value, _tags, _centerline, _profile) in enumerate(features):
        bounds = geometry.bounds
        key = (kind, math.floor(((bounds[0] + bounds[2]) / 2) / tile_size),
               math.floor(((bounds[1] + bounds[3]) / 2) / tile_size))
        grouped[key].append(feature_index)

    road_features = [feature for feature in features if feature[0] == "road"]
    road_geometries = [feature[1] for feature in road_features]
    road_tree = STRtree(road_geometries) if road_geometries else None

    children = []
    category_children = defaultdict(list)
    metadata_features = []
    tile_number = 0
    for (kind, _cell_x, _cell_y), indexes in sorted(grouped.items()):
        vertices, triangles, vertex_colors, texture_ranges = [], [], [], []
        uv_overrides = []
        for feature_index in indexes:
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
                        height = max(_append_plant_sprite(
                            vertices, triangles, x + dx, y + dy, vertex_colors, texture_ranges,
                            uv_overrides, seed=(tree_seed + index) & 0xffffffff, plant_type=plant_type,
                            season=tree_season, color_mode=tree_color)
                            for index, (dx, dy) in enumerate(offsets))
                    if instance_style == "mesh":
                        mesh_height = _append_tree(vertices, triangles, x, y, vertex_colors,
                                                   seed=tree_seed, tree_type=tree_type,
                                                   season=tree_season, color_mode=tree_color,
                                                   texture_ranges=texture_ranges)
                        height = max(height, mesh_height)
                else:
                    height = _append_facility(vertices, triangles, x, y, facility_type, vertex_colors,
                                              sport_type=tags.get("sport"))
                radius = 2.0 if feature_kind == "tree" else _facility_radius(facility_type)
                if feature_kind == "tree" and instance_style == "billboard":
                    sprite_radius = {"tree": 2.53, "shrub": 1.27, "flowers": .61}[plant_type]
                    radius = sprite_radius + (2.2 if is_understory else 0.0)
                rendered_geometry = Point(x, y).buffer(radius)
            else:
                rendered_geometry = geometry
                if feature_kind == "road":
                    height = _append_road(vertices, triangles, centerline, geometry, height, tags,
                                          vertex_colors, profile, junction_masks.get(feature_index))
                elif feature_kind == "rail":
                    height = _append_rail(vertices, triangles, centerline, geometry, height, tags, vertex_colors)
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
                elif feature_kind == "transit":
                    _append_solid(vertices, triangles, geometry, max(0.05, height - 0.3), height,
                                  vertex_colors, COLORS["transit"])
                elif isinstance(geometry, (Polygon, MultiPolygon)):
                    texture_kind = feature_kind if feature_kind in {"green", "water", "waterway"} else None
                    if texture_kind == "green" and grass_style == "natural":
                        texture_kind = "green_natural"
                    _append_polygon(vertices, triangles, geometry, height, vertex_colors, texture_kind, texture_ranges)
            vertex_colors.extend([COLORS[kind]] * (len(vertices) - len(vertex_colors)))
            metadata_geom = _metric_geometry(rendered_geometry, inverse)
            source_type, source_id = source.split("/", 1)
            properties = {"source": source, "source_type": source_type,
                          "source_id": source_id, "category": feature_kind,
                          **{key: tags[key] for key in ("name", "ref", "railway", "sport", "parking", "bridge", "layer", "gauge", "highway", "lanes", "width", "surface", "oneway", "maxspeed") if key in tags},
                          **({"geometry_estimated": True} if feature_kind == "sport" and source.startswith("node/") else {}),
                          **({"geometry_estimated": True, "tree_source": "park_scatter"} if source.startswith("generated_tree/") else {}),
                          **({"facility_type": facility_type} if facility_type else {}),
                          "height_m": float(height)}
            if feature_kind == "green":
                properties["grass_style"] = grass_style
            if feature_kind == "tree":
                if instance_style == "mesh":
                    properties.update(tree_type=tree_type, tree_type_name=TREE_STYLES[tree_type])
                else:
                    properties.update(tree_type=plant_type, tree_type_name=PLANT_TYPES[plant_type])
                if source.startswith("generated_understory/"):
                    properties.update(plant_cluster=True, cluster_size=len(offsets), geometry_estimated=True)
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
        normals = _vertex_normals(positions, indices).astype(np.float32)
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
    return dict(stats)
