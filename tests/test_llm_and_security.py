"""
Unit & Security Tests:
1. Per-session LLMConfig & API key isolation across concurrent threads.
2. HTML XSS sanitization (safe_html).
3. Retry classification (transient vs non-transient errors) & JSON extraction.
4. Workspace data isolation, backup, and restore in SQLite.
"""
from __future__ import annotations
import concurrent.futures
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.openai_tool import (
    LLMConfig,
    llm_context,
    get_active_provider,
    get_gemini_model_name,
    _resolve_keys,
    _is_transient_error,
    _extract_json,
    chat_completion,
)
from tools.database_tool import (
    initialize_database,
    save_session,
    list_sessions,
    save_prd,
    list_prds,
    save_error_log,
    get_error_logs,
    export_workspace_backup,
    restore_workspace_backup,
)
from ui.components import safe_html


def test_default_gemini_model_is_supported(monkeypatch):
    assert get_gemini_model_name() == "gemini-3.8-flash"
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.0-flash")
    assert get_gemini_model_name() == "gemini-3.8-flash"
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    assert get_gemini_model_name() == "gemini-3.8-flash"


def test_api_keys_are_isolated_per_context():
    """User A's API key in thread 1 must never leak to User B in thread 2."""
    cfg_a = LLMConfig(provider="gemini", gemini_api_key="AIza_USER_A_KEY")
    cfg_b = LLMConfig(provider="openai", openai_api_key="sk-USER_B_KEY")

    def worker(cfg: LLMConfig):
        with llm_context(cfg):
            g, o = _resolve_keys()
            prov = get_active_provider()
            return prov, g, o

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        fut_a = ex.submit(worker, cfg_a)
        fut_b = ex.submit(worker, cfg_b)
        res_a = fut_a.result()
        res_b = fut_b.result()

    assert res_a[0] == "gemini"
    assert res_a[1] == "AIza_USER_A_KEY"
    assert res_b[0] == "openai"
    assert res_b[2] == "sk-USER_B_KEY"
    # Verify neither key was written to global os.environ
    assert os.environ.get("GOOGLE_API_KEY") != "AIza_USER_A_KEY"
    assert os.environ.get("OPENAI_API_KEY") != "sk-USER_B_KEY"


def test_transient_vs_non_transient_retry():
    assert _is_transient_error(RuntimeError("429 Resource exhausted")) is True
    assert _is_transient_error(RuntimeError("503 Service Unavailable")) is True
    assert _is_transient_error(RuntimeError("401 Unauthorized invalid_api_key")) is False
    assert _is_transient_error(RuntimeError("400 Invalid argument")) is False

    # Non-transient error must fail fast (1 attempt, not 3)
    calls = {"n": 0}

    def fake_gemini(**kwargs):
        calls["n"] += 1
        raise RuntimeError("401 Unauthorized invalid_api_key")

    cfg = LLMConfig(provider="gemini", gemini_api_key="bad-key")
    with patch("tools.openai_tool._gemini_chat", side_effect=fake_gemini):
        with pytest.raises(RuntimeError):
            chat_completion("sys", "user", max_retries=3, config=cfg)
    assert calls["n"] == 1


def test_extract_json_variants():
    assert _extract_json('{"a": 1}') == {"a": 1}
    assert _extract_json('```json\n{"b": 2}\n```') == {"b": 2}
    assert _extract_json('Here is the result:\n{"c": 3}\nDone.') == {"c": 3}
    with pytest.raises(ValueError):
        _extract_json("not json at all")


def test_html_xss_sanitization():
    payload = '<script>alert("xss")</script><img src=x onerror="steal()">'
    escaped = safe_html(payload)
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert "&quot;" in escaped


def test_workspace_isolation_and_backup_restore(tmp_path, monkeypatch):
    db_file = tmp_path / "test_pm.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    initialize_database()

    save_session("sess_a", "Product A", '{"ok":true}', workspace_id="ws_alpha")
    save_prd("sess_a", "Feature A", "P0", {"feature_name": "Feature A"}, workspace_id="ws_alpha")
    save_error_log("feedback_agent", "sess_a", "Err A", workspace_id="ws_alpha")

    save_session("sess_b", "Product B", '{"ok":true}', workspace_id="ws_beta")
    save_prd("sess_b", "Feature B", "P1", {"feature_name": "Feature B"}, workspace_id="ws_beta")
    save_error_log("prd_agent", "sess_b", "Err B", workspace_id="ws_beta")

    # Alpha cannot see Beta
    alpha_sessions = list_sessions(workspace_id="ws_alpha")
    assert len(alpha_sessions) == 1
    assert alpha_sessions[0]["session_id"] == "sess_a"

    alpha_prds = list_prds(workspace_id="ws_alpha")
    assert len(alpha_prds) == 1
    assert alpha_prds[0]["feature_name"] == "Feature A"

    alpha_errs = get_error_logs(workspace_id="ws_alpha")
    assert len(alpha_errs) == 1
    assert alpha_errs[0]["error_message"] == "Err A"

    # Backup Alpha & restore into Gamma
    backup = export_workspace_backup(workspace_id="ws_alpha")
    counts = restore_workspace_backup(backup, target_workspace_id="ws_gamma")
    assert counts["sessions"] == 1
    assert counts["prds"] == 1
    gamma_sessions = list_sessions(workspace_id="ws_gamma")
    assert len(gamma_sessions) == 1
    assert gamma_sessions[0]["product_name"] == "Product A"


def test_postgres_backend_routing_and_placeholder_translation(monkeypatch):
    from tools.database_tool import _use_postgres, _DualDBCursor, get_storage_backend_info

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db.example.com:5432/sprintcraft")
    assert _use_postgres() is True
    info = get_storage_backend_info()
    assert info["backend"] == "external"
    assert info["persistent_across_restarts"] is True

    executed = []

    class FakeCursor:
        def execute(self, sql, params=()):
            executed.append((sql, params))

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    dual = _DualDBCursor(FakeConn(), is_pg=True)
    dual.execute("SELECT * FROM sessions WHERE session_id = ? AND workspace_id = ?", ("s1", "ws1"))
    assert executed[0][0] == "SELECT * FROM sessions WHERE session_id = %s AND workspace_id = %s"
    assert executed[0][1] == ("s1", "ws1")
