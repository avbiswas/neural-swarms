"""The comic studio (environments/comic): the steps, who may do what when, and the lettering."""

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent / "environments"
sys.path[:0] = [str(HERE), str(HERE / "comic")]
spec = importlib.util.spec_from_file_location("comic_server", HERE / "comic" / "server.py")
comic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comic)
from strip import FH, FW, box, bubble  # noqa: E402

DOT = [{"d": "M30 20H70V140H30Z", "fill": 2}]
PEOPLE = ["a", "b", "c"]


def studio(tmp_path=None):
    seen, sent = [], []
    s = comic.Studio("a flat", PEOPLE, tmp_path, seen.append, lambda to, text: sent.append((to, text)))
    s.seen, s.sent = seen, sent
    return s


def write(s, votes=("b", "c", "b")):
    for p in PEOPLE:
        s.act(p, "pitch", {"idea": f"{p}'s idea"})
    for p, v in zip(PEOPLE, votes):
        s.act(p, "react", {"say": "hm", "vote": v})
    s.act(s.waiting[0], "script", {"title": "Flat", "panels": [{"scene": f"s{i}", "lines": "l"} for i in range(4)]})


def test_a_whole_session(tmp_path):
    s = studio(tmp_path)
    assert s.waiting == PEOPLE and not s.sent  # they are starting anyway: nobody needs waking
    write(s)
    assert s.author == "b" and s.step_kind() == "cast"
    for p in PEOPLE:
        s.act(p, "design", {"strokes": DOT})
        s.act(p, "done", {"say": "hi"})
    leads = []
    for i in range(4):
        for n in range(3):
            me = s.waiting[0]
            assert s.step[:2] == ("draw", i) and len(s.waiting) == 1
            if n == 0:
                leads.append(me)
            s.act(me, "draw", {"strokes": DOT})
            s.act(me, "place", {"x": 80 + 120 * n, "y": 280, "scale": 1})
            s.act(me, "line", {"text": "Who’s there?", "x": 80 + 120 * n, "y": 40})
            s.act(me, "done", {"say": "next"})
        assert {x["who"] for x in s.panels[i] if x["kind"] == "cast"} == set(PEOPLE)  # everyone is in every panel
    assert set(leads[:3]) == set(PEOPLE) and leads[3] == "b"  # everyone leads one, the author the last
    s.act("a", "note", {"say": "good"})
    s.act("b", "note", {"say": "move left", "to": "a"})
    s.act("c", "note", {"say": "good"})
    assert s.step_kind() == "fix" and s.waiting == ["a"] and "move left" in s.sent[-1][1]
    with pytest.raises(ValueError, match="which panel"):
        s.act("a", "place", {"x": 50, "y": 280, "scale": 1})
    s.act("a", "place", {"x": 50, "y": 280, "scale": 1, "panel": 2})
    assert sum(x["who"] == "a" and x["kind"] == "cast" for x in s.panels[1]) == 1  # moved, not doubled
    s.act("a", "done", {"say": "there"})
    assert s.finished and (tmp_path / "strip.png").read_bytes().startswith(b"\x89PNG")
    assert s.seen[-1]["kind"] == "finished" and len({x["turn"] for x in s.seen}) == len(s.seen)


def test_only_when_it_is_your_turn():
    s = studio()
    for wrong in (("a", "draw", {"strokes": DOT}), ("a", "done", {"say": ""}), ("a", "react", {"say": "", "vote": "b"})):
        with pytest.raises(ValueError, match="Not now"):
            s.act(*wrong)
    for p in PEOPLE:
        s.act(p, "pitch", {"idea": "x"})
    with pytest.raises(ValueError, match="Not now"):
        s.act("b", "react", {"say": "", "vote": "a"})
    with pytest.raises(ValueError, match="Vote for one of: b, c"):
        s.act("a", "react", {"say": "mine is best", "vote": "a"})


def test_nobody_can_hold_it_up():
    s = studio()
    write(s)
    s.stopped("a")  # its character never gets drawn
    s.since -= 9999
    s.check_time()  # b and c never designed theirs in time
    assert s.step_kind() == "draw" and "a" not in s.waiting
    for _ in range(30):
        s.since -= 9999
        s.check_time()
    assert s.finished
    early = studio()
    for p in PEOPLE:
        early.stopped(p)
    assert early.finished


def test_too_many_strokes_draw_nothing():
    s = studio()
    write(s)
    for p in PEOPLE:
        s.act(p, "design", {"strokes": DOT})
        s.act(p, "done", {"say": ""})
    me = s.waiting[0]
    with pytest.raises(ValueError, match="too many"):
        s.act(me, "draw", {"strokes": DOT * 40})
    with pytest.raises(ValueError, match="place it first"):
        s.act(me, "done", {"say": ""})
    assert s.panels[0] == [] and s.used[me] == 0


def test_bubbles_stay_in_the_frame_and_warn():
    b = bubble("a “long” line — that needs to wrap over a few rows…", 0, 0, (200, 200))
    left, top, right, bottom = box(b)
    assert left >= 0 and top >= 0 and right <= FW and bottom <= FH and len(b["lines"]) > 1 and b["tail"]
    assert '"LONG"' in " ".join(b["lines"]) and "..." in b["lines"][-1]
    s = studio()
    first = {**bubble("hello there", 100, 40), "who": "a"}
    s.put(0, first)
    second = {**bubble("hello you", 110, 45), "who": "b"}
    s.put(0, second)
    assert "b's bubble covers a's bubble" in s.crowding(0, second)
