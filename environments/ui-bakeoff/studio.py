#!/usr/bin/env python3
"""Localhost Capture Studio for the Worktree UI Bake-Off.

Serves Original, Project (live repo), and every agent's isolated worktree on ONE
same-origin HTTP server (`Cache-Control: no-store`) so keyboard shortcuts control
all iframes in lockstep and Ship Mode refreshes `/project/` the moment you run
`neural-swarm apply <run_id> <winner>`.

Usage:
    python3 environments/ui-bakeoff/studio.py [run_id] [--port 8765]
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import mimetypes
import socketserver
import subprocess
from pathlib import Path
from urllib.parse import unquote

HOME_RUNS = Path.home() / ".neural-swarms" / "runs"
FILES = ("index.html", "style.css", "app.js")


def latest_run() -> str:
    candidates = sorted(
        (p for p in HOME_RUNS.glob("ui-bakeoff-*") if (p / "worktrees.json").is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise SystemExit("No ui-bakeoff-* run with worktrees.json found in ~/.neural-swarms/runs.")
    return candidates[0].name


def project_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in FILES:
        p = folder / name
        h.update(name.encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def git_info(project: Path) -> dict:
    def run(*args: str) -> str:
        r = subprocess.run(["git", "-C", str(project), *args], capture_output=True, text=True, check=False)
        return r.stdout.strip()

    branches = [ln.strip() for ln in run("branch").splitlines() if ln.strip()]
    status = [ln for ln in run("status", "--short").splitlines() if ln.strip()]
    wt_raw = run("worktree", "list")
    worktrees = []
    for ln in wt_raw.splitlines():
        parts = ln.split()
        if parts:
            label = Path(parts[0]).name
            rest = " ".join(parts[1:])
            worktrees.append(f"{label}  {rest}")
    return {"branches": branches, "status": status, "worktrees": worktrees}


STUDIO_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Worktree Capture Studio</title>
<style>
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    width: 100vw;
    height: 100vh;
    overflow: hidden;
    background: #090b0f;
    color: #e6ebf5;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }
  .app {
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
  }
  .bar {
    flex: none;
    height: 52px;
    padding: 0 20px;
    display: flex;
    align-items: center;
    gap: 10px;
    border-bottom: 1px solid #1d2330;
    background: #0e1218;
  }
  body.hide-chrome .bar { display: none; }
  .brand {
    font: 700 14px/1 ui-monospace, SFMono-Regular, monospace;
    color: #ff8c38;
    letter-spacing: 0.04em;
    margin-right: 8px;
  }
  .btn {
    appearance: none;
    border: 1px solid #252d3d;
    background: #141923;
    color: #cfd7e6;
    border-radius: 7px;
    padding: 7px 12px;
    font: 600 12.5px/1 -apple-system, BlinkMacSystemFont, sans-serif;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .btn:hover { border-color: #4b5873; color: #fff; }
  .btn.on { border-color: #ff8c38; color: #fff; background: #221914; }
  .btn kbd {
    font: 600 10.5px ui-monospace, monospace;
    padding: 2px 5px;
    border-radius: 4px;
    background: #1f2633;
    color: #8b97ad;
  }
  .sep { width: 1px; height: 22px; background: #232a38; margin: 0 4px; }
  .meta {
    margin-left: auto;
    font: 500 12px ui-monospace, monospace;
    color: #8b97ad;
  }
  .stage {
    flex: 1;
    min-height: 0;
    padding: 18px 24px 20px;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 24px;
  }
  .card {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 12px;
  }
  .card-head {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .who {
    display: flex;
    align-items: center;
    gap: 10px;
    font: 800 28px/1 -apple-system, BlinkMacSystemFont, sans-serif;
    letter-spacing: 0.03em;
    text-transform: uppercase;
    color: #f4f7fb;
  }
  .who i {
    width: 12px;
    height: 12px;
    border-radius: 3px;
    background: var(--c, #ff8c38);
    display: inline-block;
  }
  .file-stamp {
    font: 600 13px/1 ui-monospace, monospace;
    color: #ff8c38;
    background: rgba(255, 140, 56, 0.12);
    border: 1px solid rgba(255, 140, 56, 0.35);
    padding: 5px 9px;
    border-radius: 6px;
  }
  body:not(.show-stamp) .file-stamp { display: none; }
  .viewport {
    position: relative;
    overflow: hidden;
    border-radius: 14px;
    border: 2px solid #202736;
    background: #111;
    box-shadow: 0 18px 50px rgba(0, 0, 0, 0.45);
    flex: none;
  }
  .viewport.accent { border-color: var(--c, #ff8c38); }
  .viewport iframe {
    position: absolute;
    top: 0;
    left: 0;
    width: 720px;
    height: 900px;
    border: 0;
    transform-origin: 0 0;
    background: #ececec;
  }
  .ship-wrap {
    width: 100%;
    height: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 36px;
  }
  .ship-info {
    width: 440px;
    max-width: 38vw;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }
  .ship-title {
    font: 800 34px/1.1 -apple-system, BlinkMacSystemFont, sans-serif;
    color: #f4f7fb;
    margin: 0;
  }
  .ship-sub {
    font: 500 15px/1.45 -apple-system, BlinkMacSystemFont, sans-serif;
    color: #9aa6bc;
    margin: 0;
  }
  .git-box {
    background: #0e131b;
    border: 1px solid #222b3b;
    border-radius: 12px;
    padding: 14px 16px;
    font: 500 13px/1.6 ui-monospace, SFMono-Regular, monospace;
    color: #d6deed;
    white-space: pre-wrap;
  }
  .git-box .k { color: #7e8aa0; }
  .git-box .ok { color: #4ade80; }
  .git-box .sig { color: #ff8c38; }
  .ship-badge {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font: 700 13px/1 ui-monospace, monospace;
    padding: 8px 12px;
    border-radius: 8px;
    background: #141c27;
    border: 1px solid #263144;
    color: #98a6be;
    width: fit-content;
  }
  .ship-badge.applied {
    background: rgba(74, 222, 128, 0.14);
    border-color: rgba(74, 222, 128, 0.5);
    color: #4ade80;
  }
</style>
</head>
<body class="show-stamp">
<div class="app">
  <div class="bar">
    <span class="brand">WORKTREE STUDIO</span>
    <button class="btn on" id="m-trio" onclick="setMode('trio')">Trio <kbd>1</kbd></button>
    <button class="btn" id="m-four" onclick="setMode('four')">4-Up <kbd>2</kbd></button>
    <button class="btn" id="m-ship" onclick="setMode('ship')">Ship Repo <kbd>3</kbd></button>
    <div class="sep"></div>
    <button class="btn" onclick="triggerAll('#play')">Play / Pause <kbd>P</kbd></button>
    <button class="btn" onclick="triggerAll('#next')">Next <kbd>N</kbd></button>
    <button class="btn" onclick="triggerAll('#like')">Like <kbd>L</kbd></button>
    <button class="btn" onclick="toggleStamp()">File Stamp <kbd>T</kbd></button>
    <button class="btn" onclick="toggleChrome()">Hide Bar <kbd>H</kbd></button>
    <span class="meta" id="run-meta"></span>
  </div>
  <div class="stage" id="stage"></div>
</div>
<script>
const COLORS = { original: "#7c879b", project: "#4ade80", opus: "#f59e0b", astra: "#38bdf8", neon: "#a78bfa" };
let INFO = null;
let mode = new URLSearchParams(location.search).get("mode") || "trio";
let lastProjectHash = null;
let shipApplied = false;

function handleKey(e) {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const k = e.key.toLowerCase();
  if (k === "1") setMode("trio");
  else if (k === "2") setMode("four");
  else if (k === "3") setMode("ship");
  else if (k === "p") triggerAll("#play");
  else if (k === "n") triggerAll("#next");
  else if (k === "l") triggerAll("#like");
  else if (k === "t") toggleStamp();
  else if (k === "h") toggleChrome();
}
addEventListener("keydown", handleKey);

function wireFrame(iframe) {
  iframe.addEventListener("load", () => {
    try {
      iframe.contentWindow.addEventListener("keydown", (e) => {
        if (["1", "2", "3", "p", "n", "l", "t", "h"].includes(e.key.toLowerCase())) {
          e.preventDefault();
          handleKey(e);
        }
      });
    } catch {}
  });
}

function toggleStamp() { document.body.classList.toggle("show-stamp"); }
function toggleChrome() { document.body.classList.toggle("hide-chrome"); setTimeout(layout, 20); }

function triggerAll(selector) {
  document.querySelectorAll(".stage iframe.active-frame").forEach((f) => {
    try {
      const el = f.contentDocument && f.contentDocument.querySelector(selector);
      if (el) el.click();
    } catch {}
  });
}

function setMode(next) {
  mode = next;
  ["trio", "four", "ship"].forEach((m) => {
    const b = document.getElementById("m-" + m);
    if (b) b.classList.toggle("on", m === mode);
  });
  renderStage();
}

function makeCard(key, label, stampText, accent) {
  const card = document.createElement("div");
  card.className = "card";
  card.style.setProperty("--c", COLORS[key] || "#ff8c38");
  card.innerHTML = `
    <div class="card-head">
      <div class="who"><i></i><span>${label}</span></div>
      ${stampText ? `<span class="file-stamp">${stampText}</span>` : ""}
    </div>
    <div class="viewport ${accent ? "accent" : ""}">
      <iframe class="active-frame" src="/${key}/index.html?t=${Date.now()}" scrolling="no"></iframe>
    </div>`;
  wireFrame(card.querySelector("iframe"));
  return card;
}

function renderStage() {
  if (!INFO) return;
  const stage = document.getElementById("stage");
  stage.innerHTML = "";
  const agents = INFO.agents;

  if (mode === "trio") {
    agents.forEach((id) => stage.appendChild(makeCard(id, id, "style.css · app.js", false)));
  } else if (mode === "four") {
    stage.appendChild(makeCard("original", "original", "before", false));
    agents.forEach((id) => stage.appendChild(makeCard(id, id, "worktree", false)));
  } else if (mode === "ship") {
    const wrap = document.createElement("div");
    wrap.className = "ship-wrap";
    const card = makeCard("project", "your repo · main", "live project", true);
    card.id = "ship-card";
    wrap.appendChild(card);

    const info = document.createElement("div");
    info.className = "ship-info";
    info.id = "ship-info";
    info.innerHTML = `
      <span class="ship-badge ${shipApplied ? "applied" : ""}" id="ship-badge">
        ${shipApplied ? "APPLIED · LIVE REPO UPDATED" : "ORIGINAL REPO · UNTOUCHED"}
      </span>
      <h1 class="ship-title">One command applies your pick.</h1>
      <p class="ship-sub">Run in your terminal beside this window. This preview reloads the real repo the instant files change.</p>
      <div class="git-box" id="git-box"></div>`;
    wrap.appendChild(info);
    stage.appendChild(wrap);
    updateGitBox(INFO);
  }
  layout();
}

function updateGitBox(info) {
  const box = document.getElementById("git-box");
  if (!box) return;
  const branches = (info.git.branches || []).join("\\n") || "* main";
  const status = (info.git.status || []).join("\\n") || "(clean)";
  box.innerHTML =
    `<span class="k">$ git branch</span>\\n<span class="ok">${branches}</span>\\n\\n` +
    `<span class="k">$ git status --short</span>\\n${status}\\n\\n` +
    `<span class="k">$ neural-swarm apply ${info.run_id} &lt;winner&gt;</span>`;
}

function layout() {
  const stage = document.getElementById("stage");
  const cards = [...stage.querySelectorAll(".card")];
  if (!cards.length) return;
  const padW = 48, padH = 38;
  const gap = 24;
  const availH = Math.max(200, stage.clientHeight - padH - 44);
  let availW;
  if (mode === "ship") {
    availW = Math.min(stage.clientWidth * 0.52, availH * (720 / 900));
  } else {
    availW = (stage.clientWidth - padW - gap * (cards.length - 1)) / cards.length;
  }
  const scale = Math.min(availW / 720, availH / 900);
  const w = Math.floor(720 * scale);
  const h = Math.floor(900 * scale);
  cards.forEach((card) => {
    const vp = card.querySelector(".viewport");
    const head = card.querySelector(".card-head");
    vp.style.width = `${w}px`;
    vp.style.height = `${h}px`;
    if (head) head.style.width = `${w}px`;
    vp.querySelectorAll("iframe").forEach((f) => {
      f.style.transform = `scale(${scale})`;
    });
  });
}
addEventListener("resize", layout);

function swapProjectFrame() {
  const card = document.getElementById("ship-card");
  if (!card) return;
  const vp = card.querySelector(".viewport");
  const old = vp.querySelector("iframe.active-frame");
  const next = document.createElement("iframe");
  next.scrolling = "no";
  next.style.opacity = "0";
  next.style.transform = old ? old.style.transform : "";
  next.src = `/project/index.html?t=${Date.now()}`;
  wireFrame(next);
  next.addEventListener("load", () => {
    next.style.opacity = "1";
    next.className = "active-frame";
    if (old) old.remove();
    shipApplied = true;
    const badge = document.getElementById("ship-badge");
    if (badge) {
      badge.className = "ship-badge applied";
      badge.textContent = "APPLIED · LIVE REPO UPDATED";
    }
  });
  vp.appendChild(next);
}

async function poll() {
  try {
    const res = await fetch("/api/info", { cache: "no-store" });
    const data = await res.json();
    const first = !INFO;
    INFO = data;
    document.getElementById("run-meta").textContent = `${data.run_id} · ${data.agents.join(" / ")}`;
    if (first) {
      lastProjectHash = data.project_hash;
      renderStage();
    } else {
      updateGitBox(data);
      if (data.project_hash !== lastProjectHash) {
        lastProjectHash = data.project_hash;
        if (mode === "ship") swapProjectFrame();
      }
    }
  } catch {}
}

poll();
setInterval(poll, 350);
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Localhost Capture Studio for Worktree UI Bake-Off")
    parser.add_argument("run_id", nargs="?", default=None, help="Run ID (defaults to latest ui-bakeoff-*)")
    parser.add_argument("--port", type=int, default=8765, help="Port to serve on (default: 8765)")
    args = parser.parse_args()

    run_id = args.run_id or latest_run()
    run_dir = HOME_RUNS / run_id
    wt_file = run_dir / "worktrees.json"
    if not wt_file.is_file():
        raise SystemExit(f"Run {run_id} has no worktrees.json at {wt_file}")

    wt_data = json.loads(wt_file.read_text())
    project = Path(wt_data["project"]).resolve()
    original = project.parent / f"{project.name}-original"
    if not original.is_dir():
        original = project

    roots: dict[str, Path] = {"project": project, "original": original}
    agents: list[str] = []
    for aid, info in (wt_data.get("worktrees") or {}).items():
        roots[aid] = Path(info["path"]).resolve()
        agents.append(aid)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # noqa: ANN002
            return

        def send_bytes(self, body: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = unquote(self.path.split("?", 1)[0])
            if path in ("/", "/index.html"):
                return self.send_bytes(STUDIO_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/info":
                payload = {
                    "run_id": run_id,
                    "project": str(project),
                    "agents": agents,
                    "project_hash": project_hash(project),
                    "git": git_info(project),
                }
                return self.send_bytes(json.dumps(payload).encode("utf-8"), "application/json")

            raw = path.lstrip("/")
            parts = raw.split("/", 1)
            key = parts[0] if parts else ""
            rel = parts[1] if len(parts) > 1 and parts[1] else "index.html"
            root = roots.get(key)
            if not root:
                return self.send_bytes(b"Not found", "text/plain", 404)
            target = (root / rel).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                return self.send_bytes(b"Not found", "text/plain", 404)
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            return self.send_bytes(target.read_bytes(), ctype)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = Server(("127.0.0.1", args.port), Handler)
    print(f"Worktree Capture Studio ready at http://127.0.0.1:{args.port}")
    print(f"  Run:     {run_id}")
    print(f"  Project: {project}")
    print(f"  Agents:  {', '.join(agents)}")
    print("  Keys:    1 Trio | 2 4-Up | 3 Ship Repo | P Play | N Next | L Like | T Stamp | H Hide Bar")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
