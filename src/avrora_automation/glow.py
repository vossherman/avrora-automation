"""Animated edge textures in premultiplied BGRA, independent of Win32."""

from functools import lru_cache
from math import atan2, cos, exp, hypot, pi

DEPTH = 72
SAMPLES = 1024
PALETTES = {
    "running": ("16b6ff", "62d9ff", "f9ffff", "a7efff", "00afff", "36caff",
                "d0f7ff", "ffffff", "4ccfff", "05b4ff", "91eaff", "ffffff",
                "64dcff", "14baff", "a7edff", "f5ffff", "51caff"),
    "recovering": ("883000", "d75b00", "ff9834", "ffe3ac", "ff871f", "a94009",
                   "73320d", "f57113", "ffbd61", "cf510b"),
    "attention": ("a4053b", "ec193b", "ff573e", "ffafa0", "ff3b4e", "cf0b3f",
                  "940532", "ff365b", "ff794d", "ed1839"),
    "success": ("03885e", "00ce83", "6cffb9", "e0fff3", "21f5a1", "00b980",
                "059e86", "15edcc", "85ffb4", "15da79"),
}


def _smooth(x):
    return x * x * (3 - 2 * x)


# Subpixel sampling keeps the bright arc smooth as it bends into the sides.
SUBPIXELS = 4
# The longest stretch outside the quarter circle runs along the diagonal.
OUTER_STEPS = round((hypot(DEPTH, DEPTH) - DEPTH) * SUBPIXELS)
_CORNER_LIGHT = [1 - .34 * _smooth(i / OUTER_STEPS) for i in range(OUTER_STEPS, 0, -1)]


def _falloff(distance, reach):
    core = 135 * exp(-(distance / 4) ** 1.5)
    wash = 120 * (1 - _smooth(min(1, distance / reach))) ** 1.25
    return round(core + wash)


@lru_cache(maxsize=DEPTH)
def _fade(reach):
    return [_falloff(i / SUBPIXELS, reach) for i in range(DEPTH * SUBPIXELS)]


@lru_cache(maxsize=4)
def _texture(mode):
    colors = [bytes.fromhex(c) for c in PALETTES[mode]]
    columns, arcs = [], []
    for i in range(SAMPLES):
        p = i / SAMPLES
        u = p * len(colors)
        a, b = colors[int(u)], colors[(int(u) + 1) % len(colors)]
        f = _smooth(u - int(u))
        r, g, blue = (round(x + (y - x) * f) for x, y in zip(a, b))
        wave = .5 + .5 * cos(2 * pi * (p * 4 + .12 * cos(6 * pi * p)))
        reach = 48 + round(23 * wave) if mode == "running" else 24 + round(15 * wave)
        fade = _fade(reach)
        # Reuse the same pixel for equal alpha levels across the arc.
        shades = {a: bytes(((blue * a + 127) // 255, (g * a + 127) // 255,
                            (r * a + 127) // 255, a)) for a in set(fade)}
        pixels = [shades[a] for a in fade]
        columns.append(b"".join(pixels[::SUBPIXELS]))
        # Only the corners sample the opaque colours beyond the bright arc.
        outside = [bytes((round(blue * k), round(g * k), round(r * k), 255))
                   for k in _CORNER_LIGHT]
        arcs.append(outside + pixels)
    return columns, arcs


def _corner(x, y):
    # Project onto a quarter circle. The angular coordinate meets the
    # straight strips at +/- DEPTH so highlights travel through the joints.
    dx, dy = DEPTH - x, DEPTH - y
    offset = round(DEPTH * (1 - 4 * atan2(dx, dy) / pi))
    distance = DEPTH - hypot(dx, dy)
    return offset, OUTER_STEPS + round(distance * SUBPIXELS)


_CORNERS = [[_corner(x, y) for x in range(DEPTH)] for y in range(DEPTH)]


class Ribbon:
    """Four narrow edge bitmaps. Motion is a shift around a closed perimeter."""

    def __init__(self, width, height, mode):
        if min(width, height) <= 2 * DEPTH:
            raise ValueError("Недостаточный размер экрана.")
        self.width, self.height = width, height
        self.mode = mode
        self.length = 2 * (width + height)
        texture, arcs = _texture(mode)
        self.arcs = [arcs[i * SAMPLES // self.length] for i in range(self.length)] * 2
        columns = [texture[i * SAMPLES // self.length] for i in range(self.length)]
        self.forward = columns * 2
        self.backward = [b"".join(col[i:i+4] for i in range(4 * (DEPTH - 1), -1, -4))
                         for col in texture]
        self.backward = [self.backward[i * SAMPLES // self.length] for i in range(self.length)] * 2
        # Transpose once. Each animation frame then only copies row slices.
        data = b"".join(columns)
        self.rows = []
        self.flipped = []
        for d in range(DEPTH):
            row = bytearray(self.length * 4)
            flip = bytearray(self.length * 4)
            for channel in range(4):
                line = data[4*d + channel::4*DEPTH]
                row[channel::4] = line
                flip[channel::4] = line[::-1]
            self.rows.append(bytes(row) * 2)
            self.flipped.append(bytes(flip) * 2)

    def _horizontal(self, start, bottom):
        w = self.width
        offset = 4 * (self.length - 1 - start if bottom else start)
        rows = self.flipped if bottom else self.rows
        direction = -1 if bottom else 1
        left = start
        right = (start + direction * (w - 1)) % self.length
        arcs = self.arcs
        result = []
        for d, indices in enumerate(_CORNERS):
            middle = rows[d][offset + 4*DEPTH:offset + 4*(w - DEPTH)]
            first = b"".join(arcs[left + direction * delta][i] for delta, i in indices)
            last = b"".join(arcs[right - direction * delta][i] for delta, i in reversed(indices))
            result.append(first + middle + last)
        return b"".join(reversed(result) if bottom else result)

    def frame(self, elapsed):
        w, h, length = self.width, self.height, self.length
        period = {"running": 13, "recovering": 16, "attention": 14, "success": 12}[self.mode]
        origin = -round(length * elapsed / period) % length
        right = (origin + w + DEPTH) % length
        left = (origin - h + DEPTH) % length
        span = h - 2 * DEPTH
        return (self._horizontal(origin, False),
                self._horizontal((origin + 2*w + h - 1) % length, True),
                b"".join(reversed(self.forward[left:left+span])),
                b"".join(self.backward[right:right+span]))
