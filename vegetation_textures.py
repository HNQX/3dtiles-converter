"""Deterministic, dependency-light vegetation PNGs shared by export and preview."""
from functools import lru_cache
from pathlib import Path
import math
import struct
import zlib

import numpy as np


def _png(rgba):
    height, width = rgba.shape[:2]
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff))
    rows = b"".join(b"\0" + row.tobytes() for row in rgba)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def _ellipse(image, cx, cy, rx, ry, angle, color):
    radius = max(rx, ry) + 1
    x0, x1 = max(0, int(cx - radius)), min(len(image), int(cx + radius + 1))
    y0, y1 = max(0, int(cy - radius)), min(len(image), int(cy + radius + 1))
    if x0 >= x1 or y0 >= y1:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1]
    dx, dy = xx - cx, yy - cy
    cosine, sine = math.cos(angle), math.sin(angle)
    along = (dx * cosine + dy * sine) / rx
    across = (-dx * sine + dy * cosine) / ry
    coverage = np.clip((1 - along * along - across * across) * 3, 0, 1)
    patch = image[y0:y1, x0:x1]
    mask = coverage > .05
    tones = np.asarray(color[:3]) * (.82 + .18 * np.clip(1 - across, 0, 1))[:, :, None]
    patch[:, :, :3][mask] = np.clip(tones[mask], 0, 255).astype(np.uint8)
    patch[:, :, 3][mask] = np.maximum(patch[:, :, 3][mask], (coverage[mask] * 255).astype(np.uint8))


def _branch(image, start, end, width, tone):
    distance = math.dist(start, end)
    for fraction in np.linspace(0, 1, max(2, int(distance * 1.5))):
        x, y = np.asarray(start) * (1 - fraction) + np.asarray(end) * fraction
        _ellipse(image, x, y, width, width, 0, (tone, tone, tone))


@lru_cache(maxsize=3)
def plant_texture(kind):
    """Return a 256 px transparent plant PNG, with tintable tree/shrub foliage."""
    if kind not in {"tree", "shrub", "flowers"}:
        raise ValueError("Unknown plant type: " + str(kind))
    image = np.zeros((256, 256, 4), dtype=np.uint8)
    rng = np.random.default_rng({"tree": 137, "shrub": 821, "flowers": 1907}[kind])
    if kind == "flowers":
        for _ in range(40):
            x, y = rng.uniform(30, 226), rng.uniform(65, 218)
            base = (128 + (x - 128) * .38, 250)
            # Neutral stems accompany the colored petals in the untinted flower sprite.
            _branch(image, base, (x, y), 1.0, 135)
            for fraction in (.35, .65):
                px, py = np.asarray(base) * (1 - fraction) + np.asarray((x, y)) * fraction
                _ellipse(image, px + 4, py - 2, 7, 2.4, -.6, (142, 169, 116))
            petal = ((250, 220, 145), (231, 163, 201), (235, 233, 217))[int(rng.integers(3))]
            radius = rng.uniform(3.2, 5.0)
            for angle in np.linspace(0, 2 * math.pi, 6)[:-1]:
                _ellipse(image, x + math.cos(angle) * radius, y + math.sin(angle) * radius,
                         radius, radius * .65, angle, petal)
            _ellipse(image, x, y, 2.1, 2.1, 0, (238, 183, 55))
    else:
        root = (128, 252)
        if kind == "tree":
            _branch(image, root, (128, 92), 4.0, 130)
            clusters = []
            for _ in range(34):
                angle = rng.uniform(0, 2 * math.pi)
                radius = math.sqrt(rng.uniform(0, 1))
                x = 128 + math.cos(angle) * radius * 82
                y = 92 + math.sin(angle) * radius * 64
                _branch(image, (128, 170), (x, y), rng.uniform(1.2, 2.8), 145)
                clusters.append((x, y))
            for x, y in clusters:
                for _ in range(30):
                    lx, ly = rng.normal(x, 11), rng.normal(y, 8)
                    tone = int(rng.uniform(158, 255))
                    _ellipse(image, lx, ly, rng.uniform(3, 7), rng.uniform(1.5, 3.2), rng.uniform(0, math.pi), (tone, tone, tone))
        else:
            for x in (92, 112, 128, 146, 165):
                _branch(image, root, (x, rng.uniform(142, 164)), rng.uniform(2.0, 3.0), 132)
            for _ in range(46):
                angle = rng.uniform(0, 2 * math.pi)
                radius = math.sqrt(rng.uniform(0, 1))
                x = 128 + math.cos(angle) * radius * 68
                y = 168 + math.sin(angle) * radius * 37
                tone = int(rng.uniform(158, 255))
                _ellipse(image, x, y, rng.uniform(5, 10), rng.uniform(3.5, 7), rng.uniform(0, math.pi), (tone, tone, tone))
    return _png(image)


