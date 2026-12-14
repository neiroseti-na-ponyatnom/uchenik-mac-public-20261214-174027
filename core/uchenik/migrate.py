"""Версии схемы. Неудачный шаг откатывается и номер не растёт."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from uchenik.kb.schema import SCHEMA

DOCUMENTS_SQL = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
  title, body, source, content='documents', content_rowid='id'
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  intent TEXT NOT NULL,
  status TEXT NOT NULL,
  summary TEXT NOT NULL,
  detail TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
  id INTEGER PRIMARY KEY,
  role TEXT NOT NULL,
  body TEXT NOT NULL,
  model_called INTEGER NOT NULL,
  created_utc TEXT NOT NULL
);
"""

LATEST = 8


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _v1(db: sqlite3.Connection) -> None:
    db.executescript(DOCUMENTS_SQL)
    db.executescript(SCHEMA)


def _v2(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_events (
          id INTEGER PRIMARY KEY,
          stream TEXT NOT NULL,
          seq INTEGER NOT NULL,
          kind TEXT NOT NULL,
          body TEXT NOT NULL,
          created_utc TEXT NOT NULL,
          UNIQUE(stream, seq)
        );
        CREATE TABLE IF NOT EXISTS path_grants (
          id TEXT PRIMARY KEY,
          path TEXT NOT NULL,
          created_utc TEXT NOT NULL
        );
        """
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
    if "lease_owner" not in columns:
        db.execute("ALTER TABLE tasks ADD COLUMN lease_owner TEXT")
    if "lease_until" not in columns:
        db.execute("ALTER TABLE tasks ADD COLUMN lease_until TEXT")


def _v3(db: sqlite3.Connection) -> None:
    # Таблицы обучения: реестр, изменения, кнопка Telegram. CREATE IF NOT EXISTS — старые данные не трогаются.
    from uchenik.kb.schema import learning_columns

    db.executescript(SCHEMA)
    learning_columns(db)


def _v4(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS contexts (
          id TEXT PRIMARY KEY,
          title TEXT NOT NULL,
          source_refs TEXT NOT NULL,
          version INTEGER NOT NULL,
          created_utc TEXT NOT NULL
        );
        """
    )


def _v5(db: sqlite3.Connection) -> None:
    # BEGIN до DDL: поля и schema_migrations коммитятся одним шагом migrate().
    db.execute("BEGIN IMMEDIATE")
    have = {row[1] for row in db.execute("PRAGMA table_info(learning_rights)")}
    for name, declaration in (
        ("scope_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("evidence_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("expires_utc", "TEXT"),
    ):
        if name not in have:
            db.execute(f"ALTER TABLE learning_rights ADD COLUMN {name} {declaration}")


def _v6(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    have = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
    if "context_id" not in have:
        db.execute("ALTER TABLE turns ADD COLUMN context_id TEXT NOT NULL DEFAULT 'default'")
    db.execute("CREATE INDEX IF NOT EXISTS turns_context_order ON turns(context_id, id)")


def _v7(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    have = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
    if "sources_json" not in have:
        db.execute("ALTER TABLE turns ADD COLUMN sources_json TEXT NOT NULL DEFAULT '[]'")


def _v8(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS material_files (
        path TEXT PRIMARY KEY, source TEXT NOT NULL, original_name TEXT NOT NULL,
        sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, created_utc TEXT NOT NULL
    )""")


STEPS: list[tuple[int, str, object]] = [
    (1, "documents-and-knowledge", _v1),
    (2, "events-grants-lease", _v2),
    (3, "learning-approval-tables", _v3),
    (4, "dialogue-contexts", _v4),
    (5, "scoped-expiring-source-rights", _v5),
    (6, "dialogue-context-history", _v6),
    (7, "dialogue-source-revocation", _v7),
    (8, "registered-original-attachments", _v8),
]


def current_version(db: sqlite3.Connection) -> int:
    row = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if row is None:
        return 0
    found = db.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(found[0] if found else 0)


def migrate(db: sqlite3.Connection, steps: list[tuple[int, str, object]] | None = None) -> int:
    chosen = STEPS if steps is None else steps
    db.execute("PRAGMA foreign_keys=ON")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          applied_utc TEXT NOT NULL
        )
        """
    )
    db.commit()
    applied = current_version(db)
    for version, name, step in chosen:
        if version <= applied:
            continue
        if version != applied + 1:
            raise sqlite3.DatabaseError(f"пропущена версия схемы {applied + 1}")
        try:
            step(db)
        except Exception:
            db.rollback()
            raise
        try:
            db.execute(
                "INSERT INTO schema_migrations(version, name, applied_utc) VALUES (?,?,?)",
                (version, name, _now()),
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            applied = current_version(db)
            if applied < version:
                raise
        applied = version
    return applied
