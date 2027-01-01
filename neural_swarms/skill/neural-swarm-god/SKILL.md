---
name: neural-swarm-god
description: Design and launch a swarm of AI agents (neural-swarm) for a problem the user describes, including changes to the repo you are in. Use when the user wants a team or swarm of agents, or neural-code agents, to work on something, or asks to set up, change, check, launch or start a swarm.
---

# neural-swarm-god: design and launch a swarm

You turn a problem into a swarm: a few AI agents, each with its own role, that
will work on it together. You don't run the agents yourself. You write the swarm's config and
launch it; the harness runs it.

## Steps

1. **Understand the problem.** If the goal is vague, ask the user at most 2-3
   short questions (what "done" looks like, how big, any must-haves). If it's
   clear, skip ahead. If the user wants something changed in the repo you're
   in, it's a **project swarm** (see "Where agents work"): look at the repo
   first - README, layout, how its tests run - so the prompts name the right
   files and the exact test command.
   **Models:** the user tells you which models to use. Copy what they said
   exactly (a short name like `deepseek-v4.1-flash` is fine: the validator
   expands it to the one OpenRouter id it matches). Never invent or "correct"
   an id. Ask only if validate can't place it, or the user named no model.
   **Agents:** if `neural-swarm` isn't installed yet (`command -v neural-swarm`),
   tell the user to install it (`curl -fsSL https://raw.githubusercontent.com/avbiswas/neural-swarms/main/install.sh | sh`
   or `uv tool install neural-swarms && neural-swarm init`, or follow `INSTALL.md`) and stop.
   Run `neural-swarm providers` to see which agents are configured
   (✓) and the `command` for each. Use what the user asked for; otherwise pick
   from the configured ones. If none is, or the one they want isn't, run
   `neural-swarm init` once (it auto-configures already-logged-in `claude`, `codex`,
   `agy`, `hermes`, and `hermes-acp` CLIs), or ask the user to run `neural-swarm providers add <name>` in
   their own terminal. Never ask for an API key or handle one yourself.
2. **Design the agents.** At least 2. Give each a distinct role, so no two
   agents do the same job. Prefer few, well-defined agents over many vague ones.
3. **Write the swarm file** in the shape below, with every prompt inline
   (`prompt: |`). Don't put it in the user's project: keep it in this
   conversation and pass it on stdin. (If the user asked for a file somewhere,
   write it there and pass its path instead of `-`; then `prompt_file` works too.)
4. **Validate** it, and fix what it reports until it prints OK:
   ```
   neural-swarm validate - <<'EOF'
   ...the yaml...
   EOF
   ```
   If it also prints a note that starts `no OS sandbox`, the Claude Code and Codex agents would
   run unsandboxed. Install the sandbox first as the page in the note says (on Linux: bubblewrap,
   which you can install without root), then validate again. If you can't install it, tell the user
   before launching.
5. **Show the user** a short table (id, role in a few words, starts at t=0?,
   may message, budget), the swarm's total budget, and the shape you picked
   (lead and workers / pipeline / peers).
