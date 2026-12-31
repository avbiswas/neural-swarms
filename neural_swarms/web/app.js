// neural-swarms web view. Reads one run's events (live, over SSE) and its files; never writes.
//
//   #/                              every run
//   #/run/<id>                      overview: goal, timeline, agents, outputs
//   #/run/<id>/feed                 the run on one screen (its renderer), replay, and the log beside it
//   #/run/<id>/agent/<name>         one agent's transcript
//   #/run/<id>/file/<path>          one file, reloaded as it changes

const COLORS = ["#6fb3d2", "#e2b86b", "#c58fd6", "#8fcf7e", "#f07a6e", "#7ad1bf", "#d6cf6a", "#9aa7ff"];
const KIND_LABEL = { read: "read", edit: "edit", execute: "run", think: "plan", other: "tool" };

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const k = (n) => (n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e4 ? Math.round(n / 1e3) + "k" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n | 0));
const clock = (s) => `${(s / 60) | 0}:${String((s | 0) % 60).padStart(2, "0")}`;
const ago = (ts) => { const s = Date.now() / 1000 - ts; return s < 60 ? "just now" : s < 3600 ? `${(s / 60) | 0}m ago` : s < 86400 ? `${(s / 3600) | 0}h ago` : `${(s / 86400) | 0}d ago`; };
const enc = encodeURIComponent;

// ------------------------------------------------------------------ state

let S = fresh(null);
function fresh(runId) {
  return { runId, source: null, timers: [], swarm: null, agents: {}, order: [], start: null, end: null, final: null,
           files: [], view: null, dirty: false, msgs: {}, posts: [], spawns: [], all: [] };  // all: every event, in order
}

function agentFor(name) {
  if (!S.agents[name]) {
    const spec = S.swarm?.agents.find((a) => a.id === name) || {};
    const i = S.order.length;
    S.order.push(name);
    S.agents[name] = { name, i, color: COLORS[i % COLORS.length], model: spec.model || "", budget: spec.budget_tokens || 0,
      prompt: spec.prompt || "", role: roleOf(spec.prompt || ""), state: S.swarm?.start && !S.swarm.start.includes(name) ? "dormant" : "waiting", tokens: 0, tools: 0, failed: 0,
      events: [], calls: {}, usage: [], acts: [], now: "", lastText: [], start: null, end: null,
      turns: 0, sleeps: [], rejects: [], cost: 0, cut: null };  // sleeps: [from, to|null] - idle between turns, waiting for mail
  }
  return S.agents[name];
}

