"""Tk Canvas preview of the same tree mesh used by the OSM scene builder."""

import base64
import tkinter as tk
from tkinter import ttk

import numpy as np

from tree_styles import (GRASS_STYLES, PLANT_TYPES, TREE_COLOR_MODES, TREE_SEASONS,
                         TREE_STYLES, resolve_grass_style)


def build_preview_mesh(tree_type, season="summer", color_mode="season"):
    """Generate one deterministic example with the production tree builder."""
    from osm_scene_elements import _append_tree

    vertices, triangles, colors = [], [], []
    _append_tree(vertices, triangles, 0, 0, colors, seed=0,
                 tree_type=tree_type, season=season, color_mode=color_mode)
    return (np.asarray(vertices, dtype=float), np.asarray(triangles, dtype=int),
            np.asarray(colors, dtype=float))


def project_preview_mesh(vertices, triangles, colors, width, height):
    """Return fitted, depth-sorted Canvas polygons with directional lighting."""
    right = np.array([0.8, 0.6, 0.0])
    up = np.array([-0.18, 0.24, np.sqrt(0.91)])
    toward_viewer = np.cross(right, up)
    projected = np.column_stack((vertices @ right, -(vertices @ up)))
    lower, upper = projected.min(axis=0), projected.max(axis=0)
    extent = np.maximum(upper - lower, 1e-6)
    scale = min(max(width - 64, 1) / extent[0], max(height - 64, 1) / extent[1])
    projected = (projected - (lower + upper) / 2) * scale + (width / 2, height / 2)

    faces = vertices[triangles]
    normals = np.cross(faces[:, 1] - faces[:, 0], faces[:, 2] - faces[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
    light = np.array([-0.4, -0.6, 0.7])
    light /= np.linalg.norm(light)
    brightness = 0.58 + 0.42 * np.clip(normals @ light, 0, 1)
    face_colors = np.clip(colors[triangles].mean(axis=1) * brightness[:, None], 0, 1)
    depths = faces.mean(axis=1) @ toward_viewer
    polygons = []
    for index in np.argsort(depths, kind="stable"):
        red, green, blue = np.rint(face_colors[index] * 255).astype(int)
        fill = f"#{red:02x}{green:02x}{blue:02x}"
        polygons.append((projected[triangles[index]].ravel().tolist(), fill))
    return polygons


def show_tree_preview(parent, tree_type, season="summer", color_mode="season"):
    """Open a resizable preview dialog using the selected season and color."""
    vertices, triangles, colors = build_preview_mesh(tree_type, season, color_mode)
    dialog = tk.Toplevel(parent)
    dialog.title(f"树型与配色预览 · {TREE_STYLES[tree_type]}")
    dialog.transient(parent)
    dialog.minsize(360, 420)
    frame = ttk.Frame(dialog, padding=14)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(2, weight=1)
    ttk.Label(frame, text=TREE_STYLES[tree_type], font=("Microsoft YaHei UI", 13, "bold")).grid(
        row=0, column=0, sticky="w")
    color_label = TREE_COLOR_MODES[color_mode]
    if color_mode == "season":
        color_label = TREE_SEASONS[season]
    if tree_type == "pine":
        color_label = "实际绿色（松树）"
    ttk.Label(frame, text=f"{color_label} · 示例高度 {vertices[:, 2].max():.1f} 米").grid(
        row=1, column=0, sticky="w", pady=(5, 8))
    canvas = tk.Canvas(frame, width=420, height=400, background="#eef3f7",
                       highlightthickness=0)
    canvas.grid(row=2, column=0, sticky="nsew")

    def draw(event):
        canvas.delete("mesh")
        for points, fill in project_preview_mesh(vertices, triangles, colors, event.width, event.height):
            canvas.create_polygon(points, fill=fill, outline=fill, width=0.4, tags="mesh")

    canvas.bind("<Configure>", draw)
    ttk.Label(frame, text="此预览显示树型与配色。叶片纹理请在导出场景查看。固定示例，树高、树冠和随机季节随生成位置变化。",
              wraplength=320).grid(row=3, column=0, sticky="w", pady=(10, 8))
    ttk.Button(frame, text="关闭", command=dialog.destroy).grid(row=4, column=0, sticky="e")
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    return dialog


def build_plant_preview_mesh(plant_type, season="summer", color_mode="season"):
    """Generate the production plant geometry for the preview canvas."""
    from osm_scene_elements import _append_plant_sprite

    vertices, triangles, colors = [], [], []
    _append_plant_sprite(vertices, triangles, 0, 0, colors, [], [], seed=0,
                         plant_type=plant_type, season=season, color_mode=color_mode)
    return (np.asarray(vertices, dtype=float), np.asarray(triangles, dtype=int),
            np.asarray(colors, dtype=float))


def plant_preview_texture(plant_type, season="summer", color_mode="season"):
    """Return the production texture associated with a plant geometry preview."""
    from osm_scene_elements import _ground_texture
    from vegetation_textures import tinted_texture

    texture_kind = {"tree": "plant_tree", "shrub": "foliage",
                    "flowers": "foliage", "rock": "rock_surface"}[plant_type]
    texture = _ground_texture(texture_kind)
    if plant_type == "tree":
        _, _, colors = build_plant_preview_mesh(plant_type, season, color_mode)
        return tinted_texture(texture, tuple(colors[0]))
    return texture


def _show_texture_preview(parent, title, label, png, background, detail=""):
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.minsize(340, 390)
    frame = ttk.Frame(dialog, padding=14)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(1, weight=1)
    ttk.Label(frame, text=label, font=("Microsoft YaHei UI", 13, "bold")).grid(
        row=0, column=0, sticky="w", pady=(0, 10))
    image = tk.PhotoImage(master=dialog, data=base64.b64encode(png).decode("ascii"), format="png")
    source_width, source_height = image.width(), image.height()
    factor = max((source_width + 299) // 300, (source_height + 279) // 280)
    if factor > 1:
        image = image.subsample(factor, factor)
    else:
        factor = min(300 // source_width, 280 // source_height)
        if factor > 1:
            image = image.zoom(factor, factor)
    canvas = tk.Canvas(frame, width=300, height=280, background=background,
                       highlightthickness=0)
    canvas.grid(row=1, column=0, sticky="nsew")
    item = canvas.create_image(150, 140, image=image)
    canvas.bind("<Configure>", lambda event: canvas.coords(item, event.width / 2, event.height / 2))
    if detail:
        ttk.Label(frame, text=detail, wraplength=300).grid(row=2, column=0, sticky="w", pady=(8, 4))
    ttk.Button(frame, text="关闭", command=dialog.destroy).grid(row=3, column=0, sticky="e", pady=(8, 0))
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    dialog._plant_image = image
    return dialog


def show_plant_preview(parent, plant_type, season="summer", color_mode="season"):
    """Display the production plant geometry with directional lighting."""
    if plant_type == "tree":
        color_label = TREE_SEASONS[season] if color_mode == "season" else TREE_COLOR_MODES[color_mode]
        return _show_texture_preview(parent, f"植物预览 · {PLANT_TYPES[plant_type]}",
                                     PLANT_TYPES[plant_type],
                                     plant_preview_texture(plant_type, season, color_mode),
                                     "#eef3f7", color_label)
    vertices, triangles, colors = build_plant_preview_mesh(plant_type, season, color_mode)
    dialog = tk.Toplevel(parent)
    dialog.title(f"植物预览 · {PLANT_TYPES[plant_type]}")
    dialog.transient(parent)
    dialog.minsize(360, 420)
    frame = ttk.Frame(dialog, padding=14)
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(2, weight=1)
    ttk.Label(frame, text=PLANT_TYPES[plant_type]).grid(row=0, column=0, sticky="w")
    color_label = TREE_SEASONS[season] if color_mode == "season" else TREE_COLOR_MODES[color_mode]
    ttk.Label(frame, text="几何预览").grid(row=1, column=0, sticky="w", pady=(5, 8))
    canvas = tk.Canvas(frame, width=420, height=400, background="#eef3f7",
                       highlightthickness=0)
    canvas.grid(row=2, column=0, sticky="nsew")

    def draw(event):
        canvas.delete("mesh")
        for points, fill in project_preview_mesh(vertices, triangles, colors,
                                                 event.width, event.height):
            canvas.create_polygon(points, fill=fill, outline=fill, width=0.4, tags="mesh")

    canvas.bind("<Configure>", draw)
    ttk.Label(frame, text="此预览显示导出使用的闭合植物几何。",
              wraplength=320).grid(row=3, column=0, sticky="w", pady=(10, 8))
    ttk.Button(frame, text="关闭", command=dialog.destroy).grid(row=4, column=0, sticky="e")
    dialog.bind("<Escape>", lambda _event: dialog.destroy())
    return dialog


def grass_preview_texture(style="natural"):
    """Return the same PNG embedded by the scene exporter."""
    from osm_scene_elements import _ground_texture, grass_texture_kind

    return _ground_texture(grass_texture_kind(style))


def show_grass_preview(parent, style="natural"):
    style = resolve_grass_style(style)
    return _show_texture_preview(parent, f"草地预览 · {GRASS_STYLES[style]}",
                                 GRASS_STYLES[style], grass_preview_texture(style), "#eef3f7")

