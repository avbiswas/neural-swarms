"""Check a swarm file before launching it.

  neural-swarm validate swarm.yaml [--max-agents 8] [--max-tokens 2000000]

Prints OK, or one problem per line, so whoever wrote the file - you or the
neural-swarm-god agent - can fix it and run this again.
"""

import argparse
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

from pydantic import ValidationError

from . import providers
from .config import PROJECT, Caps, SwarmConfig, grants, load, rights, starters, total_budget
from .home import COMMANDS
from .sandbox import SANDBOXED, adapter, backend as sandbox_backend, check_platform, missing as sandbox_missing, mode as sandbox_mode, warning


def validate(config: SwarmConfig, caps: Caps, base: Path | None = Path(".")) -> list[str]:
    """What the schema alone can't see. An empty list means OK."""
    problems = []

    for agent_id, n in Counter(a.id for a in [*config.agents, *config.templates]).items():
        if n > 1:
            problems.append(f"id '{agent_id}' is used {n} times (agents and templates share names)")
    if PROJECT in config.swarm.shared:
        problems.append(f"swarm.shared: '{PROJECT}' is the user's own folder (launch with --project), not a shared folder")
    for name, n in Counter(config.swarm.shared).items():
        if n > 1:
            problems.append(f"shared folder '{name}' is listed {n} times")
    for name, n in Counter(config.swarm.channels).items():
        if n > 1:
            problems.append(f"channel '{name}' is listed {n} times in swarm.channels")

    if len(config.agents) > caps.max_agents:
        problems.append(f"{len(config.agents)} agents, but the cap is {caps.max_agents}")

    total = total_budget(config)
    if total > caps.max_total_tokens:
        what = "swarm.budget_tokens is" if config.swarm.budget_tokens else "budgets add up to"
        problems.append(f"{what} {total:,} tokens, but the cap is {caps.max_total_tokens:,}")
    for agent in [*config.agents, *config.templates]:
        if config.swarm.budget_tokens and agent.budget_tokens > config.swarm.budget_tokens:
            problems.append(f"{agent.id}: budget_tokens {agent.budget_tokens:,} is more than the whole swarm's "
                            f"({config.swarm.budget_tokens:,})")

    if config.environment:
        first = config.environment.command[0]
        if not shutil.which(first):
            problems.append(f"environment {config.environment.name}: command '{first}' is not installed")
        for part in [p for p in config.environment.command[1:] if p.endswith(".py")]:
            where = Path(part) if Path(part).is_absolute() or base is None else base / part
            if not where.is_file():
                problems.append(f"environment {config.environment.name}: no file {where}")
    problems += check_renderer(config, base)
    for agent in [*config.agents, *config.templates]:
        cmd_name = Path(agent.command[0]).name
        if cmd_name.lower().endswith((".exe", ".cmd", ".bat", ".ps1")):
            cmd_name = cmd_name.rsplit(".", 1)[0]
        if cmd_name not in COMMANDS:
            problems.append(f"{agent.id}: command '{agent.command[0]}' isn't allowed (allowed: {', '.join(COMMANDS)})")
        elif not shutil.which(agent.command[0]):
            problems.append(f"{agent.id}: command '{agent.command[0]}' is not installed")
        elif adapter(agent.command) in SANDBOXED and check_platform():
            problems.append(f"{agent.id}: {check_platform()}")
        elif adapter(agent.command) == "hermes" and not sandbox_backend() and sandbox_mode() != "off":
            problems.append(f"{agent.id}: hermes CLI runs with --yolo and needs an OS sandbox ({sandbox_missing()}); "
                            "use [hermes-acp] on platforms without one, or set NEURAL_SWARMS_SANDBOX=off")
        if agent.effort and adapter(agent.command) not in (*SANDBOXED, "neuralcode"):
            problems.append(f"{agent.id}: effort is only for neural-code, Claude Code and Codex agents")
        if agent.temperature is not None and adapter(agent.command) != "neuralcode":
            problems.append(f"{agent.id}: temperature is only for neural-code agents (Claude Code and Codex don't let you set it)")
        if agent.prompt_file and base is None:
            problems.append(f"{agent.id}: prompt_file needs a swarm file on disk; put the prompt inline")
        elif agent.prompt_file and not (base / agent.prompt_file).is_file():
            problems.append(f"{agent.id}: prompt_file {agent.prompt_file} does not exist")

    problems += check_models(config)
    problems += check_links(config)
    return problems


