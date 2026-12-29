"""Losslessly compress the building writers' glTF payloads with Meshopt.

Only the writer's tightly packed primitive attributes and index streams are
changed. PNG and structural metadata buffer views are copied byte-for-byte.
"""
from functools import lru_cache
import json
from pathlib import Path
from threading import local

import numpy as np

EXT = "EXT_meshopt_compression"
_CODEC = Path(__file__).with_name("bin") / "meshoptimizer"
_TLS = local()


@lru_cache(maxsize=2)
def _module(kind):
    try:
        import wasmtime
    except ImportError as error:
        raise ValueError("Meshopt 需要 wasmtime（pip install -r requirements.txt）；也可选择不压缩") from error
    config = wasmtime.Config()
    # Building jobs already parallelize across processes; avoid an internal
    # compiler thread pool for this small module in each worker.
    config.parallel_compilation = False
    engine = wasmtime.Engine(config)
    return wasmtime, engine, wasmtime.Module.from_file(engine, str(_CODEC / f"{kind}.wasm"))


def _instance(kind):
    cached = getattr(_TLS, kind, None)
    if cached is None:
        wasm, engine, module = _module(kind)
        store = wasm.Store(engine)
        exports = wasm.Instance(store, module, []).exports(store)
        exports["__wasm_call_ctors"](store)
        cached = store, exports
        setattr(_TLS, kind, cached)
    return cached


def ensure_available():
    """Fail before starting a long job if the requested codec is missing."""
    _module("encoder")


def _encode(data, count, stride, mode, vertices):
    store, exp = _instance("encoder")
    if mode == "ATTRIBUTES":
        bound = exp["meshopt_encodeVertexBufferBound"](store, count, stride)
        encoded_bytes = data
        encode = exp["meshopt_encodeVertexBufferLevel"]
        args = (count, stride, 2, 0)  # version 0 works with older EXT decoders
    else:
        bound = exp["meshopt_encodeIndexSequenceBound"](store, count, vertices)
        # The codec API takes uint32 input even for a glTF uint16 output stream.
        encoded_bytes = data
        encode = exp["meshopt_encodeIndexSequence"]
        args = (count,)
    sbrk = exp["sbrk"]
    input_offset = (bound + 15) & ~15
    allocated = input_offset + len(encoded_bytes)
    start = sbrk(store, allocated)
    if start < 0:
        raise MemoryError("Meshopt encoder allocation failed")
    try:
        memory = exp["memory"]
        memory.write(store, encoded_bytes, start + input_offset)
        size = encode(store, start, bound, start + input_offset, *args)
        if not 0 < size <= bound:
            raise ValueError("Meshopt buffer could not be encoded")
        return memory.read(store, start, start + size)
    finally:
        sbrk(store, -allocated)


def decode_view(blob, extension):
    """Decode the produced extension for regression tests and offline verification."""
    store, exp = _instance("decoder")
    count, stride = extension["count"], extension["byteStride"]
    mode = extension["mode"]
    offset, length = extension["byteOffset"], extension["byteLength"]
    fn = exp["meshopt_decodeVertexBuffer" if mode == "ATTRIBUTES" else "meshopt_decodeIndexSequence"]
    size = ((count + 3) & ~3) * stride
    sbrk = exp["sbrk"]
    start = sbrk(store, size + length)
    if start < 0:
        raise MemoryError("Meshopt decoder allocation failed")
    try:
        memory = exp["memory"]
        memory.write(store, blob[offset:offset+length], start + size)
        if fn(store, start, count, stride, start+size, length) != 0:
            raise ValueError("Invalid Meshopt stream")
        return bytes(memory.read(store, start, start + count*stride))
    finally:
        sbrk(store, -(size + length))


