"""A swarm's renderer: checked before launch, frozen into the run, served locked down, fed by show()."""

import asyncio
import json
import sqlite3
import sys
import urllib.request

import pytest
import yaml

from neural_swarms import swarm, web
from neural_swarms.config import Caps, SwarmConfig
from neural_swarms.validate import validate

PAGE = "<!doctype html><html><head><title>x</title></head><body><script>swarm.on({draw() {}})</script></body></html>"
AGENTS = [{"id": i, "command": ["neuralcode", "--acp"], "model": "m", "budget_tokens": 10, "prompt": "p"} for i in ("a", "b")]


def problems(base=None, **extra):
    found = validate(SwarmConfig(name="x", goal="g", agents=AGENTS, **extra), Caps(), base)
    return [p for p in found if "renderer" in p]


def test_validate_reads_the_page(tmp_path):
    assert problems() == [] and problems(renderer=PAGE) == []
    assert "never calls swarm.on" in problems(renderer="<p>hi</p>")[0]
    assert "network" in problems(renderer=PAGE + '<script src="https://cdn.example/d3.js"></script>')[0]
    assert "network" in problems(renderer=PAGE + "<script>fetch('/api/runs')</script>")[0]
    assert "on disk" in problems(renderer_file="view.html")[0]
    assert "does not exist" in problems(tmp_path, renderer_file="view.html")[0]
    (tmp_path / "view.html").write_text(PAGE)
    assert problems(tmp_path, renderer_file="view.html") == []
    with pytest.raises(ValueError, match="not both"):
        SwarmConfig(name="x", goal="g", agents=AGENTS, renderer=PAGE, renderer_file="view.html")


@pytest.mark.parametrize("inline", [True, False])
def test_launch_freezes_the_page_into_the_run(tmp_path, monkeypatch, inline):
    for name, value in {"RUNS": tmp_path / "runs", "REQUESTS": tmp_path / "requests", "ensure_supervisor": lambda: None,
                        "validate": lambda *a, **k: [], "setup": lambda run, me, command, *a, **k: command}.items():
        monkeypatch.setattr(swarm, name, value)
    (tmp_path / "view.html").write_text(PAGE)
    spec = {"name": "x", "goal": "g", "agents": AGENTS} | ({"renderer": PAGE} if inline else {"renderer_file": "view.html"})
    (tmp_path / "swarm.yaml").write_text(yaml.safe_dump(spec))
    run = tmp_path / "runs" / swarm.launch(tmp_path / "swarm.yaml")
    assert (run / "renderer.html").read_text() == PAGE
    assert json.loads((run / "swarm.json").read_text())["renderer"] is True


def test_served_with_the_bridge_and_no_rights(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "RUNS", tmp_path)
    (tmp_path / "r1").mkdir()
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    web.threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path):
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}{path}") as answer:
            return answer.read().decode(), answer.headers.get("Content-Security-Policy")

    ours, _ = get("/api/runs/r1/renderer")
    assert "The Feed's own renderer" in ours
    (tmp_path / "r1" / "renderer.html").write_text(PAGE)
    text, rules = get("/api/runs/r1/renderer")
    assert text.startswith("<!doctype html><html><head><script>") and text.index("window.swarm") < text.index("swarm.on({draw()")
    assert "sandbox allow-scripts;" in rules and "default-src 'none'" in rules
    assert get("/api/runs/r1/renderer?default")[0] == ours
    assert get("/")[1] == "frame-src 'self'"  # a renderer can't take its frame elsewhere
    server.shutdown()


def test_a_page_without_a_head_still_gets_the_bridge_first(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "RUNS", tmp_path)
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "renderer.html").write_text("<script>swarm.on({})</script>")
    assert web.renderer("r1").startswith("<!doctype html><script>")


def test_what_the_world_shows_is_logged_once_per_change(tmp_path):
    (tmp_path / "logs").mkdir()
    world = tmp_path / "world.py"
    world.write_text("""
import json, sys
def show(state): print(json.dumps({"jsonrpc": "2.0", "method": "swarm/state", "params": {"state": state}}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    if "id" in m:
        for state in ({"round": 1}, {"round": 1}, {"round": 2}, "x" * 300_000):
            show(state)
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {}}), flush=True)
""")
    db = sqlite3.connect(":memory:")
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")

    async def go():
        w = swarm.World({"name": "game", "command": [sys.executable, str(world)]}, tmp_path, db, lambda *a: None)
        await w.open([], lambda: [])
        await w.close()

    asyncio.run(go())
    got = [(who, kind, json.loads(data)) for who, kind, data in
           db.execute("select agent, type, data from events where type like 'environment_state%' order by id")]
    assert got[:2] == [("game", "environment_state", {"state": {"round": 1}}), ("game", "environment_state", {"state": {"round": 2}})]
    assert got[2][1] == "environment_state_refused" and len(got) == 3
