"""A writers' room and a drawing table: the agents make one four-panel comic together.

    environment:
      name: studio
      command: [python3, server.py, --topic, "Three AIs share an apartment"]

Each agent plays one character, in one colour, and only it can draw that character and write its
lines; all of them are in every panel, so no panel is one agent's. The session goes in steps, and
the studio wakes whoever is needed:

  pitch    everyone pitches an idea, without seeing the others'
  react    one at a time: say what you think, vote for someone else's
  script   the winner writes the four panels
  cast     everyone designs their character
  draw     panel by panel: one sets the scene, then the others step in one by one
  notes    everyone looks at the whole strip and may ask one other for one fix
  fix      they fix it

Nobody judges the result. strip.png in this environment's folder in the run is the finished page.
"""
import base64
import sys
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
from mcp import args, out, send, serve, show  # noqa: E402
from strip import CH, CW, FH, FRAMES, FW, Panel, Picture, box, bubble, draw_frame, overlap, page, tints  # noqa: E402

LEAD, EXTRA, SHEET, PATIENCE = 36, 14, 30, 300  # strokes for the scene, for a guest, for a character; seconds a step may take
TINT = {"type": ["integer", "null"], "minimum": 0, "maximum": 10}
STROKES = {"type": "array", "minItems": 1, "maxItems": 15, "items": {"type": "object", "required": ["d"], "properties": {
    "d": {"type": "string", "description": "an SVG path, e.g. M20 200 C80 150 200 150 280 200 Z"},
    "fill": {**TINT, "description": "tint of your colour to fill with, 0 (darkest) to 10 (almost white); leave out for no fill"},
    "line": {**TINT, "description": "tint to draw along the path with; leave out for no line"},
    "width": {"type": "number", "description": "width of the line (default 2)"},
    "opacity": {"type": "number", "description": "0 to 1 (default 1)"}}}}
PANEL = {"type": "integer", "minimum": 1, "maximum": FRAMES, "description": "only when fixing: which panel"}


