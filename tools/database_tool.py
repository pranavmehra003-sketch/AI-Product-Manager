"""
Database Tool — Persistent storage for product memory with multi-user workspace isolation.

Features:
1. Workspace isolation: All tables include `workspace_id` so multiple users/workspaces
   cannot read or modify each other's sessions, PRDs, decisions, or error logs.
2. Concurrency safety: Enables SQLite WAL mode + 30s busy timeout for multi-threaded access.
3. Cloud awareness: Detects `DATABASE_URL` (external PostgreSQL if configured) vs local
   SQLite (ephemeral on Streamlit Community Cloud) and exposes backend status to the UI.
4. Backup & Recovery: `export_workspace_backup()` and `restore_workspace_backup()` allow
   full JSON backup and restore of a user's workspace across deployments.
"""
from __future__ import annotations
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Generator, List, Optional

from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.getenv("DB_PATH", "./data/product_manager.db")

_TABLES_WITH_WORKSPACE = [
    "sessions",
    "approved_features",
    "prds",
    "sprint_plans",
    "rejected_features",
    "error_logs",
    "product_decisions",
]


def get_db_path() -> str:
    path = os.getenv("DB_PATH", DB_PATH)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return path


def is_cloud_ephemeral_environment() -> bool:
    """Return True if running on Streamlit Cloud without an external DATABASE_URL."""
    if os.getenv("DATABASE_URL"):
        return False
    # Streamlit Community Cloud mounts apps under /mount/src or sets STREAMLIT_SHARING_MODE
    return bool(
        os.getenv("STREAMLIT_SHARING_MODE")
        or os.getenv("STREAMLIT_RUNTIME_ENV") == "cloud"
        or os.path.exists("/mount/src")
    )


def get_storage_backend_info() -> Dict[str, Any]:
    """Return honest information about the active persistence backend."""
    db_url = os.getenv("DATABASE_URL", "").strip()
    if db_url:
        return {
            "backend": "external",
            "persistent_across_restarts": True,
            "description": "External Database (DATABASE_URL configured)",
        }
    ephemeral = is_cloud_ephemeral_environment()
    return {
        "backend": "sqlite",
        "persistent_across_restarts": not ephemeral,
        "path": get_db_path(),
        "description": (
            "Local SQLite (Ephemeral on Streamlit Cloud — use Workspace Backup to export data)"
            if ephemeral
            else "Local SQLite (WAL mode)"
        ),
    }


def _use_postgres() -> bool:
    url = os.getenv("DATABASE_URL", "").strip().lower()
    return url.startswith("postgres://") or url.startswith("postgresql://")


class _DualDBCursor:
    """Thin wrapper normalizing SQLite (`?`) vs PostgreSQL (`%s`) placeholders."""

    def __init__(self, conn, is_pg: bool):
        self._conn = conn
        self._is_pg = is_pg

    def execute(self, sql: str, params: tuple = ()):
        if self._is_pg:
            pg_sql = sql.replace("?", "%s")
            cur = self._conn.cursor()
            cur.execute(pg_sql, params)
            return cur
        return self._conn.execute(sql, params)


@contextmanager
def get_connection() -> Generator[Any, None, None]:
    """Context manager for thread-safe SQLite (WAL) or PostgreSQL connections."""
    if _use_postgres():
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(os.getenv("DATABASE_URL", "").strip(), row_factory=dict_row)
        try:
            yield _DualDBCursor(conn, is_pg=True)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(get_db_path(), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            yield _DualDBCursor(conn, is_pg=False)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _ensure_workspace_columns(conn: sqlite3.Connection) -> None:
    """Safely migrate existing SQLite tables to include workspace_id."""
    for table in _TABLES_WITH_WORKSPACE:
        cols = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if "workspace_id" not in cols:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
            )
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_workspace ON {table}(workspace_id)"
        )


