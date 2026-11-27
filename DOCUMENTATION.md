# 📘 SprintCraft (AI Product Manager) — Technical Documentation

---

## 👨‍💻 Project Creator & Maintainer
- **Creator / Developer:** **Pranav Mehra**
- **GitHub:** [@pranavmehra003-sketch](https://github.com/pranavmehra003-sketch)
- **Email:** [pranavmehra003@gmail.com](mailto:pranavmehra003@gmail.com)
- **Repository:** [https://github.com/pranavmehra003-sketch/AI-Product-Manager](https://github.com/pranavmehra003-sketch/AI-Product-Manager)
- **Live Cloud Deployment:** [https://sprint-craft.streamlit.app](https://sprint-craft.streamlit.app)

---

## 🎯 1. System Architecture

SprintCraft is a multi-agent product management pipeline orchestrated by `agents/orchestrator.py`:

1. **Parallel Analysis Phase (`ThreadPoolExecutor` + `contextvars.copy_context()`):**
   - `feedback_agent.py`: Clusters customer feedback into issues, feature requests, and sentiment.
   - `competitor_agent.py`: Fetches live web results via `ddgs` (`tools/search_tool.py`) using the dynamic current year (`datetime.now().year`), attaches source URLs & retrieval timestamps, and distinguishes `mixed` (web + AI) from `ai_inferred` provenance.
   - `analytics_agent.py`: Evaluates feature DAU/MAU, error rates, and retention/churn trends.
2. **Prioritization Phase (`prioritization_agent.py`):**
   - Combines available upstream outputs using the 5-factor weighted formula. Fails honestly if all upstream agents failed.
3. **Human-in-the-Loop Checkpoint (`ui/app.py`):**
   - PM reviews, selects/deselects, and approves features before PRD generation.
4. **PRD Generation Phase (`prd_agent.py` + `rag/retriever.py`):**
   - Queries ChromaDB for similar past PRDs and generates a 14-section `PRDDocument`.
5. **Sprint Planning & Roadmap (`sprint_agent.py`, `roadmap_agent.py`):**
   - Breaks approved features/PRDs into team tasks within story-point capacity, and generates a Now/Next/Later quarterly roadmap on demand.

### Honest Status Propagation
Every agent returns `AgentResult(status="success" | "simulated" | "error", source="ai" | "simulation" | "error")`.
- Simulation fallback is **OFF by default** (`allow_simulation_fallback=False`).
- Real API errors are logged to `error_logs` and displayed as `error` without masking them as AI success.
- When the user explicitly enables Demo Simulation Fallback, simulated outputs are labeled `simulated` (`🧪 (Demo)`).

---

## 🛠️ 2. AI Integration & Provider Configuration

Implemented in `tools/openai_tool.py`:
- **Gemini SDK:** Migrated from deprecated `google-generativeai` to **`google-genai`** (`from google import genai`, `from google.genai import types`).
- **Default Gemini Model:** `gemini-3.8-flash` (deprecated `gemini-1.5-*`, `gemini-2.0-*`, and `gemini-2.5-flash` env values are automatically normalized to `gemini-3.8-flash`).
- **OpenAI Fallback:** `gpt-4o-mini` via `openai` SDK.
- **Safety Settings:** Enforces `BLOCK_MEDIUM_AND_ABOVE` across Harassment, Hate Speech, Sexually Explicit, and Dangerous Content (`types.SafetySetting`).
- **Retry Policy:** Exponential backoff + jitter up to 3 attempts **only** on transient errors (429, 500/502/503/504, timeouts). Auth/400/safety errors fail fast on attempt 1.
- **Per-Session Isolation:** User-entered API keys are stored in `st.session_state` and passed via `LLMConfig` + `contextvars.ContextVar` — **never** written to global `os.environ`.

### Environment Variables (`.env` / Streamlit Secrets)
| Variable | Purpose | Default |
|---|---|---|
| `GOOGLE_API_KEY` / `GEMINI_API_KEY` | Google Gemini API key | *(none)* |
| `GEMINI_MODEL` | Gemini model ID | `gemini-3.8-flash` |
| `OPENAI_API_KEY` | OpenAI API key (alternative) | *(none)* |
| `OPENAI_MODEL` | OpenAI model ID | `gpt-4o-mini` |
| `LLM_PROVIDER` | Force `"gemini"` or `"openai"` | Auto-detect |
| `DB_PATH` | SQLite database path | `./data/product_manager.db` |
| `CHROMA_PATH` | ChromaDB persistence path | `./data/chroma_db` |
| `DATABASE_URL` | Optional external DB URL (to bypass cloud ephemeral disk) | *(unset)* |

---

## 🔒 3. Security Architecture

1. **API Key Isolation:** `LLMConfig` + `contextvars` isolate keys per session/thread; `os.environ` is never mutated by UI inputs.
2. **Workspace Isolation:** Every database table is scoped by `workspace_id` (random per session or derived via SHA-256 of an optional user passphrase). Users cannot view another workspace's sessions, PRDs, or error logs.
3. **HTML Sanitization:** `ui/components.py` (`safe_html`) escapes all user and LLM strings via `html.escape(..., quote=True)` before rendering HTML cards/banners.
4. **Secret Hygiene:** `.env` and `.streamlit/secrets.toml` are excluded via `.gitignore`.

---

## 🗄️ 4. Database Schema & Persistence

Managed by `tools/database_tool.py` (dual-backend: **PostgreSQL** via `psycopg` when `DATABASE_URL` is configured, or **SQLite WAL** with `busy_timeout=30000` locally) and `memory/long_term.py`:

| Table | Key Columns | Purpose |
|---|---|---|
| `sessions` | `session_id (PK)`, `workspace_id`, `product_name`, `created_at`, `status`, `state_json` | Full serialized `OrchestratorState` |
| `approved_features` | `id (PK)`, `workspace_id`, `session_id`, `feature_name`, `priority`, `priority_score`, `prd_generated` | PM-approved features |
| `rejected_features` | `id (PK)`, `workspace_id`, `session_id`, `feature_name`, `rejection_reason` | Rejected features |
| `prds` | `id (PK)`, `workspace_id`, `session_id`, `feature_name`, `priority`, `prd_json` | Generated 14-section PRDs |
| `sprint_plans` | `id (PK)`, `workspace_id`, `session_id`, `sprint_name`, `sprint_json` | Sprint plans & tasks |
| `error_logs` | `id (PK)`, `workspace_id`, `timestamp`, `agent_name`, `session_id`, `error_message`, `status` | Agent & LLM failures |
| `product_decisions` | `id (PK)`, `workspace_id`, `session_id`, `decision_type`, `decision_text`, `made_by` | Audit log of PM approvals |

All tables are indexed on `workspace_id` (`idx_<table>_workspace`).

### Backup & Recovery
The **Session History & Workspace Backup** tab provides one-click JSON export (`export_workspace_backup`) and restore (`restore_workspace_backup`) for any workspace.

---

## 🧪 5. Testing & Performance Report

### Unit & Integration Tests (`pytest -v tests/`)
Executed against `tests/test_llm_and_security.py` and `tests/test_agents_and_workflow.py` (**12 passed, 0 failed**):
- **Passed (12/12):**
  - Default & deprecated-model normalization to `gemini-3.8-flash`
  - Concurrent cross-thread `LLMConfig` API key isolation (0 leaks, global `os.environ` untouched)
  - Transient vs non-transient error retry classification (401 fails fast on attempt 1)
  - JSON extraction (raw, fenced, prose-wrapped, invalid rejection)
  - `safe_html` XSS payload escaping
  - SQLite `workspace_id` isolation & backup/restore roundtrip
  - PostgreSQL (`DATABASE_URL` + `psycopg`) dual-backend routing & `?` → `%s` placeholder translation
  - Individual execution of all 7 agents (`feedback`, `competitor`, `analytics`, `prioritization`, `prd`, `sprint`, `roadmap`)
  - Dynamic current-year competitor search (zero hardcoded `2024`) + source URLs + provenance
  - Orchestrator honest error propagation (`allow_simulation_fallback=False`) and explicit simulation labeling (`allow_simulation_fallback=True`)
  - **Live Google Gemini 3.8 Flash (`google-genai`) integration test (`test_live_gemini_feedback_agent`)**: **PASSED**
- **Live DuckDuckGo (`ddgs`) Check:** Verified live 2026 search returning URLs and UTC timestamps.

### Controlled Concurrency & Load Test (`tests/load_test.py`)
Simulates 100, 500, and 1,000 concurrent users exercising `LLMConfig` context isolation + SQLite WAL reads/writes (with mocked 5ms LLM I/O):

| Concurrent Users | Successes | Failures | Error Rate | Key/Data Leaks | Total Time | Throughput | p50 | p95 | p99 |
|---|---|---|---|---|---|---|---|---|---|
| **100** | 100 | 0 | 0.0% | **0** | 1.575s | 63.5 req/s | 377.37 ms | 1004.29 ms | 1414.95 ms |
| **500** | 500 | 0 | 0.0% | **0** | 3.533s | 141.51 req/s | 551.92 ms | 1431.26 ms | 2290.13 ms |
| **1,000** | 1,000 | 0 | 0.0% | **0** | 6.887s | 145.2 req/s | 563.66 ms | 1146.6 ms | 2434.18 ms |

*Note: This controlled load test measures Python thread-safety, `contextvars` isolation, and SQLite WAL concurrency with mocked 5ms LLM latency. End-to-end throughput under real LLM traffic is bounded by external Gemini/OpenAI API rate limits and Streamlit Community Cloud container resources.*

---

## ⚠️ 6. Known Issues & Limitations

1. **Streamlit Community Cloud Ephemeral Storage:** Without an external `DATABASE_URL` (e.g., managed PostgreSQL/Supabase), local SQLite and ChromaDB files on Streamlit Cloud can reset when the container restarts or redeploys. Use the built-in **Workspace Backup (JSON)** download/restore in the UI.
2. **External LLM Availability:** Live Gemini calls depend on Google API availability and quota (e.g., `503 UNAVAILABLE` during high demand).
3. **DuckDuckGo Rate Limits:** `ddgs` is free and keyless, so heavy automated querying may be throttled by DuckDuckGo, causing Competitor Agent to fall back to `ai_inferred` provenance.
4. **Local Python Environment:** In the local dev environment where `chromadb` is not installed, `ProductRetriever` degrades gracefully to empty RAG context (`No similar PRDs found`).
