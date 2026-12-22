"""Deterministic, dependency-light vegetation PNGs shared by export and preview."""
from functools import lru_cache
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
def tinted_plant_texture(kind, color):
    """Apply the exported linear vertex tint and alpha mask for a Tk PNG preview."""
    data = plant_texture(kind)
    size = struct.unpack_from(">I", data, 16)[0]
    offset, compressed = 8, bytearray()
    while offset < len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        if data[offset + 4:offset + 8] == b"IDAT":
            compressed.extend(data[offset + 8:offset + 8 + length])
        offset += length + 12
    rows = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8).reshape(size, size * 4 + 1)
    rgba = rows[:, 1:].reshape(size, size, 4).copy()
    srgb = rgba[:, :, :3].astype(float) / 255
    tint = np.asarray(color, dtype=float)
    linear = np.where(srgb <= .04045, srgb / 12.92, ((srgb + .055) / 1.055) ** 2.4)
    linear_tint = np.where(tint <= .04045, tint / 12.92, ((tint + .055) / 1.055) ** 2.4)
    multiplied = linear * linear_tint
    colored = np.where(multiplied <= .0031308, multiplied * 12.92,
                       1.055 * multiplied ** (1 / 2.4) - .055)
    rgba[:, :, :3] = np.rint(np.clip(colored, 0, 1) * 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(rgba[:, :, 3] >= .45 * 255, 255, 0)
    return _png(rgba)


@lru_cache(maxsize=1)
def grass_texture():
    """Return seamless natural grass with broad patches and fine blade detail."""
    size = 256
    rng = np.random.default_rng(69431)
    yy, xx = np.mgrid[:size, :size]
    x, y = 2 * math.pi * xx / (size - 1), 2 * math.pi * yy / (size - 1)
    patch = np.zeros((size, size))
    detail = np.zeros_like(patch)
    for frequency, amplitude, count in ((1, 12, 8), (3, 6, 12), (9, 2.5, 18), (25, 1.1, 22)):
        for _ in range(count):
            fx, fy = rng.integers(-frequency, frequency + 1, 2)
            wave = np.sin(x * fx + y * fy + rng.uniform(0, 2 * math.pi)) * amplitude / math.sqrt(count)
            if frequency < 9:
                patch += wave
            else:
                detail += wave
    rgba = np.empty((size, size, 4), dtype=np.uint8)
    base = np.stack((75 + patch * 1.1 + detail, 105 + patch + detail,
                     43 + patch * .65 + detail * .6), axis=-1)
    rgba[:, :, :3] = np.clip(base, 0, 255).astype(np.uint8)
    rgba[:, :, 3] = 255
    # Wrapped strokes preserve the tiling across every edge.
    for _ in range(5700):
        sx, sy = rng.integers(0, size - 1, 2)
        length = int(rng.integers(2, 7))
        lean = rng.uniform(-.6, .6)
        dry = rng.random() < .045
        color = np.asarray((142, 132, 75) if dry else (66, 98, 39)) + rng.integers(-15, 20)
        for step in range(length):
            px, py = int(sx + step * lean) % (size - 1), (sy - step) % (size - 1)
            rgba[py, px, :3] = np.clip(color + step * 2, 0, 255)
    rgba[-1] = rgba[0]
    rgba[:, -1] = rgba[:, 0]
    return _png(rgba)
