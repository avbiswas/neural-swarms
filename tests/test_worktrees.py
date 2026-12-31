"""Per-agent detached git worktrees: dirty carry-over, parallel isolation, diff, apply, clean, web API."""

import asyncio
import json
import subprocess
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from neural_swarms import config, swarm, validate, web, worktrees

# Fake ACP agent that edits files in its cwd (its isolated worktree!) based on prompt directives:
#   EDIT:<file>:<append_text>
#   CREATE:<file>:<content>
FAKE_WT_ACP = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

def send(msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def say(sid, text):
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        text = msg["params"]["prompt"][0]["text"]
        cwd = Path(os.getcwd())
        for m in re.finditer(r"EDIT:([^\s:]+):([^\n]+)", text):
            p = cwd / m.group(1)
            p.write_text(p.read_text() + m.group(2) + "\n")
            say("s1", f"edited {m.group(1)}")
        for m in re.finditer(r"CREATE:([^\s:]+):([^\n]+)", text):
            p = cwd / m.group(1)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(m.group(2) + "\n")
            say("s1", f"created {m.group(1)}")
        send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


def init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", str(path), "init"], check=True, capture_output=True)
    (path / "app.py").write_text("line1\nline2\n")
    (path / "drop.txt").write_text("gone soon\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "--no-verify", "--no-gpg-sign", "-m", "init"],
                   check=True, capture_output=True, env={**__import__("os").environ, **env})
    return path


def make_script(tmp_path, name, source):
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(source)
    p.chmod(0o755)
    return str(p)


def test_schema_and_validation_worktrees(monkeypatch):
    monkeypatch.setattr(validate, "COMMANDS", ["python3", __import__("pathlib").Path(sys.executable).name])
    y = """
name: wt-test
goal: parallel edits
policies:
  coder: {worktree: true}
  reviewer: {send: [coder-a, coder-b]}
agents:
  - id: coder-a
    command: [python3]
    model: m
    budget_tokens: 10000
    policies: [coder]
    prompt: edit
  - id: coder-b
    command: [python3]
    model: m
    budget_tokens: 10000
    policies: [coder]
    prompt: edit
"""
    cfg = config.load("-", y)
    assert validate.validate(cfg, config.Caps()) == []
    g = config.grants(cfg)
    assert g["coder-a"]["worktree"] is True
    assert config.PROJECT in g["coder-a"]["write"]


def test_worktree_carries_uncommitted_edits_detached_zero_branches(tmp_path):
    repo = init_git_repo(tmp_path / "repo")
    # Uncommitted edits: modify app.py, add untracked dirty.txt, delete drop.txt
    (repo / "app.py").write_text("line1\nline2\ndirty_user_edit\n")
    (repo / "dirty.txt").write_text("untracked user file\n")
    (repo / "drop.txt").unlink()

    branches_before = subprocess.run(["git", "-C", str(repo), "branch", "--list"], capture_output=True, text=True).stdout
    wt_path = tmp_path / "wt" / "worker-a"
    info = worktrees.create_worktree(repo, wt_path)

    assert info["carried_dirty"] is True
    assert (wt_path / "app.py").read_text() == "line1\nline2\ndirty_user_edit\n"
    assert (wt_path / "dirty.txt").read_text() == "untracked user file\n"
    assert not (wt_path / "drop.txt").exists()

    # Detached HEAD: zero extra branches created!
    branches_after = subprocess.run(["git", "-C", str(repo), "branch", "--list"], capture_output=True, text=True).stdout
    assert branches_after == branches_before

    # Baseline was snapshotted cleanly, so agent diff starts empty!
    assert worktrees.worktree_changes(wt_path) == {"added": [], "modified": [], "deleted": []}
    assert worktrees.worktree_diff(wt_path) == ""

    # Now simulate agent edits on top of the user's uncommitted edits
    (wt_path / "app.py").write_text("line1\nline2\ndirty_user_edit\nagent_line\n")
    (wt_path / "agent_new.py").write_text("print('hi')\n")
    ch = worktrees.worktree_changes(wt_path)
    assert ch == {"added": ["agent_new.py"], "modified": ["app.py"], "deleted": []}
    diff = worktrees.worktree_diff(wt_path)
    assert "+agent_line" in diff
    assert "agent_new.py" in diff

    # Apply agent changes cleanly back onto the dirty user repo!
    res = worktrees.apply_worktree(wt_path, repo)
    assert res["applied"] is True
    assert (repo / "app.py").read_text() == "line1\nline2\ndirty_user_edit\nagent_line\n"
    assert (repo / "agent_new.py").read_text() == "print('hi')\n"

    # Clean removes worktree completely
    assert worktrees.remove_worktree(repo, wt_path) is True
    assert not wt_path.exists()
    wt_list = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True).stdout
    assert str(wt_path) not in wt_list