function roleOf(prompt) {
  const line = prompt.split("\n").map((l) => l.replace(/[*#_`>]/g, "").trim()).find(Boolean) || "";
  const sentence = line.match(/^.*?[.!?](\s|$)/);
  return (sentence ? sentence[0] : line).trim().slice(0, 200);
}

const plain = (s) => String(s).replace(/[*_`#>|]/g, "").replace(/^\s*[-\d.]+\s+/, "").replace(/\s+/g, " ").trim();

// The files a tool call touched, relative to the run folder: what an edit wrote, or
// what anything else looked at outside the agent's own folder.
function pathsOf(e, kind) {
  const marker = `/runs/${S.runId}/`, cwd = `file:///agents/${e.agent}/`;
  const rel = (w) => {
    if (w.includes(marker)) return w.slice(w.indexOf(marker) + marker.length);
    if (w.startsWith("/") || w.startsWith("~")) return null;
    try { return decodeURIComponent(new URL(w, cwd).pathname.slice(1)); } catch { return null; }
  };
  const words = String(e.title || "").split(/\s+/).slice(1).map((w) => w.replace(/^['"]|['"]$/g, ""));
  if (kind === "edit") return { wrote: words[0] ? rel(words[0]) : null, reads: [] };
  const mine = `agents/${e.agent}/`;
  const reads = words.filter((w) => w.includes("/")).map(rel)
    .filter((r) => r && !(r + "/").startsWith(mine) && /^(agents\/[^/]+|shared)\/?./.test(r + "/"));
  return { wrote: null, reads };
}

// Who wrote a file: the folder it is in, or else the last agent that edited it.
function ownerOf(path) {
  const m = path.match(/^agents\/([^/]+)\//);
  if (m) return m[1];
  let best = null;
  for (const n of S.order) for (const c of Object.values(S.agents[n].calls)) if (c.wrote === path && (!best || c.ts > best.ts)) best = { ts: c.ts, n };
  return best?.n;
}
const groupOf = (path) => path.match(/^agents\/([^/]+)\//)?.[1] || path.match(/^(shared\/[^/]+)\//)?.[1] || "run";
const inGroup = (path) => path.replace(/^(agents|shared)\/[^/]+\//, "");

function kindOf(e) {
  if (e.kind && KIND_LABEL[e.kind]) return e.kind;
  const t = String(e.title || "");
  if (/^(read_file|read_skill)\b/.test(t)) return "read";
  if (/^(write_file|str_replace)\b/.test(t)) return "edit";
  if (/^(write_todos|task|subagent)\b/.test(t)) return "think";
  return "execute";
}

// Paths inside the agent's own folder are shown relative to it.
// Paths elsewhere in the run are shown from the run folder (run/agents/editor/...).
function shortTitle(title, agent) {
  const own = `/runs/${S.runId}/agents/${agent}/`, run = `/runs/${S.runId}/`;
  return String(title ?? "").split(" ").map((w) =>
    w.includes(own) ? w.slice(w.indexOf(own) + own.length) || "."
    : w.includes(run) ? "run/" + w.slice(w.indexOf(run) + run.length)
    : w.replace(new RegExp(`.*/runs/${S.runId}/?$`), "run/")).join(" ");
}

// ------------------------------------------------------------------ events

function onEvent(e) {
  S.all.push(e);
  if (S.view?.kind === "feed") queueFeed(S.view.ctx, null);
  if (e.type === "run_start") {
    S.start = e.ts;
    e.agents.forEach(agentFor);
    return touch();
  }
  if (e.type === "run_done") { S.end = e.ts; S.final = e.stopped ? "stopped" : "finished"; drawAgentBar(); return touch(); }
  if (e.type === "run_resumed") {
    S.end = null; S.final = null;
    for (const a of Object.values(S.agents)) {
      if (a.state === "done" || a.state === "never started") { a.state = "dormant"; a.end = null; a.now = "asleep · resumable"; }
    }
    drawAgentBar();
    return touch();
  }
  if (e.type === "swarm_budget_exhausted") { S.cut = e.ts; return touch(); }
  if (e.type === "swarm_budget_warning") { S.warned = e.ts; return touch(); }
  if (e.type === "board_post") {
    if (!S.posts.some((p) => p.id === e.post)) {
      S.posts.push({ id: e.post, ts: e.ts, channel: e.channel, author: e.author || e.agent || "user",
                     thread_id: e.thread_id || null, text: e.text, mentions: e.mentions || [], woke: e.woke || [] });
    }
    if (e.agent) {
      const a = agentFor(e.agent);
      a.events.push(e);
      a.acts.push({ ts: e.ts, id: e.id, label: `# #${e.channel}: ${plain(e.text)}` });
      if (S.view?.kind === "agent" && S.view.name === a.name) appendEvent(S.view.ctx, e);
    }
    if (S.view?.kind === "board") drawBoard();
    if (S.view?.kind === "feed" && e.agent) queueFeed(S.view.ctx, e);
    return touch();
  }
  if (e.type === "board_rejected") {
    if (e.agent) {
      const a = agentFor(e.agent);
      a.events.push(e);
      a.acts.push({ ts: e.ts, id: e.id, label: `✗ #${e.channel} rejected: ${e.reason}` });
      if (S.view?.kind === "agent" && S.view.name === a.name) appendEvent(S.view.ctx, e);
    }
    return touch();
  }

  if (!e.agent) return touch();  // the harness's own notes (prices, ...): nobody's lane

  const a = agentFor(e.agent);
  a.events.push(e);
  switch (e.type) {
    case "agent_start": a.state = "running"; a.start = e.ts; a.model = e.model || a.model; a.now = "starting"; break;
    case "text": if (e.text.trim()) { a.lastText.push(e.text.trim()); a.lastText = a.lastText.slice(-3); a.now = e.text.trim(); a.acts.push({ ts: e.ts, id: e.id, label: "› " + plain(e.text) }); } break;
    case "tool_call": {
      if (/send_message/.test(e.title || "")) break;  // the message event draws it
      const kind = kindOf(e), title = shortTitle(e.title, a.name);
      a.tools++; a.now = title;
      a.calls[e.call ?? e.id] = { kind, status: null, id: e.id, ts: e.ts, ...pathsOf(e, kind) };
      a.acts.push({ ts: e.ts, id: e.id, label: `${KIND_LABEL[kind]} ${title}` });
      break;
    }
    case "permission": a.acts.push({ ts: e.ts, id: e.id, label: `⚠ permission: ${e.title}` }); break;
    case "tool_result": {
      const c = a.calls[e.call] ?? Object.values(a.calls).reverse().find((x) => !x.status); if (c) c.status = e.status;
      if (e.status === "failed") a.failed++;
      break;
    }
    case "usage": if (e.session) { a.tokens = (e.session.prompt_tokens || 0) + (e.session.completion_tokens || 0); a.usage.push([e.ts, a.tokens]); } if (e.cost != null) a.cost = e.cost; break;
    case "budget_warning": a.acts.push({ ts: e.ts, id: e.id, label: "⚠ 80% of budget" }); break;
    case "budget_exhausted": a.cut = e.ts; a.acts.push({ ts: e.ts, id: e.id, label: "■ out of budget" }); break;
    case "turn_start": {
      a.turns = e.turn; a.state = "running";
      const z = a.sleeps.at(-1); if (z && z[1] == null) z[1] = e.ts;
      for (const id of e.messages || []) { const m = S.msgs[id]; if (m) m.woke = m.woke ?? e.ts; }
      if (e.turn > 1) {
        a.now = "woken by " + ((e.messages || []).map((m) => `[${m}]`).join(", ") || "a notice");
        a.acts.push({ ts: e.ts, id: e.id, label: "⏰ " + a.now });
      }
      break;
    }
    case "turn_end": a.state = "sleeping"; a.sleeps.push([e.ts, null]); a.now = "asleep · waiting for mail"; a.acts.push({ ts: e.ts, id: e.id, label: "… asleep" }); break;
    case "agent_spawned": {  // a lane appears: its creator's budget shrinks by what it gave
      const c = agentFor(e.child), t = S.swarm?.templates?.find((x) => x.id === e.template) || {};
      Object.assign(c, { budget: e.budget, model: e.model, parent: a.name, state: "dormant", prompt: t.prompt || "", role: roleOf(t.prompt || "") });
      a.budget = e.parent_budget;
      S.spawns.push({ from: a.name, to: e.child, ts: e.ts });
      a.acts.push({ ts: e.ts, id: e.id, label: `✚ created ${e.child} (${e.template})` });
      break;
    }
    case "spawn_refused": a.rejects.push({ ts: e.ts, why: `spawn refused: ${e.reason}` }); break;
    case "message": {
      S.msgs[e.msg] = { id: e.msg, from: a.name, to: e.to, ts: e.ts, text: e.text, expect: e.expect_reply, re: e.in_reply_to, woke: null };
      a.acts.push({ ts: e.ts, id: e.id, label: `✉ → ${e.to}: ${plain(e.text)}` });
      break;
    }
    case "agent_done": { const z = a.sleeps.at(-1); if (z && z[1] == null) z[1] = e.ts; }
      a.state = e.stop === "never started" ? "never started" : "done"; a.end = a.start ? e.ts : null; if (e.tokens) { a.tokens = e.tokens; a.usage.push([e.ts, a.tokens]); } a.now = "finished"; break;
    case "agent_error": a.state = "error"; a.end = e.ts; a.now = e.error; break;
    case "message_rejected": a.rejects.push({ ts: e.ts, why: e.reason || "refused" }); a.acts.push({ ts: e.ts, id: e.id, label: `✗ not allowed → ${e.to}` }); break;
    case "steer":
      S.msgs[e.msg] = { id: e.msg, from: e.sender || "user", to: a.name, ts: e.ts, text: e.text, expect: false, re: null, woke: e.mode === "inline" ? e.ts : null };
      a.acts.push({ ts: e.ts, id: e.id, label: `↳ ${e.sender || "user"} (${e.mode}): ${plain(e.text)}` });
      break;
    case "steer_rejected":
      a.acts.push({ ts: e.ts, id: e.id, label: `✗ steer rejected: ${e.reason}` });
      break;
  }
  if (S.view?.kind === "agent" && S.view.name === a.name) appendEvent(S.view.ctx, e);
  if (S.view?.kind === "feed") queueFeed(S.view.ctx, e);
  touch();
}

// Many events can land at once; redraw the summary parts at most a few times a second.
function touch() {
  if (S.dirty) return;
  S.dirty = true;
  setTimeout(() => { S.dirty = false; drawRail(); drawVitals(); if (S.view?.kind === "overview") drawOverview(); if (S.view?.kind === "board") drawBoard(); }, 150);
}

// ------------------------------------------------------------------ routing

async function route() {
  const [path, query] = location.hash.replace(/^#\/?/, "").split("?");
  const parts = path.split("/");
  if (parts[0] !== "run" || !parts[1]) return showHome();
  const runId = decodeURIComponent(parts[1]);
  if (S.runId !== runId) await openRun(runId);
  const rest = parts.slice(2);
  if (rest[0] === "agent" && rest[1]) showAgent(decodeURIComponent(rest[1]), Number(new URLSearchParams(query).get("at")) || null);
  else if (rest[0] === "file" && rest[1]) showFile(decodeURIComponent(rest.slice(1).join("/")));
  else if (rest[0] === "board") showBoard(rest[1] ? decodeURIComponent(rest[1]) : null);
  else if (rest[0] === "worktrees") showWorktrees(rest[1] ? decodeURIComponent(rest[1]) : null);
  else if (rest[0] === "feed") showFeed();
  else showOverview();
}
window.addEventListener("hashchange", route);

function go(path) { location.hash = `#/run/${enc(S.runId)}${path}`; }

document.addEventListener("keydown", (ev) => {
  if (!S.runId || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(ev.target?.tagName)) return;
  if (ev.key === " " && (S.view?.kind !== "feed" || ev.target.tagName === "BUTTON")) return;  // scrolls, or presses it
  if (ev.key === " ") ev.preventDefault();
  onKey(ev.key);
});

function onKey(key) {  // also called for keys pressed inside the feed's screen
  if (key === "Escape") go("");
  if (key === "f") go("/feed");
  if (key === "b" && (S.swarm?.swarm?.channels || []).length) go("/board");
  if (key === "w" && hasWorktrees()) go("/worktrees");
  if (S.view?.kind === "feed" && key === "l") showLogs(!logsOn);
  if (S.view?.kind === "feed" && key === " ") play(S.view.ctx);
  const n = Number(key.trim() || NaN);
  if (n >= 1 && n <= 9 && S.order[n - 1]) go(`/agent/${enc(S.order[n - 1])}`);
}

// ------------------------------------------------------------------ runs list

let homeTimer = null;
function showHome() {
  if (S.source) S.source.close();
  S.timers.forEach(clearInterval);
  S = fresh(null);
  $("home").hidden = false; $("run").hidden = true;
  $("crumbs").innerHTML = ""; $("vitals").innerHTML = "";
  const draw = async () => {
    const runs = await (await fetch("/api/runs")).json();
    $("run-list").innerHTML = runs.length ? runs.map((r) => {
      const state = r.state.startsWith("running") ? "running" : r.state;
      return `<a class="run-card" href="#/run/${enc(r.id)}">
        <span class="id">${esc(r.id)}</span>
        <span class="rgoal">${esc(r.goal || "")}</span>
        <span class="side"><span class="state ${esc(state)}">${esc(r.state)}</span><span>${r.agents} agents</span><span>${ago(r.started)}</span></span>
      </a>`;
    }).join("") : `<div class="empty">No runs yet. Launch one with <code>uv run swarm.py launch control/swarm.yaml</code></div>`;
  };
  clearInterval(homeTimer);
  draw(); homeTimer = setInterval(draw, 2500);
}

// ------------------------------------------------------------------ one run

async function openRun(runId) {
  clearInterval(homeTimer);
  if (S.source) S.source.close();
  S.timers.forEach(clearInterval);
  S = fresh(runId);
  $("home").hidden = true; $("run").hidden = false;
  $("rail-agents").innerHTML = ""; $("rail-files").innerHTML = "";
  $("overview-link").onclick = () => go("");
  $("feed-link").onclick = () => go("/feed");
  $("board-link").onclick = () => go("/board");
  $("worktrees-link").onclick = () => go("/worktrees");
  try { S.swarm = await (await fetch(`/api/runs/${enc(runId)}/file?path=swarm.json`)).json(); } catch { S.swarm = null; }
  (S.swarm?.agents || []).forEach((a) => agentFor(a.id));
  S.source = new EventSource(`/api/runs/${enc(runId)}/events`);
  S.source.onmessage = (m) => onEvent(JSON.parse(m.data));
  refreshFiles();
  S.timers.push(setInterval(refreshFiles, 1500), setInterval(() => { drawVitals(); if (S.view?.kind === "overview" && !S.final) drawOverview(); if (S.view?.kind === "feed") tick(S.view.ctx); }, 1000));
  touch();
}

function runState() {
  if (S.final) return S.final;
  const running = S.order.filter((n) => ["running", "sleeping"].includes(S.agents[n].state)).length;
  return running ? "running" : S.start ? "starting" : "waiting";
}

function drawVitals() {
  const list = S.order.map((n) => S.agents[n]);
  const tokens = list.reduce((s, a) => s + a.tokens, 0);
  const budget = S.swarm?.budget_tokens || list.reduce((s, a) => s + a.budget, 0);  // the whole swarm's
  const secs = S.start ? (S.end || Date.now() / 1000) - S.start : 0;
  const state = runState();
  $("crumbs").innerHTML = `<a href="#/">runs</a><span class="sep">/</span><a class="here" href="#/run/${enc(S.runId)}">${esc(S.runId)}</a>` +
    (S.view?.kind === "feed" ? `<span class="sep">/</span><span class="here">feed</span>` : "") +
    (S.view?.kind === "board" ? `<span class="sep">/</span><span class="here">board</span>` : "") +
    (S.view?.kind === "worktrees" ? `<span class="sep">/</span><span class="here">worktrees</span>` : "") +
    (S.view?.kind === "agent" ? `<span class="sep">/</span><span class="here">${esc(S.view.name)}</span>` : "") +
    (S.view?.kind === "file" ? `<span class="sep">/</span><span class="here">${esc(S.view.path)}</span>` : "");
  $("vitals").innerHTML = `<span class="state ${state}">${state}</span><span><b>${clock(secs)}</b></span>
    <span><b>${list.length}</b> agents</span>
    ${list.some((a) => a.cost) ? `<span><b>${"$" + list.reduce((s, a) => s + a.cost, 0).toFixed(3)}</b></span>` : ""}
    <span>${bar(tokens, budget, "var(--text)", 18)}</span>`;
}

function meter(a, w = 16) { return bar(a.tokens, a.budget, a.color, w); }

// A rich-style progress bar: ━━━━━━━━━━ in colour, the rest dim, then "used/budget".
function bar(used, budget, color, w) {
  if (!budget) return `<span class="bar-n">${k(used)} tokens</span>`;
  const over = used > budget, n = Math.min(w, Math.round((used / budget) * w));
  return `<span class="bar"><span style="color:${over ? "var(--bad)" : color}">${"━".repeat(n)}</span><span class="rest">${"━".repeat(w - n)}</span></span>` +
         `<span class="bar-n ${over ? "over" : ""}">${k(used)}/${k(budget)}</span>`;
}

function hasWorktrees() {
  return Boolean(S.swarm?.swarm?.worktrees || (S.swarm?.agents || []).some((a) => a.worktree)
                 || Object.values(S.swarm?.grants || {}).some((g) => g.worktree));
}

function drawRail() {
  const channels = S.swarm?.swarm?.channels || [];
  $("overview-link").classList.toggle("on", S.view?.kind === "overview");
  $("feed-link").classList.toggle("on", S.view?.kind === "feed");
  $("board-link").hidden = !channels.length;
  $("board-link").classList.toggle("on", S.view?.kind === "board");
  $("worktrees-link").hidden = !hasWorktrees();
  $("worktrees-link").classList.toggle("on", S.view?.kind === "worktrees");
  $("rail-agents").innerHTML = S.order.map((n, i) => {
    const a = S.agents[n];
    const on = S.view?.kind === "agent" && S.view.name === n;
    return `<a class="rail-item ${on ? "on" : ""}" href="#/run/${enc(S.runId)}/agent/${enc(n)}">
      <div class="ra-top"><span class="swatch" style="background:${a.color}"></span><span class="ra-name">${esc(n)}</span>
        <span class="state ${a.state}"></span><span class="ra-num">${i < 9 ? i + 1 : ""}</span></div>
      <div class="ra-now">${esc(plain(a.now || a.role))}</div>
      <div class="ra-meter">${meter(a)}</div></a>`;
  }).join("");
}

// ------------------------------------------------------------------ files

const shut = new Set(["run"]);  // folder groups the user collapsed; the run's own files start closed

async function refreshFiles() {
  if (!S.runId) return;
  try { S.files = await (await fetch(`/api/runs/${enc(S.runId)}/files`)).json(); } catch { return; }
  const groups = new Map();
  for (const f of S.files) {
    if (/\/\.(agents|outbox)\//.test(f.path) || /^(homes|settings)\//.test(f.path)) continue;  // harness plumbing
    const key = groupOf(f.path);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(f);
  }
  const keys = [...S.order.filter((n) => groups.has(n)), ...[...groups.keys()].filter((g) => g !== "run" && !S.agents[g]), ...(groups.has("run") ? ["run"] : [])];
  const now = Date.now() / 1000;
  $("rail-files").innerHTML = keys.length ? keys.map((g) => {
    const a = S.agents[g];
    return `<div class="f-group ${shut.has(g) ? "shut" : ""}" data-g="${esc(g)}">
      <div class="f-head">${a ? `<span class="swatch" style="background:${a.color}"></span>` : ""}${g.startsWith("shared/") ? `<span class="shared-mark">⇄</span>` : ""}${esc(g === "run" ? "run files" : g)}</div>
      ${groups.get(g).map((f) => {
        const name = g === "run" ? f.path : inGroup(f.path);
        const on = S.view?.kind === "file" && S.view.path === f.path;
        return `<a class="f-file ${now - f.mtime < 6 ? "fresh" : ""} ${on ? "on" : ""}" href="#/run/${enc(S.runId)}/file/${enc(f.path)}">
          <span class="n">${esc(name)}</span><span class="s">${f.size < 1024 ? f.size + " B" : (f.size / 1024).toFixed(1) + " KB"}</span></a>`;
      }).join("")}</div>`;
  }).join("") : `<div class="ra-now" style="margin-left:10px">nothing yet</div>`;
  for (const head of $("rail-files").querySelectorAll(".f-head")) {
    head.onclick = () => { const g = head.parentElement.dataset.g; shut.has(g) ? shut.delete(g) : shut.add(g); head.parentElement.classList.toggle("shut"); };
  }
  if (S.view?.kind === "file") loadFile();
  if (S.view?.kind === "overview") drawOutputs();
}

// ------------------------------------------------------------------ overview

function showOverview() {
  S.view = { kind: "overview" };
  $("stage").innerHTML = `<div class="page">
    <div class="panel"><div class="ptitle">goal</div><p class="goal" id="ov-goal"></p></div>
    <div class="rule">agents <span>click one to read its transcript</span></div>
    <div class="cards" id="ov-cards"></div>
    <div class="rule">timeline <span>hover to scrub · click to open that moment</span></div>
    <div class="panel tl-panel">
      <div class="ptitle">tokens · tool calls · who read whom</div>
      <div class="ptitle right"><button class="tl-play" id="tl-play">▶ replay</button></div>
      <div id="ov-timeline"></div>
      <div class="tl-tip" id="tl-tip" hidden></div>
      <div class="tl-legend">
        <span><i class="sw" style="background:var(--read)"></i>read</span><span><i class="sw" style="background:var(--edit)"></i>edit</span>
        <span><i class="sw" style="background:var(--exec)"></i>run</span><span><i class="sw" style="background:var(--bad)"></i>failed</span>
        <span><i class="dia"></i>permission</span>
        <span><i class="area"></i>tokens used</span><span><i class="dash"></i>budget</span>
        <span><svg width="22" height="10"><rect x="0" y="6" width="6" height="4" rx="1" fill="var(--paper)"/><path d="M3 8 C 9 8, 13 2, 19 2" class="lg-msg"/><circle cx="19" cy="2" r="1.8" fill="var(--ink)" stroke="var(--paper)"/></svg>message (sent → woke them)</span>
        <span><i class="zz"></i>asleep</span><span><b class="rj">✕</b>send refused</span><span><b>✚</b>created an agent</span><span><i class="cutk"></i>out of budget</span>
        <span><svg width="22" height="10"><path d="M1 9 C 9 9, 13 1, 21 1" class="lg-arc"/></svg>read another agent's work</span>
        <span><svg width="22" height="10"><path d="M1 9 C 9 9, 13 1, 21 1" class="lg-arc miss"/></svg>looked, nothing there yet</span>
      </div>
    </div>
    <div class="rule">outputs <span>files the agents wrote, newest first</span></div>
    <div id="ov-outputs"></div></div>`;
  $("stage").scrollTop = 0;
  wireTimeline();
  drawOverview(); drawOutputs(); drawRail(); drawVitals();
}

function drawOverview() {
  if (!$("ov-goal")) return;
  $("ov-goal").textContent = S.swarm?.goal || "";
  drawTimeline();

  $("ov-cards").innerHTML = S.order.map((n) => {
    const a = S.agents[n];
    const files = S.files.filter((f) => f.path.startsWith(`agents/${n}/`)).length;
    return `<div class="panel card" style="--c:${a.color}" data-a="${esc(n)}">
      <div class="ptitle"><span style="color:${a.color}">●</span>${esc(n)}</div>
      <div class="ptitle right"><span class="state ${a.state}">${a.state}</span></div>
      <div class="role">${esc(a.role || "")}</div>
      <div>${meter(a, 26)}</div>
      <div class="stats"><span><b>${a.tools}</b> tool calls</span>${a.failed ? `<span><b>${a.failed}</b> failed</span>` : ""}<span><b>${files}</b> files</span>${a.turns > 1 ? `<span><b>${a.turns}</b> turns</span>` : ""}${a.cost ? `<span><b>${"$" + a.cost.toFixed(3)}</b></span>` : ""}
        ${a.start ? `<span><b>${clock((a.end || Date.now() / 1000) - a.start)}</b></span>` : ""}</div>
      ${a.lastText.length ? `<div class="latest">${esc(plain(a.lastText.join(" ")))}</div>` : ""}
    </div>`;
  }).join("");
  for (const el of $("ov-cards").querySelectorAll(".card")) el.onclick = () => go(`/agent/${enc(el.dataset.a)}`);
}

// ------------------------------------------------------------------ timeline
//
// One lane per agent. In each lane: the tokens it has used so far (a stepped area, against
// a dashed budget line; red above it), its tool calls as ticks on the lane floor, and arcs
// to every other agent whose folder it reached into: solid when that agent had already
// written something, dashed when it looked before anything was there.

const LANE = 66, LABEL = 178;

function drawTimeline() {
  const box = $("ov-timeline");
  if (!box) return;
  const names = S.order, now = Date.now() / 1000;
  const t0 = S.start || Math.min(...names.map((n) => S.agents[n].start || Infinity));
  if (!isFinite(t0)) { box.innerHTML = `<div class="tl-wait">waiting for the harness to start…</div>`; S.tl = null; return; }
  const t1 = S.end || (S.final ? Math.max(...names.map((n) => S.agents[n].end || t0)) : now);
  const span = Math.max(1, t1 - t0);
  const W = box.clientWidth, X0 = LABEL, X1 = W - 8, H = names.length * LANE + 30;
  const x = (ts) => X0 + Math.max(0, Math.min(1, (ts - t0) / span)) * (X1 - X0);
  const top = (i) => 4 + i * LANE, floor = (i) => top(i) + LANE - 16, areaH = LANE - 24;
  const scale = Math.max(1, ...names.map((n) => Math.max(S.agents[n].budget, S.agents[n].tokens)));
  const yTok = (i, tok) => floor(i) - (tok / scale) * areaH;
  const mid = (i) => floor(i) - areaH * 0.45;
  S.tl = { t0, t1, X0, X1, x, names, H };

  let grid = "", labels = "", lanes = "", arcs = "", defs = "";
  const step = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600].find((s) => span / s <= 9) || 3600;
  for (let s = 0; s <= span + 0.01; s += step) {
    grid += `<line class="tl-grid" x1="${x(t0 + s)}" x2="${x(t0 + s)}" y1="0" y2="${H - 26}"/><text class="tl-axis" x="${x(t0 + s)}" y="${H - 8}">${clock(s)}</text>`;
  }

  names.forEach((n, i) => {
    const a = S.agents[n], c = a.color, f = floor(i), over = a.budget && a.tokens > a.budget;
    labels += `<g class="tl-label" data-a="${esc(n)}"><rect x="0" y="${mid(i) - 13}" width="9" height="9" rx="2" fill="${c}"/>
      <text class="tl-name" x="16" y="${mid(i) - 5}">${esc(n)}</text>
      <text class="tl-sub ${over ? "over" : ""}" x="16" y="${mid(i) + 11}">${k(a.tokens)}${a.budget ? " / " + k(a.budget) : ""}</text></g>`;
    lanes += `<line class="tl-floor" x1="${X0}" x2="${X1}" y1="${f}" y2="${f}"/>`;
    if (!a.start) return;
    const end = a.end || t1;
    let d = `M${x(a.start)} ${f}`, y = f;
    for (const [ts, tok] of a.usage) { d += `H${x(ts)}V${(y = yTok(i, tok))}`; }
    d += `H${x(end)}V${f}Z`;
    lanes += `<path d="${d}" fill="${c}" fill-opacity=".13" stroke="${c}" stroke-opacity=".75" stroke-width="1"/>`;
    for (const [z0, z1] of a.sleeps) {  // asleep: waiting for mail, costing nothing
      const xa = x(z0), xb = x(z1 ?? (a.end || t1));
      if (xb - xa < 2) continue;
      lanes += `<rect class="tl-sleep" x="${xa}" y="${top(i) + 6}" width="${xb - xa}" height="${f - top(i) - 6}"/>` +
        (xb - xa > 34 ? `<text class="tl-zz" x="${(xa + xb) / 2}" y="${top(i) + 17}">z z</text>` : "");
    }
    if (a.budget) {
      const yb = yTok(i, a.budget);
      defs += `<clipPath id="tl-over-${i}"><rect x="0" y="0" width="${W}" height="${yb}"/></clipPath>`;
      if (over) lanes += `<path d="${d}" clip-path="url(#tl-over-${i})" fill="var(--bad)" fill-opacity=".3" stroke="var(--bad)" stroke-width="1"/>`;
      lanes += `<line class="tl-budget" x1="${x(a.start)}" x2="${X1}" y1="${yb}" y2="${yb}"/>`;
    }
    for (const call of Object.values(a.calls)) {
      lanes += `<rect class="tk ${call.status === "failed" ? "failed" : call.kind}" x="${x(call.ts) - 1}" y="${f + 3}" width="2.4" height="8" rx=".6"/>`;
    }
    for (const e of a.events) {
      if (e.type !== "permission") continue;
      const px = x(e.ts), py = f + 7;
      lanes += `<rect class="tk permission" x="${px - 3}" y="${py - 3}" width="6" height="6" transform="rotate(45 ${px} ${py})"/>`;
    }
    lanes += `<circle cx="${x(a.start)}" cy="${f}" r="2.6" fill="var(--ink)" stroke="${c}"/>`;
    if (a.end) lanes += `<circle cx="${x(a.end)}" cy="${f}" r="3" fill="${a.state === "error" ? "var(--bad)" : "var(--ok)"}"/>`;

    // arcs: this agent looking at a file or folder outside its own. Solid from the
    // moment another agent wrote what it found; dashed if it looked in a
    // teammate's folder before anything was there.
    const drawn = new Set();
    for (const call of Object.values(a.calls)) {
      for (const r of call.reads || []) {
        const dir = r.endsWith("/") ? r : r + "/";
        let wrote = null, by = null;
        for (const m of names) {
          if (m === n) continue;
          for (const w of Object.values(S.agents[m].calls)) {
            if (w.wrote && w.ts <= call.ts && (w.wrote === r || w.wrote.startsWith(dir)) && (!wrote || w.ts > wrote.ts)) { wrote = w; by = m; }
          }
        }
        const j = names.indexOf(by || r.match(/^agents\/([^/]+)/)?.[1]);
        if (j < 0 || j === i) continue;
        const key = `${j}:${wrote ? wrote.id : "none"}:${Math.round(x(call.ts) / 6)}`;
        if (drawn.has(key)) continue;
        drawn.add(key);
        const x2 = x(call.ts), y2 = mid(i), y1 = mid(j);
        const x1 = wrote ? x(wrote.ts) : x2 - 28;
        const dx = Math.max(18, (x2 - x1) / 2);
        arcs += `<path class="arc ${wrote ? "" : "miss"}" stroke="${c}" d="M${x1} ${y1} C${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}"/>` +
          (wrote ? `<circle cx="${x1}" cy="${y1}" r="2" fill="${S.agents[names[j]].color}"/>` : `<circle cx="${x1}" cy="${y1}" r="2.2" fill="var(--ink)" stroke="${c}" stroke-opacity=".5"/>`) +
          `<circle cx="${x2}" cy="${y2}" r="2.4" fill="${c}"/>`;
      }
    }
  });

  // messages: sender's lane when sent -> recipient's lane when it woke up to read it
  let mail = "";
  for (const m of Object.values(S.msgs)) {
    const i = names.indexOf(m.from), j = names.indexOf(m.to);
    if (i < 0 || j < 0) continue;
    const x1 = x(m.ts), x2 = x(m.woke ?? m.ts), y1 = mid(i), y2 = mid(j);
    const dx = Math.max(14, (x2 - x1) / 2), c = S.agents[m.from].color;
    mail += `<path class="msg ${m.re ? "reply" : ""}" stroke="${c}" d="M${x1} ${y1} C${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}"/>` +
      `<rect class="env" x="${x1 - 4}" y="${y1 - 3}" width="8" height="6" rx="1" fill="${c}"><title>[${m.id}] ${esc(m.from)} → ${esc(m.to)}: ${esc(m.text.slice(0, 200))}</title></rect>` +
      (m.woke ? `<circle cx="${x2}" cy="${y2}" r="3" fill="var(--ink)" stroke="${c}" stroke-width="1.6"/>` : "");
  }
  // spawns: a straight drop from the creator to the new lane, marked ✚
  for (const sp of S.spawns) {
    const i = names.indexOf(sp.from), j = names.indexOf(sp.to);
    if (i < 0 || j < 0) continue;
    const px = x(sp.ts), c = S.agents[sp.from].color;
    mail += `<line class="spawn" stroke="${c}" x1="${px}" x2="${px}" y1="${mid(i)}" y2="${mid(j)}"/>` +
      `<text class="spawn-mark" x="${px + 3}" y="${mid(j) - 4}" fill="${c}">✚<title>${esc(sp.from)} created ${esc(sp.to)}</title></text>`;
  }
  // with messages in the run, they are the story; file reads step back
  if (mail) arcs = `<g class="faded">${arcs}</g>`;
  arcs += mail;
  names.forEach((n, i) => {  // a send the policies refused: it woke nobody
    for (const r of S.agents[n].rejects) {
      const px = x(r.ts), py = mid(i);
      arcs += `<path class="reject" d="M${px - 4} ${py - 4} l8 8 m0 -8 l-8 8"><title>${esc(r.why)}</title></path>`;
    }
    const cut = S.agents[n].cut || S.cut;  // out of budget (its own, or the swarm's): stopped here
    if (cut) arcs += `<line class="cut" x1="${x(cut)}" x2="${x(cut)}" y1="${top(i) + 4}" y2="${floor(i)}"><title>out of budget</title></line>`;
  });
  const live = !S.final ? `<line class="tl-now" x1="${x(now)}" x2="${x(now)}" y1="0" y2="${H - 26}"/>` : "";
  const cut = S.replay ? x(S.replay.t) : W;
  box.innerHTML = `<svg class="tl-svg" width="${W}" height="${H}"><defs>${defs}<clipPath id="tl-cut"><rect id="tl-cut-r" x="0" y="0" width="${cut}" height="${H}"/></clipPath></defs>
    ${grid}${labels}<g clip-path="url(#tl-cut)">${lanes}${arcs}</g>${live}
    <line id="tl-cursor" y1="0" y2="${H - 26}" x1="0" x2="0" visibility="hidden"/>
    <rect class="tl-hit" x="${X0}" y="0" width="${X1 - X0}" height="${H - 26}"/></svg>`;
  for (const g of box.querySelectorAll(".tl-label")) g.onclick = () => go(`/agent/${enc(g.dataset.a)}`);
  if (S.replay) showTip(S.replay.t);
  else if (S.hoverT != null) showTip(S.hoverT);
}

// What every agent was doing at time t.
function showTip(t) {
  const g = S.tl, tip = $("tl-tip"), cur = $("tl-cursor");
  if (!g || !tip || !cur) return;
  const px = g.x(t);
  cur.setAttribute("x1", px); cur.setAttribute("x2", px); cur.setAttribute("visibility", "visible");
  tip.innerHTML = `<div class="tip-t">${clock(t - g.t0)}</div>` + g.names.map((n) => {
    const a = S.agents[n];
    const tok = (a.usage.filter((u) => u[0] <= t).pop() || [0, 0])[1];
    const act = a.acts.filter((x) => x.ts <= t).pop();
    const asleep = a.sleeps.some(([z0, z1]) => t >= z0 && t < (z1 ?? Infinity));
    const what = !a.start || t < a.start ? "not started" : a.end && t >= a.end ? (a.state === "error" ? "✗ error" : "✓ finished") : asleep ? "… asleep, waiting for mail" : act ? act.label : "starting";
    return `<div class="tip-row"><i style="background:${a.color}"></i><b>${esc(n)}</b><span>${k(tok)}</span><span class="what">${esc(what)}</span></div>`;
  }).join("");
  tip.hidden = false;
  const panel = tip.parentElement, left = px + 16 + 22;
  tip.style.left = `${left + tip.offsetWidth > panel.clientWidth ? px - tip.offsetWidth + 6 : left}px`;
}

function hideTip() {
  const tip = $("tl-tip"), cur = $("tl-cursor");
  if (tip) tip.hidden = true;
  if (cur) cur.setAttribute("visibility", "hidden");
}

function wireTimeline() {
  const box = $("ov-timeline");
  const timeAt = (ev) => {
    const r = box.getBoundingClientRect(), g = S.tl;
    return g.t0 + Math.max(0, Math.min(1, (ev.clientX - r.left - g.X0) / (g.X1 - g.X0))) * (g.t1 - g.t0);
  };
  box.onmousemove = (ev) => {
    if (!S.tl || S.replay || !ev.target.classList.contains("tl-hit")) { if (!S.replay && S.hoverT != null && !ev.target.closest?.(".tl-hit")) { S.hoverT = null; hideTip(); } return; }
    S.hoverT = timeAt(ev); showTip(S.hoverT);
  };
  box.onmouseleave = () => { S.hoverT = null; if (!S.replay) hideTip(); };
  box.onclick = (ev) => {
    if (!S.tl || !ev.target.classList.contains("tl-hit")) return;
    const t = timeAt(ev), y = ev.clientY - box.getBoundingClientRect().top;
    const n = S.tl.names[Math.max(0, Math.min(S.tl.names.length - 1, Math.floor((y - 4) / LANE)))];
    const act = S.agents[n].acts.filter((a) => a.ts <= t).pop();
    go(`/agent/${enc(n)}${act ? `?at=${act.id}` : ""}`);
  };
  $("tl-play").onclick = () => {
    if (!S.tl) return;
    const { t0, t1 } = S.tl, dur = Math.min(9000, Math.max(4000, (t1 - t0) * 60)), began = performance.now();
    S.replay = { t: t0 };
    $("tl-play").textContent = "■ replaying";
    const frame = (now) => {
      if (!S.replay || S.view?.kind !== "overview" || !S.tl) { S.replay = null; return; }
      const f = Math.min(1, (now - began) / dur);
      S.replay.t = t0 + f * (t1 - t0);
      $("tl-cut-r")?.setAttribute("width", S.tl.x(S.replay.t));
      showTip(S.replay.t);
      if (f < 1) requestAnimationFrame(frame);
      else { S.replay = null; $("tl-play").textContent = "▶ replay"; hideTip(); drawTimeline(); }
    };
    requestAnimationFrame(frame);
  };
}
window.addEventListener("resize", () => { if (S.view?.kind === "overview") drawTimeline(); });

function drawOutputs() {
  if (!$("ov-outputs")) return;
  const outs = S.files.filter((f) => /^(agents|shared)\//.test(f.path) && !/\/\.(agents|outbox)\//.test(f.path)).sort((p, q) => q.mtime - p.mtime);
  $("ov-outputs").innerHTML = outs.length ? `<div class="outputs">${outs.map((f) => {
    const owner = ownerOf(f.path), a = S.agents[owner], shared = f.path.startsWith("shared/");
    return `<a class="out-row" href="#/run/${enc(S.runId)}/file/${enc(f.path)}">
      <span class="swatch" style="background:${a?.color || "var(--muted)"}"></span>
      <span class="p">${esc(shared ? f.path : inGroup(f.path))} <span class="m">· ${esc(owner || "?")}${shared ? " · shared" : ""}</span></span>
      <span class="m">${(f.size / 1024).toFixed(1)} KB</span><span class="m">${ago(f.mtime)}</span></a>`;
  }).join("")}</div>` : `<div class="empty">No files yet.</div>`;
}

// ------------------------------------------------------------------ feed
//
// The run on one screen: its renderer (a page made for this swarm, or web/renderer.html) in a
// frame, a scrubber to replay it, and beside it the log: every agent in one stream, in the order
// things happened, newest at the bottom.

const FEED_KINDS = [["message", "messages", "what agents send each other"], ["text", "agent text", "what each agent says as it works"],
                    ["activity", "activity", "tool calls, permissions, waking, sleeping, finishing"]];
const feedOff = new Set(["activity"]);  // kinds the user switched off; kept while moving between views
let logsOn = true, plainScreen = false;  // plainScreen: our renderer, though the swarm has its own
const wall = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
const scroller = () => $("feed-scroll") || $("stage");
const atBottom = () => { const s = scroller(); return s.scrollTop + s.clientHeight >= s.scrollHeight - 80; };
const toBottom = () => scroller().scrollTo({ top: scroller().scrollHeight, behavior: "instant" });

function showFeed() {
  if (S.view?.kind === "feed") return;
  const ctx = { queue: S.order.flatMap((n) => S.agents[n].events).sort((p, q) => p.id - q.id), timer: null, open: {}, last: null, el: null,
                rows: [], past: 0,  // the log's rows, and how many of them have happened at the moment on screen
                frame: null, shown: null, ready: false, sent: 0,  // the newest frame, the visible one, events posted to the newest
                at: null, playing: false, speed: null };  // at: the moment being replayed; null: the present
  S.view = { kind: "feed", ctx };
  $("stage").innerHTML = `<div class="feed-page ${logsOn ? "" : "no-logs"}" id="feed-page">
    <div class="feed-main">
      <div class="feed-screen" id="feed-screen"><p class="feed-wait">waiting for the harness to start…</p></div>
      <div class="feed-oops" id="feed-oops" hidden></div>
      <div class="feed-scrub">
        <button class="scrub-play" id="scrub-play" title="Play (space)" aria-label="Play">▶</button>
        <span id="scrub-now">0:00</span>
        <input type="range" id="scrub" min="0" max="1" step="any" value="1" aria-label="Moment in the run">
        <span id="scrub-end">0:00</span>
        <button class="feed-toggle" id="scrub-speed" title="Playback speed"></button>
        <button class="feed-toggle" id="scrub-live" title="Back to the latest"></button>
        <button class="feed-toggle" id="screen-which" hidden></button>
        <button class="feed-toggle" id="logs-toggle" title="Show or hide the logs (l)">logs</button>
      </div>
    </div>
    <aside class="feed-logs">
      <div class="feed-bar">${FEED_KINDS.map(([kind, label, title]) =>
        `<button class="feed-toggle" data-k="${kind}" title="${title}" aria-pressed="${!feedOff.has(kind)}">${label}</button>`).join("")}</div>
      <div class="feed-only" id="feed-only" hidden></div><style id="feed-only-css"></style>
      <div class="feed-scroll" id="feed-scroll"><div class="feed" id="feed"></div>
        <button class="follow" id="follow" hidden>follow live ↓</button></div>
    </aside></div>`;
  ctx.el = $("feed");
  const applyKinds = () => { for (const [kind] of FEED_KINDS) ctx.el.classList.toggle(`no-${kind}`, feedOff.has(kind)); };
  for (const b of $("stage").querySelectorAll(".feed-toggle[data-k]")) b.onclick = () => {
    const stick = atBottom(), kind = b.dataset.k;
    feedOff.has(kind) ? feedOff.delete(kind) : feedOff.add(kind);
    b.setAttribute("aria-pressed", !feedOff.has(kind));
    applyKinds();
    if (stick) toBottom();
  };
  $("follow").onclick = toBottom;
  // a click on a row's time puts that moment on the screen
  ctx.el.onclick = (ev) => { const t = ev.target.closest("time"); if (t) seek(ctx, Number(t.dataset.ts)); };
  $("scrub").oninput = () => seek(ctx, Number($("scrub").value));
  $("scrub-play").onclick = () => play(ctx);
  $("scrub-live").onclick = () => seek(ctx, null);
  $("scrub-speed").onclick = () => { ctx.speed = SPEEDS[(SPEEDS.indexOf(ctx.speed) + 1) % SPEEDS.length]; drawScrub(ctx); };
  $("logs-toggle").onclick = () => showLogs(!logsOn);
  $("screen-which").onclick = () => { plainScreen = !plainScreen; loadScreen(ctx); };
  applyKinds(); flushFeed(ctx); toBottom(); showLogs(logsOn); loadScreen(ctx);
  drawRail(); drawVitals();
}

function showLogs(on) {
  logsOn = on;
  $("feed-page")?.classList.toggle("no-logs", !on);
  $("logs-toggle")?.setAttribute("aria-pressed", on);
}

// Only one agent in the log: what it did, and the messages it got.
function selectAgent(name) {
  const box = $("feed-only");
  if (!box) return;
  const a = S.agents[name];
  box.hidden = !a;
  const q = a && CSS.escape(name);
  $("feed-only-css").textContent = a ? `.feed .fd:not([data-a="${q}"]):not([data-to="${q}"]) { display: none; }` : "";
  if (a) {
    showLogs(true);
    box.innerHTML = `<span class="swatch" style="background:${a.color}"></span><b>${esc(name)}</b>
      <a href="#/run/${enc(S.runId)}/agent/${enc(name)}">full transcript</a><button class="feed-toggle" aria-label="Show everyone">✕ everyone</button>`;
    box.querySelector("button").onclick = () => selectAgent(null);
  }
  toBottom();
}

// ---- the screen. The renderer only ever goes forward: it hears each event once, in order. To go
// back, a new frame is built out of sight, brought to the moment, and swapped in.

function loadScreen(ctx) {
  const own = S.swarm?.renderer, frame = document.createElement("iframe");
  if (ctx.frame && ctx.frame !== ctx.shown) ctx.frame.remove();  // never got to be seen
  Object.assign(ctx, { frame, ready: false, sent: 0 });
  frame.setAttribute("sandbox", "allow-scripts");
  frame.title = "The run, drawn";
  frame.src = `/api/runs/${enc(S.runId)}/renderer${own && !plainScreen ? "" : "?default"}`;
  $("feed-oops").hidden = true;
  $("screen-which").hidden = !own;
  $("screen-which").textContent = plainScreen ? "this swarm's view" : "plain view";
  $("feed-screen").append(frame);
}

window.addEventListener("message", (ev) => {
  const ctx = S.view?.kind === "feed" && S.view.ctx, m = ev.data?.swarm;
  if (!ctx || !m || ![ctx.frame?.contentWindow, ctx.shown?.contentWindow].includes(ev.source)) return;
  if (m.key) return onKey(m.key);
  if ("select" in m) return selectAgent(m.select);
  if (ev.source !== ctx.frame.contentWindow) return;
  if (m.ready) { ctx.ready = true; syncScreen(ctx, false); }
  if (m.drawn && ctx.shown !== ctx.frame) { ctx.shown?.remove(); ctx.shown = ctx.frame; ctx.shown.classList.add("on"); }
  if (m.error) {
    const own = S.swarm?.renderer && !plainScreen;
    $("feed-oops").hidden = false;
    $("feed-oops").textContent = `The renderer hit an error: ${m.error}${own ? " · “plain view” below shows the run without it" : ""}`;
  }
});

const about = () => ({ id: S.runId, name: S.swarm?.name, goal: S.swarm?.goal, environment: S.swarm?.environment?.name ?? null, start: S.start,
                       agents: (S.swarm?.agents || []).map((a) => card(agentFor(a.id))) });
const card = (a) => ({ id: a.name, model: a.model, role: a.role, color: a.color, budget: a.budget });
const tell = (ctx, m) => ctx.frame.contentWindow.postMessage(
  { agents: Object.fromEntries(S.order.map((n) => [n, card(S.agents[n])])), ...m }, "*");

// How many events have happened by ts.
function eventsBy(ts) {
  let lo = 0, hi = S.all.length;
  while (lo < hi) { const mid = (lo + hi) >> 1; S.all[mid].ts <= ts ? lo = mid + 1 : hi = mid; }
  return lo;
}

// Bring the screen to the moment the user is watching.
function syncScreen(ctx, live) {
  const upto = ctx.at == null ? S.all.length : eventsBy(ctx.at), now = ctx.at ?? (S.end || Date.now() / 1000);
  if (ctx.ready && upto < ctx.sent) loadScreen(ctx);  // back in time
  else if (ctx.ready && upto > ctx.sent) {
    tell(ctx, { ...(ctx.sent ? {} : { run: about() }), events: S.all.slice(ctx.sent, upto), live, now });
    ctx.sent = upto;
  }
  drawPast(ctx); drawScrub(ctx);
}

// Clocks in the renderer keep going while nothing happens.
function tick(ctx) {
  if (ctx.ready && ctx.sent && ctx.at == null && !S.final) tell(ctx, { tick: true, now: Date.now() / 1000 });
}

// While replaying, what hasn't happened yet is dim in the log, and the log keeps up.
function drawPast(ctx) {
  const n = ctx.rows.length;
  let to = ctx.past;
  if (ctx.at == null) to = n;
  else {
    while (to < n && ctx.rows[to].e.ts <= ctx.at) to++;
    while (to > 0 && ctx.rows[to - 1].e.ts > ctx.at) to--;
  }
  for (let i = Math.min(to, ctx.past); i < Math.max(to, ctx.past); i++) ctx.rows[i].el.classList.toggle("later", i >= to);
  if (ctx.at != null && to !== ctx.past) {
    let i = to - 1;
    while (i > 0 && !ctx.rows[i].el.offsetParent) i--;  // hidden by a filter
    const el = ctx.rows[i]?.el, box = $("feed-scroll");
    if (el?.offsetParent) box.scrollTop += el.getBoundingClientRect().bottom - box.getBoundingClientRect().bottom + 60;
  }
  ctx.past = to;
}

// ---- replay

const SPEEDS = [1, 4, 16, 64, 256];

function seek(ctx, ts, live = false) {
  const last = S.all.at(-1)?.ts ?? 0;
  if (!live) ctx.playing = false;
  ctx.at = ts == null || ts >= last ? null : ts;
  syncScreen(ctx, live);
  if (ctx.at == null) toBottom();
}

function play(ctx) {
  if (ctx.playing) { ctx.playing = false; return drawScrub(ctx); }
  if (S.all.length < 2) return;
  if (ctx.at == null) seek(ctx, S.all[0].ts);  // from the start
  ctx.playing = true;
  let before = performance.now();
  const frame = (now) => {
    if (S.view?.ctx !== ctx || !ctx.playing) return;
    const passed = Math.min(0.1, (now - before) / 1000) * ctx.speed;
    before = now;
    if (ctx.ready) {
      const next = S.all[eventsBy(ctx.at)]?.ts ?? ctx.at;
      const to = Math.max(ctx.at + passed, next - 1.5 * ctx.speed);  // no more than 1.5 s of nothing
      if (to >= S.all.at(-1).ts) { ctx.playing = false; return seek(ctx, null, true); }
      seek(ctx, to, true);
    }
    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
  drawScrub(ctx);
}

function drawScrub(ctx) {
  const bar = $("scrub");
  if (!bar || !S.all.length) return;
  const t0 = S.start ?? S.all[0].ts, t1 = S.all.at(-1).ts, at = ctx.at ?? t1;
  ctx.speed ??= S.final ? SPEEDS.find((s) => (t1 - t0) / s <= 90) || SPEEDS.at(-1) : null;  // the whole run in a minute or so
  bar.min = t0; bar.max = t1; bar.value = at;
  bar.style.setProperty("--done", `${t1 > t0 ? (100 * (at - t0)) / (t1 - t0) : 100}%`);
  $("scrub-now").textContent = clock(at - t0); $("scrub-end").textContent = clock(t1 - t0);
  $("scrub-play").textContent = ctx.playing ? "❚❚" : "▶";
  $("scrub-play").setAttribute("aria-label", ctx.playing ? "Pause" : "Play");
  $("scrub-speed").textContent = `${ctx.speed ?? 4}×`;
  ctx.speed ??= 4;
  $("scrub-live").textContent = S.final ? "end" : "● live";
  $("scrub-live").setAttribute("aria-pressed", ctx.at == null);
}

// Events come in bursts (a whole run at once, on opening it): add them to the page in batches.
function queueFeed(ctx, e) {
  if (e) ctx.queue.push(e);
  ctx.timer ??= setTimeout(() => {
    ctx.timer = null;
    if (S.view?.ctx !== ctx) return;  // the user moved to another view
    const stick = atBottom(), added = flushFeed(ctx);
    syncScreen(ctx, ctx.at == null && Date.now() / 1000 - (S.all.at(-1)?.ts ?? 0) < 10);
    if (ctx.at != null) return;  // replaying: the log stays where the replay is
    if (stick) toBottom();
    else if (added) $("follow").hidden = false;
  }, 100);
}

// Returns whether anything the user can see was added.
function flushFeed(ctx) {
  const rows = [];
  let seen = false;
  for (const e of ctx.queue) {
    if (e.type === "text") {
      // A reply arrives as one event per line. Its lines stay together in one row, even when
      // other agents speak in between, unless it paused and the feed has moved on.
      let row = ctx.open[e.agent];
      if (row && row !== ctx.last && e.ts - row.ts > 2) row = ctx.open[e.agent] = null;
      if (!e.text.trim()) { if (row) row.raw += "\n"; continue; }
      if (!row) { row = ctx.open[e.agent] = ctx.last = { kind: "text", e, raw: "", el: null }; rows.push(row); }
      row.raw += (row.raw ? "\n" : "") + e.text;
      row.ts = e.ts;
      if (row.el) row.el.querySelector(".md").innerHTML = markdown(row.raw);
      seen ||= !feedOff.has("text");
      continue;
    }
    const [kind, html] = feedRow(e) || [];
    if (!kind) continue;
    ctx.open[e.agent] = null;
    rows.push(ctx.last = { kind, e, html, el: null });
    seen ||= !feedOff.has(kind);
  }
  ctx.queue = [];
  const from = ctx.el.children.length;
  ctx.el.insertAdjacentHTML("beforeend", rows.map(({ kind, e, html, raw }) => {
    const a = S.agents[e.agent];
    return `<div class="fd ${kind}" data-a="${esc(e.agent)}"${e.type === "message" ? ` data-to="${esc(e.to)}"` : ""}><time data-ts="${e.ts}" title="${esc(new Date(e.ts * 1000).toLocaleString())} · click to see this moment">${wall(e.ts)}<span>+${clock(Math.max(0, e.ts - (S.start ?? e.ts)))}</span></time>
      <a class="fd-who" style="color:${a.color}" title="Open this moment in ${esc(e.agent)}'s transcript" href="#/run/${enc(S.runId)}/agent/${enc(e.agent)}?at=${e.id}">${esc(e.agent)}</a>
      <div class="fd-body">${kind === "text" ? `<div class="md">${markdown(raw)}</div>` : html}</div></div>`;
  }).join(""));
  rows.forEach((row, i) => { row.el = ctx.el.children[from + i]; row.el.classList.toggle("later", ctx.at != null); });
  if (ctx.at == null) ctx.past += rows.length;
  ctx.rows.push(...rows);
  return seen;
}

// One event as [kind, html], or nothing if the feed doesn't show it.
function feedRow(e) {
  const to = (name) => `<b style="color:${S.agents[name]?.color || "var(--paper)"}">${esc(name ?? "?")}</b>`;
  switch (e.type) {
    case "message": return ["message", `<div class="fd-to">✉ → ${to(e.to)} <span>[${e.msg}]${e.in_reply_to ? ` · answering [${e.in_reply_to}]` : ""}${e.expect_reply ? " · expects a reply" : ""}${e.wake === false ? " · note, doesn't wake them" : ""}</span></div><div class="fd-mail">${esc(e.text)}</div>`];
    case "message_rejected": return ["message", `<span class="bad">✉ → ${to(e.to)} rejected: ${esc(e.reason)}</span>`];
    case "steer": return ["message", `<div class="fd-to">↳ <b>${esc(e.sender || "user")}</b> → ${to(e.agent)} <span>[${e.msg}] · ${esc(e.mode)}</span></div><div class="fd-mail">${esc(e.text)}</div>`];
    case "steer_rejected": return ["message", `<span class="bad">↳ steer rejected: ${esc(e.reason)}</span>`];
    case "board_post": return ["message", `<div class="fd-to"># <b>#${esc(e.channel)}</b> <span>[#${e.post}]${e.thread_id ? ` · re [#${e.thread_id}]` : ""}${(e.woke || []).length ? ` · wakes ${esc(e.woke.join(", "))}` : ""}</span></div><div class="fd-mail">${esc(e.text)}</div>`];
    case "board_rejected": return ["message", `<span class="bad"># #${esc(e.channel)} rejected: ${esc(e.reason)}</span>`];
    case "tool_call": return /send_message|board_post/.test(e.title || "") ? null : ["activity", `<span class="k ${kindOf(e)}">${KIND_LABEL[kindOf(e)]}</span> ${esc(shortTitle(e.title, e.agent))}`];
    case "permission": return ["activity", `⚠ asked permission: ${esc(e.title)} → ${esc(e.decision)}`];
    case "turn_start": return e.turn < 2 ? null : ["activity", `⏰ woken by ${(e.messages || []).map((m) => `[${m}]`).join(", ") || "a notice"}`];
    case "turn_end": return ["activity", "… asleep until a message arrives"];
    case "agent_spawned": return ["activity", `✚ created ${to(e.child)}`];
    case "spawn_refused": return ["activity", `<span class="bad">✚ spawn refused: ${esc(e.reason)}</span>`];
    case "environment_state_refused": return ["activity", `<span class="bad">✗ its state is too big to show (${k(e.size)} characters, the limit is ${k(e.limit)})</span>`];
    case "budget_warning": return ["activity", "⚠ used 80% of its budget"];
    case "budget_exhausted": return ["activity", `<span class="bad">■ out of budget, stopped</span>`];
    case "agent_done": return ["activity", `✓ finished (${esc(e.stop)})`];
    case "agent_error": return ["activity", `<span class="bad">✗ error: ${esc(e.error)}</span>`];
  }
}

// ------------------------------------------------------------------ one agent

function showAgent(name, at) {
  const a = agentFor(name);
  const ctx = { el: null, para: null, raw: "", steps: null, calls: {} };
  S.view = { kind: "agent", name, ctx };
  $("stage").innerHTML = `<div class="page">
    <div class="agent-head"><span class="swatch" style="background:${a.color};width:12px;height:12px"></span><h1>${esc(name)}</h1>
      <span class="state ${a.state}" id="ag-state">${a.state}</span></div>
    <div class="agent-role">${esc(a.role)}</div>
    <div class="agent-bar"><span class="chip">${esc(a.model || "model ?")}</span><span class="chip" id="ag-tokens"></span>
      <span class="chip" id="ag-tools"></span></div>
    ${a.prompt ? `<details class="prompt"><summary>The prompt it was given</summary><div class="md">${markdown(a.prompt)}</div></details>` : ""}
    <div class="transcript" id="transcript"></div>
    <form class="steer-bar" id="steer-form" hidden>
      <input class="steer-input" id="steer-input" type="text" placeholder="Send a steering message to ${esc(name)}…" autocomplete="off">
      <label class="steer-opt" id="steer-opt" title="Cancel current turn if busy and deliver immediately"><input type="checkbox" id="steer-interrupt">interrupt</label>
      <button class="steer-send" id="steer-send" type="submit">Send</button>
      <div class="steer-err" id="steer-err" hidden></div>
    </form>
    <button class="follow" id="follow" hidden>follow live ↓</button></div>`;
  ctx.el = $("transcript");
  for (const e of a.events) appendEvent(ctx, e, true);
  drawAgentBar(); drawRail(); drawVitals();
  $("steer-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const input = $("steer-input"), err = $("steer-err"), text = input.value.trim();
    if (!text) return;
    err.hidden = true;
    input.disabled = true;
    const resuming = Boolean(S.final);
    try {
      const res = await fetch(`/api/runs/${enc(S.runId)}/${resuming ? "resume" : "send"}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(resuming ? { to: name, text } : { to: name, text, interrupt: $("steer-interrupt").checked }),
      });
      const body = await res.json();
      if (!res.ok) throw new Error(body.error || "failed to send");
      input.value = "";
      $("steer-interrupt").checked = false;
    } catch (e) {
      err.textContent = e.message;
      err.hidden = false;
    } finally {
      input.disabled = false;
      input.focus();
    }
  };
  $("follow").onclick = () => { $("stage").scrollTop = $("stage").scrollHeight; };
  if (at) {
    const target = [...ctx.el.querySelectorAll("[data-ev]")].reverse().find((el) => Number(el.dataset.ev) <= at);
    if (target) setTimeout(() => { target.scrollIntoView({ block: "center" }); target.classList.add("flash"); if (target.tagName === "DETAILS") target.open = true; }, 30);
  } else {
    $("stage").scrollTop = a.state === "running" ? $("stage").scrollHeight : 0;
  }
}

function drawAgentBar() {
  const a = S.view?.kind === "agent" && S.agents[S.view.name];
  if (!a || !$("ag-tokens")) return;
  $("ag-state").className = `state ${a.state}`; $("ag-state").textContent = a.state;
  $("ag-tokens").innerHTML = `tokens ${bar(a.tokens, a.budget, a.color, 20)}`;
  $("ag-tools").textContent = `${a.tools} tool calls${a.failed ? ` · ${a.failed} failed` : ""}`;
  if ($("steer-form")) {
    const resuming = Boolean(S.final);
    $("steer-form").hidden = !resuming && ["done", "error", "never started"].includes(a.state);
    $("steer-opt").hidden = resuming;
    $("steer-send").textContent = resuming ? "Resume" : "Send";
    $("steer-input").placeholder = resuming ? `Resume ${a.name} with a message…` : `Send a steering message to ${a.name}…`;
  }
}

function appendEvent(ctx, e, replay = false) {
  const stage = $("stage");
  const atBottom = stage.scrollTop + stage.clientHeight >= stage.scrollHeight - 80;
  const add = (html) => { ctx.el.insertAdjacentHTML("beforeend", html); return ctx.el.lastElementChild; };
  const a = S.agents[e.agent];
  const ts = `<span class="ts">${clock(Math.max(0, e.ts - (a?.start ?? S.start ?? e.ts)))}</span>`;
  const note = (cls, html) => { ctx.para = ctx.steps = null; add(`<div class="row t-note ${cls}" data-ev="${e.id}">${ts}<span>${html}</span></div>`); };
  switch (e.type) {
    case "text":
      if (!e.text.trim()) { if (ctx.para) ctx.raw += "\n"; break; }  // a blank line is a paragraph break inside the same reply
      if (!ctx.para) { ctx.para = add(`<div class="row" data-ev="${e.id}">${ts}<div class="t-text md"></div></div>`).lastElementChild; ctx.raw = ""; ctx.steps = null; }
      ctx.raw += (ctx.raw ? "\n" : "") + e.text;
      ctx.para.innerHTML = markdown(ctx.raw);
      break;
    case "tool_call": {
      if (/send_message/.test(e.title || "")) break;  // shown as its ✉ message row instead
      ctx.para = null;
      if (!ctx.steps) ctx.steps = add(`<div class="t-steps"></div>`);
      const kind = kindOf(e);
      ctx.steps.insertAdjacentHTML("beforeend", `<details class="t-step" data-ev="${e.id}"><summary>${ts}<span class="r"></span>` +
        `<span class="k ${kind}">${KIND_LABEL[kind]}</span><span class="t">${esc(shortTitle(e.title, e.agent))}</span></summary><pre>…</pre></details>`);
      ctx.calls[e.call ?? e.id] = ctx.steps.lastElementChild;
      break;
    }
    case "tool_result": {
      const el = ctx.calls[e.call] ?? Object.values(ctx.calls).reverse().find((x) => x.querySelector(".r").className === "r");
      if (el) { el.querySelector(".r").className = `r ${e.status}`; el.querySelector("pre").textContent = e.output || "(no output)"; }
      break;
    }
    case "permission": note("permission", `⚠ asked permission: ${esc(e.title)}${e.kind ? ` (${esc(e.kind)})` : ""} → <b>${esc(e.decision)}</b>${e.reason ? ` · ${esc(e.reason)}` : ""}`); break;
    case "message":
      note("msg out", `✉ <b>[${e.msg}] → ${esc(e.to)}</b>${e.in_reply_to ? ` · answering [${e.in_reply_to}]` : ""}${e.expect_reply ? " · expects a reply" : ""}${e.wake === false ? " · note, doesn't wake them" : ""}<blockquote class="mail">${esc(e.text)}</blockquote>`);
      break;
    case "turn_start": {
      if (e.turn < 2) break;
      const got = (e.messages || []).map((id) => S.msgs[id]).filter(Boolean);
      note("msg in", `⏰ <b>woken</b> · turn ${e.turn}` + got.map((m) =>
        `<div class="mail-in"><b style="color:${S.agents[m.from]?.color}">[${m.id}] ${esc(m.from)}</b>${m.re ? ` · answering [${m.re}]` : ""}${m.expect ? " · expects a reply" : ""}<blockquote class="mail">${esc(m.text)}</blockquote></div>`).join(""));
      break;
    }
    case "completion": if (e.how !== "reply") note("permission", `· your [${e.request}] to ${esc(e.by)}: <b>${esc(e.how)}</b> - ${esc(e.why)}`); break;
    case "message_rejected": note("error", `✉ rejected (to ${esc(e.to ?? "?")}): ${esc(e.reason)}`); break;
    case "steer": note("msg in steer", `↳ <b>[${e.msg}] from ${esc(e.sender || "user")}</b> · ${esc(e.mode)}<blockquote class="mail">${esc(e.text)}</blockquote>`); break;
    case "steer_rejected": note("error", `↳ steer rejected: ${esc(e.reason)}`); break;
    case "board_post": note("msg out", `# <b>[#${e.post}] #${esc(e.channel)}</b>${e.thread_id ? ` · re [#${e.thread_id}]` : ""}${(e.woke || []).length ? ` · wakes ${esc(e.woke.join(", "))}` : ""}<blockquote class="mail">${esc(e.text)}</blockquote>`); break;
    case "board_rejected": note("error", `# #${esc(e.channel)} rejected: ${esc(e.reason)}`); break;
    case "agent_spawned": note("msg out", `✚ <b>created ${esc(e.child)}</b> from template ${esc(e.template)} · ${k(e.budget)} tokens, taken from its own (${k(e.parent_budget)} left)<blockquote class="mail">${esc(e.task)}</blockquote>`); break;
    case "spawn_refused": note("error", `✚ spawn refused (${esc(e.name || "?")}): ${esc(e.reason)}`); break;
    case "budget_warning": note("permission", `⚠ used 80% of its budget (${k(e.tokens)} of ${k(e.budget)} tokens)`); break;
    case "budget_exhausted": note("error", `■ out of budget: ${k(e.tokens)} of ${k(e.budget)} tokens - stopped`); break;
    case "turn_end": note("sleep", `… ended turn ${e.turn} · asleep until a message arrives`); break;
    case "agent_done": note("done", `✓ finished (${esc(e.stop)}) · ${e.turns || 1} turns · ${k(e.tokens || 0)} tokens`); break;
    case "agent_error": note("error", `✗ error: ${esc(e.error)}`); break;
  }
  if (replay) return;
  drawAgentBar();
  if (S.agents[e.agent]?.state !== "running" || Date.now() / 1000 - e.ts > 10) return;  // history, not live: stay put
  if (atBottom) stage.scrollTop = stage.scrollHeight;
  else $("follow").hidden = false;
}

document.addEventListener("scroll", () => {
  const stage = scroller(), btn = $("follow");
  if (btn && stage.scrollTop + stage.clientHeight >= stage.scrollHeight - 80) btn.hidden = true;
}, true);

// ------------------------------------------------------------------ message board

function showBoard(channel) {
  const channels = S.swarm?.swarm?.channels || [];
  const active = (channel && channels.includes(channel)) ? channel : (channels[0] || null);
  S.view = { kind: "board", channel: active, replyTo: null };
  $("stage").innerHTML = `<div class="page board-page">
    <div class="board-head"><h1>Message board</h1><div class="board-tabs" id="board-tabs"></div></div>
    <div class="board-posts" id="board-posts"></div>
    <form class="steer-bar board-form" id="board-form" hidden>
      <span class="board-reply-tag" id="board-reply-tag" hidden></span>
      <input class="steer-input" id="board-input" type="text" placeholder="Post to channel… (use @agent to wake)" autocomplete="off">
      <button class="steer-send" type="submit">Post</button>
      <div class="steer-err" id="board-err" hidden></div>
    </form>
  </div>`;
  $("board-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const input = $("board-input"), err = $("board-err"), text = input.value.trim();
    if (!text || !S.view?.channel) return;
    err.hidden = true; input.disabled = true;
    try {
      const res = await fetch(`/api/runs/${enc(S.runId)}/board`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ channel: S.view.channel, text, thread_id: S.view.replyTo }),
      });
      const body = await res.json();
      if (!res.ok) throw new Error(body.error || "failed to post");
      input.value = ""; S.view.replyTo = null; drawBoard();
    } catch (e) {
      err.textContent = e.message; err.hidden = false;
    } finally {
      input.disabled = false; input.focus();
    }
  };
  drawBoard(); drawRail(); drawVitals();
}

function drawBoard() {
  if (S.view?.kind !== "board" || !$("board-tabs")) return;
  const channels = S.swarm?.swarm?.channels || [];
  if (!channels.length) {
    $("board-tabs").innerHTML = "";
    $("board-posts").innerHTML = `<p class="ra-now">This run has no message-board channels.</p>`;
    $("board-form").hidden = true;
    return;
  }
  if (!channels.includes(S.view.channel)) S.view.channel = channels[0];
  const ch = S.view.channel;
  $("board-tabs").innerHTML = channels.map((c) => {
    const count = S.posts.filter((p) => p.channel === c).length;
    return `<button type="button" class="board-tab ${c === ch ? "on" : ""}" data-ch="${esc(c)}">#${esc(c)}<span>${count}</span></button>`;
  }).join("");
  $("board-tabs").querySelectorAll(".board-tab").forEach((btn) => {
    btn.onclick = () => { S.view.channel = btn.dataset.ch; S.view.replyTo = null; drawBoard(); };
  });

  const posts = S.posts.filter((p) => p.channel === ch);
  const roots = posts.filter((p) => !p.thread_id);
  const byThread = {};
  for (const p of posts) if (p.thread_id) (byThread[p.thread_id] ||= []).push(p);

  const renderPost = (p, isReply) => {
    const col = S.agents[p.author]?.color || "var(--signal)";
    const when = S.start ? `+${clock(Math.max(0, p.ts - S.start))}` : "";
    const woke = (p.woke || []).length ? `<span class="bp-woke">woke ${esc(p.woke.join(", "))}</span>` : "";
    const replyBtn = !isReply && !S.final ? `<button type="button" class="bp-reply" data-re="${p.id}">reply</button>` : "";
    return `<div class="bp ${isReply ? "bp-child" : ""}">
      <div class="bp-head"><span class="bp-id">#${p.id}</span><b style="color:${col}">${esc(p.author)}</b>
        <span class="bp-ts">${when}</span>${woke}${replyBtn}</div>
      <div class="bp-text md">${markdown(p.text)}</div>
    </div>`;
  };

  $("board-posts").innerHTML = roots.length ? roots.map((r) =>
    `<div class="bp-thread">${renderPost(r, false)}${(byThread[r.id] || []).map((c) => renderPost(c, true)).join("")}</div>`
  ).join("") : `<p class="ra-now">No posts in #${esc(ch)} yet.</p>`;

  $("board-posts").querySelectorAll(".bp-reply").forEach((btn) => {
    btn.onclick = () => { S.view.replyTo = Number(btn.dataset.re); drawBoard(); $("board-input").focus(); };
  });

  $("board-form").hidden = Boolean(S.final);
  $("board-input").placeholder = S.view.replyTo ? `Reply in thread #${S.view.replyTo}…` : `Post to #${ch}… (use @agent to wake)`;
  const tag = $("board-reply-tag");
  if (S.view.replyTo) {
    tag.hidden = false;
    tag.innerHTML = `re #${S.view.replyTo} <button type="button" id="board-cancel-re">×</button>`;
    $("board-cancel-re").onclick = () => { S.view.replyTo = null; drawBoard(); };
  } else {
    tag.hidden = true;
  }
}

// ------------------------------------------------------------------ worktrees

async function showWorktrees(selected) {
  S.view = { kind: "worktrees", agent: selected || null };
  $("stage").innerHTML = `<div class="page">
    <div class="board-head"><h1>Worktrees</h1><div class="board-tabs" id="wt-tabs"></div></div>
    <div id="wt-body"><p class="ra-now">loading…</p></div>
  </div>`;
  drawRail(); drawVitals();
  await drawWorktrees();
}

async function drawWorktrees() {
  if (S.view?.kind !== "worktrees" || !$("wt-tabs")) return;
  const info = await (await fetch(`/api/runs/${enc(S.runId)}/worktrees`)).json();
  if (S.view?.kind !== "worktrees") return;
  const ids = Object.keys(info.worktrees || {});
  if (!ids.length) {
    $("wt-tabs").innerHTML = "";
    $("wt-body").innerHTML = `<p class="ra-now">No worktrees in this run.</p>`;
    return;
  }
  const active = (S.view.agent && ids.includes(S.view.agent)) ? S.view.agent : ids[0];
  S.view.agent = active;
  $("wt-tabs").innerHTML = ids.map((id) => {
    const w = info.worktrees[id];
    const n = (w.added?.length || 0) + (w.modified?.length || 0) + (w.deleted?.length || 0);
    return `<button type="button" class="board-tab ${id === active ? "on" : ""}" data-wt="${esc(id)}">${esc(id)}<span>${n}</span></button>`;
  }).join("");
  $("wt-tabs").querySelectorAll(".board-tab").forEach((btn) => {
    btn.onclick = () => { S.view.agent = btn.dataset.wt; drawWorktrees(); };
  });
  const w = info.worktrees[active];
  const filesHtml = [
    ...(w.added || []).map((f) => `<div class="wt-f add">+ ${esc(f)}</div>`),
    ...(w.modified || []).map((f) => `<div class="wt-f mod">~ ${esc(f)}</div>`),
    ...(w.deleted || []).map((f) => `<div class="wt-f del">- ${esc(f)}</div>`),
  ].join("") || `<p class="ra-now">No changes yet in ${esc(active)}'s worktree.</p>`;
  let diffText = "";
  if (w.exists) {
    try { diffText = await (await fetch(`/api/runs/${enc(S.runId)}/diff?agent=${enc(active)}`)).text(); } catch {}
  }
  if (S.view?.kind !== "worktrees" || S.view.agent !== active) return;
  const diffHtml = diffText ? diffText.split("\n").map((ln) => {
    const cls = ln.startsWith("+") && !ln.startsWith("+++") ? "add" : ln.startsWith("-") && !ln.startsWith("---") ? "del" : ln.startsWith("@@") ? "hunk" : "";
    return `<span class="${cls}">${esc(ln)}</span>`;
  }).join("\n") : "";
  $("wt-body").innerHTML = `
    <div class="wt-meta"><span><code>${esc(w.path)}</code></span><span>apply: <code>neural-swarm apply ${esc(S.runId)} ${esc(active)}</code></span></div>
    <div class="wt-files">${filesHtml}</div>
    ${diffHtml ? `<pre class="wt-diff">${diffHtml}</pre>` : ""}`;
}

// ------------------------------------------------------------------ one file

function showFile(path) {
  S.view = { kind: "file", path, mtime: null };
  $("stage").innerHTML = `<div class="page"><div class="file-head" id="file-head"></div><div class="file-body" id="file-body"><p class="ra-now">loading…</p></div></div>`;
  $("stage").scrollTop = 0;
  drawRail(); drawVitals(); refreshFiles();
}

async function loadFile() {
  const v = S.view, f = S.files.find((x) => x.path === v.path);
  if (!f) { $("file-head").innerHTML = `<h1>${esc(v.path)}</h1><span class="chip">not there (yet)</span>`; return; }
  if (f.mtime === v.mtime) return;  // unchanged since we showed it
  v.mtime = f.mtime;
  const owner = ownerOf(f.path), a = owner && S.agents[owner];
  $("file-head").innerHTML = `<h1>${esc(f.path.replace(/^agents\/[^/]+\//, ""))}</h1>
    ${a ? `<a class="chip" href="#/run/${enc(S.runId)}/agent/${enc(owner)}"><span class="swatch" style="background:${a.color}"></span>written by ${esc(owner)}</a>` : `<span class="chip">${esc(f.path)}</span>`}
    <span class="chip">${(f.size / 1024).toFixed(1)} KB</span><span class="chip">changed ${ago(f.mtime)}</span>`;
  const text = await (await fetch(`/api/runs/${enc(S.runId)}/file?path=${enc(f.path)}`)).text();
  if (S.view !== v) return;
  $("file-body").innerHTML = f.path.endsWith(".md") ? `<div class="md reading">${markdown(text)}</div>`
    : `<pre>${esc(f.path.endsWith(".json") ? pretty(text) : text)}</pre>`;
}
function pretty(t) { try { return JSON.stringify(JSON.parse(t), null, 2); } catch { return t; } }

// ------------------------------------------------------------------ markdown

// Just enough to read a story, a plan or an agent's reply, line by line:
// headings, rules, "- " lists, "|" tables, and paragraphs.
function markdown(src) {
  const inline = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
                              .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>");
  let html = "", para = [], list = [], table = [];
  const flush = () => {
    if (para.length) html += `<p>${para.map(inline).join("<br>")}</p>`;
    if (list.length) html += `<ul>${list.map((l) => `<li>${inline(l)}</li>`).join("")}</ul>`;
    if (table.length) {
      const rows = table.filter((r) => !/^\s*\|?\s*:?-{2,}/.test(r)).map((r) => r.replace(/^\s*\||\|\s*$/g, "").split("|"));
      html += `<table>${rows.map((cells, i) => `<tr>${cells.map((c) => `<${i ? "td" : "th"}>${inline(c.trim())}</${i ? "td" : "th"}>`).join("")}</tr>`).join("")}</table>`;
    }
    para = []; list = []; table = [];
  };
  for (const line of src.split("\n")) {
    const h = line.match(/^(#{1,4})\s+(.*)$/), q = line.match(/^\s*>\s?(.*)$/), li = line.match(/^\s*[-*]\s+(.*)$/), tr = /^\s*\|.*\|\s*$/.test(line);
    if (!line.trim()) flush();
    else if (h) { flush(); const n = Math.min(h[1].length, 3); html += `<h${n}>${inline(h[2])}</h${n}>`; }
    else if (q) { flush(); html += `<blockquote>${inline(q[1])}</blockquote>`; }
    else if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) { flush(); html += "<hr>"; }
    else if (tr) { if (para.length || list.length) { const keep = table; table = []; flush(); table = keep; } table.push(line); }
    else if (li) { if (para.length || table.length) { const keep = list; list = []; flush(); list = keep; } list.push(li[1]); }
    else { if (list.length || table.length) { const keep = para; para = []; flush(); para = keep; } para.push(line); }
  }
  flush();
  return html;
}

route();
