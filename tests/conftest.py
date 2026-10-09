import os

import pytest


@pytest.fixture(autouse=True)
def _no_external_notifications(monkeypatch):
    """Never post to the real Discord webhook or run the job worker in tests."""
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("CROSSLISTER_NO_WORKER", "1")


@pytest.fixture(autouse=True)
def _not_paused(monkeypatch):
    """Vinted is NOT paused, whatever the real config.yaml says.

    The live guards read config.yaml straight off disk so an operator edit
    takes effect without a restart — which also means the operator's edit
    reached the test suite. Setting vinted.paused_until for a real suspension
    made 17 tests fail on a queue that was correctly refusing to run.

    A test that cares about the pause patches it back on for itself."""
    monkeypatch.setattr("app.config.vinted_paused", lambda: False)
    monkeypatch.setattr("app.config.vinted_paused_until", lambda: None)


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Point all app storage (db, photos) at a temp directory."""
    monkeypatch.setenv("CROSSLISTER_DATA_DIR", str(tmp_path))
    from app import db

    db.reset_engine_for_tests()
    yield tmp_path
    db.reset_engine_for_tests()


@pytest.fixture()
def client(data_dir):
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def session(data_dir):
    from app import db

    db.init_db()
    gen = db.get_session()
    s = next(gen)
    yield s
    s.close()
