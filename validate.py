"""Check a swarm file before anything runs.

  uv run validate.py control/swarm.yaml [--max-agents 8] [--max-tokens 2000000]

Prints OK, or one problem per line, so whoever wrote the file - you or the
neural-swarm-god agent - can fix it and run this again.
"""

import argparse
import shutil
import sys
from collections import Counter
from pathlib import Path

from pydantic import ValidationError

from config import Caps, SwarmConfig, grants, load, rights, starters, total_budget


def validate(config: SwarmConfig, caps: Caps, base: Path = Path(".")) -> list[str]:
    """What the schema alone can't see. An empty list means OK."""
    problems = []

    for agent_id, n in Counter(a.id for a in [*config.agents, *config.templates]).items():
        if n > 1:
            problems.append(f"id '{agent_id}' is used {n} times (agents and templates share names)")
    for name, n in Counter(config.swarm.shared).items():
        if n > 1:
            problems.append(f"shared folder '{name}' is listed {n} times")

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

    for agent in [*config.agents, *config.templates]:
        if not shutil.which(agent.command[0]):
            problems.append(f"{agent.id}: command '{agent.command[0]}' is not installed")
        if agent.prompt_file and not (base / agent.prompt_file).is_file():
            problems.append(f"{agent.id}: prompt_file {agent.prompt_file} does not exist")

    problems += check_links(config)
    return problems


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
                if folder not in config.swarm.shared:
                    problems.append(f"policy '{name}': write names '{folder}', which is not in swarm.shared")

    problems += check_spawning(config)

    # Who can be woken: start from t=0 and follow who may message whom. Replies
    # don't count - a reply only goes back to someone who is already running.
    can = grants(config)
    reached, todo = set(), [i for i in starters(config) if i in ids]
    while todo:
        agent = todo.pop()
        if agent not in reached:
            reached.add(agent)
            todo += can[agent]["send"]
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("--max-agents", type=int, default=Caps().max_agents)
    parser.add_argument("--max-tokens", type=int, default=Caps().max_total_tokens)
    args = parser.parse_args()

    try:
        config = load(args.file)
    except ValidationError as broken:
        # Same one-line-per-problem shape as ours, e.g. "agents.1.budget_tokens: ..."
        problems = [
            f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in broken.errors()
        ]
    else:
        caps = Caps(max_agents=args.max_agents, max_total_tokens=args.max_tokens)
        problems = validate(config, caps, base=Path(args.file).parent)

    if problems:
        print("\n".join(problems))
        sys.exit(1)
    own = sum(a.budget_tokens for a in config.agents)
    pool = f" (their own budgets add up to {own:,})" if own != total_budget(config) else ""
    print(f"OK: {len(config.agents)} agents, {total_budget(config):,} tokens in total{pool}")


if __name__ == "__main__":
    main()

