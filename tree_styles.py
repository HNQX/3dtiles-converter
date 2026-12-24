"""Shared tree silhouettes and selection validation (standard library only)."""

TREE_STYLES = {
    "round": "圆冠阔叶树",
    "spreading": "开展遮荫树",
    "oval": "高椭圆乔木",
    "ginkgo": "扇冠银杏",
    "willow": "垂柳",
    "pine": "层冠松树",
}
TREE_MODES = {"all": "随机生成所有树", "custom": "自己选（可多选）"}

TREE_SEASONS = {
    "random": "随机季节",
    "spring": "春季嫩绿",
    "summer": "夏季常绿",
    "autumn": "秋季黄叶",
}

TREE_COLOR_MODES = {
    "season": "按季节变化",
    "green": "绿色",
    "yellow_green": "黄绿色",
    "yellow": "黄色",
}

TREE_PALETTES = {
    "round": {
        "spring": ((0.37, 0.64, 0.25), (0.48, 0.72, 0.28), (0.29, 0.56, 0.22)),
        "summer": ((0.16, 0.43, 0.20), (0.20, 0.49, 0.23), (0.13, 0.38, 0.17)),
        "autumn": ((0.80, 0.55, 0.12), (0.90, 0.68, 0.18), (0.68, 0.39, 0.10)),
    },
    "spreading": {
        "spring": ((0.35, 0.62, 0.25), (0.46, 0.70, 0.29), (0.29, 0.53, 0.21)),
        "summer": ((0.20, 0.46, 0.20), (0.25, 0.52, 0.22), (0.16, 0.41, 0.18)),
        "autumn": ((0.77, 0.51, 0.12), (0.88, 0.64, 0.16), (0.65, 0.38, 0.09)),
    },
    "oval": {
        "spring": ((0.39, 0.66, 0.28),),
        "summer": ((0.23, 0.48, 0.19),),
        "autumn": ((0.84, 0.61, 0.16),),
    },
    "ginkgo": {
        "spring": ((0.52, 0.68, 0.24),),
        "summer": ((0.48, 0.60, 0.17),),
        "autumn": ((0.95, 0.72, 0.12), (0.99, 0.82, 0.24)),
    },
    "willow": {
        "spring": ((0.36, 0.62, 0.24), (0.43, 0.68, 0.27)),
        "summer": ((0.30, 0.48, 0.17), (0.27, 0.46, 0.16)),
        "autumn": ((0.78, 0.57, 0.15), (0.87, 0.65, 0.18)),
    },
    "pine": {
        "spring": ((0.17, 0.43, 0.24),),
        "summer": ((0.10, 0.32, 0.18),),
        "autumn": ((0.17, 0.39, 0.21),),
    },
}


def resolve_tree_season(season="summer"):
    if season not in TREE_SEASONS:
        raise ValueError("树木季节只能是 " + ", ".join(TREE_SEASONS))
    return season


def resolve_tree_color(color="season"):
    if color not in TREE_COLOR_MODES:
        raise ValueError("树木颜色只能是 " + ", ".join(TREE_COLOR_MODES))
    return color



def resolve_tree_types(mode="all", tree_types=None):
    """Return a canonical pool, preserving deterministic selection across callers."""
    if mode not in TREE_MODES:
        raise ValueError("树木生成方式只能是 all 或 custom")
    if mode == "all":
        return tuple(TREE_STYLES)
    if isinstance(tree_types, str):
        tree_types = [value.strip() for value in tree_types.split(",") if value.strip()]
    selected = set(tree_types or ())
    if not selected:
        raise ValueError("自选树型时请至少选择一种树")
    unknown = selected.difference(TREE_STYLES)
    if unknown:
        raise ValueError("未知树型：" + ", ".join(sorted(unknown)))
    return tuple(style for style in TREE_STYLES if style in selected)


PLANT_STYLES = {"mesh": "立体树冠", "billboard": "交叉贴片植物", "both": "两种样式"}
PLANT_REPRESENTATIONS = {"mesh", "billboard"}


def resolve_plant_styles(style="mesh"):
    """Return the selected plant representations in stable order."""
    if isinstance(style, str):
        style = [item.strip() for item in style.split(",") if item.strip()]
    selected = set(style or ())
    if not selected:
        raise ValueError("植物样式至少选择一种")
    if selected == {"both"}:
        selected = set(PLANT_REPRESENTATIONS)
    if "both" in selected:
        raise ValueError("植物样式 both 不能与其他样式组合")
    unknown = selected.difference(PLANT_REPRESENTATIONS)
    if unknown:
        raise ValueError("未知植物样式：" + ", ".join(sorted(unknown)))
    return tuple(item for item in ("mesh", "billboard") if item in selected)


def resolve_plant_style(style="mesh"):
    """Return the legacy scalar style or the explicit combined mode."""
    styles = resolve_plant_styles(style)
    return "both" if len(styles) == 2 else styles[0]
PLANT_TYPES = {"tree": "树木", "shrub": "灌木", "flowers": "花丛"}
GRASS_STYLES = {
    "natural": "自然斑驳草地",
    "spring": "春季鲜绿草地",
    "dry": "干燥荒草纹理",
    "dense": "深绿密草纹理",
    "simple": "简洁草地",
    "realistic": "真实摄影草地（Grass004）",
}



def _resolve_choice(value, choices, label):
    value = str(value or "").strip()
    if value not in choices:
        raise ValueError(f"{label}只能是" + ", ".join(choices))
    return value



def resolve_grass_style(style="natural"):
    return _resolve_choice(style, GRASS_STYLES, "草地样式")


def resolve_plant_types(plant_types=None):
    if plant_types is None:
        return tuple(PLANT_TYPES)
    if isinstance(plant_types, str):
        plant_types = [item.strip() for item in plant_types.split(",") if item.strip()]
    selected = set(plant_types or ())
    if not selected:
        raise ValueError("植物类型至少选择一种")
    unknown = selected.difference(PLANT_TYPES)
    if unknown:
        raise ValueError("未知植物类型：" + ", ".join(sorted(unknown)))
    return tuple(kind for kind in PLANT_TYPES if kind in selected)
