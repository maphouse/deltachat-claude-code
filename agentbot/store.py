import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path.cwd() / "agentbot.db"
# verbosity a new chat starts with (0 off, 1 on, 2 full); the bot sets it from
# config verbose_tools at startup
DEFAULT_VERBOSE = 1


def _connect():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = _connect()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bindings (
            chat_id         INTEGER PRIMARY KEY,
            session_id      TEXT NOT NULL,
            cwd             TEXT NOT NULL,
            model           TEXT,
            permission_mode TEXT,
            effort          TEXT,
            backend         TEXT,
            verbose         INTEGER DEFAULT 1,
            name            TEXT,
            created_at      TEXT NOT NULL,
            last_used       TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS usage (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id         INTEGER NOT NULL,
            session_id      TEXT NOT NULL,
            ts              TEXT NOT NULL,
            cost_usd        REAL,
            input_tokens    INTEGER,
            output_tokens   INTEGER,
            cache_read      INTEGER,
            cache_creation  INTEGER,
            num_turns       INTEGER,
            duration_ms     INTEGER
        );
        CREATE TABLE IF NOT EXISTS shared_chats (
            chat_id    INTEGER PRIMARY KEY,
            shared_by  TEXT NOT NULL,
            shared_at  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reviews (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            msg_id      INTEGER UNIQUE NOT NULL,
            chat_id     INTEGER NOT NULL,
            session_id  TEXT,
            versions    TEXT NOT NULL,
            last_serial INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_context (
            chat_id    INTEGER PRIMARY KEY,
            prompt     TEXT NOT NULL,
            set_by     TEXT,
            updated_at TEXT NOT NULL
        );
    """)
    # columns added after the first release: (table, column, declaration)
    for table, col, decl in [("bindings", "backend", "TEXT")]:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()
    conn.close()


def get_setting(key: str, default: str = None) -> str | None:
    conn = _connect()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def delete_setting(key: str):
    conn = _connect()
    conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    conn.commit()
    conn.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def get_binding(chat_id: int) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM bindings WHERE chat_id = ?", (chat_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_binding(chat_id: int, session_id: str, cwd: str, model: str,
                permission_mode: str, effort: str = None, name: str = None):
    conn = _connect()
    now = now_iso()
    conn.execute("""
        INSERT INTO bindings (chat_id, session_id, cwd, model, permission_mode,
                              effort, name, created_at, last_used, verbose)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            session_id = excluded.session_id,
            cwd = excluded.cwd,
            model = excluded.model,
            permission_mode = excluded.permission_mode,
            effort = excluded.effort,
            name = excluded.name,
            last_used = excluded.last_used
    """, (chat_id, session_id, cwd, model, permission_mode, effort, name, now, now,
          DEFAULT_VERBOSE))
    conn.commit()
    conn.close()


def touch_binding(chat_id: int):
    conn = _connect()
    conn.execute("UPDATE bindings SET last_used = ? WHERE chat_id = ?",
                 (now_iso(), chat_id))
    conn.commit()
    conn.close()


def update_binding(chat_id: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [now_iso(), chat_id]
    conn = _connect()
    conn.execute(f"UPDATE bindings SET {cols}, last_used = ? WHERE chat_id = ?", vals)
    conn.commit()
    conn.close()


def delete_binding(chat_id: int):
    conn = _connect()
    conn.execute("DELETE FROM bindings WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def is_shared(chat_id: int) -> bool:
    conn = _connect()
    row = conn.execute("SELECT 1 FROM shared_chats WHERE chat_id = ?", (chat_id,)).fetchone()
    conn.close()
    return row is not None


def set_shared(chat_id: int, shared_by: str):
    conn = _connect()
    conn.execute(
        "INSERT INTO shared_chats (chat_id, shared_by, shared_at) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id) DO NOTHING",
        (chat_id, shared_by, now_iso()),
    )
    conn.commit()
    conn.close()


def unset_shared(chat_id: int):
    conn = _connect()
    conn.execute("DELETE FROM shared_chats WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def get_chat_prompt(chat_id: int) -> str | None:
    conn = _connect()
    row = conn.execute("SELECT prompt FROM chat_context WHERE chat_id = ?", (chat_id,)).fetchone()
    conn.close()
    return row["prompt"] if row else None


def set_chat_prompt(chat_id: int, prompt: str, set_by: str = None):
    conn = _connect()
    conn.execute(
        "INSERT INTO chat_context (chat_id, prompt, set_by, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET prompt = excluded.prompt, "
        "set_by = excluded.set_by, updated_at = excluded.updated_at",
        (chat_id, prompt, set_by, now_iso()),
    )
    conn.commit()
    conn.close()


def clear_chat_prompt(chat_id: int):
    conn = _connect()
    conn.execute("DELETE FROM chat_context WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()


def _review(row) -> dict | None:
    if not row:
        return None
    r = dict(row)
    r["versions"] = json.loads(r["versions"])
    return r


def add_review(msg_id: int, chat_id: int, session_id: str | None, text: str) -> int:
    conn = _connect()
    cur = conn.execute(
        "INSERT INTO reviews (msg_id, chat_id, session_id, versions, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (msg_id, chat_id, session_id, json.dumps([text]), now_iso()),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def get_review(review_id: int) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
    conn.close()
    return _review(row)


def get_review_by_msg(msg_id: int) -> dict | None:
    conn = _connect()
    row = conn.execute("SELECT * FROM reviews WHERE msg_id = ?", (msg_id,)).fetchone()
    conn.close()
    return _review(row)


def add_review_version(review_id: int, text: str) -> int:
    """Append a version; returns its 1-based number."""
    conn = _connect()
    row = conn.execute("SELECT versions FROM reviews WHERE id = ?", (review_id,)).fetchone()
    versions = json.loads(row["versions"]) + [text]
    conn.execute("UPDATE reviews SET versions = ? WHERE id = ?",
                 (json.dumps(versions), review_id))
    conn.commit()
    conn.close()
    return len(versions)


def set_review_serial(review_id: int, serial: int):
    conn = _connect()
    conn.execute("UPDATE reviews SET last_serial = ? WHERE id = ?", (serial, review_id))
    conn.commit()
    conn.close()


def all_bindings() -> list[dict]:
    conn = _connect()
    rows = conn.execute("SELECT * FROM bindings ORDER BY last_used DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def record_usage(chat_id: int, session_id: str, cost_usd: float = None,
                 input_tokens: int = None, output_tokens: int = None,
                 cache_read: int = None, cache_creation: int = None,
                 num_turns: int = None, duration_ms: int = None):
    conn = _connect()
    conn.execute("""
        INSERT INTO usage (chat_id, session_id, ts, cost_usd, input_tokens,
                           output_tokens, cache_read, cache_creation,
                           num_turns, duration_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (chat_id, session_id, now_iso(), cost_usd, input_tokens,
          output_tokens, cache_read, cache_creation, num_turns, duration_ms))
    conn.commit()
    conn.close()


def session_usage(session_id: str) -> dict:
    conn = _connect()
    row = conn.execute("""
        SELECT COUNT(*) as turns, SUM(cost_usd) as total_cost,
               SUM(input_tokens) as total_input, SUM(output_tokens) as total_output,
               SUM(duration_ms) as total_duration
        FROM usage WHERE session_id = ?
    """, (session_id,)).fetchone()
    conn.close()
    return dict(row)


def all_usage() -> dict:
    conn = _connect()
    row = conn.execute("""
        SELECT COUNT(*) as turns, SUM(cost_usd) as total_cost,
               SUM(input_tokens) as total_input, SUM(output_tokens) as total_output
        FROM usage
    """).fetchone()
    conn.close()
    return dict(row)


def week_usage() -> dict:
    conn = _connect()
    row = conn.execute("""
        SELECT COUNT(*) as turns,
               COUNT(DISTINCT session_id) as sessions,
               SUM(input_tokens) as total_input,
               SUM(output_tokens) as total_output,
               SUM(duration_ms) as total_duration
        FROM usage
        WHERE ts >= datetime('now', '-7 days')
    """).fetchone()
    conn.close()
    return dict(row)


def today_usage() -> dict:
    conn = _connect()
    row = conn.execute("""
        SELECT COUNT(*) as turns,
               COUNT(DISTINCT session_id) as sessions,
               SUM(input_tokens) as total_input,
               SUM(output_tokens) as total_output,
               SUM(duration_ms) as total_duration
        FROM usage
        WHERE ts >= datetime('now', 'start of day')
    """).fetchone()
    conn.close()
    return dict(row)