def initialize_database() -> None:
    """Create all database tables and workspace indexes if they don't exist."""
    if _use_postgres():
        with get_connection() as db:
            stmts = [
                """CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    product_name TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT DEFAULT 'active',
                    state_json TEXT
                )""",
                """CREATE TABLE IF NOT EXISTS approved_features (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    session_id TEXT,
                    feature_name TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    priority_score DOUBLE PRECISION,
                    reason TEXT,
                    approved_at TEXT NOT NULL,
                    prd_generated INTEGER DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS prds (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    session_id TEXT,
                    feature_name TEXT NOT NULL,
                    priority TEXT,
                    prd_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS sprint_plans (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    session_id TEXT,
                    sprint_name TEXT NOT NULL,
                    sprint_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS rejected_features (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    session_id TEXT,
                    feature_name TEXT NOT NULL,
                    rejection_reason TEXT,
                    rejected_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS error_logs (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    timestamp TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    session_id TEXT,
                    error_message TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'failed'
                )""",
                """CREATE TABLE IF NOT EXISTS product_decisions (
                    id SERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    session_id TEXT,
                    decision_type TEXT NOT NULL,
                    decision_text TEXT NOT NULL,
                    made_by TEXT DEFAULT 'PM',
                    created_at TEXT NOT NULL
                )""",
            ]
            for s in stmts:
                db.execute(s)
            for table in _TABLES_WITH_WORKSPACE:
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_workspace ON {table}(workspace_id)")
        return

    with get_connection() as db:
        conn = db._conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                product_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT DEFAULT 'active',
                state_json TEXT
            );

            CREATE TABLE IF NOT EXISTS approved_features (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                session_id TEXT,
                feature_name TEXT NOT NULL,
                priority TEXT NOT NULL,
                priority_score REAL,
                reason TEXT,
                approved_at TEXT NOT NULL,
                prd_generated INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS prds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                session_id TEXT,
                feature_name TEXT NOT NULL,
                priority TEXT,
                prd_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sprint_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                session_id TEXT,
                sprint_name TEXT NOT NULL,
                sprint_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rejected_features (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                session_id TEXT,
                feature_name TEXT NOT NULL,
                rejection_reason TEXT,
                rejected_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS error_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                timestamp TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                session_id TEXT,
                error_message TEXT NOT NULL,
                retry_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'failed'
            );

            CREATE TABLE IF NOT EXISTS product_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                session_id TEXT,
                decision_type TEXT NOT NULL,
                decision_text TEXT NOT NULL,
                made_by TEXT DEFAULT 'PM',
                created_at TEXT NOT NULL
            );
        """)
        _ensure_workspace_columns(conn)


# ─── Session Operations ───────────────────────────────────────────────────────

def save_session(
    session_id: str,
    product_name: str,
    state_json: str,
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        if _use_postgres():
            conn.execute("""
                INSERT INTO sessions (session_id, workspace_id, product_name, created_at, state_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (session_id) DO UPDATE SET
                    workspace_id = EXCLUDED.workspace_id,
                    product_name = EXCLUDED.product_name,
                    created_at = EXCLUDED.created_at,
                    state_json = EXCLUDED.state_json
            """, (session_id, workspace_id, product_name, datetime.now().isoformat(), state_json))
        else:
            conn.execute("""
                INSERT OR REPLACE INTO sessions
                    (session_id, workspace_id, product_name, created_at, state_json)
                VALUES (?, ?, ?, ?, ?)
            """, (session_id, workspace_id, product_name, datetime.now().isoformat(), state_json))


def load_session(
    session_id: str,
    workspace_id: str = "default",
) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ? AND workspace_id = ?",
            (session_id, workspace_id),
        ).fetchone()
        return dict(row) if row else None


def list_sessions(
    workspace_id: str = "default",
    limit: int = 20,
) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT session_id, workspace_id, product_name, created_at, status "
            "FROM sessions WHERE workspace_id = ? ORDER BY created_at DESC LIMIT ?",
            (workspace_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


# ─── Feature Operations ───────────────────────────────────────────────────────

def save_approved_feature(
    session_id: str,
    feature_name: str,
    priority: str,
    priority_score: float,
    reason: str,
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO approved_features
                (workspace_id, session_id, feature_name, priority, priority_score, reason, approved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (workspace_id, session_id, feature_name, priority, priority_score, reason, datetime.now().isoformat()))


def save_rejected_feature(
    session_id: str,
    feature_name: str,
    reason: str,
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO rejected_features
                (workspace_id, session_id, feature_name, rejection_reason, rejected_at)
            VALUES (?, ?, ?, ?, ?)
        """, (workspace_id, session_id, feature_name, reason, datetime.now().isoformat()))