def tool(name, description, required=(), **properties):
    return {"name": name, "description": description, "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


TEXT = {"type": "string", "maxLength": 400}
TOOLS = [
    tool("look", "What is going on, what is asked of you now, everything said so far, and pictures. Call it whenever you are woken."),
    tool("pitch", "Pitch your idea for the strip to the room, in 2 or 3 sentences, punchline included.", ["idea"], idea=TEXT),
    tool("react", "Say what you think of the pitches, straight to the others, and vote for one that isn't yours.", ["say", "vote"],
         say=TEXT, vote={"type": "string", "description": "whose pitch"}),
    tool("script", "Write the strip everyone will draw.", ["title", "panels"], title={"type": "string", "maxLength": 50},
         panels={"type": "array", "minItems": FRAMES, "maxItems": FRAMES, "items": {"type": "object", "required": ["scene", "lines"], "properties": {
             "scene": {"type": "string", "maxLength": 240, "description": "where we are and what everyone is doing"},
             "lines": {"type": "string", "maxLength": 300, "description": "who says what; they may improve their own line"}}}}),
    tool("design", f"Draw your character, once, for the whole strip: {CW} wide, {CH} high, feet at y={CH}, head near the top, facing right. "
                   "Calling it again starts it over. You get a picture back.", ["strokes"], strokes={**STROKES, "maxItems": SHEET}),
    tool("draw", f"Draw in the panel ({FW} wide, {FH} high, 0,0 top left): the scene if you lead it, otherwise props and expressions. "
                 "You get a picture back.", ["strokes"], strokes=STROKES, panel=PANEL),
    tool("erase", "Take back your own last strokes in the panel.", ["count"], count={"type": "integer", "minimum": 1}, panel=PANEL),
    tool("place", "Put your character in the panel. Calling it again moves it.", ["x", "y", "scale"],
         x={"type": "number", "description": "where its feet are, across"}, y={"type": "number", "description": f"where its feet are, down; the floor is often near {FH - 20}"},
         scale={"type": "number", "description": f"1 = {CW} x {CH}; about 1 to 1.4 fits three characters"},
         flip={"type": "boolean", "description": "true: faces left"}, panel=PANEL),
    tool("line", "Your character's speech bubble (one per panel; calling it again changes it). The studio does the lettering and the tail. "
                 "Place your character first.", ["text", "x", "y"], text={"type": "string", "maxLength": 80, "description": "short: 10 words or fewer. Empty: no bubble"},
         x={"type": "number", "description": "middle of the bubble"}, y={"type": "number", "description": "middle of the bubble; bubbles usually sit in the top third"},
         shout={"type": "boolean"}, panel=PANEL),
    tool("note", "Ask one other to fix one thing of theirs, or say the strip is good as it is.", ["say"], say=TEXT,
         to={"type": "string", "description": "who should fix something; leave out if nothing needs fixing"}),
    tool("done", "Hand over: you are finished with this step. Say something to the others about it.", ["say"], say=TEXT),
]


def text_of(value, size=400):
    return " ".join(str(value or "").split())[:size]


class Studio:
    def __init__(self, topic, people, folder=None, show=lambda state: None, send=lambda to, text: None):
        self.topic, self.people, self.folder, self.show, self.send = topic, people, folder, show, send
        self.inks = {p: tints(i) for i, p in enumerate(people)}
        self.pitches, self.votes, self.asks = {}, {}, []
        self.title, self.script, self.author = topic, [], people[0]
        self.cast, self.panels, self.talk = {}, [[] for _ in range(FRAMES)], []
        self.gone, self.counter, self.finished, self.lock = set(), 0, False, threading.RLock()
        self.tell("open", topic=topic, size=[FW, FH], sheet=[CW, CH], people=people,
                  tints={p: ["#%02x%02x%02x" % t for t in self.inks[p]] for p in people})
        self.plan = [("pitch", people, None)] + [("react", [p], None) for p in people] + [("script", None, None), ("cast", people, None)]
        self.enter(wake=False)

    # ---- telling the people watching, and the room

    def tell(self, kind, **what):
        """Show a change; view.html adds them up. (The number makes each one different.)"""
        self.counter += 1
        self.show({"turn": self.counter, "kind": kind, **what})

    def say(self, who, text, about="", to=None):
        text = text_of(text)
        if text:
            self.talk.append((who, about, text))
            self.tell("say", who=who, text=text, about=about, to=to)

    # ---- the steps

    def enter(self, wake=True):
        """Start the next step that someone can take."""
        while True:
            if not self.plan:
                if self.step_kind() == "notes" and self.asks:
                    self.plan = [("fix", [p for p in self.people if any(to == p for _, to, _ in self.asks)], None)]
                else:
                    return self.finish()
            kind, who, panel = self.plan.pop(0)
            if kind == "script":
                who = [self.winner()]
            self.step = (kind, panel, who[0])
            self.waiting = [p for p in who if p not in self.gone]
            self.used = {p: 0 for p in self.people}
            self.since = time.time()
            if self.waiting:
                break
            self.leave()
        self.tell("step", step=kind, panel=panel, who=self.waiting)
        if wake:
            for p in self.waiting:
                self.send(p, f"{self.task(p)} Call look first.")

    def step_kind(self):
        return self.step[0]

    def leave(self):
        """What a finished step sets up."""
        kind = self.step_kind()
        if kind == "script":
            if not self.script:  # the writer never delivered: the pitch is the script
                self.script = [{"scene": f"Part {i + 1} of 4 of the pitch: {self.pitches.get(self.author, self.topic)}", "lines": ""} for i in range(FRAMES)]
                self.tell("script", who=self.author, title=self.title, panels=self.script)
            n = len(self.people)
            for i in range(FRAMES):  # everyone leads one; the author leads the last
                first = self.people.index(self.author) + 1 + i
                order = [self.people[(first + k) % n] for k in range(n)]
                self.plan += [("draw", [p], i) for p in (order if i < FRAMES - 1 else [self.author, *[p for p in order if p != self.author]])]
            self.plan.append(("notes", self.people, None))

    def pass_on(self, me):
        if me in self.waiting:
            self.waiting.remove(me)
            if self.waiting:
                self.tell("step", step=self.step_kind(), panel=self.step[1], who=self.waiting)
            else:
                self.leave()
                self.enter()

    def winner(self):
        counts = {p: sum(v == p for v in self.votes.values()) for p in self.pitches if p not in self.gone}
        self.author = max(counts, key=counts.get) if counts else next((p for p in self.people if p not in self.gone), self.people[0])
        self.tell("winner", who=self.author)
        return self.author

    def finish(self):
        self.finished, self.waiting = True, []
        if self.folder:
            (self.folder / "strip.png").write_bytes(page([self.picture(i) for i in range(FRAMES)])[0])
        self.tell("finished", title=self.title)
        for p in self.people:
            if p not in self.gone:
                self.send(p, "The strip is finished. Thank you! There is nothing left to do: end your turn.")

    def check_time(self):
        """Someone ended their turn without handing over, or is stuck: go on without them."""
        if not self.finished and time.time() - self.since > PATIENCE:
            late, self.waiting = self.waiting, self.waiting[-1:]
            self.tell("late", who=late)
            self.pass_on(self.waiting[0])

    def stopped(self, who):
        self.gone.add(who)
        if not self.finished:
            self.pass_on(who)

    # ---- what they see

    def task(self, me):
        kind, panel, lead = self.step
        if self.finished:
            return "The strip is finished. End your turn."
        if me not in self.waiting:
            return f"Nothing for you right now (waiting on {', '.join(self.waiting)}). End your turn; the studio wakes you."
        if kind == "pitch":
            return "Pitch your idea for the strip with `pitch`. The others pitch at the same time; you'll see theirs next."
        if kind == "react":
            return "Read the pitches and what was said about them. Answer the others with `react` and vote for a pitch that isn't yours."
        if kind == "script":
            return "Your pitch won. Write the four panels with `script`: use the best of what the others said, and give everyone something to do in every panel."
        if kind == "cast":
            return (f"Design your character with `design` (up to {SHEET} strokes). It must read at a small size: a clear silhouette, a big face, dark outline, one "
                    "funny detail. Look at the picture, improve it once or twice, then call `done`.")
        if kind == "draw" and me == lead:
            return (f"You lead panel {panel + 1}. Draw the scene (up to {LEAD} strokes): a simple room or place in light tints (6 to 9), so the characters "
                    "stand out, with only the props the joke needs. Leave the top third free for bubbles and room for everyone. Then `place` your character, "
                    "give it its `line`, and call `done` with a word to the next one.")
        if kind == "draw":
            return (f"Step into panel {panel + 1}: `place` your character so it reacts to what is there, and give it its `line` in reading order (left to right, top to "
                    f"bottom) without covering anyone. You may add up to {EXTRA} strokes with `draw` (a prop, sweat, motion). Then call `done` with a word to the others.")
        if kind == "notes":
            return "Read the whole strip as a reader would. Use `note`: ask one of the others to fix the one thing of theirs that hurts the joke most, or say it's good."
        wants = "; ".join(f"{a} asks: {t}" for a, to, t in self.asks if to == me)
        return f"Fix what you were asked: {wants}. Use place, line, draw (up to {EXTRA} strokes) or erase with the panel's number, then call `done` with an answer."

    def picture(self, i):
        return draw_frame(self.inks, self.cast, self.panels[i])

    def sheet(self, who):
        pic = Picture(self.inks, (CW, CH))
        pic.character(who, self.cast.get(who, []), CW / 2, CH)
        return pic.png()

    @staticmethod
    def answer(text, *images):
        return [{"type": "text", "text": text}] + [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(i).decode()} for i in images], False

    def in_panel(self, i):
        rows = []
        for item in self.panels[i]:
            if item["kind"] != "stroke":
                l, t, r, b = map(round, box(item))
                what = f"{item['who']}'s character" + (" (faces left)" if item.get("flip") else "") if item["kind"] == "cast" else f"{item['who']}'s bubble \"{' '.join(item['lines'])}\""
                rows.append(f"  {what}: x {l} to {r}, y {t} to {b}")
        return "\n".join(rows) or "  no characters or bubbles yet"

    def look(self, me):
        kind, panel, _ = self.step
        parts = [f"THE STUDIO. {', '.join(self.people)} are making one {FRAMES}-panel comic strip together.\nTOPIC: {self.topic}",
                 f"You play a character: yourself. You draw in {me}'s colour only, in 11 tints from 0 (almost black) to 10 (almost white). Only you can draw your "
                 "character and write its lines, and all of you are in every panel.", f"NOW: {self.task(me)}"]
        if self.pitches and kind != "pitch":
            parts.append("PITCHES:\n" + "\n".join(f"  {p}: {t}" for p, t in self.pitches.items()))
        if self.script:
            parts.append(f"SCRIPT: \"{self.title}\", by {self.author}\n" + "\n".join(f"  Panel {i + 1}: {s['scene']} LINES: {s['lines']}" for i, s in enumerate(self.script)))
        said = [f"  {w}: {t}" for w, about, t in self.talk if about != "pitch"]
        if said:
            parts.append("SAID SO FAR:\n" + "\n".join(said[-14:]))
        images = []
        if kind == "cast":
            images = [self.sheet(me)] if self.cast.get(me) else []
        elif kind == "draw":
            parts.append(f"IN PANEL {panel + 1} NOW ({FW} x {FH}):\n{self.in_panel(panel)}")
            parts.append("Pictures: panel " + str(panel + 1) + " now" + (", then the whole page so far" if panel else "") + ".")
            images = [self.picture(panel).png()] + ([page([self.picture(i) for i in range(FRAMES)])[1]] if panel else [])
        elif kind in ("notes", "fix") or self.finished:
            parts += [f"PANEL {i + 1}:\n{self.in_panel(i)}" for i in range(FRAMES)]
            images = [page([self.picture(i) for i in range(FRAMES)])[0]]
        return self.answer("\n\n".join(parts), *images)

    # ---- what they do

    def allowed(self, me, *kinds):
        if self.finished or me not in self.waiting or self.step_kind() not in kinds:
            raise ValueError(f"Not now. {self.task(me)}")

    def where(self, given):
        """The panel being worked on: the step's, or when fixing the one they name."""
        if self.step_kind() == "draw":
            return self.step[1]
        i = given.get("panel")
        if not isinstance(i, int) or not 1 <= i <= FRAMES:
            raise ValueError(f"Say which panel (1 to {FRAMES}).")
        return i - 1

    def strokes(self, me, given, limit):
        strokes = given.get("strokes")
        if not isinstance(strokes, list) or not strokes:
            raise ValueError("strokes must be a list with at least one stroke.")
        if self.used[me] + len(strokes) > limit:
            raise ValueError(f"That's too many: you have {limit - self.used[me]} of {limit} strokes left in this step. Nothing was drawn.")
        clean = []
        for n, s in enumerate(strokes, 1):
            try:
                clean.append(Panel.check(s))
            except ValueError as wrong:
                raise ValueError(f"Nothing was drawn. Stroke {n}: {wrong}.") from None
        self.used[me] += len(strokes)
        return clean

    def put(self, i, item, replace=False):
        """Add something to a panel; a character or a bubble replaces the one its owner had there."""
        old = [x for x in self.panels[i] if replace and x["who"] == item["who"] and x["kind"] == item["kind"]]
        self.panels[i] = [x for x in self.panels[i] if x not in old]
        self.counter += 1
        item["id"] = self.counter
        self.panels[i].append(item)
        return [x["id"] for x in old]

    def mine(self, i, me, kind):
        return next((x for x in self.panels[i] if x["who"] == me and x["kind"] == kind), None)

    def crowding(self, i, item):
        """What a character or bubble covers, or is covered by, in words."""
        said = []
        for other in self.panels[i]:
            if other is item or other["kind"] == "stroke":
                continue
            top, under = (item, other) if item["kind"] == "line" else (other, item)
            if top["kind"] != "line":
                continue
            space = box(under)
            if under["kind"] == "cast":  # only the head matters
                space = (space[0] + (space[2] - space[0]) * .2, space[1], space[2] - (space[2] - space[0]) * .2, space[1] + (space[3] - space[1]) * .4)
            if overlap(box(top), space) > .08:
                said.append(f"{top['who']}'s bubble covers {under['who']}'s {'bubble' if under['kind'] == 'line' else 'head'}")
        return f" CAREFUL: {'; '.join(said)}. Move yours." if said else ""

    def act(self, me, tool, given):
        """One tool call -> (what they see, is it an error)."""
        if tool == "look":
            return self.look(me)
        if tool == "pitch":
            self.allowed(me, "pitch")
            self.pitches[me] = text_of(given.get("idea")) or "no idea"
            self.say(me, self.pitches[me], "pitch")
        elif tool == "react":
            self.allowed(me, "react")
            vote = given.get("vote")
            if vote not in self.pitches or vote == me:
                raise ValueError(f"Vote for one of: {', '.join(p for p in self.pitches if p != me)}.")
            self.votes[me] = vote
            self.say(me, given.get("say"), "vote", vote)
        elif tool == "script":
            self.allowed(me, "script")
            panels = given.get("panels")
            if not isinstance(panels, list) or len(panels) != FRAMES or not all(isinstance(p, dict) for p in panels):
                raise ValueError(f"The script needs exactly {FRAMES} panels, each with scene and lines.")
            self.title = text_of(given.get("title"), 50) or self.topic
            self.script = [{"scene": text_of(p.get("scene"), 240), "lines": text_of(p.get("lines"), 300)} for p in panels]
            self.tell("script", who=me, title=self.title, panels=self.script)
        elif tool == "design":
            self.allowed(me, "cast")
            self.used[me] = 0
            self.cast[me] = self.strokes(me, given, SHEET)
            self.tell("cast", who=me, strokes=self.cast[me])
            return self.answer("Your character. Improve it with another design, or call done.", self.sheet(me))
        elif tool == "draw":
            self.allowed(me, "draw", "fix")
            i, limit = self.where(given), LEAD if self.step_kind() == "draw" and me == self.step[2] else EXTRA
            items = [{"kind": "stroke", "who": me, "stroke": s} for s in self.strokes(me, given, limit)]
            for item in items:
                self.put(i, item)
            self.tell("put", panel=i, items=items, gone=[])
            return self.answer(f"Drawn. {limit - self.used[me]} strokes left in this step.", self.picture(i).png())
        elif tool == "erase":
            self.allowed(me, "draw", "fix")
            i = self.where(given)
            mine = [x for x in self.panels[i] if x["who"] == me and x["kind"] == "stroke"][-max(1, int(given.get("count") or 1)):]
            self.panels[i] = [x for x in self.panels[i] if x not in mine]
            self.used[me] = max(0, self.used[me] - len(mine))
            self.tell("put", panel=i, items=[], gone=[x["id"] for x in mine])
            return self.answer(f"Took back {len(mine)}.", self.picture(i).png())
        elif tool == "place":
            self.allowed(me, "draw", "fix")
            i = self.where(given)
            item = {"kind": "cast", "who": me, "x": min(FW, max(0, float(given["x"]))), "y": min(FH + 80, max(40, float(given["y"]))),
                    "scale": min(3, max(.3, float(given.get("scale") or 1))), "flip": bool(given.get("flip"))}
            gone, items = self.put(i, item, replace=True), [item]
            if speech := self.mine(i, me, "line"):  # its tail follows
                moved = {**bubble(" ".join(speech["lines"]), speech["x"], speech["y"], self.head(item), speech["shout"]), "who": me}
                gone += self.put(i, moved, replace=True)
                items.append(moved)
            self.tell("put", panel=i, items=items, gone=gone)
            return self.answer("Placed." + self.crowding(i, item), self.picture(i).png())
        elif tool == "line":
            self.allowed(me, "draw", "fix")
            i, body = self.where(given), text_of(given.get("text"), 80)
            who = self.mine(i, me, "cast")
            if not who:
                raise ValueError("Place your character first; the tail points at it.")
            if not body:
                old = self.mine(i, me, "line")
                self.panels[i] = [x for x in self.panels[i] if x is not old]
                self.tell("put", panel=i, items=[], gone=[old["id"]] if old else [])
                return self.answer("No bubble.", self.picture(i).png())
            item = {**bubble(body, float(given["x"]), float(given["y"]), self.head(who), given.get("shout")), "who": me}
            gone = self.put(i, item, replace=True)
            self.tell("put", panel=i, items=[item], gone=gone)
            return self.answer("Lettered." + self.crowding(i, item), self.picture(i).png())
        elif tool == "note":
            self.allowed(me, "notes")
            to = given.get("to") or None
            if to and (to == me or to not in self.people):
                raise ValueError(f"to must be one of: {', '.join(p for p in self.people if p != me)}.")
            if to:
                self.asks.append((me, to, text_of(given.get("say"))))
            self.say(me, given.get("say"), "fix" if to else "", to)
        elif tool == "done":
            self.allowed(me, "cast", "draw", "fix")
            kind = self.step_kind()
            if kind == "cast" and not self.cast.get(me):
                raise ValueError("Design your character first.")
            if kind == "draw" and not self.mine(self.step[1], me, "cast"):
                raise ValueError("Your character isn't in the panel yet: place it first.")
            self.say(me, given.get("say"))
        self.pass_on(me)
        return "Done. End your turn now; the studio wakes you when it needs you.", False

    @staticmethod
    def head(item):
        return item["x"], item["y"] - CH * item["scale"] * .82


def main():
    a = args(lambda p: p.add_argument("--topic", required=True))
    studio = Studio(a.topic, a.agents, a.dir, show, send)

    def call(me, name, given):
        if me not in studio.people:
            return "You are not part of this studio.", True
        with studio.lock:
            try:
                return studio.act(me, name, given)
            except (ValueError, KeyError, TypeError) as wrong:
                return str(wrong), True

    def stopped(agent):
        with studio.lock:
            studio.stopped(agent)

    def clock():  # a word every second, so the run doesn't end while everyone waits for a slow one
        while not studio.finished:
            out({"method": "swarm/alive"})
            with studio.lock:
                studio.check_time()
            time.sleep(1)

    threading.Thread(target=clock, daemon=True).start()
    serve("studio", TOOLS, call, stopped)


if __name__ == "__main__":
    main()
