"""表紙の平均色（Lab 色空間）。問いのきっかけの「デザインとしての並び」（第5部 5.2）に使う。

表紙の画像を小さく縮めて平均の RGB を取り、sRGB（D65）→ CIE Lab に直す。保存は SQLite の
registered_books.cover_lab に "L,a,b"（小数2桁）。計算は scripts/compute_cover_lab.py。
"""
from __future__ import annotations

import io


def _lin(c: float) -> float:
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def rgb_to_lab(r: float, g: float, b: float) -> tuple[float, float, float]:
    rl, gl, bl = _lin(r), _lin(g), _lin(b)
    x = (0.4124 * rl + 0.3576 * gl + 0.1805 * bl) / 0.95047
    y = (0.2126 * rl + 0.7152 * gl + 0.0722 * bl) / 1.0
    z = (0.0193 * rl + 0.1192 * gl + 0.9505 * bl) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def average_lab(image_bytes: bytes) -> tuple[float, float, float] | None:
    """画像の平均色（Lab）。読めなければ None。"""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB").resize((32, 32))
    except Exception:  # noqa: BLE001
        return None
    px = list(img.getdata())
    if not px:
        return None
    n = len(px)
    r, g, b = (sum(p[i] for p in px) / n for i in range(3))
    return rgb_to_lab(r, g, b)


def format_lab(lab) -> str | None:
    return None if lab is None else ",".join(f"{v:.2f}" for v in lab)


def parse_lab(text: str | None) -> list[float] | None:
    try:
        vals = [float(v) for v in (text or "").split(",")]
    except ValueError:
        return None
    return vals if len(vals) == 3 else None
