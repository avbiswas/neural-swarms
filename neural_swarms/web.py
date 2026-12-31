"""The browser view: follow any swarm by its ID, and look at its files as they're written.

Started by `neural-swarm up`, next to the supervisor. Plain standard library: an
HTTP server, and Server-Sent Events for the live stream.

  /                                the page (web/index.html, app.js, style.css); #/run/<id> follows a run
  /api/runs                        every run and its state
  /api/runs/<id>/events            the run's events, live (SSE); reconnects pick up where they left off
  /api/runs/<id>/files             every file in the run folder, with size and last change
  /api/runs/<id>/file?path=...     one file's contents
  /api/runs/<id>/renderer          the page the Feed draws the run with: the swarm's own, or ours
                                   (web/renderer.html; ?default asks for it), with web/bridge.js put in
  POST /api/runs/<id>/send         queue a steering message for a running agent
  POST /api/runs/<id>/resume       resume a finished run by messaging one or more agents
"""

import json
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import swarm as swarm_mod
from .home import RUNS

PAGE = Path(__file__).resolve().parent / "web" / "index.html"
PRIVATE = ("homes", "settings", ".operator", ".resuming", "board", "worktrees")  # internal folders/markers
ASSETS = {"app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
# A renderer is written by an agent and shows what agents said, so it gets no trust: an origin of
# its own (it can't read this server's pages) and no network. It only hears what the Feed posts to it.
RENDERER_RULES = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
                  "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:")
MAX_FILE = 512 * 1024  # bigger files are cut; this is a viewer, not a download server
MAX_STEER = 32 * 1024


def read_db(run_id):
    path = RUNS / run_id / "events.db"
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True) if path.exists() else None


def run_info(run_id):
    """What the runs list shows: state, agents, when it started."""
    run = RUNS / run_id
    swarm = json.loads((run / "swarm.json").read_text()) if (run / "swarm.json").exists() else {}
    info = {"id": run_id, "name": swarm.get("name"), "goal": swarm.get("goal"),
            "agents": len(swarm.get("agents", [])), "started": run.stat().st_mtime, "state": "waiting"}
    db = read_db(run_id)
    if db:
        try:
            if (run / ".resuming").exists():
                info["state"] = "resuming"
            elif swarm_mod.run_finished(db):
                info["state"] = "finished"
            else:
                since = db.execute(
                    "select coalesce(max(id), 0) from events where type in ('run_start', 'run_resumed')").fetchone()[0]
                types = [t for (t,) in db.execute("select type from events where id >= ?", (since,))]
                finished = types.count("agent_done") + types.count("agent_error")
                info["state"] = f"running {finished}/{info['agents']}"
            first = db.execute("select ts from events order by id limit 1").fetchone()
            info["started"] = first[0] if first else info["started"]
        finally:
            db.close()
    return info


def files(run_id):
    run = RUNS / run_id
    out = []
    for path in sorted(run.rglob("*")):
        rel = path.relative_to(run)
        if path.is_file() and not rel.name.startswith("events.db") and rel.parts[0] not in PRIVATE:
            stat = path.stat()
            out.append({"path": str(rel), "size": stat.st_size, "mtime": stat.st_mtime})
    return out


def inside(run_id, rel):
    """The file, if it is really inside this run's folder. No ../ tricks."""
    run = (RUNS / run_id).resolve()
    path = (run / rel).resolve()
    if not path.is_relative_to(run) or path.relative_to(run).parts[:1] in [(p,) for p in PRIVATE]:
        return None
    return path if path.is_file() else None


