"""The mural wall: every painter gets one panel, one colour and the same topic.

    environment:
      name: wall
      command: [python3, server.py, --topic, "the sea at night", --minutes, 12]

Painters paint with SVG paths, a few strokes at a time, and get a picture of their panel back each
time. Nobody sees another panel, and nothing here says which is best: that's for whoever watches.
Each panel is saved as a PNG in this environment's folder in the run.
"""
import base64
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
from canvas import PIGMENTS, H, Panel, W  # noqa: E402
from mcp import args, serve, show  # noqa: E402

STROKES, AT_ONCE = 160, 10
TINT = {"type": ["integer", "null"], "minimum": 0, "maximum": 10}
TOOLS = [
    {"name": "look", "description": "Your topic, your colour, the rules, the time left, and a picture of your panel. Call it first.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "paint",
     "description": f"Paint 1 to {AT_ONCE} strokes on your panel, in order, each over what is there. You get a picture of "
                    f"your panel back. The panel is {W} wide and {H} high; 0,0 is the top left corner.",
     "inputSchema": {"type": "object", "properties": {
         "strokes": {"type": "array", "minItems": 1, "maxItems": AT_ONCE, "items": {"type": "object", "properties": {
             "d": {"type": "string", "description": "an SVG path, e.g. M20 300 C80 250 200 250 280 300 Z"},
             "fill": {**TINT, "description": "tint to fill the shape with, 0 (darkest) to 10 (lightest); leave out for no fill"},
             "line": {**TINT, "description": "tint to draw along the path with; leave out for no line"},
             "width": {"type": "number", "description": "width of the line (default 2)"},
             "opacity": {"type": "number", "description": "0 to 1 (default 1); low values build up glow, mist and shadow"}},
             "required": ["d"]}},
         "note": {"type": "string", "maxLength": 90, "description": "a few words on what you are painting now, for the people watching"}},
         "required": ["strokes", "note"]}},
    {"name": "undo", "description": "Take back your last strokes. They count as unused again.",
     "inputSchema": {"type": "object", "properties": {"count": {"type": "integer", "minimum": 1}}, "required": ["count"]}},
    {"name": "finish", "description": "Sign your mural. After this you can't change it.",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string", "maxLength": 60},
         "statement": {"type": "string", "maxLength": 160, "description": "one sentence for the wall label"}},
         "required": ["title", "statement"]}},
]


class Wall:
    def __init__(self, topic, painters, minutes, folder=None, show=lambda state: None):
        self.topic, self.folder, self.show = topic, folder, show
        self.panels = {p: Panel(i) for i, p in enumerate(painters)}
        self.signed, self.deadline, self.turn = {}, time.time() + 60 * minutes, 0
        self.lock = threading.Lock()
        self.tell(kind="open", topic=topic, deadline=self.deadline, size=[W, H], strokes=STROKES, tints={
            p: ["#%02x%02x%02x" % t for t in panel.tints] for p, panel in self.panels.items()})

    def tell(self, **what):
        """Show a change, not the whole wall: view.html adds them up. (The turn makes each one different.)"""
        self.turn += 1
        self.show({"turn": self.turn, **what})

    def picture(self, me, text):
        png = self.panels[me].png()
        if self.folder:
            (self.folder / f"{me}.png").write_bytes(png)
        return [{"type": "text", "text": text}, {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode()}], False

    def left(self, me):
        s = max(0, int(self.deadline - time.time()))
        return f"{len(self.panels[me].strokes)} of {STROKES} strokes used, {s // 60} min {s % 60} s left."

    def look(self, me):
        i = list(self.panels).index(me)
        return self.picture(me, f"""THE TOPIC: {self.topic}

Your panel is {W} wide and {H} high. Your colour is {PIGMENTS[i % len(PIGMENTS)][0]}, in 11 tints: 0 is almost black, 10 almost white (the bare wall).
You can use {STROKES} strokes, up to {AT_ONCE} at a time. The {len(self.panels) - 1} other painters have the same topic, a panel each and another colour. You can't see their panels.
Sign with finish when it is done; an unsigned mural is shown as it is when time runs out.
{self.left(me)}""")

    def closed(self, me):
        if me in self.signed:
            return "Your mural is signed. You are done: end your turn."
        if time.time() > self.deadline:
            return "Time is up. Your mural stays as it is: end your turn."

    def paint(self, me, strokes, note):
        panel = self.panels[me]
        if why := self.closed(me):
            return why, True
        if not isinstance(strokes, list) or not 0 < len(strokes) <= AT_ONCE:
            return f"strokes must be a list of 1 to {AT_ONCE}.", True
        if len(panel.strokes) + len(strokes) > STROKES:
            return f"That's more strokes than you have. {self.left(me)}", True
        clean = []
        for n, s in enumerate(strokes, 1):
            try:
                clean.append(Panel.check(s))
            except ValueError as wrong:
                return f"Nothing was painted. Stroke {n}: {wrong}.", True
        panel.add(clean)
        self.tell(kind="paint", who=me, strokes=clean, note=" ".join(str(note or "").split())[:90])
        return self.picture(me, f"Painted. {self.left(me)}")

    def undo(self, me, count):
        if why := self.closed(me):
            return why, True
        n = self.panels[me].undo(max(1, int(count)))
        self.tell(kind="undo", who=me, count=n)
        return self.picture(me, f"Took back {n}. {self.left(me)}")

    def finish(self, me, title, statement):
        if me in self.signed:
            return self.closed(me), True
        if not self.panels[me].strokes:
            return "Your panel is still empty.", True
        self.signed[me] = " ".join(str(title or "Untitled").split())[:60]
        self.tell(kind="signed", who=me, title=self.signed[me], statement=" ".join(str(statement or "").split())[:160])
        return "Signed. You are done: end your turn.", False


def main():
    a = args(lambda p: (p.add_argument("--topic", required=True), p.add_argument("--minutes", type=float, default=12)))
    wall = Wall(a.topic, a.agents, a.minutes, a.dir, show)

    def call(me, tool, given):
        if me not in wall.panels:
            return "You are not one of the painters.", True
        with wall.lock:
            if tool == "look":
                return wall.look(me)
            if tool == "paint":
                return wall.paint(me, given.get("strokes"), given.get("note"))
            if tool == "undo":
                return wall.undo(me, given.get("count") or 1)
            return wall.finish(me, given.get("title"), given.get("statement"))

    serve("wall", TOOLS, call)


if __name__ == "__main__":
    main()
