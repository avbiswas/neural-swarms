import pytest

from neural_swarms import providers


@pytest.fixture(autouse=True)
def providers_file(tmp_path_factory, monkeypatch):
    """Never the real one. Every provider is configured (with no keys to inject)."""
    path = tmp_path_factory.mktemp("providers") / "providers.json"
    monkeypatch.setattr(providers, "FILE", path)
    monkeypatch.setattr(providers, "configured", lambda name, saved, real=providers.configured:
                        real(name, saved) if path.exists() else True)
    return path
