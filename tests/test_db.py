"""Neon connection helper: which URL it uses and how it connects (no real database needed)."""
import pytest

from polymail import db


def test_prefers_database_url():
    env = {"DATABASE_URL": "postgresql://a/db", "POSTGRES_URL": "postgresql://b/db"}
    assert db.database_url(env) == "postgresql://a/db"


def test_falls_back_to_postgres_url():
    assert db.database_url({"DATABASE_URL": " ", "POSTGRES_URL": "postgresql://b/db"}) == "postgresql://b/db"


def test_missing_url_fails_closed():
    with pytest.raises(db.DatabaseError):
        db.database_url({})


def test_connect_requires_tls(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    calls = []
    monkeypatch.setattr(psycopg, "connect", lambda url, **kw: calls.append((url, kw)))

    db.connect({"DATABASE_URL": "postgresql://u@host/db"})
    db.connect({"DATABASE_URL": "postgresql://u@host/db?sslmode=verify-full"})

    assert calls[0] == ("postgresql://u@host/db", {"sslmode": "require", "connect_timeout": 10})
    assert calls[1][1] == {"connect_timeout": 10}
