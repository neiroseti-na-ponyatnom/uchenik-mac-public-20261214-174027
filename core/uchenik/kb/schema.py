from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_articles (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  document_id INTEGER NOT NULL REFERENCES documents(id),
  span_start INTEGER NOT NULL,
  span_end INTEGER NOT NULL,
  title TEXT NOT NULL,
  lead TEXT NOT NULL,
  kind TEXT NOT NULL,
  origin TEXT NOT NULL,
  significance TEXT NOT NULL,
  uncertainty TEXT NOT NULL,
  trust_note TEXT NOT NULL,
  source_label TEXT NOT NULL,
  lesson_title TEXT NOT NULL,
  term TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  version INTEGER NOT NULL DEFAULT 1,
  delete_nonce TEXT,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_indexed (
  document_id INTEGER PRIMARY KEY REFERENCES documents(id),
  body_sha TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_revisions (
  id INTEGER PRIMARY KEY,
  article_id INTEGER NOT NULL REFERENCES kb_articles(id),
  version INTEGER NOT NULL,
  body TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  UNIQUE(article_id, version)
);
CREATE TABLE IF NOT EXISTS kb_links (
  id INTEGER PRIMARY KEY,
  from_id INTEGER NOT NULL REFERENCES kb_articles(id),
  to_id INTEGER NOT NULL REFERENCES kb_articles(id),
  kind TEXT NOT NULL,
  reason TEXT NOT NULL,
  UNIQUE(from_id, to_id, kind)
);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
  public_id UNINDEXED,
  title,
  lead,
  kind,
  source
);
CREATE TABLE IF NOT EXISTS kb_idempotency (
  operation TEXT NOT NULL,
  key TEXT NOT NULL,
  payload_sha TEXT NOT NULL,
  response_json TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  PRIMARY KEY (operation, key)
);
CREATE TABLE IF NOT EXISTS kb_competencies (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  article_id INTEGER NOT NULL UNIQUE REFERENCES kb_articles(id),
  document_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  lesson_title TEXT NOT NULL,
  status TEXT NOT NULL,
  steps_json TEXT NOT NULL,
  criteria_json TEXT NOT NULL,
  limitations_json TEXT NOT NULL,
  conditions_json TEXT NOT NULL,
  card_method INTEGER NOT NULL,
  skill_slug TEXT NOT NULL,
  skill_sha TEXT NOT NULL,
  why TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_practice (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  competency_id INTEGER NOT NULL REFERENCES kb_competencies(id),
  status TEXT NOT NULL,
  exercise TEXT NOT NULL,
  cards_json TEXT NOT NULL,
  correction_json TEXT,
  nonce_hash TEXT,
  expires_utc TEXT,
  version INTEGER NOT NULL,
  result_json TEXT,
  task_id TEXT,
  context_id TEXT,
  summary TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_proposals (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  competency_id INTEGER NOT NULL UNIQUE REFERENCES kb_competencies(id),
  title TEXT NOT NULL,
  target TEXT NOT NULL,
  rationale TEXT NOT NULL,
  diff TEXT NOT NULL,
  sources_json TEXT NOT NULL,
  tests_json TEXT NOT NULL,
  rollback TEXT NOT NULL,
  budget TEXT NOT NULL,
  uncertainty TEXT NOT NULL,
  effects_json TEXT NOT NULL,
  digest TEXT NOT NULL,
  status TEXT NOT NULL,
  version INTEGER NOT NULL,
  task_id TEXT,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_discussions (
  id INTEGER PRIMARY KEY,
  proposal_id INTEGER NOT NULL REFERENCES kb_proposals(id),
  body TEXT NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_approvals (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  proposal_id INTEGER NOT NULL REFERENCES kb_proposals(id),
  digest TEXT NOT NULL,
  proposal_version INTEGER NOT NULL,
  nonce_hash TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  budget_id TEXT NOT NULL,
  status TEXT NOT NULL,
  version INTEGER NOT NULL,
  expires_utc TEXT NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_qualifications (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  competency_id INTEGER NOT NULL REFERENCES kb_competencies(id),
  status TEXT NOT NULL,
  nonce_hash TEXT,
  expires_utc TEXT,
  verdict TEXT,
  summary TEXT NOT NULL,
  baseline_json TEXT,
  skill_json TEXT,
  model_called INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_approval_grants (
  challenge_id TEXT PRIMARY KEY,
  nonce_hash TEXT NOT NULL,
  digest TEXT NOT NULL,
  version INTEGER NOT NULL,
  consumed INTEGER NOT NULL DEFAULT 0,
  channel TEXT NOT NULL DEFAULT 'socket',
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_phone_buttons (
  token_hash TEXT PRIMARY KEY,
  challenge_id TEXT NOT NULL,
  nonce TEXT NOT NULL,
  digest TEXT NOT NULL,
  version INTEGER NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_changes (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  competency_id INTEGER,
  kind TEXT NOT NULL,
  client TEXT NOT NULL,
  target_rel TEXT NOT NULL,
  title TEXT NOT NULL,
  base_sha TEXT NOT NULL,
  after_sha TEXT NOT NULL,
  body TEXT NOT NULL,
  diff TEXT NOT NULL,
  digest TEXT NOT NULL,
  status TEXT NOT NULL,
  version INTEGER NOT NULL,
  summary TEXT NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_change_approvals (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  change_id INTEGER NOT NULL,
  digest TEXT NOT NULL,
  change_version INTEGER NOT NULL,
  nonce_hash TEXT NOT NULL,
  status TEXT NOT NULL,
  version INTEGER NOT NULL,
  channel TEXT NOT NULL DEFAULT 'socket',
  expires_utc TEXT NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_change_executions (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  change_id INTEGER NOT NULL,
  approval_id TEXT NOT NULL,
  status TEXT NOT NULL,
  summary TEXT NOT NULL,
  applied INTEGER NOT NULL,
  files_json TEXT NOT NULL,
  backup_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_sources (
  id TEXT PRIMARY KEY,
  origin TEXT NOT NULL,
  title TEXT NOT NULL,
  type TEXT NOT NULL,
  state TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_rights (
  id TEXT PRIMARY KEY,
  origin TEXT NOT NULL,
  effects_json TEXT NOT NULL,
  purpose TEXT NOT NULL,
  revoked INTEGER NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_plans (
  id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL,
  lesson_ids_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_lessons (
  id TEXT PRIMARY KEY,
  origin TEXT NOT NULL,
  title TEXT NOT NULL,
  url TEXT NOT NULL,
  state TEXT NOT NULL,
  coverage_json TEXT NOT NULL,
  position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_executions (
  id INTEGER PRIMARY KEY,
  public_id TEXT NOT NULL UNIQUE,
  proposal_id INTEGER NOT NULL REFERENCES kb_proposals(id),
  approval_id TEXT NOT NULL,
  status TEXT NOT NULL,
  summary TEXT NOT NULL,
  applied INTEGER NOT NULL,
  files_json TEXT NOT NULL,
  version INTEGER NOT NULL,
  created_utc TEXT NOT NULL,
  updated_utc TEXT NOT NULL
);
"""


def ensure(db) -> None:
    from uchenik.migrate import migrate

    migrate(db)


def learning_columns(db) -> None:
    """Канал подтверждения для таблиц обучения. Повторный вызов ничего не меняет."""
    _column(db, "kb_approval_grants", "channel", "TEXT NOT NULL DEFAULT 'socket'")
    _column(db, "kb_change_approvals", "channel", "TEXT NOT NULL DEFAULT 'socket'")


def _column(db, table: str, name: str, declaration: str) -> None:
    have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if name not in have:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
