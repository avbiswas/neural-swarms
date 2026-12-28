import io
import json
import stat

import pytest

from neural_swarms import providers, swarm
from neural_swarms.config import load

YAML = """
name: t
goal: g
agents:
  - {id: a, command: [claude], model: sonnet, budget_tokens: 10, prompt: hi}
  - {id: b, command: [claude-agent-acp], model: sonnet, budget_tokens: 10, prompt: hi}
  - {id: c, command: [my-own-agent], model: m, budget_tokens: 10, prompt: hi}
"""


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def machine(monkeypatch, providers_file):
    """Everything installed and logged in, nothing configured."""
    providers.write({})
    monkeypatch.setattr(providers, "unavailable", lambda name: None)
    monkeypatch.setattr(providers, "logged_in", lambda name: True)
    return providers_file


def test_a_swarm_needs_its_providers(machine):
    config = load("x.yaml", text=YAML)
    first, second = providers.problems(config)  # and nothing about my-own-agent
    assert first.startswith("a: provider 'claude' isn't configured") and "providers add claude-acp" in second
    providers.write({"claude": {}, "claude-acp": {"ANTHROPIC_API_KEY": "k"}})
    assert providers.problems(config) == []


def test_launch_refuses_and_makes_no_run(machine, tmp_path, monkeypatch):
    monkeypatch.setattr(swarm, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(swarm, "validate", lambda *a, **k: [])
    with pytest.raises(ValueError, match="provider 'claude' isn't configured"):
        swarm.launch(tmp_path / "x.yaml", text=YAML)
    assert not (tmp_path / "runs").exists()


def test_typed_keys_are_saved_for_you_only(machine, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", Terminal("\n"))  # BASE_URL: the default
    monkeypatch.setattr(providers.getpass, "getpass", lambda prompt: "sk-secret")
    providers.main(["add", "neural-code"], dict)
    assert json.loads(machine.read_text()) == {
        "neural-code": {"BASE_URL": "https://openrouter.ai/api/v1", "API_KEY": "sk-secret"}}
    assert stat.S_IMODE(machine.stat().st_mode) == 0o600
    assert "sk-secret" not in capsys.readouterr().out
    assert providers.keys("neuralcode")["API_KEY"] == "sk-secret" and providers.keys("codex-acp") == {}


def test_several_at_once_and_remove(machine, capsys):
    providers.main(["add", "claude", "claude-acp", "--from-env"], lambda: {"ANTHROPIC_API_KEY": "k", "OTHER": "x"})
    assert providers.read() == {"claude": {}, "claude-acp": {"ANTHROPIC_API_KEY": "k"}}
    providers.main(["remove", "claude-acp"])
    assert providers.read() == {"claude": {}}


def test_picking_from_the_list(machine, monkeypatch):
    monkeypatch.setattr("sys.stdin", Terminal("2, codex\n"))
    providers.main([], dict)
    assert providers.read() == {"claude": {}, "codex": {}}


def test_failures_save_nothing(machine, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # an agent, not a terminal
    monkeypatch.setattr(providers, "logged_in", lambda name: False)
    with pytest.raises(SystemExit):
        providers.main(["add", "claude", "codex-acp"], dict)
    out = capsys.readouterr().out
    assert "claude auth login" in out and "needs a key" in out and providers.read() == {}


def test_agy_provider_setup(machine):
    cfg = load("x.yaml", text="name: t\ngoal: g\nagents:\n"
               "  - {id: a, command: [agy, acp], model: gemini-4-hydrogen, budget_tokens: 10, prompt: hi}\n"
               "  - {id: b, command: [agy, acp], model: gemini-4-hydrogen, budget_tokens: 10, prompt: hi}\n")
    assert providers.problems(cfg) == ["a, b: provider 'agy' isn't configured - run `neural-swarm providers add agy` in a terminal"]
    providers.main(["add", "agy"], dict)
    assert providers.read() == {"agy": {}}
    assert providers.problems(cfg) == []


def test_auto_configure_adds_only_logged_in_clis(machine, monkeypatch):
    monkeypatch.setattr(providers, "unavailable", lambda name: None if name in ("claude", "codex", "claude-acp") else "missing")
    monkeypatch.setattr(providers, "logged_in", lambda name: name == "claude")
    added = providers.auto_configure()
    assert added == ["claude"]
    assert providers.read() == {"claude": {}}
    # Idempotent: calling again adds nothing and preserves existing API keys
    providers.write({"claude": {}, "claude-acp": {"ANTHROPIC_API_KEY": "k"}})
    assert providers.auto_configure() == []
    assert providers.read() == {"claude": {}, "claude-acp": {"ANTHROPIC_API_KEY": "k"}}


def test_init_auto_configures_logged_in_clis(machine, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(providers, "logged_in", lambda name: name in ("claude", "agy"))
    swarm.init()
    out = capsys.readouterr().out
    assert "auto-configured logged-in CLIs: claude, agy" in out
    assert providers.read() == {"claude": {}, "agy": {}}
    assert (tmp_path / ".claude" / "skills" / "neural-swarm-god" / "SKILL.md").exists()
    assert (tmp_path / ".agents" / "skills" / "neural-swarm-god" / "SKILL.md").exists()
