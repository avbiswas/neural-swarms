# UI Bake-Off (`worktrees: true`)

Three flagship coding agents (**Opus**, **Astra**, **Neon**) receive the **exact same prompt** and redesign the **exact same 3 files** (`index.html`, `style.css`, `app.js`) in parallel — each inside its own detached git worktree (`worktrees: true`, zero branch clutter, carrying uncommitted edits).

## Quick start

```bash
# 1. Initialize (or reset) the standalone demo repo with 3 committed tracks + 1 uncommitted track
python3 environments/ui-bakeoff/init_demo.py

# 2. Launch the 3-model worktree swarm
neural-swarm launch environments/ui-bakeoff/swarm.yaml --project runs/worktree-player

# 3. Follow live in the dashboard
#    Feed (3 side-by-side live previews + aligned git diff counts): http://localhost:8642/#/run/<id>/feed
#    Worktrees tab (real git diffs per agent, press `w`):           http://localhost:8642/#/run/<id>/worktrees

# 4. Open the localhost Capture Studio (interactive same-origin iframes + live Ship Repo auto-reload)
python3 environments/ui-bakeoff/studio.py <id> --port 8787
#    Open http://127.0.0.1:8787
```

## Capture Studio shortcuts (`studio.py`)

| Key | Action |
|---|---|
| `1` | **Trio** — Opus \| Astra \| Neon live side-by-side (best for X hook & comparison) |
| `2` | **4-Up** — Original \| Opus \| Astra \| Neon |
| `3` | **Ship Repo** — Live preview of `runs/worktree-player` + live `git branch` / `git status` (reloads automatically when you run `neural-swarm apply`) |
| `P` | Play / Pause all visible frames simultaneously |
| `N` | Next track across all visible frames simultaneously |
| `L` | Like track across all visible frames |
| `T` | Toggle `style.css · app.js` file stamp above each panel |
| `H` | Hide top toolbar for clean 16:9 screen recording |

## Repeatable live `apply` takes

```bash
# Inspect branch + worktrees (proof of zero new branches)
git -C runs/worktree-player branch          # * main
git -C runs/worktree-player worktree list   # main + 3 (detached HEAD) worktrees

# Apply any winner cleanly into the real repo (unstaged)
neural-swarm apply <id> opus    # or astra / neon

# Reset back to the untouched dirty starting state for another take
python3 environments/ui-bakeoff/init_demo.py --reset

# When completely done, remove all detached worktrees
neural-swarm clean <id>
```

## 45-second X shot list (Opus + Astra cut)

| Time | Visual | On-screen caption |
|---|---|---|
| `0:00–0:03` | Studio Mode `1` (**Trio**), all 3 playing live with `style.css` stamp | **3 agents editing the same file at once.** |
| `0:03–0:06` | Studio Mode `2` (**4-Up**): Original + 3 copies, inset `worktrees: true` | **3 isolated Git worktrees.** |
| `0:06–0:15` | Dashboard Feed (`f`) replay sped up: all 3 diverge, aligned diff counters climb | **Same prompt. Same 3 files.** |
| `0:15–0:24` | Dashboard Worktrees (`w`): hold 3s on `opus`, `astra`, `neon` diffs | **3 different Git diffs.** |
| `0:24–0:28` | Terminal: `git branch` (`* main`) + `git worktree list` (3 detached) | **Zero new branches.** |
| `0:28–0:34` | Studio Mode `1` (**Trio**): press `P` (play together), then `N` (next together) | **Which one would you pick?** |
| `0:34–0:42` | Studio Mode `3` (**Ship Repo**) beside terminal: run `neural-swarm apply <id> <winner>` → direct live reload → click Play (one continuous take!) | **One command applies my pick.** |
| `0:42–0:45` | Labelled trio final frame | **neural-swarms · Opus, Astra or Neon?** |

## Ready-to-post X copy

> Three agents edited the same three files at the same time. My original app stayed untouched until I picked a winner.
>
> `neural-swarms` gave each agent its own Git worktree. Zero new branches. One command to apply the design I liked.
>
> Which would you pick — Opus, Astra or Neon?
