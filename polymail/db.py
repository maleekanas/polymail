"""Neon Postgres connection.

Neon's Vercel integration sets ``DATABASE_URL`` (pooled); ``POSTGRES_URL`` is accepted as a fallback.
Serverless functions are short-lived, so each call opens one connection through Neon's pooler and the
caller closes it, usually with ``with connect() as conn:``.
"""
from __future__ import annotations

import os
from typing import Mapping

URL_VARIABLES = ("DATABASE_URL", "POSTGRES_URL")


class DatabaseError(Exception):
    pass


def database_url(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    for name in URL_VARIABLES:
        url = (env.get(name) or "").strip()
        if url:
            return url
    raise DatabaseError("No database configured: set DATABASE_URL (added by the Neon integration).")


def connect(env: Mapping[str, str] | None = None, **kwargs):
    """Open a psycopg connection to Neon. TLS is required unless the URL already sets ``sslmode``."""
    import psycopg

    url = database_url(env)
    if "sslmode=" not in url:
        kwargs.setdefault("sslmode", "require")
    kwargs.setdefault("connect_timeout", 10)
    return psycopg.connect(url, **kwargs)
