"""生成 DistillCollector 应用图标源图（1024×1024 PNG，无第三方依赖）。

设计：深色圆角方底（slate-900）+ 青色蒸馏液滴（数据精华）。
纯 Python 逐像素渲染，2×2 超采样抗锯齿。
"""
import struct
import zlib

W = H = 1024
BG = (15, 23, 42, 255)        # slate-900 #0f172a
DROP = (34, 211, 238, 255)    # cyan-400 #22d3ee
TRANS = (0, 0, 0, 0)

RADIUS = 220                  # 圆角半径
CX, CY, CR = 512, 610, 225    # 液滴圆身
APEX = (512, 235)             # 液滴尖顶
BASE_L = (325, 615)           # 三角底点（与圆身相切近似）
BASE_R = (699, 615)


def in_rounded_square(x: float, y: float) -> bool:
    r = RADIUS
    # 中央十字带（非角部）必在内部；角部按最近角圆心距离判定
    if r <= x <= W - r or r <= y <= H - r:
        return True
    cx = r if x < r else W - r
    cy = r if y < r else H - r
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def in_circle(x: float, y: float) -> bool:
    return (x - CX) ** 2 + (y - CY) ** 2 <= CR * CR


def sign(ax, ay, bx, by, px, py) -> float:
    return (ax - px) * (by - py) - (bx - px) * (ay - py)


def in_triangle(x: float, y: float) -> bool:
    a, b, c = APEX, BASE_L, BASE_R
    d1 = sign(a[0], a[1], b[0], b[1], x, y)
    d2 = sign(b[0], b[1], c[0], c[1], x, y)
    d3 = sign(c[0], c[1], a[0], a[1], x, y)
    has_neg = d1 < 0 or d2 < 0 or d3 < 0
    has_pos = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_neg and has_pos)


def in_drop(x: float, y: float) -> bool:
    return in_circle(x, y) or in_triangle(x, y)


def pixel(x: int, y: int) -> tuple:
    # 2×2 超采样
    cnt_bg = cnt_drop = 0
    for sx, sy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
        if not in_rounded_square(x + sx, y + sy):
            continue
        if in_drop(x + sx, y + sy):
            cnt_drop += 1
        else:
            cnt_bg += 1
    if cnt_drop == 0 and cnt_bg == 0:
        return TRANS
    total = cnt_drop + cnt_bg
    # 混合：液滴占比 → 颜色插值（抗锯齿边缘自然过渡）
    t = cnt_drop / total
    r = round(BG[0] * (1 - t) + DROP[0] * t)
    g = round(BG[1] * (1 - t) + DROP[1] * t)
    b = round(BG[2] * (1 - t) + DROP[2] * t)
    a = round(255 * total / 4)
    return (r, g, b, a)


def main() -> None:
    rows = []
    for y in range(H):
        row = bytearray()
        for x in range(W):
            row.extend(bytes(pixel(x, y)))
        rows.append(bytes(row))

    def chunk(tag: bytes, data: bytes) -> bytes:
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + r for r in rows)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    out = "src-tauri/app-icon.png"
    with open(out, "wb") as f:
        f.write(png)
    print(f"wrote {out} ({len(png)} bytes)")


if __name__ == "__main__":
    main()
