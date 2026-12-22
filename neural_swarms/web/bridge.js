// What a renderer gets: `swarm`. The Feed (app.js) puts this in front of the page's own scripts and
// posts it the run's events; the page has no network and can't reach the dashboard any other way.
//
//   swarm.on({
//     start(run)           once: {id, name, goal, environment, start, agents: [{id, model, role, color, budget}]}
//     event(e, live)       every event in order: {id, ts, agent, type, ...}
//     state(state, live, e)  what the environment showed: its show(state)
//     draw(live)           after each batch of the above, and every second of a live run: paint here
//   })
//   live is false while catching up on the past: update the data, skip the animations.
//
//   swarm.agent(name)      {id, model, role, color, budget} of anyone, agents created later too
//   swarm.select(name)     show only this agent in the logs next to the page (null: everyone)
//   swarm.now              the time (seconds) on screen: the present, or the moment being replayed
//   swarm.esc(text)        text made safe for innerHTML
//   swarm.clock(ts)        "2:07", since the run started
(() => {
  const post = (m) => parent.postMessage({ swarm: m }, "*");
  const failed = (e) => post({ error: String(e?.message || e) });
  let on = null, agents = {}, told = false;
  const call = (name, ...args) => { try { on?.[name]?.(...args); } catch (e) { console.error(e); failed(e); } };
  addEventListener("error", (e) => failed(`${e.message} (line ${e.lineno})`));
  addEventListener("unhandledrejection", (e) => failed(e.reason));

  const swarm = window.swarm = {
    run: null, now: 0,
    on(handlers) { on = handlers; if (!told) { told = true; post({ ready: true }); } },
    agent: (name) => agents[name] || { id: name, color: "#8a867e", model: "", role: "" },
    select: (name) => post({ select: name ?? null }),
    esc: (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])),
    clock(ts) { const s = Math.max(0, ts - (swarm.run?.start ?? ts)) | 0; return `${(s / 60) | 0}:${String(s % 60).padStart(2, "0")}`; },
  };

  addEventListener("message", ({ source, data: m }) => {
    if (source !== parent) return;
    if (m.agents) agents = m.agents;
    if (m.run) { swarm.run = m.run; call("start", m.run); }
    if (m.now) swarm.now = m.now;
    if (m.tick) call("draw", true);
    if (!m.events) return;
    for (const e of m.events) {
      call("event", e, m.live);
      if (e.type === "environment_state") call("state", e.state, m.live, e);
    }
    call("draw", m.live);
    post({ drawn: true });
  });

  // The Feed's own keys still work after a click in here.
  addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey || e.defaultPrevented || /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(e.target.tagName)) return;
    if (e.key === " ") e.preventDefault();
    post({ key: e.key });
  });

  // The dashboard's look, as a starting point: a page can use these or ignore them.
  document.head.insertAdjacentHTML("beforeend", `<style>
    :root { color-scheme: dark; --ink: #0f1012; --panel: #15171a; --raise: #1b1e22; --line: #25292e; --paper: #e9e4da; --text: #cfcac0;
      --muted: #8a867e; --faint: #5d5a55; --signal: #ff6a3d; --ok: #8fcf7e; --bad: #f07a6e; --warn: #e6b45e;
      --sans: "Hanken Grotesk", ui-sans-serif, system-ui, sans-serif; --mono: "IBM Plex Mono", ui-monospace, Menlo, monospace; }
    * { box-sizing: border-box; }
    html, body { margin: 0; height: 100%; background: var(--ink); color: var(--text); font: 14px/1.5 var(--sans); }
  </style>`);
})();