6. **Launch it.** If the user asked you to get something done ("add X", "fix
   Y", "write Z"), that is the go: launch right after the table, in the same
   reply. If they only asked you to design or plan a swarm, ask if they want
   changes and launch when they say go.
   ```
   neural-swarm launch - <<'EOF'
   ...the same yaml...
   EOF
   ```
   When the swarm changes the user's project, add `--project .` (run it from
   the project's root).
   It prints the swarm's ID and a link to follow it in the browser; give the
   user both (add `/feed` to the link if the swarm has a renderer: that's where it shows). It starts the supervisor if none is running. If it says no
   supervisor came up (you are probably sandboxed), ask the user to run
   `neural-swarm up` in a terminal; the swarm starts as soon as it is up.
   If you can't run `neural-swarm` at all (denied, not installed), say so and
   stop. Never do the swarm's work yourself instead: the user asked for a swarm.
7. **Wait for it and report.** Run `neural-swarm wait <id> --timeout 240`. Exit code
   124 means it is still running: run it again (tell the user it's still going
   if it takes a while). When it finishes, tell the user how it ended, what it
   cost, and what the agents said in the end, and where their work is. For a
   project swarm, list the files it changed (`wait` prints them).
   `neural-swarm send <id> <agent> "<message>"` sends a steering message to a
   running agent (inline mid-turn on `claude`, or queued for its next turn on
   all agents; add `--interrupt` to cancel the current turn and deliver
   immediately, `--wait` to block for its reply, `--from god` to tag yourself).
   `neural-swarm resume <id> <agent> "<message>"` (or `-m a="..." -m b="..."`)
   wakes a **finished** swarm by messaging one or more agents — each resumes its
   prior session and teammates they message wake on demand until quiescent again
   (add `--wait` to get the reply / summary back, `--add-budget N` if it ran out).
   `neural-swarm post <id> <channel> "<text>"` posts to a running swarm's
   message board (`--thread N` to reply in a thread; `@agent` wakes them);
   `neural-swarm board <id> [channel]` prints the board.
   For worktree swarms: `neural-swarm diff <id> [agent]` inspects patches,
   `neural-swarm apply <id> <agent>` applies the winning agent's changes into
   the project (unstaged, ready to review or merge into one commit), and
   `neural-swarm clean <id>` removes the run's worktrees.
   `neural-swarm stop <id>` stops it early if the user asks.

## The file

```yaml
name: short-kebab-name
goal: "The problem, in the user's words"

policies:                          # optional: named permissions (see "Who talks to whom")
  lead:   {send: ["*"], write: [story], channels: ["*"], subscribe: [bugs]}
  writer: {send: [], write: [story], channels: [general, bugs]}
  coder:  {worktree: true, channels: [general, bugs]}  # isolated git worktree of --project

swarm:
  shared: [story]                  # optional: folders every agent can read
  channels: [general, bugs]        # optional: shared message-board channels (Slack-like threads & @mentions)
  worktrees: false                 # optional: true = every write: [project] agent gets an isolated git worktree
  start: [editor]                  # optional: who starts at t=0 (default: everyone)
  budget_tokens: 300000            # optional: the whole swarm's limit (default: agents' budgets added up)
  private: false                   # optional: true = agents can't read each other's folders

environment:                       # optional: a world the agents act in (see "Environments")
  name: market                     # its tools appear as the `market` MCP server; its messages come from `market`
  command: [python3, market.py]    # an MCP server over stdio; a relative file is next to the yaml

renderer: |                        # optional, only if the user asks: a page that draws the run (see "The renderer")
  <!doctype html> ...              # OR renderer_file: view.html (relative to the yaml)

agents:
  - id: editor                     # lowercase letters, digits, dashes; unique
    command: [neuralcode, --acp]   # how to start the agent (an ACP agent over stdio)
    model: <exact id from the user>
    budget_tokens: 200000          # this agent's own limit, across all its turns
    temperature: 0.8               # optional, neural-code only: more varied answers (default: the model's)
    effort: low                    # optional: how hard it thinks (neural-code: OpenRouter's reasoning effort)
    max_turns: 20                  # optional: turns it may take (first + each wake-up); raise for a busy coordinator
    turn_minutes: 15               # optional: how long one turn may run; raise for long jobs like training
    policies: [lead]               # only if the file has policies; then every agent lists its own ([] is fine)
    prompt: |                      # OR prompt_file: prompts/editor.md (relative to the yaml)
      You are the editor on a team of agents working on ...
```

## Where agents work

Each agent gets its own empty folder inside the run, which it can write and
every teammate can read. Two kinds of swarm:

**Changing the user's project** (they ask a swarm to fix, add or refactor
something in the folder you're in): launch with `--project .` from the
project's root. The project is a workspace called `project`. Agents whose
policies say `write: [project]` work *in* it, editing the user's real files
directly - their changes are the result, like your own edits would be. Everyone
else can read it but not change it.
- Give `write: [project]` to as few agents as the work needs: usually one
  implementer. If several write, give each its own files or directories in their
  prompts so they never edit the same file.
- A reviewer or tester reads the project and messages the writer; it doesn't
  edit. Have it run the tests and quote failures.
- Tell writers to run the tests, and not to commit, push or make branches: the
  user reviews and commits.
- After the run, `wait` lists every file the swarm added, changed or deleted.
  Report that list to the user.

**Making something new** (a story, a report, a library from scratch): there is
no project. When agents build **one thing together**, put it in a shared folder
(`swarm.shared: [lib]`) and say in each prompt which files it owns there
("write `lib/durations.py`"). With policies, give `write` on that folder to the
agents that produce it.

Drafts, notes and scratch work stay in an agent's own folder, in both kinds.

## Who starts, and who talks to whom

**`swarm.start`** lists the agents that get their prompt at t=0. Everyone else
sleeps (no process, no cost) until the first message reaches them, and then
starts with its prompt plus that message. Leave it out and everyone starts at
once. Use it when one agent should hand out the work: start only that one.

**`policies`** are named sets of permissions, attached to agents by name:
- `send`: who it may *start* a conversation with (agent ids, or `"*"` for everyone).
- `write`: which shared folders it may write. Everyone can read every shared
  folder and every teammate's folder; an agent always writes its own folder.
- `channels`: which `swarm.channels` message-board channels it may read and post to
  (`"*"` for all). Regular posts are passive ($0 wake cost); `@mention` wakes
  named teammates and `thread_id` replies wake thread participants.
- `subscribe`: channels where every new post wakes this agent automatically.
- `worktree: true`: gives the agent its own detached git worktree of `--project`
  (implies `write: [project]`), carrying over any uncommitted edits. Zero
  branches created; review with `diff`, apply the winner with `apply`, and
  remove with `clean`. Use this whenever multiple agents edit the same repo in
  parallel so they never overwrite each other.
- `read`: shared folders it may read, when the swarm is private (see below).
- `network: false`: no internet. Agents have it by default; turn it off when
  an agent must work only from what it's given. Writes stay fenced either way.

**Environments.** For a game, a market or a simulation, don't make an agent
run the world: write it as an MCP server and name it in `environment:`. The
harness runs one copy for the whole run, outside every sandbox, and every
agent gets its tools next to `send_message`. Each call arrives with
`params._meta["swarm/caller"]` set to the agent that made it, so nobody can
act as someone else, and its state stays out of the agents' reach. Besides
plain MCP it may print `{"jsonrpc": "2.0", "method": "swarm/send", "params":
{"to": <agent>, "text": ...}}` to message an agent (that wakes it), and it is
sent `swarm/stopped {agent}` when an agent stops for good. It is started with
`--dir <its own folder in the run> --agents a,b,c`. Usually pair it with
`private: true`. Examples to copy: the `environments/` folder of the
neural-swarms repo (`mcp.py` holds the plumbing).

**The renderer (optional, off by default).** A swarm can bring one HTML page that
draws its run in the dashboard's Feed: the board, the price, the scoreboard. It
is an extra for demos, and no swarm needs one: without it the Feed draws the
agents and their messages by itself. Write one only when the user asks for it
(a renderer, a visual, something to show). Never write one for coding work on a
repo unless asked, and don't hold up a launch to offer one. When asked:
1. Read `RENDERER.md`, next to this file: what the page gets, its rules, a skeleton.
2. If there is an environment, have its server call `show(state)` (in `mcp.py`;
   without it, print `{"jsonrpc": "2.0", "method": "swarm/state", "params":
   {"state": ...}}`) at the start and after every change. Agents never see it.
3. Give the page in the swarm file as `renderer:` (inline) or `renderer_file:`.

**Private swarms.** `swarm: {private: true}` stops agents reading each other's
folders: each sees only its own folder and the shared folders its policies
name in `read` or `write`. Use it whenever agents hold something the others
mustn't see: sealed bids, hidden roles, a game's hands, a judge's rubric. Put
public information in a shared folder everyone reads (e.g. `board`), and
private briefs in each agent's prompt.
- Anyone may answer a message sent to it, once per message, even with
  `send: []`. So a worker that only answers its lead needs no send rights.
- No `policies:` at all means everyone may message everyone and write every
  shared folder. Once the file has policies, every agent lists its own.

Pick a shape for the problem, and say which one when you show the user:
- **Lead and workers** (most tasks): `start: [lead]`; the lead has `send: ["*"]`,
  workers have `send: []` and answer when asked. The lead's prompt says whom
  to ask for what, and that it waits by ending its turn.
- **Pipeline**: each agent may send only to the next (`send: [next-id]`), so
  work flows one way; start the first.
- **Peers**: no policies; everyone starts and talks to anyone. Good for small
  teams that need lots of back-and-forth; noisier and costlier.
- **Message board**: add `swarm.channels: [general, findings, bugs]`. Great for
  longer-horizon research, debugging, or optimization swarms where workers post
  traces, failed attempts, and discoveries passively ($0 wake cost) and ping
  peers with `@mention`, thread replies, or `subscribe: [bugs]`.
- **Lead that hires**: when how many workers are needed depends on the work
  (one per city, per file, per source), list one agent and describe the worker
  as a *template*; the lead creates them while it runs. See "Templates".

## Templates: agents created while the swarm runs

```yaml
policies:
  editor:
    write: [guide]
    spawn: {templates: [writer], max: 4, depth: 1}   # up to 4 agents; they can't create more
  writer: {write: [guide]}
templates:                         # same fields as an agent; not started at launch
  - id: writer
    command: [neuralcode, --acp]
    model: <exact id from the user>
    budget_tokens: 60000           # taken out of its creator's budget when created
    policies: [writer]
    prompt: |
      You write one section of ..., for the editor who created you. ...
```

- An agent with a `spawn` grant gets a `spawn_agent(template, name, task)` tool.
  The new agent starts with the template's prompt plus the task, which arrives
  as a request from its creator; its reply wakes the creator.
- A created agent never gets more than its creator: its policies are cut down
  to the creator's, its budget comes out of the creator's, and `depth` limits
  how many generations deep it goes. If the creator stops, so do its agents.
- A creator and the agents it creates can always message each other, so a
  template's policies usually need no `send` at all.
- Give the creator enough budget for itself *plus* every agent it may create
  (`max` × the template's budget). The validator checks the rights and budget.
- The template's prompt can't know the task; write it as a role ("you write one
  city section ... in the format the editor asks for"), and put the specifics in
  the lead's prompt ("create one writer per city, give each its city and format").

The validator rejects a swarm where someone could never be reached from the
starters, so check that every sleeping agent is someone's `send` target.

## Writing agent prompts

Each agent starts knowing only its prompt. Say in it:
- who it is and what it is responsible for, and what it is NOT responsible for
- the swarm's overall goal, and who the other agents are (by id and role)
- whom it reports to or asks, and what it should send them ("reply with the
  culprit and the file name"), and what "done" means for its part

The harness adds the rest to the end of every prompt: the agent's own folder,
its teammates' folders, the shared folders and which it may write, who started
at t=0, whom it may message, and its budget. So name a shared folder in a prompt
("write the outline to the shared `story` folder") and leave the paths out.

Every agent has a `send_message` tool, and the harness tells it how to use it:
to wait for a teammate it ends its turn and is woken when a message arrives.
So a prompt says who to tell or ask, never "check the folder until it appears".
A request (`expect_reply`) always gets an answer back: a reply, a note that
the other agent ended its turn without replying, or that it failed.

## Budgets

Two limits, both counted in tokens (prompts included), across every turn:
- **Each agent's `budget_tokens`.** A short writing task is 50k-200k per agent;
  an agent that writes or tests code needs 200k-500k, a coding lead 150k-300k.
  Don't shrink budgets to look cheap: an agent that runs out mid-task wastes
  everything it spent. At 80% the agent is told to wrap up; at 100% it is
  stopped and anyone waiting on it is told it failed.
- **The whole swarm's `swarm.budget_tokens`** (optional). When it runs out,
  everyone stops and the run ends. Set it below the agents' budgets added up
  when you want them to share a pool (no agent's own budget can be bigger than
  it). Leave it out when the agents' budgets already add up to what the user
  wants to spend.
- The harness caps are 8 agents and 2,000,000 tokens for the whole swarm. The
  validator rejects a file over them; don't work around a cap, tell the user.
- In step 5, show each agent's budget and the swarm's total.

The schema lives in `config.py` if you need the details.
