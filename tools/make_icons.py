#!/usr/bin/env python3
"""
Render the ytclip extension icons.

Amber rounded square with a white range bar across the middle: the selected
slice on a timeline. Pure stdlib so it needs nothing installed; run it again
whenever you want to regenerate the PNGs.

    python make_icons.py
"""

import math
import os
import struct
import zlib

SIZES = (16, 32, 48, 128)
SUPERSAMPLE = 8

TOP = (255, 199, 90)
BOTTOM = (226, 114, 42)
BAR = (255, 255, 255)


def rounded_rect_distance(px, py, width, height, radius):
    """Signed distance from a point to a rounded rectangle (negative = inside)."""
    half_w = width / 2 - radius
    half_h = height / 2 - radius
    qx = abs(px - width / 2) - half_w
    qy = abs(py - height / 2) - half_h
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - radius


def render(size):
    """Return RGBA bytes for one icon size."""
    pixels = bytearray(size * size * 4)
    inset = size * 0.045
    tile = size - inset * 2
    radius = tile * 0.24
    bar_half_w = tile * 0.31
    bar_half_h = tile * 0.085
    bar_radius = max(0.6, size * 0.05)

    step = 1.0 / SUPERSAMPLE
    samples = SUPERSAMPLE * SUPERSAMPLE

    for y in range(size):
        for x in range(size):
            red = green = blue = alpha = 0.0

            for sy in range(SUPERSAMPLE):
                for sx in range(SUPERSAMPLE):
                    px = x + (sx + 0.5) * step
                    py = y + (sy + 0.5) * step

                    if rounded_rect_distance(px - inset, py - inset, tile, tile, radius) >= 0:
                        continue

                    # vertical gradient across the tile
                    t = min(1.0, max(0.0, (py - inset) / tile))
                    r = TOP[0] + (BOTTOM[0] - TOP[0]) * t
                    g = TOP[1] + (BOTTOM[1] - TOP[1]) * t
                    b = TOP[2] + (BOTTOM[2] - TOP[2]) * t

                    # the selected-slice bar
                    bar = rounded_rect_distance(
                        px - (size / 2 - bar_half_w),
                        py - (size / 2 - bar_half_h),
                        bar_half_w * 2,
                        bar_half_h * 2,
                        bar_radius,
                    )
                    if bar < 0:
                        r, g, b = BAR

                    red += r
                    green += g
                    blue += b
                    alpha += 255.0

            index = (y * size + x) * 4
            if alpha > 0:
                covered = alpha / samples
                pixels[index] = int(round(red / alpha * 255))
                pixels[index + 1] = int(round(green / alpha * 255))
                pixels[index + 2] = int(round(blue / alpha * 255))
                pixels[index + 3] = int(round(covered))
    return bytes(pixels)


def write_png(path, size, rgba):
    rows = b"".join(
        b"\x00" + rgba[y * size * 4:(y + 1) * size * 4] for y in range(size)
    )

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", header)
    png += chunk(b"IDAT", zlib.compress(rows, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as handle:
        handle.write(png)


def main():
    out_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "extension", "icons",
    )
    os.makedirs(out_dir, exist_ok=True)
    for size in SIZES:
        path = os.path.join(out_dir, f"icon{size}.png")
        write_png(path, size, render(size))
        print(f"wrote {path} ({os.path.getsize(path)} bytes)")


if __name__ == "__main__":
    main()
