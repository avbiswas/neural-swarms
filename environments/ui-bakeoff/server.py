"""MCP environment for the Worktree UI Bake-Off.

Watches each agent's isolated git worktree (`../worktrees.json`), renders 720x900
Playwright previews on a dedicated browser thread, returns idle + playing screenshots
and DOM checks when agents call `preview`, and streams per-agent snapshots + live
`git diff --numstat` counts to the Dashboard Feed (`view.html`).
"""
from __future__ import annotations

import os
import sys

try:
    import playwright  # noqa: F401
except ImportError:
    for cand in (
        os.path.expanduser("~/miniforge3/bin/python3"),
        os.path.expanduser("~/miniconda3/bin/python3"),
        os.path.expanduser("~/anaconda3/bin/python3"),
        "/opt/homebrew/bin/python3",
    ):
        if os.path.isfile(cand) and os.path.realpath(cand) != os.path.realpath(sys.executable):
            os.execv(cand, [cand, *sys.argv])

import base64
import hashlib
import http.server
import json
import mimetypes
import queue
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote

sys.path[:0] = [str(Path(__file__).resolve().parent.parent)]
from mcp import args, serve, show  # noqa: E402

FILES = ("index.html", "style.css", "app.js")
REQUIRED_IDS = ("play", "next", "prev", "like", "seek", "title", "artist", "queue")
MAX_SHOT_B64 = 175_000  # safely below harness MAX_STATE = 262,144 chars

TOOLS = [
    {
        "name": "preview",
        "description": (
            "Render your worktree's music player at 720x900 in headless Chromium, "
            "click Play to capture the playing state, verify required hooks/overflow/Next track, "
            "and return both screenshots plus a diagnostic checklist."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {
                    "type": "string",
                    "maxLength": 72,
                    "description": "Short 3-6 word description of your visual direction for the live feed.",
                }
            },
        },
    }
]


def _make_static_server(roots: dict[str, Path]) -> tuple[socketserver.ThreadingTCPServer, int]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # noqa: ANN002
            return

        def do_GET(self):
            raw = unquote(self.path.split("?", 1)[0]).lstrip("/")
            parts = raw.split("/", 1)
            key = parts[0] if parts else ""
            rel = parts[1] if len(parts) > 1 and parts[1] else "index.html"
            root = roots.get(key)
            if not root:
                self.send_error(404)
                return
            target = (root / rel).resolve()
            if not target.is_relative_to(root.resolve()) or not target.is_file():
                self.send_error(404)
                return
            data = target.read_bytes()
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _content_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in FILES:
        p = folder / name
        h.update(name.encode())
        h.update(b"\x00")
        if p.is_file():
            try:
                h.update(p.read_bytes())
            except OSError:
                h.update(b"<err>")
        h.update(b"\x00")
    return h.hexdigest()


