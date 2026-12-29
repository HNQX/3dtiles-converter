"""Stable SHP city tileset subtype IDs, grouped from normalized render styles.

Add future subtypes here. IDs are public URL segments; keep existing ones stable.
Rules are mutually exclusive within each role, and unknown styles go to `other`.
"""

SUBTYPES = {
    "poi": {
        "bus_stop": ("公交站", ("bus_stop",)),
        "bus_station": ("公交总站", ("bus_station",)),
        "subway_entrance": ("地铁出入口", ("subway_entrance",)),
        "station": ("车站", ("station",)),
        "platform": ("站台", ("platform",)),
        "ferry_terminal": ("轮渡码头", ("ferry_terminal",)),
        "airport": ("机场", ("airport",)),
        "attraction": ("景点", ("attraction",)),
        "park": ("公园点", ("park",)),
        "school": ("学校", ("school",)),
        "library": ("图书馆", ("library",)),
        "museum": ("博物馆", ("museum",)),
        "hospital": ("医院", ("hospital",)),
        "parking": ("停车场", ("parking",)),
        "bicycle_parking": ("自行车停车点", ("bicycle_parking",)),
        "sport": ("运动设施", ("sport",)),
        "playground": ("游乐场", ("playground",)),
        "shelter": ("遮蔽设施", ("shelter",)),
        "street_lamp": ("路灯", ("street_lamp",)),
        "traffic_signals": ("交通信号灯", ("traffic_signals",)),
        "bench": ("长椅", ("bench",)),
        "waste_basket": ("废物箱", ("waste_basket",)),
        "tree": ("树木点", ("tree",)),
        "other": ("其他设施点", ()),
    },
    "road": {
        "expressway": ("高速及快速路", ("motorway", "motorway_link", "trunk", "trunk_link")),
        "arterial": ("主次干道及支路", ("primary", "secondary", "tertiary", "primary_link",
                                         "secondary_link", "tertiary_link")),
        "residential": ("居住区道路", ("residential", "living_street")),
        "service": ("服务道路", ("service", "track")),
        "pedestrian": ("步行道与台阶", ("footway", "pedestrian", "steps", "path")),
        "cycleway": ("骑行道", ("cycleway",)),
        "other": ("其他道路", ()),
    },
}

STYLE_TO_SUBTYPE = {
    role: {style: ident for ident, (_, styles) in definitions.items() for style in styles}
    for role, definitions in SUBTYPES.items()
}