def check_renderer(config: SwarmConfig, base: Path | None) -> list[str]:
    """The Feed's page for this swarm: it's there, it listens to the run, and it needs nothing from
    the internet (the dashboard blocks that, so it would show up broken)."""
    page = config.renderer
    if config.renderer_file:
        if base is None:
            return ["renderer_file needs a swarm file on disk; put the page inline in renderer"]
        if not (base / config.renderer_file).is_file():
            return [f"renderer_file {config.renderer_file} does not exist"]
        page = (base / config.renderer_file).read_text()
    if page is None:
        return []
    problems = []
    if "swarm.on(" not in page:
        problems.append("renderer: it never calls swarm.on({...}), so it would stay empty")
    if re.search(r"""(<script[^>]*\ssrc|<link[^>]*\shref|<img[^>]*\ssrc)\s*=\s*["']?(https?:)?//|@import|\bfetch\(""", page):
        problems.append("renderer: it loads something from the network, which is blocked; put everything in the page")
    return problems


def check_models(config: SwarmConfig) -> list[str]:
    """Every neural-code agent's model exists on OpenRouter. A short name that matches exactly one
    id ("deepseek-v4.1-flash") becomes that id ("deepseek/deepseek-v4.1-flash") - in config, so
    launch uses it. Skipped when the list can't be had (no network). Claude Code and Codex use
    their own model ids: not looked up here, the adapter says at startup if it has no such model."""
    import json
    import urllib.request

    if not any(adapter(a.command) == "neuralcode" for a in [*config.agents, *config.templates]):
        return []
    try:
        with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=5) as answer:
            known = {m["id"] for m in json.load(answer)["data"]}
    except Exception:  # noqa: BLE001 - offline or sandboxed: can't check, so don't
        return []
    problems = []
    for agent in [*config.agents, *config.templates]:
        if adapter(agent.command) != "neuralcode" or agent.model in known:  # neural-code uses OpenRouter ids
            continue
        same = sorted(k for k in known if k.split("/", 1)[-1] == agent.model)
        if len(same) == 1:
            RESOLVED[agent.model] = agent.model = same[0]
            continue
        near = same or sorted(k for k in known if agent.model.lower() in k.lower())[:5]
        problems.append(f"{agent.id}: no model called '{agent.model}'"
                        + (f" - did you mean {' or '.join(near)}?" if near else ""))
    return problems

RESOLVED = {}  # short model name -> the full id it was taken to mean

def check_links(config: SwarmConfig) -> list[str]:
    """start and policies: every name exists, and every agent can be reached."""
    problems = []
    ids = {a.id for a in config.agents}
    for name in config.swarm.start or []:
        if name not in ids:
            problems.append(f"swarm.start: no agent called '{name}'")
    for name, n in Counter(config.swarm.start or []).items():
        if n > 1:
            problems.append(f"swarm.start: '{name}' is listed {n} times")

    if config.policies is None:
        for agent in [*config.agents, *config.templates]:
            if agent.policies is not None:
                problems.append(f"{agent.id}: has policies, but there is no top-level 'policies:' section")
        if config.templates:
            problems.append("templates need policies: only an agent with a spawn grant can create one")
        if config.swarm.worktrees:
            problems.append("swarm.worktrees needs policies granting `write: [project]` or `worktree: true`")
    else:
        # Once policies exist, nobody gets permissions by default: each agent says what it has.
        for agent in [*config.agents, *config.templates]:
            if agent.policies is None:
                problems.append(f"{agent.id}: no 'policies:' (use [] for: own folder only, replies only)")
            for name in agent.policies or []:
                if name not in config.policies:
                    problems.append(f"{agent.id}: no policy called '{name}'")
                elif set(config.policies[name].send) == {agent.id}:
                    problems.append(f"{agent.id}: policy '{name}' lets it message only itself")
        for name, policy in config.policies.items():
            for target in policy.send:
                if target in {t.id for t in config.templates}:
                    problems.append(f"policy '{name}': send names template '{target}' - an agent may always "
                                    "message the agents it creates, so leave it out")
                elif target != "*" and target not in ids:
                    problems.append(f"policy '{name}': send names no agent called '{target}'")
            for template in policy.spawn.templates if policy.spawn else []:
                if template not in {t.id for t in config.templates}:
                    problems.append(f"policy '{name}': spawn names no template called '{template}'")
            for folder in policy.write:
                if folder not in config.swarm.shared and folder != PROJECT:
                    problems.append(f"policy '{name}': write names '{folder}', which is not in swarm.shared")
            for ch in policy.channels:
                if ch != "*" and ch not in config.swarm.channels:
                    problems.append(f"policy '{name}': channels names '{ch}', which is not in swarm.channels")
            for ch in policy.subscribe:
                if ch != "*" and ch not in config.swarm.channels:
                    problems.append(f"policy '{name}': subscribe names '{ch}', which is not in swarm.channels")

    problems += check_spawning(config)

    # Who can be woken: start from t=0 and follow who may message whom (or wake via a shared channel).
    # Replies don't count - a reply only goes back to someone who is already running.
    can = grants(config)
    by_channel = {}
    for aid, grant in can.items():
        for ch in grant.get("channels", []):
            by_channel.setdefault(ch, []).append(aid)
    reached, todo = set(), [i for i in starters(config) if i in ids]
    while todo:
        agent = todo.pop()
        if agent not in reached:
            reached.add(agent)
            todo += can[agent]["send"]
            for ch in can[agent].get("channels", []):
                todo += by_channel.get(ch, [])
    for agent in config.agents:
        if agent.id not in reached:
            problems.append(f"{agent.id}: never runs - it isn't in swarm.start and no running agent may message it")
    return problems

