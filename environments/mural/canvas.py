"""A panel of wall, painted with SVG paths in the tints of one pigment. Standard library only.

A stroke is {"d": SVG path, "fill": tint or None, "line": tint or None, "width": line width, "opacity": 0-1}.
Tints go from 0 (almost black) to 10 (almost white) of the painter's own colour. `Panel.png()` is
what the painter sees of its work; people see the same strokes drawn by view.html.
"""
import colorsys
import math
import re
import struct
import zlib

W, H, SCALE = 300, 400, 1.5  # the panel in its own units, and pixels per unit in the picture
PIGMENTS = [("blue", 199, .62), ("gold", 39, .75), ("violet", 286, .5), ("green", 107, .5), ("red", 6, .75), ("teal", 168, .5)]
TOKEN = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
TAKES = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}


def tints(i):
    """The 11 tints of pigment i, dark to light, as (r, g, b)."""
    _, hue, sat = PIGMENTS[i % len(PIGMENTS)]
    return [tuple(round(255 * c) for c in colorsys.hls_to_rgb(hue / 360, .06 + .089 * k, sat)) for k in range(11)]


def arc(x0, y0, rx, ry, turn, large, sweep, x, y):
    """An SVG elliptical arc as points (the endpoint-to-centre conversion from the SVG spec)."""
    rx, ry = abs(rx), abs(ry)
    if not rx or not ry or (x0, y0) == (x, y):
        return [(x, y)]
    cos, sin = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    dx, dy = (x0 - x) / 2, (y0 - y) / 2
    a, b = cos * dx + sin * dy, cos * dy - sin * dx
    grow = math.sqrt(max(1, (a / rx) ** 2 + (b / ry) ** 2))
    rx, ry = rx * grow, ry * grow
    under = (rx * b) ** 2 + (ry * a) ** 2
    k = math.sqrt(max(0, (rx * ry) ** 2 / under - 1)) * (-1 if bool(large) == bool(sweep) else 1)
    ca, cb = k * rx * b / ry, -k * ry * a / rx
    cx, cy = cos * ca - sin * cb + (x0 + x) / 2, sin * ca + cos * cb + (y0 + y) / 2
    start = math.atan2((b - cb) / ry, (a - ca) / rx)
    sweep_by = math.atan2((-b - cb) / ry, (-a - ca) / rx) - start
    if sweep and sweep_by < 0:
        sweep_by += 2 * math.pi
    elif not sweep and sweep_by > 0:
        sweep_by -= 2 * math.pi
    n = max(6, int(abs(sweep_by) * math.sqrt(max(rx, ry)) * 1.5))
    turns = [start + sweep_by * i / n for i in range(1, n + 1)]
    return [(cx + cos * rx * math.cos(t) - sin * ry * math.sin(t), cy + sin * rx * math.cos(t) + cos * ry * math.sin(t))
            for t in turns[:-1]] + [(x, y)]


def flatten(d):
    """An SVG path as [(points, closed)]. Raises ValueError, saying what is wrong with it."""
    if TOKEN.sub("", d).strip(" ,\t\n\r"):
        raise ValueError("d may hold only SVG path commands and numbers")
    # An arc's two flags may be written without spaces ("a5 5 0 01 9 9"); ask for spaces instead of guessing.
    tokens, out, points, i = TOKEN.findall(d), [], [], 0
    x = y = 0.0
    command, control, before = None, None, ""

    def bezier(*p):
        size = sum(math.dist(p[k], p[k + 1]) for k in range(len(p) - 1))
        n = max(4, min(40, int(size / 4)))
        for s in range(1, n + 1):
            q, t = list(p), s / n
            while len(q) > 1:
                q = [((1 - t) * a[0] + t * b[0], (1 - t) * a[1] + t * b[1]) for a, b in zip(q, q[1:])]
            points.append(q[0])

    while i < len(tokens):
        if tokens[i].isalpha():
            command, i = tokens[i], i + 1
        elif command is None or command in "Zz":
            raise ValueError("a path starts with M")
        up, n = command.upper(), TAKES[command.upper()]
        if not points and not out and up != "M":
            raise ValueError("a path starts with M")
        try:
            v = [float(t) for t in tokens[i:i + n]]
        except ValueError:
            v = []
        if len(v) != n:
            raise ValueError(f"{command} needs {n} numbers (put spaces between them)")
        if any(abs(z) > 5000 for z in v):
            raise ValueError("a number in d is far outside the panel")
        i += n
        rel = command.islower()
        if up == "Z":
            if points:
                x, y = points[0]
                out.append((points, True))
                points = []
            before = up
            continue
        if up == "H":
            v = [v[0] + (x if rel else 0), y]
        elif up == "V":
            v = [x, v[0] + (y if rel else 0)]
        elif up == "A":
            v = v[:5] + ([v[5] + x, v[6] + y] if rel else v[5:])
        elif rel:
            v = [z + (y if k % 2 else x) for k, z in enumerate(v)]
        if up == "M":
            if points:
                out.append((points, False))
            points = [(v[0], v[1])]
            command = "l" if rel else "L"  # more pairs after M are lines
        else:
            points = points or [(x, y)]  # after Z, on from where it closed
            if up in "LHV":
                points.append((v[-2], v[-1]))
            elif up == "A":
                points += arc(x, y, *v)
            else:
                if up in "ST":
                    mirror = (2 * x - control[0], 2 * y - control[1]) if control and before in ("CS" if up == "S" else "QT") else (x, y)
                    v = [*mirror, *v]
                p = [(x, y), *zip(v[::2], v[1::2])]
                control = p[-2]
                bezier(*p)
        if up not in "CSQT":
            control = None
        x, y, before = v[-2], v[-1], up
    if points:
        out.append((points, False))
    if not out:
        raise ValueError("d is empty")
    return out


