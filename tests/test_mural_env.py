"""The mural wall (environments/mural): what can be painted, what it looks like, and whose panel is whose."""

import base64
import sys
import zlib
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "environments" / d) for d in ("mural", "")]
import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("mural_server", Path(__file__).resolve().parent.parent / "environments/mural/server.py")
mural = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mural)
from canvas import H, Panel, W, flatten  # noqa: E402


def at(panel, x, y):
    i = (int(y * 1.5) * panel.w + int(x * 1.5)) * 3
    return tuple(panel.pixels[i:i + 3])


def painted(*strokes):
    panel = Panel(0)
    panel.add([Panel.check(s) for s in strokes])
    return panel


def test_shapes_land_where_they_should():
    p = painted({"d": "M50 50h100v100h-100z", "fill": 0})
    assert at(p, 100, 100) == p.tints[0] and at(p, 40, 100) == p.tints[10] and at(p, 160, 100) == p.tints[10]
    circle = painted({"d": "M100 200 A50 50 0 1 0 200 200 A50 50 0 1 0 100 200 Z", "fill": 3})
    assert at(circle, 150, 200) == circle.tints[3] and at(circle, 150, 155) == circle.tints[3]
    assert at(circle, 105, 155) == circle.tints[10]  # the corner of its box
    line = painted({"d": "M0 200 L300 200", "line": 0, "width": 10})
    assert at(line, 150, 203) == line.tints[0] and at(line, 150, 208) == line.tints[10]
    curve = painted({"d": "M0 400 Q150 0 300 400", "line": 0, "width": 8})
    assert at(curve, 150, 200) == curve.tints[0]
    everything = painted({"d": "M-50-50H350V450H-50Z", "fill": 5})
    assert at(everything, 0, 0) == at(everything, W - 1, H - 1) == everything.tints[5]


def test_opacity_and_undo():
    p = painted({"d": "M0 0H300V400H0Z", "fill": 0, "opacity": .5})
    assert all(abs(a - (b + c) / 2) <= 1 for a, b, c in zip(at(p, 9, 9), p.tints[0], p.tints[10]))
    assert p.undo(5) == 1 and at(p, 9, 9) == p.tints[10]
    raw = p.png()
    assert raw.startswith(b"\x89PNG") and len(zlib.decompress(raw[raw.index(b"IDAT") + 4:-16])) == p.h * (p.w * 3 + 1)


@pytest.mark.parametrize("d", ["", "L10 10", "M10", "M0 0 L5", "M0 0 url(#x)", '"><script>', "M0 0 L1e9 0", "M0 0 Z 5 5"])
def test_bad_paths_are_refused(d):
    with pytest.raises(ValueError):
        flatten(d)


def test_the_wall_keeps_panels_apart_and_shows_changes():
    seen = []
    wall = mural.Wall("night", ["a", "b"], 10, show=seen.append)
    ok = {"d": "M0 0H9V9Z", "fill": 2}
    content, failed = wall.paint("a", [ok, ok], "stars")
    assert not failed and base64.b64decode(content[1]["data"]).startswith(b"\x89PNG")
    assert len(wall.panels["a"].strokes) == 2 and not wall.panels["b"].strokes
    text, failed = wall.paint("a", [ok, {"d": "nope", "fill": 1}], "")
    assert failed and "Stroke 2" in text and len(wall.panels["a"].strokes) == 2  # all or nothing
    assert wall.paint("a", [ok] * 11, "")[1] and wall.paint("a", [{"d": ok["d"]}], "")[1] and wall.finish("b", "t", "s")[1]
    wall.undo("a", 1)
    assert not wall.finish("a", "Night", "It is dark.")[1] and wall.paint("a", [ok], "")[1]
    wall.deadline = 0
    assert "Time is up" in wall.paint("b", [ok], "")[0]
    assert [s["kind"] for s in seen] == ["open", "paint", "undo", "signed"] and len({s["turn"] for s in seen}) == 4
