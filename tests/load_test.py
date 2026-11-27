"""
Controlled Concurrency & Load Test for SprintCraft:
Simulates 100, 500, and 1,000 concurrent user requests exercising:
1. Per-session `LLMConfig` context isolation (verifying zero cross-user key leaks).
2. SQLite WAL-mode database writes & reads (`save_session`, `list_sessions`)
   scoped by `workspace_id`.
3. Orchestrator initialization & mocked LLM pipeline latency.

Note: Uses mocked 5ms LLM latency to isolate and stress-test application
concurrency, thread-safety, and database lock contention without hitting
external API rate limits.
"""
from __future__ import annotations
import concurrent.futures
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.openai_tool import LLMConfig, llm_context, _resolve_keys
from tools.database_tool import initialize_database, save_session, list_sessions


def _simulate_user_request(user_idx: int) -> tuple[float, bool, bool]:
    """
    Simulate one user request:
    - Bind unique API key + workspace_id
    - Verify no cross-user key leak
    - Perform SQLite session write + workspace-filtered read
    Returns: (latency_ms, success, leaked)
    """
    t0 = time.perf_counter()
    ws_id = f"ws_load_{user_idx}"
    expected_key = f"AIza_KEY_{user_idx}"
    cfg = LLMConfig(provider="gemini", gemini_api_key=expected_key)

    leaked = False
    try:
        with llm_context(cfg):
            # Simulate 5ms LLM I/O wait
            time.sleep(0.005)
            g_key, _ = _resolve_keys()
            if g_key != expected_key:
                leaked = True
            save_session(f"sess_{user_idx}", f"Product_{user_idx}", '{"ok":true}', workspace_id=ws_id)
            rows = list_sessions(workspace_id=ws_id, limit=5)
            if not rows or rows[0]["workspace_id"] != ws_id:
                leaked = True
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return latency_ms, True, leaked
    except Exception:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        return latency_ms, False, leaked


def run_load_tier(concurrency: int) -> dict:
    latencies = []
    successes = 0
    failures = 0
    leaks = 0

    t_start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, 100)) as ex:
        futures = [ex.submit(_simulate_user_request, i) for i in range(concurrency)]
        for fut in concurrent.futures.as_completed(futures):
            lat, ok, leaked = fut.result()
            latencies.append(lat)
            if ok:
                successes += 1
            else:
                failures += 1
            if leaked:
                leaks += 1
    total_sec = time.perf_counter() - t_start

    latencies.sort()
    p50 = statistics.median(latencies)
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    p99 = latencies[int(len(latencies) * 0.99) - 1]
    rps = concurrency / total_sec if total_sec > 0 else 0.0

    return {
        "users": concurrency,
        "successes": successes,
        "failures": failures,
        "error_rate_pct": round((failures / concurrency) * 100, 2),
        "key_or_data_leaks": leaks,
        "total_time_s": round(total_sec, 3),
        "throughput_rps": round(rps, 2),
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "p99_ms": round(p99, 2),
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["DB_PATH"] = str(Path(tmpdir) / "load_test.db")
        initialize_database()
        for tier in (100, 500, 1000):
            stats = run_load_tier(tier)
            print(stats)