@lru_cache(maxsize=48)
def tinted_texture(data, color, alpha_cutoff=.35):
    """Apply an exported linear vertex tint and alpha mask to a filter-0 RGBA PNG."""
    width, height = struct.unpack_from(">II", data, 16)
    offset, compressed = 8, bytearray()
    while offset < len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        if data[offset + 4:offset + 8] == b"IDAT":
            compressed.extend(data[offset + 8:offset + 8 + length])
        offset += length + 12
    rows = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8).reshape(height, width * 4 + 1)
    if np.any(rows[:, 0] != 0):
        raise ValueError("Tinted vegetation PNGs must use the filter-0 RGBA encoding")
    rgba = rows[:, 1:].reshape(height, width, 4).copy()
    srgb = rgba[:, :, :3].astype(float) / 255
    tint = np.asarray(color, dtype=float)
    linear = np.where(srgb <= .04045, srgb / 12.92, ((srgb + .055) / 1.055) ** 2.4)
    linear_tint = np.where(tint <= .04045, tint / 12.92, ((tint + .055) / 1.055) ** 2.4)
    multiplied = linear * linear_tint
    colored = np.where(multiplied <= .0031308, multiplied * 12.92,
                       1.055 * multiplied ** (1 / 2.4) - .055)
    rgba[:, :, :3] = np.rint(np.clip(colored, 0, 1) * 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(rgba[:, :, 3] >= alpha_cutoff * 255, 255, 0)
    return _png(rgba)


def tinted_plant_texture(kind, color):
    """Apply the exported tint and mask to a generated plant texture."""
    return tinted_texture(plant_texture(kind), tuple(color))


# Base, fresh blade and straw colors; mottling strength and straw probability.
_GRASS_PALETTES = {
    "natural": ((73, 107, 38), (74, 112, 35), (151, 139, 69), 1.0, .045),
    "spring": ((89, 133, 38), (96, 146, 37), (177, 170, 84), .95, .03),
    "dry": ((117, 105, 51), (101, 104, 48), (166, 139, 76), 1.2, .68),
    "dense": ((47, 73, 29), (56, 89, 34), (107, 119, 56), .65, .015),
}


@lru_cache(maxsize=16)
def asset_texture(name):
    """Load a bundled photographic vegetation asset without runtime dependencies."""
    path = Path(__file__).resolve().parent / "assets" / "vegetation" / name
    return path.read_bytes()


@lru_cache(maxsize=4)
def grass_texture(style="natural"):
    """Generate a repeatable top-down grass PNG with wrapped blades and patches."""
    if style not in _GRASS_PALETTES:
        raise ValueError(f"Unknown detailed grass style: {style}")
    base, leaf, straw, contrast, straw_chance = _GRASS_PALETTES[style]
    dense = style == "dense"
    # Render a toroidal 255 px core and repeat its first row/column at the edges.
    period = 255
    rng = np.random.default_rng(69431)
    yy, xx = np.mgrid[:period, :period]
    x, y = 2 * math.pi * xx / period, 2 * math.pi * yy / period
    patch = np.zeros((period, period))
    for frequency, amplitude, count in ((2, 14, 12), (5, 8, 12), (12, 5, 16)):
        for _ in range(count):
            fx, fy = rng.integers(-frequency, frequency + 1, 2)
            patch += np.sin(x * fx + y * fy + rng.uniform(0, 2 * math.pi)) * amplitude / math.sqrt(count)
    patch *= contrast
    grain = rng.normal(0, 4.0, patch.shape)
    patch_tint = (1.25, .94, .49) if style == "dry" else (.91, 1, .61)
    rgb = np.asarray(base) + patch[..., None] * patch_tint + grain[..., None]

    count = 9500 if dense else 7100
    sx, sy = rng.integers(0, period, (2, count))
    angle = rng.uniform(0, 2 * math.pi, count)
    length = rng.uniform(1.8, 5.7, count)
    if dense:
        # A mixture of short background blades and longer blades fanning out from tufts.
        tufts = 380
        centers = rng.integers(0, period, (2, tufts))
        tuft = rng.integers(0, tufts, count // 2)
        sx[:len(tuft)], sy[:len(tuft)] = centers[:, tuft] + rng.integers(-3, 4, (2, len(tuft)))
        length[:len(tuft)] = rng.uniform(4.2, 12.5, len(tuft))
    is_straw = rng.random(count) < straw_chance
    pigment = np.where(is_straw[:, None], straw, leaf)
    shade = patch[sy % period, sx % period] * .75 + rng.normal(0, 13, count)
    bend = rng.uniform(-.65, .65, count)
    # Paint complete blades in order so nearer blades occlude earlier strokes.
    for i in range(count):
        steps = np.linspace(0, 1, math.ceil(length[i] * 1.4))
        arc = angle[i] + steps * bend[i]
        px = np.rint(sx[i] + steps * length[i] * np.cos(arc)).astype(int) % period
        py = np.rint(sy[i] + steps * length[i] * np.sin(arc)).astype(int) % period
        color = pigment[i] + shade[i] + (18 * steps - 7)[:, None]
        rgb[py, px] = .28 * rgb[py, px] + .72 * color
    rgba = np.full((period + 1, period + 1, 4), 255, dtype=np.uint8)
    rgba[:-1, :-1, :3] = np.clip(rgb, 0, 255).astype(np.uint8)
    rgba[-1] = rgba[0]
    rgba[:, -1] = rgba[:, 0]
    return _png(rgba)
