"""Answering an agent's ACP `session/request_permission` from what its grants allow.

Claude Code and Codex ask before they edit, run or fetch. Nobody is there to answer, so the
harness does: from the agent's grants (the folders it may write, whether it has network)
and what the request says it is about to do. The decision is a pure function, decide();
everything unclear is a no. Reads are allowed: the OS sandbox lets agents read anyway.

File writes are checked against the same folders the OS sandbox lets the agent write
(sandbox.write_roots). Network is only an ACP-level policy here: the adapters need the
internet for their model, so a shell command that reaches the network is refused by
looking at its text, which is best-effort and not a kernel guarantee.
"""

import re
import shlex
from pathlib import Path

PATH_FIELDS = ("path", "Path", "file_path", "filePath", "filename", "notebook_path", "notebookPath", "source", "destination",
               "source_path", "destination_path", "src", "dst", "dest", "old_path", "new_path", "oldPath", "newPath",
               "from_path", "to_path")
COMMAND_FIELDS = ("command", "cmd", "script", "shell_command", "CommandLine")
EDITS = ("edit", "delete", "move")
CONTENT_FIELDS = ("content", "new_string", "old_string", "new_source", "edits", "changes", "patch")
V4A_IGNORE = re.compile(r"^\*\*\*\s*(?:Begin\s+Patch|End\s+Patch|End\s+of\s+File)\s*$")
V4A_SINGLE = re.compile(r"^\*\*\*\s*(?:(?:Add|Update|Delete)\s+File|Move\s+to):\s*(.+?)\s*$")
V4A_MOVE = re.compile(r"^\*\*\*\s*Move\s+File:\s*(.+?)\s*->\s*(.+?)\s*$")


def _v4a_patch_paths(patch_text):
    """Extract every target path from a V4A patch; returns [None] (fail-closed) on any unknown
    `***` header or empty target list."""
    if not isinstance(patch_text, str):
        return [None]
    paths = []
    for raw_line in patch_text.splitlines():
        line = raw_line.removesuffix("\r")
        if not line.startswith("***"):
            continue
        if V4A_IGNORE.match(line):
            continue
        if m := V4A_MOVE.match(line):
            paths.extend([m.group(1), m.group(2)])
        elif m := V4A_SINGLE.match(line):
            paths.append(m.group(1))
        else:
            return [None]  # unrecognized or malformed V4A directive: fail closed
    return paths if paths else [None]

# The harness's own tools. ACP calls them kind "other"; Claude titles them mcp__swarm__send_message.
SWARM_TOOL = re.compile(r"^(?:tool:\s*)?(?:mcp__swarm__|swarm[./:]\s*)?(send_message|spawn_agent|board_post|board_read)$", re.I)

# Programs that talk to a network, as a command word (best-effort: this is text matching).
NETWORK_PROGRAMS = ("curl wget nc ncat netcat socat ssh scp sftp rsync ftp tftp telnet ping ping6 traceroute dig "
                    "nslookup openssl aria2c lynx w3m httpie http https gh").split()
NETWORK_PATTERNS = [
    r"(?:^|[\s;&|(`$])(?:\S*/)?(?:" + "|".join(NETWORK_PROGRAMS) + r")(?=$|[\s;&|)`])",
    r"\bgit\s+(?:\S+\s+)*?(?:clone|fetch|pull|push|ls-remote|remote\s+update|submodule\s+update)\b",
    r"(?:^|[\s;&|(`])(?:\S*/)?(?:pip3?|pipx|uv|npm|pnpm|yarn|bun|brew|cargo|gem|apt|apt-get|conda|go|poetry)"
    r"\s+(?:\S+\s+)*?(?:install|add|update|upgrade|download|get|publish|search|i)\b",
    r"(?:^|[\s;&|(`])(?:\S*/)?(?:npx|uvx|pipx|bunx|pnpx)\b",
    r"\bpip\s+install\b",
    r"[a-z][a-z0-9+.-]*://",  # any URL
    r"\bgit@[\w.-]+:",
    r"/dev/(?:tcp|udp)/",
    r"\b(?:import|from)\s+(?:socket|urllib|http|requests|httpx|aiohttp|ftplib|smtplib|telnetlib|ssl|asyncio\.streams)\b",
    r"\bsocket\s*\.\s*(?:socket|create_connection|getaddrinfo)|\burlopen\b|\brequests\s*\.\s*(?:get|post|put|request)",
    r"\brequire\s*\(\s*['\"](?:node:)?(?:https?|net|dns|tls|dgram|http2)['\"]",
    r"\bfetch\s*\(|\bnew\s+WebSocket\b|\bXMLHttpRequest\b",
]
NETWORK = re.compile("|".join(f"(?:{p})" for p in NETWORK_PATTERNS), re.I)


def decide(params, cwd, roots, network, world=None):
    """May the agent do this? -> (allowed, why).

    params: the request's params (or just its toolCall). cwd: the session's working folder.
    roots: the folders the agent may write. network: whether its grant has network.
    world: the swarm's environment, if it has one: its tools are there to be used."""
    call = params.get("toolCall", params)
    if call.get("name") == "call_mcp_tool" and isinstance(call.get("rawInput"), dict):
        server, tool = call["rawInput"].get("ServerName"), call["rawInput"].get("ToolName")
        if server == "swarm" and tool in ("send_message", "spawn_agent", "board_post", "board_read"):
            return True, "the swarm's own tool; the mailbox enforces who may send, spawn, and use the board"
        if world and server == world:
            return True, f"a tool of the {world} environment; its server enforces its rules"
        return False, f"unrecognised MCP tool ({server!r}/{tool!r}): refused"
    kind = kind_of(call)
    title = str(call.get("title") or "")
    if kind in (None, "other") and SWARM_TOOL.match(title.strip().strip("`").strip()):
        return True, "the swarm's own tool; the mailbox enforces who may send and spawn"
    # By the call's own kind, not kind_of: a world's tool may well take a "query" or a "command".
    if world and call.get("kind") in (None, "", "other") and re.fullmatch(
            rf"(?:mcp__{re.escape(world)}__|{re.escape(world)}[./:]\s*)[\w-]+", title.strip().strip("`").strip()):
        return True, f"a tool of the {world} environment; its server enforces its rules"
    if kind in ("read", "search", "think"):
        return True, f"{kind} is allowed"
    if kind in EDITS:
        return writable(call, cwd, roots, kind)
    if kind == "execute":
        return runnable(call, network)
    if kind == "fetch":
        return (True, "fetch, and the agent has network") if network else (False, "fetch needs the network grant")
    return False, f"unrecognised request (kind {kind!r}): refused"