def outline(paths, width):
    """A line of some width as polygons that all turn the same way, so their union is what's painted."""
    r, polygons = max(width, .4) / 2, []
    for points, closed in paths:
        for a, b in zip(points, points[1:] + (points[:1] if closed else [])):
            size = math.dist(a, b)
            if size:
                nx, ny = (b[1] - a[1]) / size * r, (a[0] - b[0]) / size * r
                polygons.append([(a[0] + nx, a[1] + ny), (a[0] - nx, a[1] - ny), (b[0] - nx, b[1] - ny), (b[0] + nx, b[1] + ny)])
        if r * SCALE > .6 or len(points) == 1:
            n = max(6, min(24, int(r * 4)))
            for px, py in points:
                polygons.append([(px + r * math.cos(-2 * math.pi * k / n), py + r * math.sin(-2 * math.pi * k / n)) for k in range(n)])
    return [p if sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(p, p[1:] + p[:1])) > 0 else p[::-1] for p in polygons]


def png(w, h, pixels):
    """RGB bytes as a PNG file."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\0" + pixels[y * w * 3:(y + 1) * w * 3] for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


class Panel:
    def __init__(self, pigment, size=(W, H)):
        self.tints, self.strokes = tints(pigment), []
        self.w, self.h = round(size[0] * SCALE), round(size[1] * SCALE)
        self.wipe()

    def wipe(self):
        self.pixels = bytearray(bytes(self.tints[10]) * (self.w * self.h))

    @staticmethod
    def check(s):
        """A stroke as asked for -> one that can be painted. Raises ValueError."""
        if not isinstance(s, dict) or not isinstance(s.get("d"), str):
            raise ValueError("a stroke needs d, an SVG path")
        if len(s["d"]) > 2500:
            raise ValueError("d is longer than 2500 characters; split it into several strokes")
        flatten(s["d"])
        clean = {"d": " ".join(s["d"].split())}
        for key in ("fill", "line"):
            tint = s.get(key)
            if tint is not None and (isinstance(tint, bool) or not isinstance(tint, int | float) or not 0 <= tint <= 10):
                raise ValueError(f"{key} must be a tint from 0 to 10")
            clean[key] = None if tint is None else round(tint)
        if clean["fill"] is None and clean["line"] is None:
            raise ValueError("a stroke needs fill, line or both")
        try:
            clean["width"] = min(200.0, max(.3, float(s.get("width") or 2)))
            clean["opacity"] = min(1.0, max(.03, float(s["opacity"] if s.get("opacity") is not None else 1)))
        except (TypeError, ValueError):
            raise ValueError("width and opacity must be numbers") from None
        return clean

    def add(self, strokes):
        for s in strokes:
            self.strokes.append(s)
            self.put(s)

    def undo(self, n):
        n = min(n, len(self.strokes))
        del self.strokes[len(self.strokes) - n:]
        self.wipe()
        for s in self.strokes:
            self.put(s)
        return n

    def put(self, s):
        paths = flatten(s["d"])
        if s["fill"] is not None:
            self.area([p for p, _ in paths if len(p) > 2], self.tints[s["fill"]], s["opacity"])
        if s["line"] is not None:
            self.area(outline(paths, s["width"]), self.tints[s["line"]], s["opacity"])

    def area(self, polygons, color, opacity, fine=2):
        """Fill the union (nonzero winding) of some polygons, with soft edges."""
        rows = {}  # each fine row -> where edges cross it
        for polygon in polygons:
            for (x0, y0), (x1, y1) in zip(polygon, polygon[1:] + polygon[:1]):
                if y0 == y1:
                    continue
                way = 1 if y1 > y0 else -1
                if way < 0:
                    x0, y0, x1, y1 = x1, y1, x0, y0
                a, b, step = y0 * SCALE * fine, y1 * SCALE * fine, (x1 - x0) / (y1 - y0) / fine
                for row in range(max(0, math.ceil(a - .5)), min(self.h * fine, math.ceil(b - .5))):
                    rows.setdefault(row, []).append((x0 * SCALE + (row + .5 - a) * step, way))
        cover = {}
        for row, crossings in rows.items():
            crossings.sort()
            line, wind, left = cover.setdefault(row // fine, [0.0] * (self.w + 2)), 0, 0
            for x, way in crossings:
                if not wind:
                    left = x
                wind += way
                if not wind:
                    a, b = max(0.0, left), min(float(self.w), x)
                    if b > a:  # as changes in cover from one pixel to the next, summed below
                        for edge, sign in ((a, 1), (b, -1)):
                            px = int(edge)
                            line[px] += sign * (px + 1 - edge)
                            line[px + 1] += sign * (edge - px)
        pixels = self.pixels
        for y, line in cover.items():
            total, at = 0.0, y * self.w * 3
            for x in range(self.w):
                total += line[x]
                k = total / fine * opacity
                if k > .995:
                    pixels[at:at + 3] = bytes(color)
                elif k > .004:
                    for c in range(3):
                        pixels[at + c] = round(pixels[at + c] + (color[c] - pixels[at + c]) * k)
                at += 3

    def png(self):
        return png(self.w, self.h, self.pixels)
