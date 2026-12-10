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

from config import Caps, SwarmConfig, load


def validate(config: SwarmConfig, caps: Caps, base: Path = Path(".")) -> list[str]:
    """What the schema alone can't see. An empty list means OK."""
    problems = []

    for agent_id, n in Counter(a.id for a in config.agents).items():
        if n > 1:
            problems.append(f"agent id '{agent_id}' is used {n} times")
    for name, n in Counter(config.swarm.shared).items():
        if n > 1:
            problems.append(f"shared folder '{name}' is listed {n} times")

    if len(config.agents) > caps.max_agents:
        problems.append(f"{len(config.agents)} agents, but the cap is {caps.max_agents}")

    total = sum(a.budget_tokens for a in config.agents)
    if total > caps.max_total_tokens:
        problems.append(f"budgets add up to {total:,} tokens, but the cap is {caps.max_total_tokens:,}")

    for agent in config.agents:
        if not shutil.which(agent.command[0]):
            problems.append(f"{agent.id}: command '{agent.command[0]}' is not installed")
        if agent.prompt_file and not (base / agent.prompt_file).is_file():
            problems.append(f"{agent.id}: prompt_file {agent.prompt_file} does not exist")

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
    print(f"OK: {len(config.agents)} agents, {sum(a.budget_tokens for a in config.agents):,} tokens")


if __name__ == "__main__":
    main()
