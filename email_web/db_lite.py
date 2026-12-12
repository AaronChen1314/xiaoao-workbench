"""Lightweight non-app.py database and config bootstrap for background workers.

Initializes only ``models.db`` against a minimal ``Flask`` stub so workers do
not import ``app.py``, ``PIL``, ``flask_wtf``, ``flask_limiter``, or 200+ web
routes/blueprints.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import time

from flask import Flask


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def create_worker_app(
    *,
    database_url: str | None = None,
    testing: bool | None = None,
    skip_migrations: bool | None = None,
    pool_size: int = 3,
    max_overflow: int = 1,
) -> Flask:
    """Create a minimal Flask app bound only to ``models.db`` for worker lanes."""
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    import models

    is_testing = bool(testing) if testing is not None else _bool_env("TESTING", False)
    if not is_testing:
        models.validate_production_secrets()

    worker_app = Flask("meeting_worker_lite")
    worker_app.config.update(
        TESTING=is_testing,
        SECRET_KEY=os.environ.get("SECRET_KEY", "fallback_dev_key_change_me"),
        CODEX_INVITE_ENABLED=_bool_env("CODEX_INVITE_ENABLED", False),
        TENCENT_MEETING_ENABLED=_bool_env("TENCENT_MEETING_ENABLED", False),
        MEETING_V2_ENABLED=_bool_env("MEETING_V2_ENABLED", False),
        MEETING_EMAIL_NOTIFICATION_ENABLED=_bool_env("MEETING_EMAIL_NOTIFICATION_ENABLED", False),
        QQ_ASSISTANT_ENABLED=_bool_env("QQ_ASSISTANT_ENABLED", False),
        QQ_ASSISTANT_GROUP_ENABLED=_bool_env("QQ_ASSISTANT_GROUP_ENABLED", False),
        MEETING_SERIES_ENABLED=_bool_env("MEETING_SERIES_ENABLED", False),
        SECRETARY_TASKS_ENABLED=_bool_env("SECRETARY_TASKS_ENABLED", True),
        SECRETARY_CENTER_ENABLED=_bool_env("SECRETARY_CENTER_ENABLED", True),
        SECRETARY_AGENDA_ENABLED=_bool_env("SECRETARY_AGENDA_ENABLED", True),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
    )

    uri = models.normalize_database_url(database_url if database_url is not None else os.environ.get("DATABASE_URL"))
    worker_app.config["SQLALCHEMY_DATABASE_URI"] = uri
    engine_options: dict = {
        "pool_pre_ping": True,
        "pool_recycle": _int_env("DATABASE_POOL_RECYCLE_SECONDS", 300),
        "hide_parameters": True,
    }
    if uri.startswith("postgresql"):
        stmt_ms = min(120000, _int_env("DATABASE_STATEMENT_TIMEOUT_MS", 30000))
        lock_ms = min(30000, _int_env("DATABASE_LOCK_TIMEOUT_MS", 5000))
        engine_options.update(
            {
                "pool_size": max(1, int(pool_size)),
                "max_overflow": max(0, int(max_overflow)),
                "pool_timeout": 15,
                "connect_args": {
                    "connect_timeout": 10,
                    "options": f"-c statement_timeout={stmt_ms} -c lock_timeout={lock_ms}",
                },
            }
        )
    worker_app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options

    models.db.init_app(worker_app)

    should_skip = (
        _bool_env("SKIP_STARTUP_SCHEMA_MIGRATIONS", False)
        if skip_migrations is None
        else bool(skip_migrations)
    )
    if uri.startswith("postgresql") and should_skip:
        return worker_app

    with worker_app.app_context():
        last_error = None
        for attempt in range(2):
            try:
                models.db.create_all()
                if not is_testing:
                    models.ensure_schema_migrations()
                    models.seed_from_config()
                return worker_app
            except Exception as exc:
                models.db.session.rollback()
                last_error = exc
                if attempt == 0:
                    time.sleep(2)
        raise last_error  # type: ignore[misc]


@contextmanager
def session_scope(worker_app: Flask):
    """Run a unit of work inside ``worker_app.app_context()`` and clean up session."""
    from models import db

    with worker_app.app_context():
        try:
            yield db.session
        finally:
            db.session.remove()


__all__ = ["create_worker_app", "session_scope"]
