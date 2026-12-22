"""The comic page: four frames of strokes, characters and speech bubbles, and what they look like.

A character is drawn once, on a 100 x 140 sheet (feet at the bottom, facing right), then placed in
any frame at a size, flipped or not. Lettering is done here, so bubbles always hold real text.
"""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mural"))
from canvas import SCALE, Panel, flatten, outline, png, tints  # noqa: E402

FRAMES, FW, FH, CW, CH = 4, 400, 300, 100, 140
PAPER, INK = (250, 248, 243), (24, 22, 20)
LETTER, ROW, WRAP = 8, 14, 20  # a letter's width, a line's height, letters per line

# A 5 x 7 pixel font, space to Z: five columns a letter, the lowest bit on top. Bubbles are in capitals.
FONT = bytes.fromhex(
    "0000000000 00005F0000 0007000700 147F147F14 242A7F2A12 2313086462 3649562050 0008070300 001C224100 0041221C00 2A1C7F1C2A"
    "08083E0808 0080703000 0808080808 0000606000 2010080402 3E5149453E 00427F4000 7249494946 2141494D33 1814127F10 2745454539"
    "3C4A494931 4121110907 3649494936 464949291E 0000140000 0040340000 0008142241 1414141414 0041221408 0201590906 3E415D594E"
    "7C1211127C 7F49494936 3E41414122 7F4141413E 7F49494941 7F09090901 3E41415173 7F0808087F 00417F4100 2040413F01 7F08142241"
    "7F40404040 7F021C027F 7F0408107F 3E4141413E 7F09090906 3E4151215E 7F09192946 2649494932 03017F0103 3F4040403F 1F2040201F"
    "3F4038403F 6314081463 0304780403 6159494D43")
PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "—": "-", "–": "-", "…": "...", "[": "(", "]": ")"})


def wrap(text):
    lines = [""]
    for word in text.split():
        while len(word) > WRAP:
            lines, word = [*lines, word[:WRAP]], word[WRAP:]
        if lines[-1] and len(lines[-1]) + 1 + len(word) > WRAP:
            lines.append("")
        lines[-1] = f"{lines[-1]} {word}".strip()
    return [line for line in lines if line]


def bubble(text, x, y, head=None, shout=False):
    """A speech bubble centred near x, y and kept inside the frame; its tail points at head."""
    text = "".join(c for c in " ".join(str(text).translate(PLAIN).upper().split()) if " " <= c <= "Z")
    lines = wrap(text)
    w, h = max(map(len, lines), default=1) * LETTER + 20, len(lines) * ROW + 14
    x, y = min(FW - w / 2 - 5, max(w / 2 + 5, x)), min(FH - h / 2 - 5, max(h / 2 + 5, y))
    b = {"kind": "line", "lines": lines, "x": round(x, 1), "y": round(y, 1), "w": w, "h": h, "shout": bool(shout), "tail": None}
    if head:
        dx, dy = head[0] - x, head[1] - y
        size = math.hypot(dx, dy) or 1
        edge = min(w / 2 / abs(dx) if dx else 1e9, h / 2 / abs(dy) if dy else 1e9)
        if edge < .9:  # the head isn't behind the bubble
            reach = edge + (1 - edge) * .6
            nx, ny, k = -dy / size * 6, dx / size * 6, edge * .8
            b["tail"] = [round(v, 1) for v in (x + dx * k + nx, y + dy * k + ny, x + dx * reach, y + dy * reach, x + dx * k - nx, y + dy * k - ny)]
    return b


def box(item):
    """Where a character or a bubble is: left, top, right, bottom."""
    if item["kind"] == "line":
        return item["x"] - item["w"] / 2, item["y"] - item["h"] / 2, item["x"] + item["w"] / 2, item["y"] + item["h"] / 2
    s = item["scale"]
    return item["x"] - CW / 2 * s, item["y"] - CH * s, item["x"] + CW / 2 * s, item["y"]


def overlap(a, b):
    """How much of b is covered by a, 0 to 1."""
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    return max(0, w) * max(0, h) / ((b[2] - b[0]) * (b[3] - b[1]))


