from contextlib import contextmanager

from fastapi import HTTPException

from app import main


class Cursor:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql):
        assert sql == "SELECT 1"

    def fetchone(self):
        return (1,)


class Connection:
    def cursor(self):
        return Cursor()


def test_ready_checks_database(monkeypatch):
    @contextmanager
    def connected():
        yield Connection()

    monkeypatch.setattr(main, "get_db", connected)
    assert main.readiness_check() == {"status": "ready"}


def test_ready_hides_database_failure(monkeypatch):
    @contextmanager
    def disconnected():
        raise RuntimeError("private database host and credentials")
        yield

    monkeypatch.setattr(main, "get_db", disconnected)
    try:
        main.readiness_check()
    except HTTPException as exc:
        assert exc.status_code == 503
        assert exc.detail == "Database unavailable"
        assert "private" not in exc.detail
    else:
        raise AssertionError("Expected a 503 response")
