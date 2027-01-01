#!/usr/bin/env python3
"""Create or reset the standalone `worktree-player` git repo for the UI bake-off demo.

Usage:
    python3 environments/ui-bakeoff/init_demo.py                # creates runs/worktree-player
    python3 environments/ui-bakeoff/init_demo.py --reset        # restores the dirty starting state
    python3 environments/ui-bakeoff/init_demo.py --dir /path    # custom location
"""
import argparse
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DIR = ROOT / "runs" / "worktree-player"

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=720, initial-scale=1">
  <title>Now Playing</title>
  <link rel="stylesheet" href="style.css">
</head>
<body data-playing="false">
  <main class="player">
    <header class="bar">
      <span class="app-name">Music Player v0.1</span>
      <span id="status">Paused</span>
    </header>

    <div id="cover" class="cover" aria-label="Album artwork"></div>

    <section class="meta">
      <div class="meta-text">
        <h1 id="title">Midnight Static</h1>
        <p id="artist">Low Pass</p>
      </div>
      <button id="like" type="button" aria-pressed="false">Like</button>
    </section>

    <section class="scrubber">
      <input id="seek" type="range" min="0" max="214" value="42" aria-label="Track progress">
      <div class="times">
        <span id="elapsed">0:42</span>
        <span id="duration">3:34</span>
      </div>
    </section>

    <section class="controls">
      <button id="prev" type="button">Prev</button>
      <button id="play" type="button">Play</button>
      <button id="next" type="button">Next</button>
    </section>

    <section class="queue-box">
      <h2>Up Next</h2>
      <ol id="queue"></ol>
    </section>
  </main>
  <script src="app.js"></script>
</body>
</html>
"""

STYLE_CSS = """* {
  box-sizing: border-box;
}

html, body {
  margin: 0;
  padding: 0;
  width: 720px;
  height: 900px;
  overflow: hidden;
  background: #ececec;
  color: #1a1a1a;
  font-family: Georgia, "Times New Roman", serif;
}

.player {
  width: 720px;
  height: 900px;
  padding: 24px 28px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 1px solid #999;
  padding-bottom: 8px;
  font-size: 16px;
}

.cover {
  width: 300px;
  height: 300px;
  border: 1px solid #777;
  background: #cfcfcf;
  align-self: center;
  display: flex;
  align-items: center;
  justify-content: center;
}

.cover svg {
  width: 100%;
  height: 100%;
  display: block;
}

.meta {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

#title {
  margin: 0;
  font-size: 32px;
  line-height: 1.15;
}

#artist {
  margin: 4px 0 0;
  font-size: 20px;
  color: #555;
}

.scrubber {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

#seek {
  width: 100%;
  height: 22px;
}

.times {
  display: flex;
  justify-content: space-between;
  font-family: monospace;
  font-size: 15px;
  color: #444;
}

.controls {
  display: flex;
  gap: 12px;
}

button {
  font-family: inherit;
  font-size: 18px;
  padding: 10px 20px;
  border: 1px solid #666;
  background: #dcdcdc;
  color: #111;
  cursor: pointer;
}

#play {
  font-weight: bold;
  min-width: 120px;
}

#like[aria-pressed="true"] {
  background: #c8c8c8;
  text-decoration: underline;
}

.queue-box {
  border-top: 1px solid #999;
  padding-top: 10px;
  flex: 1;
  min-height: 0;
}

.queue-box h2 {
  margin: 0 0 8px;
  font-size: 18px;
}

#queue {
  margin: 0;
  padding: 0;
  list-style: none;
}

#queue li {
  display: flex;
  justify-content: space-between;
  padding: 7px 8px;
  border: 1px solid #bbb;
  margin-bottom: 6px;
  background: #f5f5f5;
  font-size: 16px;
  cursor: pointer;
}

#queue li.active {
  background: #d8d8d8;
  font-weight: bold;
}
"""

APP_JS_BASE = """const TRACKS = [
  { title: "Midnight Static", artist: "Low Pass", seconds: 214, hue: 215 },
  { title: "Paper Satellite", artist: "Mono Transit", seconds: 186, hue: 32 },
  { title: "Glass Harbor", artist: "Northbound", seconds: 248, hue: 162 },
];

const state = {
  index: 0,
  playing: false,
  elapsed: 42,
  liked: new Set(),
};

const els = {
  cover: document.getElementById("cover"),
  title: document.getElementById("title"),
  artist: document.getElementById("artist"),
  status: document.getElementById("status"),
  seek: document.getElementById("seek"),
  elapsed: document.getElementById("elapsed"),
  duration: document.getElementById("duration"),
  prev: document.getElementById("prev"),
  play: document.getElementById("play"),
  next: document.getElementById("next"),
  like: document.getElementById("like"),
  queue: document.getElementById("queue"),
};