def _doc_length(doc):
    return len(json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def compress_building(doc, blob):
    """Return smaller (doc, BIN), or the original pair when overhead wins.

    Vertex records are compared as bytes, so no rounding, tolerance weld, or
    merging across feature IDs, normals or UV seams can change the geometry.
    Sequence-mode indices preserve the order of triangles, lines and corners.
    """
    if len(blob) < 2048:
        return doc, blob
    original_views, accessors = doc["bufferViews"], doc["accessors"]
    primitives = doc["meshes"][0]["primitives"]
    attrs = sorted({a for prim in primitives for a in prim["attributes"].values()})
    indices = sorted({prim["indices"] for prim in primitives})
    if not attrs or not indices:
        return doc, blob
    count = accessors[attrs[0]]["count"]
    if count <= 0:
        return doc, blob
    attrs_layout = []
    for index in attrs:
        a = accessors[index]
        view = original_views[a["bufferView"]]
        length = view["byteLength"]
        stride, rem = divmod(length, count)
        if (a["count"] != count or rem or stride not in (4, 8, 12, 16)
                or a.get("byteOffset", 0) or view.get("byteStride", stride) != stride):
            raise ValueError("Unexpected building vertex buffer layout")
        attrs_layout.append((index, view.get("byteOffset", 0), stride))
    # Concatenate all live attributes for exact welding with a vectorized sort.
    stride = sum(n for _, _, n in attrs_layout)
    rows = np.empty((count, stride), dtype=np.uint8)
    col = 0
    for _, start, n in attrs_layout:
        rows[:, col:col+n] = np.frombuffer(blob, np.uint8, count*n, start).reshape(count, n)
        col += n
    _, first, inverse = np.unique(rows.reshape(-1).view(f"V{stride}"), return_index=True, return_inverse=True)
    order = first.argsort()
    first = first[order]
    remap = np.empty(len(first), dtype=np.uint32)
    remap[order] = np.arange(len(first), dtype=np.uint32)
    remap = remap[inverse.reshape(-1)]
    size = len(first)
    used = set(attrs) | set(indices)
    replaced_views = {accessors[i]["bufferView"] for i in used}
    # Preserve original buffer-view indices for raw PNG and metadata references.
    views = [None] * len(original_views)
    binary = bytearray()
    virtual = 0
    used_compression = False

    def append(data):
        offset = len(binary)
        binary.extend(data)
        binary.extend(b"\0" * (-len(binary) % 4))
        return offset

    def pack(data, n, stride, mode, target, input_data=None):
        nonlocal virtual, used_compression
        encoded = _encode(data if input_data is None else input_data, n, stride, mode, size)
        if len(encoded) + 170 >= len(data):
            return {"buffer": 0, "byteOffset": append(data), "byteLength": len(data), "target": target}
        v = {"buffer": 1, "byteOffset": virtual, "byteLength": len(data), "target": target,
             "extensions": {EXT: {"buffer": 0, "byteOffset": append(encoded), "byteLength": len(encoded),
                                   "byteStride": stride, "count": n, "mode": mode}}}
        if mode == "ATTRIBUTES":
            v["byteStride"] = stride
        virtual += (len(data) + 3) & ~3
        used_compression = True
        return v

    for i, view in enumerate(original_views):
        if i not in replaced_views:
            off = view.get("byteOffset", 0)
            views[i] = dict(view, byteOffset=append(blob[off:off+view["byteLength"]]))

    def add_view(old, value):
        if views[old] is None:
            views[old] = value
            return old
        views.append(value)
        return len(views) - 1

    output_accessors = {}
    col = 0
    for i, _, n in attrs_layout:
        a = accessors[i]
        data = rows[first, col:col+n].tobytes()
        col += n
        output_accessors[i] = dict(a, count=size, bufferView=add_view(a["bufferView"], pack(data, size, n, "ATTRIBUTES", 34962)))
    for i in indices:
        a = accessors[i]
        view = original_views[a["bufferView"]]
        off = view.get("byteOffset", 0) + a.get("byteOffset", 0)
        if a["componentType"] != 5125 or a["type"] != "SCALAR":
            raise ValueError("Unexpected building index layout")
        src = np.frombuffer(blob, dtype="<u4", count=a["count"], offset=off)
        ix = remap[src]
        # 65535 cannot be used as a glTF uint16 index (primitive restart value).
        width = 2 if size <= 65535 else 4
        wide = ix.astype("<u4", copy=False).tobytes()
        data = ix.astype("<u2").tobytes() if width == 2 else wide
        a2 = dict(a, componentType=5123 if width == 2 else 5125, min=[int(ix.min())], max=[int(ix.max())])
        a2.pop("byteOffset", None)
        a2["bufferView"] = add_view(a["bufferView"], pack(data, len(ix), width, "INDICES", 34963, wide))
        output_accessors[i] = a2
    renumber = {old: new for new, old in enumerate(sorted(output_accessors))}
    mesh = dict(doc["meshes"][0], primitives=[dict(p, indices=renumber[p["indices"]],
                attributes={k: renumber[v] for k, v in p["attributes"].items()}) for p in primitives])
    assert all(v is not None for v in views)
    changed = dict(doc, meshes=[mesh], bufferViews=views, accessors=[output_accessors[i] for i in renumber],
                   buffers=[{"byteLength": len(binary)}])
    if used_compression:
        changed["buffers"].append({"byteLength": virtual, "extensions": {EXT: {"fallback": True}}})
        changed["extensionsUsed"] = [*doc.get("extensionsUsed", []), EXT]
        changed["extensionsRequired"] = [*doc.get("extensionsRequired", []), EXT]
    if len(binary) + _doc_length(changed) + 8 >= len(blob) + _doc_length(doc):
        return doc, blob
    return changed, bytes(binary)