def renderer(run_id, default=False):
    """The run's renderer (or ours), with the bridge that gives it `swarm` placed before its own scripts."""
    page = RUNS / run_id / "renderer.html"
    text = (PAGE.parent / "renderer.html" if default or not page.is_file() else page).read_text()
    bridge = f"<script>\n{(PAGE.parent / 'bridge.js').read_text()}\n</script>"
    for tag in (r"<head(\s[^>]*)?>", r"<html(\s[^>]*)?>", r"<!doctype[^>]*>"):
        if found := re.search(tag, text, re.I):
            return text[:found.end()] + bridge + text[found.end():]
    return "<!doctype html>" + bridge + text


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # keep the supervisor's terminal for the supervisor

    def send(self, body, kind="application/json", status=200, rules=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        if rules:
            self.send_header("Content-Security-Policy", rules)
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        try:
            if not parts:
                # frame-src: a renderer can't send its frame to another site, taking the run's events along
                return self.send(PAGE.read_bytes(), "text/html; charset=utf-8", rules="frame-src 'self'")
            if len(parts) == 1 and parts[0] in ASSETS:
                return self.send((PAGE.parent / parts[0]).read_bytes(), ASSETS[parts[0]])
            if parts == ["api", "runs"]:
                runs = [run_info(p.name) for p in RUNS.glob("*/")] if RUNS.exists() else []
                return self.send(json.dumps(sorted(runs, key=lambda r: -r["started"])))
            if len(parts) == 4 and parts[:2] == ["api", "runs"]:
                run_id, what = parts[2], parts[3]
                if not (RUNS / run_id).is_dir() or "/" in run_id or run_id.startswith("."):
                    return self.send('{"error": "no such run"}', status=404)
                if what == "events":
                    return self.stream(run_id)
                if what == "files":
                    return self.send(json.dumps(files(run_id)))
                if what == "renderer":
                    default = "default" in parse_qs(url.query, keep_blank_values=True)
                    return self.send(renderer(run_id, default), "text/html; charset=utf-8", rules=RENDERER_RULES)
                if what == "board":
                    qs = parse_qs(url.query)
                    ch = qs.get("channel", [None])[0]
                    th = qs.get("thread_id", [None])[0]
                    try:
                        tid = int(th) if th is not None else None
                    except ValueError:
                        return self.send('{"error": "bad thread_id"}', status=400)
                    return self.send(json.dumps(swarm_mod.read_board_posts(run_id, channel=ch, thread_id=tid)))
                if what == "worktrees":
                    return self.send(json.dumps(swarm_mod.worktrees_info(run_id)))
                if what == "diff":
                    ag = parse_qs(url.query).get("agent", [None])[0]
                    try:
                        patch = swarm_mod.diff_run(run_id, agent=ag)
                    except ValueError as bad:
                        return self.send(json.dumps({"error": str(bad)}), status=400)
                    return self.send(patch[:MAX_FILE], "text/plain; charset=utf-8")
                if what == "file":
                    path = inside(run_id, parse_qs(url.query).get("path", [""])[0])
                    if not path:
                        return self.send('{"error": "no such file"}', status=404)
                    data = path.read_bytes()[:MAX_FILE]
                    return self.send(data.decode("utf-8", "replace"), "text/plain; charset=utf-8")
            self.send('{"error": "not found"}', status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser went away

    def do_POST(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        try:
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "send":
                run_id = parts[2]
                if not (RUNS / run_id).is_dir() or "/" in run_id or run_id.startswith("."):
                    return self.send('{"error": "no such run"}', status=404)
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self.send('{"error": "bad Content-Length"}', status=400)
                if length <= 0 or length > MAX_STEER:
                    return self.send('{"error": "invalid body size"}', status=400)
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return self.send('{"error": "invalid JSON"}', status=400)
                if not isinstance(body, dict) or not isinstance(body.get("to"), str):
                    return self.send('{"error": "missing to"}', status=400)
                try:
                    client_id = swarm_mod.send(run_id, body["to"], body.get("text") or "",
                                               sender=body.get("from") or "user",
                                               interrupt=bool(body.get("interrupt")))
                except ValueError as bad:
                    return self.send(json.dumps({"error": str(bad)}), status=400)
                return self.send(json.dumps({"ok": True, "id": client_id}))
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "resume":
                run_id = parts[2]
                if not (RUNS / run_id).is_dir() or "/" in run_id or run_id.startswith("."):
                    return self.send('{"error": "no such run"}', status=404)
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self.send('{"error": "bad Content-Length"}', status=400)
                if length <= 0 or length > MAX_STEER:
                    return self.send('{"error": "invalid body size"}', status=400)
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return self.send('{"error": "invalid JSON"}', status=400)
                if not isinstance(body, dict):
                    return self.send('{"error": "invalid body"}', status=400)
                pairs = []
                if isinstance(body.get("messages"), list):
                    for item in body["messages"]:
                        if not isinstance(item, dict) or not isinstance(item.get("to"), str):
                            return self.send('{"error": "each message needs to and text"}', status=400)
                        pairs.append((item["to"], item.get("text") or ""))
                elif isinstance(body.get("to"), str):
                    pairs.append((body["to"], body.get("text") or ""))
                else:
                    return self.send('{"error": "missing to or messages"}', status=400)
                try:
                    add_budget = int(body.get("add_budget") or 0)
                    client_ids, _ = swarm_mod.resume(run_id, pairs, sender=body.get("from") or "user",
                                                     add_budget=add_budget)
                except ValueError as bad:
                    return self.send(json.dumps({"error": str(bad)}), status=400)
                return self.send(json.dumps({"ok": True, "ids": client_ids}))
            if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "board":
                run_id = parts[2]
                if not (RUNS / run_id).is_dir() or "/" in run_id or run_id.startswith("."):
                    return self.send('{"error": "no such run"}', status=404)
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self.send('{"error": "bad Content-Length"}', status=400)
                if length <= 0 or length > MAX_STEER:
                    return self.send('{"error": "invalid body size"}', status=400)
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return self.send('{"error": "invalid JSON"}', status=400)
                if not isinstance(body, dict) or not isinstance(body.get("channel"), str):
                    return self.send('{"error": "missing channel"}', status=400)
                tid = body.get("thread_id")
                if tid is not None and (not isinstance(tid, int) or isinstance(tid, bool)):
                    return self.send('{"error": "thread_id must be an integer"}', status=400)
                try:
                    client_id = swarm_mod.post_board(
                        run_id, body["channel"], body.get("text") or "",
                        thread_id=tid, sender=body.get("from") or "user",
                        mentions=body.get("mentions"))
                except ValueError as bad:
                    return self.send(json.dumps({"error": str(bad)}), status=400)
                return self.send(json.dumps({"ok": True, "id": client_id}))
            self.send('{"error": "not found"}', status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream(self, run_id):
        """Every event after the last one the browser saw, then new ones as they land."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        last = int(self.headers.get("Last-Event-ID") or 0)  # EventSource sends this on reconnect
        db = None
        while True:
            db = db or read_db(run_id)  # the harness may not have started yet
            rows = db.execute("select id, ts, agent, type, data from events where id > ? order by id",
                              (last,)).fetchall() if db else []
            for last, ts, agent, type_, data in rows:
                event = {"id": last, "ts": ts, "agent": agent, "type": type_, **json.loads(data)}
                self.wfile.write(f"id: {last}\ndata: {json.dumps(event)}\n\n".encode())
            if not rows:
                self.wfile.write(b": still here\n\n")  # keeps the connection alive, and notices if it isn't
            self.wfile.flush()
            time.sleep(0.3)


def serve(port):
    """Start the web view in the background. Returns the URL."""
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://localhost:{port}"
