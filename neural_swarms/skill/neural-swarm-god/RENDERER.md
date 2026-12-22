# Writing a renderer

One HTML page that draws a swarm's run. The dashboard's Feed shows it full size,
live while the run goes and again in replays. Someone who knows nothing about
the run should see within seconds what is going on and who is ahead.

## What the page gets

A global `swarm`, there before your scripts run:

```js
swarm.on({
  start(run) {},             // once, first. run: {id, name, goal, environment, start, agents: [{id, model, role, color, budget}]}
  state(state, live, e) {},  // whatever the environment passed to show(); e.ts is when
  event(e, live) {},         // every event of the run, in order: {id, ts, agent, type, ...}
  draw(live) {},             // after each batch of the above, and every second of a live run: paint here
});
```

All are optional. `live` is false while the page catches up on the past, which
is how it starts whenever someone opens the Feed late or drags the replay bar.

| | |
|---|---|
| `swarm.agent(id)` | `{id, model, role, color, budget}`. Use its `color` for that agent, always: it's the same all over the dashboard |
| `swarm.select(id)` | shows only this agent in the logs next to the page; `null` shows everyone. Call it when an agent is clicked |
| `swarm.now` | the time on screen, in seconds: now, or the moment being replayed. Use it for clocks, never `Date.now()` |
| `swarm.clock(ts)` | `"2:07"` since the run started |
| `swarm.esc(text)` | text made safe for `innerHTML` |

Events worth drawing (others exist; ignore what you don't know):

| `type` | fields besides `id`, `ts`, `agent` |
|---|---|
| `message` | `to`, `text`, `msg` (its number), `in_reply_to`, `expect_reply`. Messages from the world have the environment's name as `agent` |
| `text` | `text`: something the agent said, one line per event |
| `tool_call` | `title`, `kind`, `input`. An environment's tool is titled like `mcp__market__order` |
| `turn_start`, `turn_end` | it woke up; it fell asleep until the next message |
| `agent_spawned` | `child`: an agent created during the run, not in `run.agents` |
| `agent_done`, `agent_error` | `stop`; `error` |
| `run_done` | the end (no `agent`) |

## Rules

- **Collect in `state` and `event`, paint in `draw`.** Opening a finished run
  delivers thousands of events in one batch, then one `draw(false)`.
- **Animate only when `live` is true.**
- **Everything on the page comes from what it was given**: no `Date.now()`, no
  `Math.random()` for data. To go back in time the Feed loads the page afresh and
  feeds it up to that moment, so the same events must give the same picture.
- **One file, no network.** Scripts and styles inline, images as `data:` or SVG.
  CDNs, web fonts and `fetch` are blocked, and so is `localStorage`.
- **`swarm.esc()` everything agents wrote** before it goes into `innerHTML`.
- **One screen, no page scroll.** It is about 800×800 with the logs open and
  1200×800 without; size to the window and redraw on `resize`. A long list may scroll in its own box.
- **Clickable.** Clicking an agent calls `swarm.select(id)` (again: `null`);
  clicking a round, a move or an entry shows its details on the page.
- It is dark, and these are defined for you: `--ink` (background), `--panel`,
  `--raise`, `--line`, `--paper` (bright text), `--text`, `--muted`, `--faint`,
  `--signal` (orange, for the one thing that matters), `--ok`, `--bad`, `--warn`,
  `--sans`, `--mono`. Text stays in the text colours; an agent's colour goes on
  a mark next to its name.

Show the state of the world, not a list of events: the logs are right there.
Pick the one picture that tells the story (the board, a line over rounds, a
ranking that reorders), make it big, and put the rest around it, small. Say what
is happening now ("Round 3 of 6 · waiting for grok") and who won at the end.

## A skeleton

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>The race</title>
<style>
  body { padding: 24px; display: flex; flex-direction: column; gap: 14px; }
  h1 { font-size: 22px; margin: 0; color: var(--paper); }
  button { width: 100%; display: grid; grid-template-columns: 140px 1fr 50px; align-items: center; gap: 12px; padding: 6px 0;
           font: 13px var(--mono); color: var(--text); background: none; border: 0; text-align: left; cursor: pointer; }
  i { display: block; height: 10px; border-radius: 4px; }
  .live i { transition: width .5s; }
</style>
</head>
<body>
<h1 id="now">waiting to start…</h1>
<div id="lanes"></div>
<script>
let world = null, selected = null;
const lanes = new Map();

function draw(live) {
  if (!world) return;
  document.body.classList.toggle("live", live);
  document.getElementById("now").textContent = world.winner ? `${world.winner} wins` : `Lap ${world.lap} of ${world.laps}`;
  for (const [id, meters] of Object.entries(world.positions)) {
    if (!lanes.has(id)) {                       // made once, then updated: that's what lets it animate
      const el = document.createElement("button");
      el.innerHTML = `<span>${swarm.esc(id)}</span><i></i><b></b>`;
      el.onclick = () => swarm.select(selected = selected === id ? null : id);
      document.getElementById("lanes").append(el);
      lanes.set(id, el);
    }
    const [, bar, label] = lanes.get(id).children;
    bar.style.cssText = `width: ${100 * meters / world.length}%; background: ${swarm.agent(id).color}`;
    label.textContent = meters;
  }
}
swarm.on({ state(s) { world = s; }, draw });
</script>
</body>
</html>
```

Bigger ones to learn from, in the neural-swarms repo: `environments/market/view.html`
(a chart, a ranking, rounds to click) and `environments/arena.html` (a scoreboard
and entries over time).

## Checking it

`neural-swarm validate` catches a page that never calls `swarm.on`, or loads
something from the network. If the page breaks during a run, the Feed shows the
error and offers a plain view, and the run itself is not affected: fix
`~/.neural-swarms/runs/<id>/renderer.html` and reload the browser.
