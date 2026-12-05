"""Draws the app icon (an SD card with a check mark) and writes assets/icon.png + assets/icon.ico.
Uses only tkinter (PNG export) and hand-built ICO containers, so no imaging libraries are needed.
Usage: python tools/make_icon.py"""
import os
import struct
import tkinter as tk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAVY, GOLD, GREEN, WHITE = (30, 58, 95), (214, 158, 46), (47, 133, 90), (255, 255, 255)
SS = 4  # supersampling per axis


def inside_card(x, y):
    # card body: 0.18..0.78 wide, 0.08..0.92 tall, top-right corner cut, rounded-ish corners
    l, r, t, b = 0.20, 0.80, 0.08, 0.92
    if not (l <= x <= r and t <= y <= b):
        return False
    if x - (r - 0.20) > (y - t) * 1.0 and y < t + 0.20:      # diagonal notch
        return False
    rad = 0.05
    for cx, cy in ((l + rad, t + rad), (l + rad, b - rad), (r - rad, b - rad)):
        if (x < l + rad if cx < 0.5 else x > r - rad) and (y < t + rad if cy < 0.5 else y > b - rad):
            if (x - cx) ** 2 + (y - cy) ** 2 > rad ** 2:
                return False
    return True


def contact(x, y):
    if not (0.16 <= y <= 0.34):
        return False
    for i in range(4):
        x0 = 0.28 + i * 0.105
        if x0 <= x <= x0 + 0.065 and (i < 3 or y >= 0.16):
            return True
    return False


def badge(x, y):
    cx, cy, rr = 0.70, 0.74, 0.22
    d2 = (x - cx) ** 2 + (y - cy) ** 2
    if d2 > rr ** 2:
        return None
    if d2 > (rr - 0.025) ** 2:
        return WHITE

    def seg(px, py, ax, ay, bx, by, w):
        vx, vy = bx - ax, by - ay
        t = max(0, min(1, ((px - ax) * vx + (py - ay) * vy) / (vx * vx + vy * vy)))
        return (px - ax - t * vx) ** 2 + (py - ay - t * vy) ** 2 <= w * w
    if seg(x, y, 0.60, 0.745, 0.675, 0.815, 0.032) or seg(x, y, 0.675, 0.815, 0.80, 0.665, 0.032):
        return WHITE
    return GREEN


def pixel(x, y):
    b = badge(x, y)
    if b:
        return b + (255,)
    if inside_card(x, y):
        return (GOLD if contact(x, y) else NAVY) + (255,)
    return (0, 0, 0, 0)


def render(size):
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(SS):
                for sx in range(SS):
                    c = pixel((px + (sx + .5) / SS) / size, (py + (sy + .5) / SS) / size)
                    a = c[3]
                    acc[0] += c[0] * a; acc[1] += c[1] * a; acc[2] += c[2] * a; acc[3] += a
            a = acc[3] / (SS * SS)
            if acc[3]:
                row.append((round(acc[0] / acc[3]), round(acc[1] / acc[3]), round(acc[2] / acc[3]), round(a)))
            else:
                row.append((0, 0, 0, 0))
        rows.append(row)
    return rows


def to_png_bytes(tkroot, rows, path):
    size = len(rows)
    img = tk.PhotoImage(master=tkroot, width=size, height=size)
    for y, row in enumerate(rows):
        for x, (r, g, b, a) in enumerate(row):
            if a:
                img.put(f"#{r:02x}{g:02x}{b:02x}", (x, y))
            img.transparency_set(x, y, a < 128) if a < 255 else None
    img.write(path, format="png")
    with open(path, "rb") as f:
        return f.read()


def to_bmp_entry(rows):
    """32-bit BMP (DIB) payload for an ICO entry, keeping real partial alpha."""
    size = len(rows)
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
    pix = bytearray()
    for row in reversed(rows):
        for r, g, b, a in row:
            pix += bytes((b, g, r, a))
    mask_row = ((size + 31) // 32) * 4
    return header + bytes(pix) + bytes(mask_row * size)


def main():
    os.makedirs(os.path.join(ROOT, "assets"), exist_ok=True)
    root = tk.Tk()
    root.withdraw()
    entries = []
    for s in (16, 24, 32, 48, 64, 128, 256):
        rows = render(s)
        if s == 256:
            data = to_png_bytes(root, rows, os.path.join(ROOT, "assets", "icon.png"))
        else:
            data = to_bmp_entry(rows)
        entries.append((s, data))
    root.destroy()
    out = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    blobs = b""
    for s, data in entries:
        out += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(data), offset + len(blobs))
        blobs += data
    with open(os.path.join(ROOT, "assets", "icon.ico"), "wb") as f:
        f.write(out + blobs)
    print("wrote assets/icon.ico and assets/icon.png")


if __name__ == "__main__":
    main()
