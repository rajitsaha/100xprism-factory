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