def check_spawning(config: SwarmConfig) -> list[str]:
    """A created agent never gets more than its creator: rights and budget. (Depth needs no
    check here: the harness gives each generation one less than its creator had.)"""
    if config.policies is None:
        return []
    problems = []
    templates = {t.id: t for t in config.templates}
    used = set()
    for parent in [*config.agents, *config.templates]:
        mine = rights(config, parent.policies)
        if not mine["spawn"]:
            continue
        for name in mine["spawn"]["templates"]:
            child = templates.get(name)
            if not child:
                continue  # reported with the policy
            used.add(name)
            theirs = rights(config, child.policies)
            where = f"{parent.id} may create '{name}', but"
            if "*" in theirs["send"] and "*" not in mine["send"]:
                problems.append(f"{where} '{name}' may message everyone and {parent.id} may not")
            elif "*" not in mine["send"]:
                extra = theirs["send"] - mine["send"] - {"*", parent.id}
                if extra:
                    problems.append(f"{where} '{name}' may message {', '.join(sorted(extra))} and {parent.id} may not")
            if theirs["write"] - mine["write"]:
                problems.append(f"{where} '{name}' may write {', '.join(sorted(theirs['write'] - mine['write']))} "
                                f"and {parent.id} may not")
            if "*" in theirs["channels"] and "*" not in mine["channels"]:
                problems.append(f"{where} '{name}' has access to all channels and {parent.id} doesn't")
            elif "*" not in mine["channels"] and (theirs["channels"] - mine["channels"]):
                extra = theirs["channels"] - mine["channels"]
                problems.append(f"{where} '{name}' may use channel(s) {', '.join(sorted(extra))} and {parent.id} may not")
            if theirs["network"] and not mine["network"]:
                problems.append(f"{where} '{name}' has network access and {parent.id} doesn't")
            if theirs["spawn"]:
                if theirs["spawn"]["templates"] - mine["spawn"]["templates"]:
                    problems.append(f"{where} '{name}' may create agents {parent.id} can't")
            if child.budget_tokens >= parent.budget_tokens:
                problems.append(f"{where} its budget ({child.budget_tokens:,}) comes out of {parent.id}'s "
                                f"({parent.budget_tokens:,}), which isn't enough")
    for name in templates:
        if name not in used:
            problems.append(f"template '{name}': no agent may create it (no policy's spawn lists it)")
    return problems


def main(args=None):
    parser = argparse.ArgumentParser(prog="neural-swarm validate")
    parser.add_argument("file", help="a swarm file, or - to read it from stdin")
    parser.add_argument("--max-agents", type=int, default=Caps().max_agents)
    parser.add_argument("--max-tokens", type=int, default=Caps().max_total_tokens)
    args = parser.parse_args(args)
    text = sys.stdin.read() if args.file == "-" else None

    try:
        config = load(args.file, text)
    except ValidationError as broken:
        # Same one-line-per-problem shape as ours, e.g. "agents.1.budget_tokens: ..."
        problems = [
            f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in broken.errors()
        ]
    else:
        caps = Caps(max_agents=args.max_agents, max_total_tokens=args.max_tokens)
        problems = validate(config, caps, base=None if text is not None else Path(args.file).parent)
        try:
            problems += providers.problems(config)
        except ValueError as broken:
            problems.append(str(broken))

    if problems:
        print("\n".join(problems))
        sys.exit(1)
    own = sum(a.budget_tokens for a in config.agents)
    pool = f" (their own budgets add up to {own:,})" if own != total_budget(config) else ""
    for short, full in RESOLVED.items():
        print(f"model {short} = {full}")
    print(f"OK: {len(config.agents)} agents, {total_budget(config):,} tokens in total{pool}")
    if any(adapter(a.command) in SANDBOXED for a in [*config.agents, *config.templates]) and warning():
        print(f"note: {warning()}")


if __name__ == "__main__":
    main()

