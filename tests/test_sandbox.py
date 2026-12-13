import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from neural_swarms import sandbox, swarm, validate
from neural_swarms.config import Caps, load
from neural_swarms.swarm import Agent

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def run(tmp_path):
    run = tmp_path / "run"
    for sub in ("agents/me", "shared/notes", "shared/other"):
        (run / sub).mkdir(parents=True)
    return run


@pytest.fixture
def on_mac(monkeypatch):
    monkeypatch.setattr(sandbox, "check_platform", lambda: None)  # wrapping works on any machine


def fake_program(folder, name, body="#!/bin/sh\nexit 0\n"):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(body)
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------- what is an adapter, where may it write

def test_adapter_is_the_programs_name():
    assert sandbox.adapter(["claude-agent-acp"]) == "claude-agent-acp"
    assert sandbox.adapter(["/opt/bin/codex-acp", "--x"]) == "codex-acp"
    assert sandbox.adapter(["neuralcode", "--acp"]) == "neuralcode"
    assert sandbox.adapter(["sandbox-exec", "-p", "x", "codex-acp"]) is None  # a wrapped command is not detected
    assert sandbox.adapter(["python"]) is None and sandbox.adapter([]) is None


def test_write_roots(run, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    link = tmp_path / "link"
    link.symlink_to(run / "agents" / "me")
    assert sandbox.write_roots(run, "me", [], project) == [(run / "agents" / "me").resolve()]
    assert sandbox.write_roots(link.parent / "run", "me", ["notes"], None) == [
        (run / "agents" / "me").resolve(), (run / "shared" / "notes").resolve()]
    assert project.resolve() in sandbox.write_roots(run, "me", ["notes", "project"], project)
    assert project.resolve() not in sandbox.write_roots(run, "me", ["notes"], project)  # no grant, no project
    assert sandbox.write_roots(run, "me", ["project"], None) == [(run / "agents" / "me").resolve()]
    assert (run / "shared" / "other").resolve() not in sandbox.write_roots(run, "me", ["notes"], project)


def writable(text):
    """The paths the profile lets the agent write (its write layers), in profile order."""
    return [line.split('"')[1] for line in text.splitlines()
            if line.startswith("(allow file-read* file-write* file-link (subpath ")]


def test_profile_writes_only_roots_and_home(run, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    home = sandbox.home(run, "me")
    roots = sandbox.write_roots(run, "me", ["notes"], project)
    text = sandbox.profile(roots, home)
    assert text.startswith("(version 1)\n(deny default)")
    assert "(allow file-read*)" in text
    assert writable(text) == [str(r) for r in roots] + [str(home)]
    assert str(project) not in text and "other" not in text
    assert "~" not in text and ".claude" not in text and ".codex" not in text
    assert f'(deny file-write* (subpath "{roots[0]}/.git")' in text  # .git stays read-only under every root
    assert f'(subpath "{roots[1]}/.git")' in text
    assert "(allow network*)" in text  # the adapter needs its model API, whatever the grant


def test_profile_has_project_only_when_granted(run, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    roots = sandbox.write_roots(run, "me", ["project"], project)
    assert str(project.resolve()) in writable(sandbox.profile(roots, sandbox.home(run, "me")))


def test_profile_quotes_paths():
    text = sandbox.profile([Path('/tmp/a "b")(allow default)')], Path("/tmp/home"))
    assert '(subpath "/tmp/a \\"b\\")(allow default)")' in text
    assert "\n(allow default)" not in text  # it stayed inside the string, it is not a rule


# ---------------------------------------------------------------- the wrapped command

def test_wrap_is_an_argv_not_a_shell_string(run, tmp_path, on_mac):
    argv = sandbox.wrap(["/bin/claude-agent-acp", "--model", "a b; rm -rf /"], "claude-agent-acp", run, "me", ["notes"])
    assert argv[:2] == ["sandbox-exec", "-p"]
    assert argv[3:] == ["/bin/claude-agent-acp", "--model", "a b; rm -rf /"]  # the original, untouched
    assert str((run / "shared" / "notes").resolve()) in writable(argv[2])


def test_wrap_creates_the_home_inside_the_run(run, on_mac):
    sandbox.wrap(["codex-acp"], "codex-acp", run, "me", [])
    home = run / "homes" / "me"
    assert (home / "tmp").is_dir() and (home / ".codex").is_dir()
    sandbox.wrap(["claude-agent-acp"], "claude-agent-acp", run, "you", [])
    assert (run / "homes" / "you" / ".claude").is_dir()


def test_codex_config_says_no_nested_sandbox_and_no_auth_file(run, on_mac):
    sandbox.wrap(["codex-acp"], "codex-acp", run, "me", [])
    config = (run / "homes" / "me" / ".codex" / "config.toml").read_text()
    assert 'sandbox_mode = "danger-full-access"' in config
    assert 'approval_policy = "never"' in config
    assert 'cli_auth_credentials_store = "ephemeral"' in config


def test_refuses_outside_macos(run, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="macOS"):
        sandbox.wrap(["codex-acp"], "codex-acp", run, "me", [])
    assert not (run / "homes").exists()


def test_refuses_without_sandbox_exec(run, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="sandbox-exec"):
        sandbox.wrap(["codex-acp"], "codex-acp", run, "me", [])


# ---------------------------------------------------------------- environment

def test_environment_moves_everything_into_the_home(run):
    home = sandbox.home(run, "me")
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-ant-secret", "OPENAI_API_KEY": "sk-secret",
            "HOME": "/Users/real", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/Users/real/.claude"}
    env = sandbox.adapter_env(base, home, "claude-agent-acp")
    assert env["HOME"] == str(home) and env["TMPDIR"] == str(home / "tmp")
    assert env["CLAUDE_CONFIG_DIR"] == str(home / ".claude") and "CODEX_HOME" not in env
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-secret" and env["OPENAI_API_KEY"] == "sk-secret"  # passed through
    assert "CLAUDECODE" not in env and env["PATH"] == "/bin"
    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "npm_config_cache"):
        assert Path(env[key]).is_relative_to(home)
    codex = sandbox.adapter_env(base, home, "codex-acp")
    assert codex["CODEX_HOME"] == str(home / ".codex") and codex["HOME"] == str(home)


def test_keys_are_never_written_to_the_run(run, monkeypatch, on_mac):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-needle")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-needle")
    for name in ("claude-agent-acp", "codex-acp"):
        argv = swarm.setup(run, "me", [name], {"write": [], "network": True})
        assert "needle" not in " ".join(argv)
    for path in run.rglob("*"):
        if path.is_file():
            assert "needle" not in path.read_text(errors="ignore"), path


def test_auth_method_needs_its_variables():
    methods = [{"id": "chatgpt", "type": "agent"},
               {"id": "openai-api-key", "type": "env_var", "vars": [{"name": "OPENAI_API_KEY"}]},
               {"id": "codex-api-key", "type": "env_var", "vars": [{"name": "CODEX_API_KEY"}]}]
    assert sandbox.auth_method(methods, {"OPENAI_API_KEY": "x"}) == "openai-api-key"
    assert sandbox.auth_method(methods, {"CODEX_API_KEY": "x"}) == "codex-api-key"
    assert sandbox.auth_method(methods, {"OPENAI_API_KEY": ""}) is None
    assert sandbox.auth_method(None, {"OPENAI_API_KEY": "x"}) is None
    plain = [{"id": "api-key", "name": "API Key"}, {"id": "chat-gpt", "name": "ChatGPT"}]  # codex-acp 2.x
    assert sandbox.auth_method(plain, {"OPENAI_API_KEY": "x"}) == "api-key"
    assert sandbox.auth_method(plain, {}) is None


# ---------------------------------------------------------------- setting the session up

def opt(id_, category, *values):
    return {"id": id_, "category": category, "options": [{"value": v} for v in values]}


CLAUDE_OPTIONS = [opt("model", "model", "default", "sonnet", "haiku"), opt("effort", "thought_level", "low", "high"),
                  opt("mode", "mode", "default", "auto", "bypassPermissions")]


def test_claude_settings_model_effort_and_asking_mode():
    session = {"sessionId": "s", "configOptions": CLAUDE_OPTIONS}
    calls = sandbox.session_settings("claude-agent-acp", session, "sonnet", "low")
    assert [(c[1]["configId"], c[1]["value"]) for c in calls] == [("model", "sonnet"), ("effort", "low"), ("mode", "default")]
    assert {c[0] for c in calls} == {"session/set_config_option"}
    assert [c[1]["configId"] for c in sandbox.session_settings("claude-agent-acp", session, "haiku")] == ["model", "mode"]


def test_settings_refuse_what_the_adapter_does_not_offer():
    session = {"sessionId": "s", "configOptions": CLAUDE_OPTIONS}
    with pytest.raises(RuntimeError, match="no model 'gpt-9'.*default, sonnet, haiku"):
        sandbox.session_settings("claude-agent-acp", session, "gpt-9")
    with pytest.raises(RuntimeError, match="no effort 'max'"):
        sandbox.session_settings("claude-agent-acp", session, "sonnet", "max")
    with pytest.raises(RuntimeError, match="offers no model setting"):
        sandbox.session_settings("claude-agent-acp", {"sessionId": "s"}, "sonnet")


def test_codex_settings_use_our_sandbox_only():
    """Its other modes sandbox each command, which fails inside the harness's sandbox."""
    session = {"sessionId": "s", "configOptions": [opt("mode", "mode", "agent", "agent-full-access"),
                                                   opt("model", "model", "gpt-5", "gpt-5-mini")]}
    calls = sandbox.session_settings("codex-acp", session, "gpt-5-mini")
    assert [(c[1]["configId"], c[1]["value"]) for c in calls] == [("model", "gpt-5-mini"), ("mode", "agent-full-access")]


# ---------------------------------------------------------------- setup: neural-code is unchanged

def test_setup_neuralcode_as_before(run, tmp_path):
    program = fake_program(tmp_path / "bin", "neuralcode")
    argv = swarm.setup(run, "me", [str(program), "--acp"], {"write": ["notes", "project"], "network": False}, project=str(tmp_path))
    assert argv == [str(program), "--acp", "--settings", str(run / "settings" / "me.json"), "--home", str(run / "homes" / "me")]
    folders = [str(run / "agents" / "me"), str(run / "shared" / "notes")]  # the project is its cwd, not an entry
    assert json.loads((run / "settings" / "me.json").read_text()) == {
        "permissions": {"write_paths": folders, "bash": {"*": "allow"}},
        "sandbox": {"write_paths": folders, "network": False,
                    # the whole run is hidden (all of ~/.neural-swarms, when the run is in there) but the agents' folders (not private) and readable shared ones
                    "deny_read": [str(run.resolve())], "allow_read": [str(run.resolve() / "agents"), str(run.resolve() / "logs" / "me.stderr")]}}
    assert (run / "homes" / "me").is_dir() and not (run / "homes" / "me" / "tmp").exists()


def test_setup_other_commands_untouched(run, tmp_path):
    program = fake_program(tmp_path / "bin", "something")
    assert swarm.setup(run, "me", [str(program), "-x"], {"write": []}) == [str(program), "-x"]


def test_setup_wraps_adapters(run, tmp_path, on_mac):
    program = fake_program(tmp_path / "bin", "codex-acp")
    argv = swarm.setup(run, "me", [str(program), "--flag"], {"write": ["notes"], "network": True})
    assert argv[:2] == ["sandbox-exec", "-p"] and argv[3:] == [str(program), "--flag"]
    assert not (run / "settings").exists()  # neural-code's settings are not for them


# ---------------------------------------------------------------- launch and spawn

def swarm_yaml(*commands):
    agents = "\n".join(f"""  - id: a{i}
    command: [{c}]
    model: {'some/model' if c == 'neuralcode' else 'vendor-model'}
    budget_tokens: 1000
    prompt: hi
    policies: [p]""" for i, c in enumerate(commands))
    return f"name: t\ngoal: g\nagents:\n{agents}\npolicies:\n  p:\n    send: ['*']\n    write: [notes]\nswarm:\n  shared: [notes]\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    bin = tmp_path / "bin"
    for name in ("neuralcode", "claude-agent-acp", "codex-acp"):
        fake_program(bin, name)
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr(swarm, "RUNS", runs)
    monkeypatch.setattr(swarm, "HOME", tmp_path / "swarms-home")  # a project may not be inside it
    monkeypatch.setattr(swarm, "REQUESTS", tmp_path / "requests")
    monkeypatch.setattr(swarm, "ensure_supervisor", lambda *a, **k: True)
    monkeypatch.setattr(sandbox, "check_platform", lambda: None)
    monkeypatch.setattr(validate, "check_platform", lambda: None)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    return runs


def test_launch_records_the_adapter_and_wraps_only_adapters(home, tmp_path):
    run_id = swarm.launch(tmp_path / "s.yaml", text=swarm_yaml("neuralcode", "claude-agent-acp", "codex-acp"))
    frozen = json.loads((home / run_id / "swarm.json").read_text())
    nc, claude, codex = frozen["agents"]
    assert [a["adapter"] for a in frozen["agents"]] == ["neuralcode", "claude-agent-acp", "codex-acp"]
    assert nc["command"][0].endswith("neuralcode") and nc["command"][1:3] == ["--settings", str(home / run_id / "settings" / "a0.json")]
    assert claude["command"][:2] == ["sandbox-exec", "-p"] and claude["command"][3].endswith("claude-agent-acp")
    assert codex["command"][3].endswith("codex-acp")
    assert (home / run_id / "homes" / "a1" / ".claude").is_dir() and (home / run_id / "homes" / "a2" / ".codex").is_dir()
    assert str((home / run_id / "shared" / "notes").resolve()) in writable(claude["command"][2])


def test_launch_cwd_and_project(home, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    text = swarm_yaml("claude-agent-acp", "codex-acp").replace("write: [notes]", "write: [notes, project]")
    run_id = swarm.launch(tmp_path / "s.yaml", text=text, project=project)
    claude = json.loads((home / run_id / "swarm.json").read_text())["agents"][0]
    assert claude["cwd"] == str(project.resolve())
    assert str(project.resolve()) in writable(claude["command"][2])


def test_launch_without_project_grant_leaves_project_read_only(home, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    run_id = swarm.launch(tmp_path / "s.yaml", text=swarm_yaml("claude-agent-acp", "codex-acp"), project=project)
    claude = json.loads((home / run_id / "swarm.json").read_text())["agents"][0]
    assert claude["cwd"] is None and str(project.resolve()) not in claude["command"][2]


def test_launch_refuses_adapters_outside_macos(home, tmp_path, monkeypatch):
    monkeypatch.setattr(validate, "check_platform", lambda: "Claude Code and Codex agents need macOS")
    with pytest.raises(ValueError, match="a1: Claude Code and Codex agents need macOS"):
        swarm.launch(tmp_path / "s.yaml", text=swarm_yaml("neuralcode", "claude-agent-acp"))
    assert not list(home.iterdir())  # nothing was created for a refused swarm


def database(run):
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    return db


def post_db(run):
    return swarm.open_db(run.name)


def post_office(home, tmp_path, commands):
    text = swarm_yaml(*commands) + """templates:
  - id: helper
    command: [%s]
    model: vendor-model
    budget_tokens: 100
    prompt: help
    policies: [q]
""" % ("codex-acp") 
    text = text.replace("policies:\n  p:", "policies:\n  q:\n    write: [notes]\n  p:\n    spawn: {templates: [helper]}\n", 1)
    run_id = swarm.launch(tmp_path / "s.yaml", text=text)
    run = home / run_id
    return run, swarm.PostOffice(run, json.loads((run / "swarm.json").read_text()), post_db(run))


def test_spawned_adapter_gets_the_same_isolation(home, tmp_path):
    run, office = post_office(home, tmp_path, ["neuralcode", "neuralcode"])
    office.spawn(office.agents["a0"], {"id": "m1", "spawn": "helper", "name": "kid", "task": "do it"})
    kid = office.agents["kid"]
    assert kid.spec["adapter"] == "codex-acp"
    assert kid.spec["command"][:2] == ["sandbox-exec", "-p"] and kid.spec["command"][3].endswith("codex-acp")
    assert writable(kid.spec["command"][2]) == [str((run / "agents" / "kid").resolve()),
                                                 str((run / "shared" / "notes").resolve()),
                                                 str((run / "homes" / "kid").resolve())]
    assert (run / "homes" / "kid" / ".codex" / "config.toml").is_file()
    assert kid.grants["write"] == ["notes"] and kid.grants is office.grants["kid"]


def test_spawned_neuralcode_is_set_up_as_before(home, tmp_path):
    run, office = post_office(home, tmp_path, ["neuralcode", "neuralcode"])
    office.templates["helper"]["command"] = ["neuralcode"]
    office.spawn(office.agents["a0"], {"id": "m1", "spawn": "helper", "name": "kid", "task": "do it"})
    kid = office.agents["kid"]
    assert kid.spec["adapter"] == "neuralcode" and kid.spec["command"][1] == "--settings"
    assert (run / "settings" / "kid.json").is_file()


# ---------------------------------------------------------------- Agent.open: env and model handshake

FAKE_ADAPTER = r'''
import json, os, sys
catalog = json.loads(os.environ["FAKE_CATALOG"])
log = open(os.environ["FAKE_LOG"], "a")
def send(m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method = m.get("method")
    log.write(json.dumps({"method": method, "params": m.get("params"), "HOME": os.environ.get("HOME"),
        "MODEL": os.environ.get("MODEL"), "CODEX_HOME": os.environ.get("CODEX_HOME"),
        "CLAUDE_CONFIG_DIR": os.environ.get("CLAUDE_CONFIG_DIR"),
        "CLAUDE_CODE_TMPDIR": os.environ.get("CLAUDE_CODE_TMPDIR"), "KEY": os.environ.get("OPENAI_API_KEY")}) + "\n")
    log.flush()
    if method == "initialize":
        send({"id": m["id"], "result": {"protocolVersion": 1, "authMethods": catalog.get("auth", [])}})
    elif method == "session/new":
        send({"id": m["id"], "result": {"sessionId": "s1", **catalog.get("session", {})}})
    elif method in ("authenticate", "session/set_model", "session/set_config_option"):
        send({"id": m["id"], "result": {}})
'''


def open_agent(tmp_path, adapter, model, catalog, monkeypatch, env=None):
    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    script = tmp_path / "fake_adapter.py"
    script.write_text(FAKE_ADAPTER)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CATALOG", json.dumps(catalog))
    monkeypatch.setenv("FAKE_LOG", str(log))
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NEURALCODE_HOME", str(tmp_path / "nohome"))
    spec = {"id": "me", "model": model, "cwd": None, "adapter": adapter,
            "command": [sys.executable, str(script)]}  # not wrapped: macOS won't nest a sandbox here
    agent = Agent(spec, run, database(run), ["me"])

    async def go():
        try:
            await asyncio.wait_for(agent.open(), 20)
        finally:
            if agent.proc:
                agent.proc.kill()
                await agent.proc.wait()

    try:
        asyncio.run(go())
    finally:
        calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return agent, calls


CLAUDE = {"session": {"configOptions": CLAUDE_OPTIONS}}
CODEX = {"auth": [{"id": "openai-api-key", "type": "env_var", "vars": [{"name": "OPENAI_API_KEY"}]}],
         "session": {"configOptions": [{"id": "model", "category": "model", "options": [{"value": "gpt-5"}]},
                                       {"id": "mode", "category": "mode", "options": [{"value": "agent-full-access"}]}]}}


def test_claude_opens_in_its_home_and_picks_its_model(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL", raising=False)
    agent, calls = open_agent(tmp_path, "claude-agent-acp", "haiku", CLAUDE, monkeypatch, {"ANTHROPIC_API_KEY": "k"})
    home = str((tmp_path / "run" / "homes" / "me").resolve())
    assert [c["method"] for c in calls] == ["initialize", "session/new"] + ["session/set_config_option"] * 2
    assert calls[2]["params"] == {"sessionId": "s1", "configId": "model", "value": "haiku"}
    assert calls[3]["params"] == {"sessionId": "s1", "configId": "mode", "value": "default"}
    assert calls[0]["HOME"] == home and calls[0]["CLAUDE_CONFIG_DIR"] == home + "/.claude"
    assert calls[0]["CLAUDE_CODE_TMPDIR"] == home + "/tmp"  # its Bash tool writes there
    assert calls[0]["MODEL"] is None  # the model is chosen after session/new, not by the environment


def test_claude_refuses_a_model_it_does_not_offer(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="no model 'gpt-5'"):
        open_agent(tmp_path, "claude-agent-acp", "gpt-5", CLAUDE, monkeypatch)


def test_claude_refuses_when_it_cannot_choose(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="offers no model setting"):
        open_agent(tmp_path, "claude-agent-acp", "opus", {}, monkeypatch)


def test_codex_logs_in_with_the_key_and_picks_its_model(tmp_path, monkeypatch):
    agent, calls = open_agent(tmp_path, "codex-acp", "gpt-5", CODEX, monkeypatch, {"OPENAI_API_KEY": "k"})
    assert [c["method"] for c in calls] == ["initialize", "authenticate", "session/new",
                                            "session/set_config_option", "session/set_config_option"]  # model, mode
    assert calls[1]["params"] == {"methodId": "openai-api-key"}
    assert calls[0]["CODEX_HOME"].endswith("homes/me/.codex") and calls[0]["KEY"] == "k"


def test_codex_without_a_key_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        open_agent(tmp_path, "codex-acp", "gpt-5", CODEX, monkeypatch)


def test_neuralcode_open_is_as_before(tmp_path, monkeypatch):
    agent, calls = open_agent(tmp_path, "neuralcode", "some/model", {}, monkeypatch)
    assert [c["method"] for c in calls] == ["initialize", "session/new"]  # no set_model, no authenticate
    assert calls[0]["MODEL"] == "some/model"
    assert calls[0]["HOME"] == os.environ["HOME"]  # its home comes from --home, not from the environment


def test_neuralcode_still_reads_its_keys_file(tmp_path, monkeypatch):
    (tmp_path / "nohome").mkdir()
    (tmp_path / "nohome" / "env").write_text("OPENROUTER_API_KEY=from-file\n")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("NEURALCODE_HOME", str(tmp_path / "nohome"))
    assert swarm.agent_env(keys=True)["OPENROUTER_API_KEY"] == "from-file"
    assert "OPENROUTER_API_KEY" not in swarm.agent_env()  # the adapters never get it


# ---------------------------------------------------------------- models and commands in validation

def config(*pairs):
    agents = "\n".join(f"  - {{id: a{i}, command: [{c}], model: {m}, budget_tokens: 10, prompt: hi}}"
                       for i, (c, m) in enumerate(pairs))
    return load("x.yaml", text=f"name: t\ngoal: g\nagents:\n{agents}\n")


def test_adapter_models_are_not_looked_up(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("OpenRouter was asked")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    assert validate.check_models(config(("claude-agent-acp", "opus"), ("codex-acp", "gpt-5"))) == []


class Listing:
    def __init__(self, ids):
        self.ids = ids
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, *args):
        return json.dumps({"data": [{"id": i} for i in self.ids]}).encode()


def test_only_neuralcode_models_are_checked_and_expanded(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Listing(["acme/fast-1", "acme/opus"]))
    cfg = config(("neuralcode", "fast-1"), ("claude-agent-acp", "opus"), ("codex-acp", "fast-1"), ("neuralcode", "nope"))
    problems = validate.check_models(cfg)
    assert [a.model for a in cfg.agents] == ["acme/fast-1", "opus", "fast-1", "nope"]  # only the first is expanded
    assert problems == ["a3: no model called 'nope'"]


def test_prices_skip_openrouter_without_models(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("asked OpenRouter"))
    assert swarm.prices(set()) == {}


def commands(value):
    env = {k: v for k, v in os.environ.items() if k != "NEURAL_SWARMS_COMMANDS"}
    if value is not None:
        env["NEURAL_SWARMS_COMMANDS"] = value
    out = subprocess.run([sys.executable, "-c", "from neural_swarms.home import COMMANDS; print(COMMANDS)"],
                         cwd=ROOT, env={**env, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, check=True)
    return eval(out.stdout)


def test_default_and_overridden_commands():
    assert commands(None) == ["neuralcode", "claude-agent-acp", "codex-acp", "claude", "codex"]
    assert commands(" neuralcode , codex-acp,,") == ["neuralcode", "codex-acp"]
    assert commands("neuralcode") == ["neuralcode"]


def test_validate_checks_command_installed_and_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(validate.shutil, "which", lambda name: None)
    assert validate.validate(config(("codex-acp", "gpt-5"), ("codex-acp", "gpt-5")), Caps())[0:1] == ["a0: command 'codex-acp' is not installed"]
    monkeypatch.setattr(validate.shutil, "which", lambda name: name)
    monkeypatch.setattr(validate, "check_platform", lambda: "needs macOS")
    problems = validate.validate(config(("codex-acp", "gpt-5"), ("neuralcode", "m")), Caps())
    assert "a0: needs macOS" in problems and not any(p.startswith("a1:") and "macOS" in p for p in problems)


# ---------------------------------------------------------------- the real sandbox-exec, where it works

@pytest.fixture
def sandboxed(run, tmp_path):
    """Run a shell command under the generated profile; skip if macOS won't (nested, or not macOS)."""
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    if sandbox.check_platform():
        pytest.skip("not macOS")
    roots = sandbox.write_roots(run, "me", ["notes"], project)
    (sandbox.home(run, "me") / "tmp").mkdir(parents=True)  # wrap() makes it when an agent starts
    text = sandbox.profile(roots, sandbox.home(run, "me"))
    probe = subprocess.run(["sandbox-exec", "-p", text, "/usr/bin/true"], capture_output=True)
    if probe.returncode:
        pytest.skip("sandbox-exec does not run here (probably inside another sandbox)")

    def go(script):
        return subprocess.run(["sandbox-exec", "-p", text, "/bin/sh", "-c", script], capture_output=True, text=True).returncode
    return go, run, project


def test_real_sandbox_allows_roots_and_denies_the_rest(sandboxed, tmp_path):
    go, run, project = sandboxed
    assert go(f"echo x > {run}/agents/me/file") == 0
    assert go(f"echo x > {run}/shared/notes/file") == 0
    assert go(f"echo x > {run}/homes/me/tmp/file") == 0
    assert go("echo x > /dev/null") == 0
    assert go(f"echo x > {run}/shared/other/file") != 0
    assert go(f"echo x > {tmp_path}/outside") != 0
    assert go(f"echo x > {project}/file") != 0  # no project grant here
    assert go(f"cat {run}/agents/me/file > /dev/null") == 0  # reads are open


def test_real_sandbox_keeps_git_read_only(run, tmp_path):
    if sandbox.check_platform():
        pytest.skip("not macOS")
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    text = sandbox.profile(sandbox.write_roots(run, "me", ["project"], project), sandbox.home(run, "me"))
    if subprocess.run(["sandbox-exec", "-p", text, "/usr/bin/true"], capture_output=True).returncode:
        pytest.skip("sandbox-exec does not run here")
    def go(script):
        return subprocess.run(["sandbox-exec", "-p", text, "/bin/sh", "-c", script], capture_output=True).returncode
    assert go(f"echo x > {project}/file") == 0
    assert go(f"echo x > {project}/.git/HEAD") != 0


def test_a_run_frozen_before_adapters_were_recorded_falls_back_to_the_command():
    assert swarm.adapter_of(["/x/neuralcode", "--acp"]) == "neuralcode"  # what Agent.open uses without spec["adapter"]


# ---------------------------------------------------------------- usage, from the adapters' own logs

def test_claude_usage_counts_each_message_once(tmp_path):
    import json
    log = tmp_path / ".claude" / "projects" / "-some-project" / "s1.jsonl"
    log.parent.mkdir(parents=True)
    use = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 5}
    lines = [{"type": "assistant", "message": {"id": "msg_a", "usage": use}},  # two blocks of one message
             {"type": "assistant", "message": {"id": "msg_a", "usage": use}},
             {"type": "assistant", "message": {"id": "msg_b", "usage": {"input_tokens": 1, "output_tokens": 2}}},
             {"type": "user", "message": {"content": "hi"}}]
    log.write_text("\n".join(json.dumps(line) for line in lines) + '\n{"usage": half a li')
    assert sandbox.usage("claude-agent-acp", tmp_path) == {"prompt_tokens": 1111, "completion_tokens": 7, "cached_tokens": 1000}


def test_codex_usage_takes_each_sessions_last_total(tmp_path):
    import json
    def count(i, c, o):
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": i, "cached_input_tokens": c, "output_tokens": o}}}})
    for name, lines in {"a.jsonl": [count(10, 0, 1), count(50, 20, 4)], "b.jsonl": [count(7, 7, 7)]}.items():
        log = tmp_path / ".codex" / "sessions" / "2026" / "12" / "11" / name
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("\n".join(lines) + '\n{"type": "event_msg", "payload": {"type": "token_count", "info": null}}')
    assert sandbox.usage("codex-acp", tmp_path) == {"prompt_tokens": 57, "completion_tokens": 11, "cached_tokens": 27}


def test_no_logs_no_tokens(tmp_path):
    assert sandbox.usage("claude-agent-acp", tmp_path)["prompt_tokens"] == 0
    assert sandbox.usage("codex-acp", tmp_path)["completion_tokens"] == 0


def test_a_saved_key_reaches_its_agent_only(tmp_path, monkeypatch):
    from neural_swarms import providers

    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "from-env")
    providers.write({"codex-acp": {"OPENAI_API_KEY": "saved"}, "claude-acp": {"ANTHROPIC_API_KEY": "other"}})
    _, calls = open_agent(tmp_path, "codex-acp", "gpt-5", CODEX, monkeypatch)
    assert calls[0]["KEY"] == "saved"
    assert providers.keys("codex-acp") == {"OPENAI_API_KEY": "saved"}


def test_a_broken_environment_fails_the_run_and_says_why(home, tmp_path):
    (tmp_path / "world.py").write_text("raise ImportError('no mcp.py here')\n")
    text = swarm_yaml("neuralcode", "neuralcode") + f"environment: {{name: game, command: [{sys.executable}, world.py]}}\n"
    (tmp_path / "s.yaml").write_text(text)
    run_id = swarm.launch(tmp_path / "s.yaml")
    asyncio.run(swarm.run_swarm(run_id))
    code, info = swarm.wait(run_id, 0)
    assert code == 1
    assert "the `game` environment didn't start: ImportError: no mcp.py here" in swarm.show(info)