class Picture(Panel):
    """Pixels for the agents to look at. People see the same things drawn by view.html."""
    def __init__(self, inks, size):
        self.inks = inks  # painter -> tints
        super().__init__(0, size)

    def wipe(self):
        self.pixels = bytearray(bytes(PAPER) * (self.w * self.h))

    def stroke(self, who, s, move=lambda p: p, scale=1):
        paths = [([move(p) for p in points], closed) for points, closed in flatten(s["d"])]
        if s["fill"] is not None:
            self.area([p for p, _ in paths if len(p) > 2], self.inks[who][s["fill"]], s["opacity"])
        if s["line"] is not None:
            self.area(outline(paths, s["width"] * scale), self.inks[who][s["line"]], s["opacity"])

    def character(self, who, strokes, x, y, scale=1, flip=False):
        k = -scale if flip else scale
        for s in strokes:
            self.stroke(who, s, lambda p: (x + (p[0] - CW / 2) * k, y + (p[1] - CH) * scale), scale)

    def bubble(self, who, b):
        l, t, r, btm = box(b)
        rect = [(l, t), (r, t), (r, btm), (l, btm)]
        tail = [tuple(b["tail"][i:i + 2]) for i in (0, 2, 4)] if b["tail"] else None
        for shape in filter(None, (tail, rect)):
            self.area(outline([(shape, True)], 5 if b["shout"] else 3), self.inks[who][3], 1)
        for shape in filter(None, (rect, tail)):
            self.area([shape], (255, 255, 255), 1)
        for n, line in enumerate(b["lines"]):
            left = round((b["x"] - len(line) * LETTER / 2 + 1) * SCALE)
            top = round((b["y"] - len(b["lines"]) * ROW / 2 + n * ROW + 2) * SCALE)
            for i, c in enumerate(line):
                for col, bits in enumerate(FONT[(ord(c) - 32) * 5:(ord(c) - 32) * 5 + 5]):
                    for row in range(8):
                        if bits >> row & 1:
                            for py in (0, 1):
                                at = ((top + row * 2 + py) * self.w + left + i * LETTER * 3 // 2 + col * 2) * 3
                                self.pixels[at:at + 6] = bytes(INK) * 2


def draw_frame(inks, cast, items):
    pic = Picture(inks, (FW, FH))
    for item in items:
        if item["kind"] == "stroke":
            pic.stroke(item["who"], item["stroke"])
        elif item["kind"] == "cast":
            pic.character(item["who"], cast.get(item["who"], []), item["x"], item["y"], item["scale"], item["flip"])
    for item in items:
        if item["kind"] == "line":
            pic.bubble(item["who"], item)
    return pic


def page(pictures):
    """The four frames, two by two, as one PNG at full size, and one half as big."""
    gap, w, h = 18, pictures[0].w, pictures[0].h
    W, H = 2 * w + 3 * gap, 2 * h + 3 * gap
    out = bytearray(b"\xff" * (W * H * 3))
    for i, pic in enumerate(pictures):
        left, top = gap + (i % 2) * (w + gap), gap + (i // 2) * (h + gap)
        for y in range(-3, h + 3):
            at = ((top + y) * W + left - 3) * 3
            out[at:at + (w + 6) * 3] = bytes(INK) * (w + 6)
            if 0 <= y < h:
                out[at + 9:at + 9 + w * 3] = pic.pixels[y * w * 3:(y + 1) * w * 3]
    small = bytearray()
    for y in range(0, H - 1, 2):
        a, b = out[y * W * 3:(y + 1) * W * 3], out[(y + 1) * W * 3:(y + 2) * W * 3]
        for x in range(0, (W - 1) * 3, 6):
            small += bytes((a[x + c] + a[x + 3 + c] + b[x + c] + b[x + 3 + c]) // 4 for c in range(3))
    return png(W, H, out), png((W) // 2, H // 2, small)


__all__ = ["CH", "CW", "FH", "FRAMES", "FW", "Panel", "Picture", "box", "bubble", "draw_frame", "overlap", "page", "tints"]