def _diff_stats(wt_path: Path) -> dict[str, list[int]]:
    stats = {f: [0, 0] for f in FILES}
    try:
        r = subprocess.run(
            ["git", "-C", str(wt_path), "diff", "--numstat", "HEAD", "--", *FILES],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 3 and parts[2] in stats:
                    try:
                        stats[parts[2]] = [int(parts[0]), int(parts[1])]
                    except ValueError:
                        pass
    except Exception:
        pass
    return stats


def _encode_jpeg_under_limit(page) -> tuple[bytes, str]:
    raw = b""
    b64 = ""
    for quality in (82, 70, 58, 46, 36):
        raw = page.screenshot(type="jpeg", quality=quality)
        b64 = base64.b64encode(raw).decode("ascii")
        if len(b64) <= MAX_SHOT_B64:
            break
    return raw, f"data:image/jpeg;base64,{b64}"


class RendererWorker:
    """Dedicated single-thread Playwright runner (sync API requires thread affinity)."""

    def __init__(self, port: int):
        self.port = port
        self.jobs: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.init_error: Exception | None = None
        threading.Thread(target=self._loop, daemon=True).start()
        self.ready.wait(timeout=30)

    def _loop(self) -> None:
        from playwright.sync_api import sync_playwright

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                self.ready.set()
                while True:
                    job = self.jobs.get()
                    if job is None:
                        break
                    name, click_play, res_q = job
                    try:
                        res_q.put((True, self._capture(browser, name, click_play)))
                    except Exception as exc:  # noqa: BLE001
                        res_q.put((False, exc))
                browser.close()
        except Exception as exc:  # noqa: BLE001
            self.init_error = exc
            self.ready.set()

    def _capture(self, browser, name: str, click_play: bool) -> dict:
        context = browser.new_context(viewport={"width": 720, "height": 900}, device_scale_factor=1)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)

        # Block external network requests so offline-only designs are genuinely verified
        def route_handler(route):
            url = route.request.url
            if url.startswith(f"http://127.0.0.1:{self.port}/") or url.startswith("data:") or url.startswith("blob:"):
                route.continue_()
            else:
                errors.append(f"blocked external request: {url}")
                route.abort()

        page.route("**/*", route_handler)
        try:
            url = f"http://127.0.0.1:{self.port}/{name}/index.html?t={int(time.time() * 1000)}"
            page.goto(url, wait_until="load", timeout=10_000)
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

            checks = page.evaluate(
                """(reqIds) => {
                  const missing = reqIds.filter(id => !document.getElementById(id));
                  const q = document.getElementById('queue');
                  const qCount = q ? q.querySelectorAll('li, [data-track], button').length || q.children.length : 0;
                  const titleBefore = document.getElementById('title')?.textContent?.trim() || '';
                  return {
                    missing,
                    overflowX: document.documentElement.scrollWidth > 720,
                    overflowY: document.documentElement.scrollHeight > 900,
                    scrollW: document.documentElement.scrollWidth,
                    scrollH: document.documentElement.scrollHeight,
                    queueCount: qCount,
                    titleBefore,
                    playingBefore: document.body.dataset.playing || '',
                  };
                }""",
                list(REQUIRED_IDS),
            )

            idle_bytes, idle_uri = _encode_jpeg_under_limit(page)
            playing_bytes = None
            playing_uri = None
            playing_after = None
            next_changed = None

            if click_play and "play" not in checks["missing"]:
                try:
                    page.locator("#play").click(timeout=2000)
                    page.wait_for_timeout(320)
                    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
                    playing_after = page.evaluate("() => document.body.dataset.playing || ''")
                    playing_bytes, playing_uri = _encode_jpeg_under_limit(page)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"play click failed: {exc}")

                if "next" not in checks["missing"]:
                    try:
                        page.locator("#next").click(timeout=2000)
                        page.wait_for_timeout(160)
                        title_after = page.evaluate("() => document.getElementById('title')?.textContent?.trim() || ''")
                        next_changed = bool(title_after and title_after != checks["titleBefore"])
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"next click failed: {exc}")

            return {
                "idle_bytes": idle_bytes,
                "idle_uri": idle_uri,
                "playing_bytes": playing_bytes,
                "playing_uri": playing_uri,
                "checks": {
                    **checks,
                    "playingAfter": playing_after,
                    "nextChanged": next_changed,
                    "errors": errors[:8],
                },
            }
        finally:
            context.close()

    def capture(self, name: str, click_play: bool = False) -> dict:
        if self.init_error:
            raise self.init_error
        res_q: queue.Queue = queue.Queue()
        self.jobs.put((name, click_play, res_q))
        ok, payload = res_q.get(timeout=25)
        if not ok:
            raise payload
        return payload


