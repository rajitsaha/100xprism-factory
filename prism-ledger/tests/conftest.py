import pytest


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """Never read this machine's Factory state or write its prism-ledger config."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    for name in ("PRISM_LEDGER_FACTORY_DATABASE_URL", "FACTORY_DATABASE_URL", "FACTORY_SQLITE_PATH",
                 "TOKENS_SQLITE_PATH", "PRISM_LEDGER_HOST"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_real_launchctl(monkeypatch):
    """A test that reaches the real launchctl could unload this user's own jobs; fail it instead."""
    from prism_ledger import service

    def refuse(*args):
        raise AssertionError(f"test called the real launchctl: {args}")

    monkeypatch.setattr(service, "_launchctl", refuse)
    monkeypatch.delenv("PRISM_LEDGER_DATABASE_URL", raising=False)