def get_past_approved_features(
    limit: int = 50,
    workspace_id: str = "default",
) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM approved_features WHERE workspace_id = ? ORDER BY approved_at DESC LIMIT ?",
            (workspace_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


# ─── PRD Operations ──────────────────────────────────────────────────────────

def save_prd(
    session_id: str,
    feature_name: str,
    priority: str,
    prd_data: Dict,
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO prds (workspace_id, session_id, feature_name, priority, prd_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (workspace_id, session_id, feature_name, priority, json.dumps(prd_data), datetime.now().isoformat()))
        conn.execute("""
            UPDATE approved_features SET prd_generated = 1
            WHERE workspace_id = ? AND session_id = ? AND feature_name = ?
        """, (workspace_id, session_id, feature_name))


def list_prds(
    limit: int = 20,
    workspace_id: str = "default",
) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, workspace_id, session_id, feature_name, priority, prd_json, created_at "
            "FROM prds WHERE workspace_id = ? ORDER BY created_at DESC LIMIT ?",
            (workspace_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


# ─── Sprint Operations ────────────────────────────────────────────────────────

def save_sprint_plan(
    session_id: str,
    sprint_name: str,
    sprint_data: Dict,
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO sprint_plans (workspace_id, session_id, sprint_name, sprint_json, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (workspace_id, session_id, sprint_name, json.dumps(sprint_data), datetime.now().isoformat()))


# ─── Error Log Operations ─────────────────────────────────────────────────────

def save_error_log(
    agent_name: str,
    session_id: str,
    error_message: str,
    retry_count: int = 0,
    status: str = "failed",
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO error_logs
                (workspace_id, timestamp, agent_name, session_id, error_message, retry_count, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (workspace_id, datetime.now().isoformat(), agent_name, session_id, str(error_message)[:2000], retry_count, status))


def get_error_logs(
    session_id: Optional[str] = None,
    limit: int = 50,
    workspace_id: str = "default",
) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        if session_id:
            rows = conn.execute(
                "SELECT * FROM error_logs WHERE workspace_id = ? AND session_id = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (workspace_id, session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM error_logs WHERE workspace_id = ? ORDER BY timestamp DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]


# ─── Decision Log ─────────────────────────────────────────────────────────────

def save_decision(
    session_id: str,
    decision_type: str,
    decision_text: str,
    made_by: str = "PM",
    workspace_id: str = "default",
) -> None:
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO product_decisions
                (workspace_id, session_id, decision_type, decision_text, made_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (workspace_id, session_id, decision_type, decision_text, made_by, datetime.now().isoformat()))


# ─── Workspace Backup & Recovery ──────────────────────────────────────────────

def export_workspace_backup(workspace_id: str = "default") -> Dict[str, Any]:
    """Export all data belonging to `workspace_id` as a JSON-serializable dict."""
    with get_connection() as conn:
        backup: Dict[str, Any] = {
            "schema_version": 2,
            "workspace_id": workspace_id,
            "exported_at": datetime.now().isoformat(),
            "tables": {},
        }
        for table in _TABLES_WITH_WORKSPACE:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE workspace_id = ?", (workspace_id,)
            ).fetchall()
            backup["tables"][table] = [dict(r) for r in rows]
        return backup


def restore_workspace_backup(
    backup_data: Dict[str, Any],
    target_workspace_id: str = "default",
) -> Dict[str, int]:
    """Restore workspace records from a backup dict into `target_workspace_id`."""
    tables = backup_data.get("tables", {})
    counts: Dict[str, int] = {}

    with get_connection() as conn:
        for row in tables.get("sessions", []):
            if _use_postgres():
                conn.execute(
                    "INSERT INTO sessions (session_id, workspace_id, product_name, created_at, status, state_json) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (session_id) DO UPDATE SET "
                    "workspace_id = EXCLUDED.workspace_id, product_name = EXCLUDED.product_name, "
                    "created_at = EXCLUDED.created_at, status = EXCLUDED.status, state_json = EXCLUDED.state_json",
                    (
                        row["session_id"],
                        target_workspace_id,
                        row["product_name"],
                        row["created_at"],
                        row.get("status", "active"),
                        row.get("state_json"),
                    ),
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO sessions (session_id, workspace_id, product_name, created_at, status, state_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        row["session_id"],
                        target_workspace_id,
                        row["product_name"],
                        row["created_at"],
                        row.get("status", "active"),
                        row.get("state_json"),
                    ),
                )
            counts["sessions"] = counts.get("sessions", 0) + 1

        for row in tables.get("approved_features", []):
            conn.execute(
                "INSERT INTO approved_features (workspace_id, session_id, feature_name, priority, priority_score, reason, approved_at, prd_generated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    target_workspace_id,
                    row.get("session_id"),
                    row["feature_name"],
                    row["priority"],
                    row.get("priority_score"),
                    row.get("reason"),
                    row["approved_at"],
                    row.get("prd_generated", 0),
                ),
            )
            counts["approved_features"] = counts.get("approved_features", 0) + 1

        for row in tables.get("prds", []):
            conn.execute(
                "INSERT INTO prds (workspace_id, session_id, feature_name, priority, prd_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    target_workspace_id,
                    row.get("session_id"),
                    row["feature_name"],
                    row.get("priority"),
                    row["prd_json"],
                    row["created_at"],
                ),
            )
            counts["prds"] = counts.get("prds", 0) + 1

        for row in tables.get("sprint_plans", []):
            conn.execute(
                "INSERT INTO sprint_plans (workspace_id, session_id, sprint_name, sprint_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    target_workspace_id,
                    row.get("session_id"),
                    row["sprint_name"],
                    row["sprint_json"],
                    row["created_at"],
                ),
            )
            counts["sprint_plans"] = counts.get("sprint_plans", 0) + 1

        for row in tables.get("product_decisions", []):
            conn.execute(
                "INSERT INTO product_decisions (workspace_id, session_id, decision_type, decision_text, made_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    target_workspace_id,
                    row.get("session_id"),
                    row["decision_type"],
                    row["decision_text"],
                    row.get("made_by", "PM"),
                    row["created_at"],
                ),
            )
            counts["product_decisions"] = counts.get("product_decisions", 0) + 1

    return counts