function fmt(sec) {
  const s = Math.max(0, Math.floor(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function coverSvg(track) {
  const bg = `hsl(${track.hue}, 14%, 76%)`;
  const fg = `hsl(${track.hue}, 18%, 54%)`;
  return `
    <svg viewBox="0 0 300 300" xmlns="http://www.w3.org/2000/svg">
      <rect width="300" height="300" fill="${bg}"/>
      <rect x="42" y="42" width="216" height="216" fill="${fg}"/>
      <circle cx="150" cy="150" r="54" fill="${bg}"/>
      <circle cx="150" cy="150" r="14" fill="${fg}"/>
    </svg>`;
}

function render() {
  const track = TRACKS[state.index];
  document.body.dataset.playing = String(state.playing);
  els.title.textContent = track.title;
  els.artist.textContent = track.artist;
  els.status.textContent = state.playing ? "Playing" : "Paused";
  els.cover.innerHTML = coverSvg(track);
  els.seek.max = String(track.seconds);
  els.seek.value = String(Math.floor(state.elapsed));
  els.elapsed.textContent = fmt(state.elapsed);
  els.duration.textContent = fmt(track.seconds);
  els.play.textContent = state.playing ? "Pause" : "Play";

  const isLiked = state.liked.has(state.index);
  els.like.setAttribute("aria-pressed", String(isLiked));
  els.like.textContent = isLiked ? "Liked" : "Like";

  els.queue.innerHTML = "";
  TRACKS.forEach((t, i) => {
    const li = document.createElement("li");
    if (i === state.index) li.className = "active";
    li.innerHTML = `<span>${i + 1}. ${t.title} — ${t.artist}</span><span>${fmt(t.seconds)}</span>`;
    li.addEventListener("click", () => {
      state.index = i;
      state.elapsed = 0;
      render();
    });
    els.queue.appendChild(li);
  });
}

els.play.addEventListener("click", () => {
  state.playing = !state.playing;
  render();
});

els.next.addEventListener("click", () => {
  state.index = (state.index + 1) % TRACKS.length;
  state.elapsed = 0;
  render();
});

els.prev.addEventListener("click", () => {
  state.index = (state.index - 1 + TRACKS.length) % TRACKS.length;
  state.elapsed = 0;
  render();
});

els.like.addEventListener("click", () => {
  if (state.liked.has(state.index)) state.liked.delete(state.index);
  else state.liked.add(state.index);
  render();
});

els.seek.addEventListener("input", () => {
  state.elapsed = Number(els.seek.value);
  els.elapsed.textContent = fmt(state.elapsed);
});

setInterval(() => {
  if (!state.playing) return;
  const track = TRACKS[state.index];
  state.elapsed += 1;
  if (state.elapsed >= track.seconds) {
    state.index = (state.index + 1) % TRACKS.length;
    state.elapsed = 0;
  }
  render();
}, 1000);

render();
"""

APP_JS_DIRTY = APP_JS_BASE.replace(
    '  { title: "Glass Harbor", artist: "Northbound", seconds: 248, hue: 162 },\n];',
    '  { title: "Glass Harbor", artist: "Northbound", seconds: 248, hue: 162 },\n'
    '  { title: "Uncommitted", artist: "The Dirty Trees", seconds: 198, hue: 350 },\n];',
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "GIT_AUTHOR_NAME": "Demo Author",
            "GIT_AUTHOR_EMAIL": "demo@local",
            "GIT_COMMITTER_NAME": "Demo Author",
            "GIT_COMMITTER_EMAIL": "demo@local",
        },
    )


def write_snapshot(folder: Path, app_js: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text(INDEX_HTML)
    (folder / "style.css").write_text(STYLE_CSS)
    (folder / "app.js").write_text(app_js)


def init_repo(target: Path, reset_only: bool) -> None:
    backup = target.parent / f"{target.name}-original"
    if reset_only:
        if not (target / ".git").exists():
            raise SystemExit(f"Cannot reset: {target} is not initialized yet. Run without --reset first.")
        for name in ("index.html", "style.css", "app.js"):
            shutil.copy2(backup / name, target / name)
        print(f"Reset {target} to dirty starting state (3 committed tracks + 1 uncommitted track).")
        return

    if target.exists():
        shutil.rmtree(target)
    if backup.exists():
        shutil.rmtree(backup)

    target.mkdir(parents=True)
    _git(target, "init", "-b", "main")
    write_snapshot(target, APP_JS_BASE)
    _git(target, "add", "index.html", "style.css", "app.js")
    _git(target, "commit", "-m", "Initial prototype: offline music player")

    # Add track #4 as an uncommitted edit to prove worktrees carry dirty edits cleanly
    (target / "app.js").write_text(APP_JS_DIRTY)

    # Save exact frozen dirty starting state for Capture Studio & take resets
    write_snapshot(backup, APP_JS_DIRTY)

    print(f"Initialized demo repo: {target}")
    print(f"Frozen original copy:  {backup}")
    print("State: branch `main`, 1 commit + 1 uncommitted track (`Uncommitted` in app.js).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or reset the UI bake-off demo git repo.")
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="Path for the demo git repo")
    parser.add_argument("--reset", action="store_true", help="Restore the 3 files from the dirty backup")
    args = parser.parse_args()
    init_repo(args.dir.resolve(), args.reset)


if __name__ == "__main__":
    main()