def test_parallel_worktree_swarm_launch_diff_apply_clean_and_web(tmp_path, monkeypatch):
    repo = init_git_repo(tmp_path / "repo")
    (repo / "app.py").write_text("line1\nline2\nuser_wip\n")  # dirty edit carried into both worktrees

    acp = make_script(tmp_path, "fake-wt-acp", FAKE_WT_ACP)
    runs = tmp_path / "runs"
    reqs = tmp_path / "requests"
    monkeypatch.setattr(swarm, "RUNS", runs)
    monkeypatch.setattr(swarm, "REQUESTS", reqs)
    monkeypatch.setattr(web, "RUNS", runs)
    monkeypatch.setattr(swarm, "ensure_supervisor", lambda: None)
    monkeypatch.setattr(swarm, "prices", lambda models: {})
    monkeypatch.setattr(validate, "COMMANDS", ["python3", __import__("pathlib").Path(sys.executable).name])

    yaml_text = f"""
name: race
goal: two parallel implementations
policies:
  coder: {{worktree: true}}
agents:
  - id: worker-a
    command: [{sys.executable}, {acp}]
    model: m
    budget_tokens: 50000
    policies: [coder]
    prompt: |
      EDIT:app.py:from_worker_a
      CREATE:a_only.py:a = 1
  - id: worker-b
    command: [{sys.executable}, {acp}]
    model: m
    budget_tokens: 50000
    policies: [coder]
    prompt: |
      EDIT:app.py:from_worker_b
      CREATE:b_only.py:b = 2
"""
    # Launch without git repo fails cleanly
    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    with pytest.raises(ValueError, match="require a git repository"):
        swarm.launch("race.yaml", text=yaml_text, project=non_git)

    run_id = swarm.launch("race.yaml", text=yaml_text, project=repo)
    asyncio.run(asyncio.wait_for(swarm.run_swarm(run_id), 15))

    # Original repo was NEVER touched by either agent!
    assert (repo / "app.py").read_text() == "line1\nline2\nuser_wip\n"
    assert not (repo / "a_only.py").exists()
    assert not (repo / "b_only.py").exists()

    # Summary includes both worktrees
    info = swarm.summary(run_id)
    assert info["outcome"] == "quiescent"
    assert set(info["worktrees"]["worktrees"]) == {"worker-a", "worker-b"}
    assert info["worktrees"]["worktrees"]["worker-a"]["added"] == ["a_only.py"]
    assert info["worktrees"]["worktrees"]["worker-a"]["modified"] == ["app.py"]

    # Web API returns worktrees + diff cleanly
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs/{run_id}/worktrees", timeout=5) as r:
            wt_json = json.loads(r.read())
        assert "worker-a" in wt_json["worktrees"] and "worker-b" in wt_json["worktrees"]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs/{run_id}/diff?agent=worker-a", timeout=5) as r:
            patch = r.read().decode()
        assert "+from_worker_a" in patch
        assert "from_worker_b" not in patch
    finally:
        server.shutdown()
        server.server_close()

    # Apply winner (worker-a) to user's repo & clean up
    applied = swarm.apply_run(run_id, "worker-a")
    assert applied["applied"] is True
    assert (repo / "app.py").read_text() == "line1\nline2\nuser_wip\nfrom_worker_a\n"
    assert (repo / "a_only.py").read_text() == "a = 1\n"

    removed = swarm.clean_run(run_id)
    assert set(removed) == {"worker-a", "worker-b"}
    assert not (runs / run_id / "worktrees").exists()


def test_hiding_worktrees_privacy(tmp_path):
    run = tmp_path / "r1"
    (run / "worktrees").mkdir(parents=True)
    _, pub = swarm.hiding(run, "a", {"read": []}, private=False)
    _, priv = swarm.hiding(run, "a", {"read": []}, private=True)
    assert (run.resolve() / "worktrees") in pub
    assert (run.resolve() / "worktrees") not in priv