class Stage:
    def __init__(self, env_dir: Path, agents: list[str]):
        self.env_dir = env_dir
        self.run_dir = env_dir.parent
        self.agents = agents
        wt_json = self.run_dir / "worktrees.json"
        data = json.loads(wt_json.read_text()) if wt_json.exists() else {}
        self.project = Path(data["project"]) if data.get("project") else None
        self.worktrees: dict[str, Path] = {
            aid: Path(info["path"]) for aid, info in (data.get("worktrees") or {}).items()
        }

        roots: dict[str, Path] = {}
        if self.project:
            roots["original"] = self.project
        for aid, wt in self.worktrees.items():
            roots[aid] = wt

        self.srv, port = _make_static_server(roots)
        self.worker = RendererWorker(port)
        self.lock = threading.Lock()
        self.hashes: dict[str, str] = {}
        self.revs: dict[str, int] = {aid: 0 for aid in agents}
        self.notes: dict[str, str] = {aid: "isolated git worktree" for aid in agents}
        self.done_agents: set[str] = set()
        self.stop_event = threading.Event()

        # Publish initial baseline screenshot of original app so all 3 columns start identical
        orig_shot = ""
        if self.project:
            try:
                cap = self.worker.capture("original", click_play=False)
                orig_shot = cap["idle_uri"]
                (self.env_dir / "original.jpg").write_bytes(cap["idle_bytes"])
            except Exception:
                orig_shot = ""

        show({"kind": "open", "agents": self.agents, "original": orig_shot, "files": list(FILES)})
        for aid in self.agents:
            wt = self.worktrees.get(aid)
            if wt:
                self.hashes[aid] = _content_hash(wt)
            show(
                {
                    "kind": "snap",
                    "agent": aid,
                    "status": "editing",
                    "shot": orig_shot,
                    "files": {f: [0, 0] for f in FILES},
                    "note": "isolated git worktree",
                    "rev": 0,
                }
            )

        threading.Thread(target=self._watch_loop, daemon=True).start()

    def _publish(self, aid: str, status: str, shot: str | None = None, note: str | None = None) -> None:
        wt = self.worktrees.get(aid)
        files = _diff_stats(wt) if wt else {f: [0, 0] for f in FILES}
        self.revs[aid] = self.revs.get(aid, 0) + 1
        if note:
            self.notes[aid] = " ".join(str(note).split())[:72]
        payload = {
            "kind": "snap",
            "agent": aid,
            "status": status,
            "files": files,
            "note": self.notes.get(aid, ""),
            "rev": self.revs[aid],
        }
        if shot:
            payload["shot"] = shot
        show(payload)

    def _watch_loop(self) -> None:
        pending: dict[str, tuple[str, float]] = {}
        while not self.stop_event.is_set():
            time.sleep(0.75)
            now = time.time()
            for aid in self.agents:
                if aid in self.done_agents:
                    continue
                wt = self.worktrees.get(aid)
                if not wt or not wt.is_dir():
                    continue
                h = _content_hash(wt)
                if h == self.hashes.get(aid):
                    pending.pop(aid, None)
                    continue
                prev = pending.get(aid)
                if not prev or prev[0] != h:
                    pending[aid] = (h, now)
                    continue
                if now - prev[1] < 0.7:
                    continue
                pending.pop(aid, None)
                self.hashes[aid] = h
                try:
                    cap = self.worker.capture(aid, click_play=False)
                    shot = cap["idle_uri"] if not cap["checks"]["errors"] else None
                    with self.lock:
                        if aid not in self.done_agents:
                            self._publish(aid, "editing", shot=shot)
                except Exception:
                    with self.lock:
                        if aid not in self.done_agents:
                            self._publish(aid, "editing", shot=None)

    def preview(self, aid: str, note: str = "") -> tuple[list[dict] | str, bool]:
        wt = self.worktrees.get(aid)
        if not wt:
            return f"No worktree found for {aid}.", True
        h = _content_hash(wt)
        cap = self.worker.capture(aid, click_play=True)
        (self.env_dir / f"{aid}_idle.jpg").write_bytes(cap["idle_bytes"])
        if cap["playing_bytes"]:
            (self.env_dir / f"{aid}_playing.jpg").write_bytes(cap["playing_bytes"])

        feed_shot = cap["playing_uri"] or cap["idle_uri"]
        with self.lock:
            self.hashes[aid] = h
            self._publish(aid, "previewing", shot=feed_shot, note=note)

        c = cap["checks"]
        lines = [
            f"Preview captured for `{aid}` at 720x900:",
            f"- Missing required IDs: {', '.join(c['missing']) if c['missing'] else 'none (OK)'}",
            f"- Viewport fit: {c['scrollW']}x{c['scrollH']} ({'OVERFLOW - fix!' if (c['overflowX'] or c['overflowY']) else 'OK, zero scroll'})",
            f"- Queue items found: {c['queueCount']} ({'OK' if c['queueCount'] >= 4 else 'expected 4 tracks!'})",
            f"- After clicking #play: body[data-playing]={c['playingAfter']!r} ({'OK' if c['playingAfter'] == 'true' else 'FIX: must be true'})",
            f"- After clicking #next: title changed = {c['nextChanged']} ({'OK' if c['nextChanged'] else 'FIX: #next must switch track'})",
            f"- Errors: {'; '.join(c['errors']) if c['errors'] else 'none (OK)'}",
        ]
        parts: list[dict] = [
            {"type": "text", "text": "\n".join(lines)},
            {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(cap["idle_bytes"]).decode("ascii")},
        ]
        if cap["playing_bytes"]:
            parts.append(
                {
                    "type": "image",
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(cap["playing_bytes"]).decode("ascii"),
                }
            )
        return parts, False

    def on_stopped(self, aid: str | None) -> None:
        if not aid or aid not in self.worktrees:
            return
        with self.lock:
            self.done_agents.add(aid)
        try:
            cap = self.worker.capture(aid, click_play=True)
            (self.env_dir / f"{aid}_idle.jpg").write_bytes(cap["idle_bytes"])
            if cap["playing_bytes"]:
                (self.env_dir / f"{aid}_playing.jpg").write_bytes(cap["playing_bytes"])
            shot = cap["playing_uri"] or cap["idle_uri"]
            with self.lock:
                self._publish(aid, "done", shot=shot)
        except Exception:
            with self.lock:
                self._publish(aid, "done", shot=None)


def main() -> None:
    a = args()
    stage = Stage(a.dir, a.agents)

    def call(caller: str, tool: str, given: dict):
        if tool == "preview":
            return stage.preview(caller, given.get("note") or "")
        return f"Unknown tool: {tool}", True

    serve("stage", TOOLS, call, stopped=stage.on_stopped)


if __name__ == "__main__":
    main()
