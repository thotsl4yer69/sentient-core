"""Make a VRM/GLB lighter for the Orin's slow WiFi: textures over MAX px are halved (the 2048 px
thumbnail goes to 256 px), PNGs are re-encoded optimised. Everything else (meshes, blend shapes,
the VRM extensions and licence metadata) is copied byte for byte.

    python tools/vrma/vrm_light.py IN.vrm OUT.vrm [--max 1024]
"""

from __future__ import annotations

import io
import json
import struct
import sys

from PIL import Image


def main(src: str, dst: str, max_px: int = 1024) -> None:
    with open(src, "rb") as f:
        b = f.read()
    jl = struct.unpack("<I", b[12:16])[0]
    j = json.loads(b[20 : 20 + jl])
    bin_ = b[20 + jl + 8 :]
    thumb = None
    ext = j.get("extensions", {})
    meta = (ext.get("VRM") or {}).get("meta") or (ext.get("VRMC_vrm") or {}).get("meta") or {}
    thumb = meta.get("texture") if "VRM" in ext else None  # VRM 0.x: texture index of the thumbnail
    thumb_img = j["textures"][thumb]["source"] if thumb is not None and thumb < len(j.get("textures", [])) else None
    new_views: dict[int, bytes] = {}
    for i, im in enumerate(j.get("images", [])):
        v = j["bufferViews"][im["bufferView"]]
        data = bin_[v.get("byteOffset", 0) : v.get("byteOffset", 0) + v["byteLength"]]
        x = Image.open(io.BytesIO(data))
        limit = 256 if i == thumb_img or im.get("name") == "Thumbnail" else max_px
        if max(x.size) > limit:
            f = limit / max(x.size)
            x = x.resize((max(1, round(x.size[0] * f)), max(1, round(x.size[1] * f))), Image.LANCZOS)
        out = io.BytesIO()
        x.save(out, "PNG", optimize=True)
        new = out.getvalue()
        new_views[im["bufferView"]] = new if len(new) < len(data) or max(x.size) < max(Image.open(io.BytesIO(data)).size) else data
    # rebuild the binary chunk, every bufferView 4-byte aligned
    parts, off = [], 0
    for k, v in enumerate(j["bufferViews"]):
        data = new_views.get(k) or bin_[v.get("byteOffset", 0) : v.get("byteOffset", 0) + v["byteLength"]]
        pad = (4 - off % 4) % 4
        parts.append(b"\0" * pad)
        off += pad
        v["byteOffset"], v["byteLength"] = off, len(data)
        parts.append(data)
        off += len(data)
    blob = b"".join(parts)
    blob += b"\0" * ((4 - len(blob) % 4) % 4)
    j["buffers"][0]["byteLength"] = len(blob)
    js = json.dumps(j, ensure_ascii=False, separators=(",", ":")).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    total = 12 + 8 + len(js) + 8 + len(blob)
    with open(dst, "wb") as f:
        f.write(struct.pack("<III", 0x46546C67, 2, total))
        f.write(struct.pack("<II", len(js), 0x4E4F534A) + js)
        f.write(struct.pack("<II", len(blob), 0x004E4942) + blob)
    print(f"{src}: {len(b) / 1048576:.1f} MB -> {dst}: {total / 1048576:.1f} MB")


if __name__ == "__main__":
    args = sys.argv[1:]
    mx = int(args[args.index("--max") + 1]) if "--max" in args else 1024
    main(args[0], args[1], mx)