def kind_of(call):
    """The tool call's kind. Claude Code's permission requests carry none (only title and
    rawInput), so then it is read from what the input holds - and anything odd stays None."""
    kind = call.get("kind")
    if isinstance(kind, str) and kind:
        return kind
    raw = call.get("rawInput")
    if not isinstance(raw, dict) or not raw:
        return None
    args = raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}  # Hermes: {"tool": ..., "arguments": {...}}
    merged = {**raw, **{k: v for k, v in args.items() if k not in raw}} if args else raw
    if any(f in merged for f in COMMAND_FIELDS):
        return "execute"
    if "url" in merged or "query" in merged:
        return "fetch"
    if any(f in merged for f in CONTENT_FIELDS):
        return "edit"
    if "pattern" in raw:  # top-level only: never auto-allow an unknown nested tool just for taking `pattern`
        return "search"
    if set(raw) <= {"file_path", "offset", "limit"}:
        return "read"
    return None


def paths_of(call):
    """The paths a tool call says it touches (None if one can't be read as a path)."""
    found = []
    for location in call.get("locations") or []:
        found.append(location.get("path") if isinstance(location, dict) else None)
    raw = call.get("rawInput")
    has_patch = False
    if isinstance(raw, dict):
        for source in (raw, raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}):
            found += [source[f] for f in PATH_FIELDS if f in source]
            if isinstance(source.get("changes"), dict):  # a patch: one entry per file
                found += list(source["changes"])
            if "patch" in source:
                has_patch = True
                found += _v4a_patch_paths(source.get("patch"))
    for item in call.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "diff" and "path" in item:
            # Skip Hermes' comma-joined fallback display path when authoritative V4A patch targets were parsed.
            if not (has_patch and isinstance(item.get("path"), str) and ", " in item["path"]):
                found.append(item.get("path"))
    return found


def writable(call, cwd, roots, kind):
    """edit, delete, move: every path it touches must be inside a folder the agent may write."""
    found = paths_of(call)
    if not found:
        return False, f"{kind}: no file path to check, refused"
    roots = [Path(r).resolve() for r in roots]
    for path in found:
        if not isinstance(path, str) or not path.strip():
            return False, f"{kind}: a path could not be read, refused"
        try:
            real = (Path(cwd) / Path(path).expanduser()).resolve()
        except (ValueError, OSError, RuntimeError):
            return False, f"{kind}: {path!r} is not a usable path, refused"
        root = next((r for r in roots if real.is_relative_to(r)), None)
        if root is None:
            return False, f"{kind}: {path} is outside the folders this agent may write"
        if ".git" in real.relative_to(root).parts:
            return False, f"{kind}: {path} is inside .git, which stays read-only"
    return True, f"{kind}: {len(found)} path(s), all inside writable folders"


def command_of(call):
    """The shell command text, if the call has one (a list is how Codex sends argv)."""
    raw = call.get("rawInput")
    if not isinstance(raw, dict):
        return None
    for source in (raw, raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}):
        for field in COMMAND_FIELDS:
            value = source.get(field)
            if isinstance(value, list) and all(isinstance(v, str) for v in value) and value:
                return shlex.join(value) + " " + " ".join(value)  # the joined form and the raw words
            if isinstance(value, str) and value.strip():
                return value
    return None


def runnable(call, network):
    """execute: the OS sandbox fences what a command can write. Network is refused by its text."""
    if network:
        return True, "run, and the agent has network"
    command = command_of(call)
    if command is None:
        return False, "run: no command to inspect and no network grant, refused"
    hit = NETWORK.search(command)
    if hit:
        return False, f"run: looks like network use ({hit.group().strip()!r}) and the agent has no network grant"
    return True, "run: a local command; the OS sandbox limits its writes"


def choose(options, allow):
    """The option to answer with, by kind: the first allow_once / reject_once. Never an
    `always` one. None if the agent offered no such option."""
    want = "allow_once" if allow else "reject_once"
    for option in options or []:
        if isinstance(option, dict) and option.get("kind") == want and option.get("optionId") is not None:
            return option["optionId"]
    return None


def respond(params, cwd, roots, network, world=None):
    """The whole answer: (the JSON-RPC result, what to log). No safe option: `cancelled`."""
    call = params.get("toolCall", params)
    allow, why = decide(params, cwd, roots, network, world)
    option = choose(params.get("options"), allow)
    if option is None:
        outcome = {"outcome": "cancelled"}
        why += f" (no {'allow_once' if allow else 'reject_once'} option offered: cancelled)"
    else:
        outcome = {"outcome": "selected", "optionId": option}
    return {"outcome": outcome}, {
        "title": call.get("title"), "kind": kind_of(call), "decision": "allow" if allow and option else "deny",
        "reason": why, "option": option, "outcome": outcome["outcome"]}
