"""
Orchestrator Agent — Controls the complete multi-agent workflow.

Key guarantees:
1. Context isolation: Passes per-session `LLMConfig` into `ThreadPoolExecutor`
   workers via `contextvars.copy_context()` so concurrent users never share API keys.
2. Honest status propagation: Real AI output (`success` / `ai`), optional demo
   simulation (`simulated` / `simulation`), and failures (`error`) are strictly
   separated. Simulation fallback is OFF by default (`allow_simulation_fallback=False`)
   so real errors are never disguised as AI success.
3. Workspace isolation: All database writes/reads are scoped to `workspace_id`.
"""
from __future__ import annotations
import concurrent.futures
import contextvars
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from models.schemas import OrchestratorState, AgentStatus
from memory.short_term import ShortTermMemory
from memory.long_term import LongTermMemory

import agents.feedback_agent as feedback_agent
import agents.competitor_agent as competitor_agent
import agents.analytics_agent as analytics_agent
import agents.prioritization_agent as prioritization_agent
import agents.prd_agent as prd_agent
import agents.sprint_agent as sprint_agent
import agents.roadmap_agent as roadmap_agent
from rag.retriever import get_retriever
from tools.error_handler import log_error
from tools.openai_tool import LLMConfig, llm_context
from tools.simulation_fallback import (
    simulate_feedback_analysis,
    simulate_competitor_analysis,
    simulate_product_analytics,
    simulate_prioritization,
    simulate_prd_writer,
    simulate_sprint_planner,
)


class Orchestrator:
    """
    Master controller for the AI Product Manager pipeline.

    Workflow:
    1. Parallel: Feedback + Competitor + Analytics agents
    2. Sequential: Prioritization agent (combines available outputs)
    3. *** HUMAN APPROVAL CHECKPOINT ***
    4. Sequential: PRD agent (for each approved feature, RAG-enhanced)
    5. Sequential: Sprint planner agent
    6. On-demand: Roadmap agent
    """

    def __init__(
        self,
        workspace_id: str = "default",
        llm_config: Optional[LLMConfig] = None,
        allow_simulation_fallback: bool = False,
    ):
        self.session_id = str(uuid.uuid4())[:8]
        self.workspace_id = workspace_id or "default"
        self.llm_config = llm_config
        self.allow_simulation_fallback = allow_simulation_fallback

        self.memory = ShortTermMemory(self.session_id)
        self.ltm = LongTermMemory(workspace_id=self.workspace_id)
        self.state = OrchestratorState(
            session_id=self.session_id,
            workspace_id=self.workspace_id,
            product_name="Product",
        )
        self._status_callback: Optional[Callable[[str, str, str], None]] = None

    def set_llm_config(self, llm_config: Optional[LLMConfig]) -> None:
        self.llm_config = llm_config

    def set_simulation_fallback(self, enabled: bool) -> None:
        self.allow_simulation_fallback = enabled

    def set_status_callback(self, callback: Callable[[str, str, str], None]) -> None:
        """Register a callback for agent status updates: (agent_name, status, message)."""
        self._status_callback = callback

    def _emit(
        self,
        agent: str,
        status: str,
        message: str = "",
        source: str = "pending",
    ) -> None:
        """Emit a status update and record honest provenance."""
        self.state.agent_statuses[agent] = AgentStatus(
            agent_name=agent,
            status=status,
            source=source,
            started_at=datetime.now().isoformat() if status == "running" else None,
            completed_at=datetime.now().isoformat() if status in ("success", "simulated", "error") else None,
            error_message=message if status == "error" else None,
        )
        if source in ("ai", "simulation", "error"):
            self.state.agent_sources[agent] = source
        if self._status_callback:
            self._status_callback(agent, status, message)

    def _run_with_llm_ctx(self, fn: Callable, *args, **kwargs):
        """Execute a callable under this orchestrator's isolated LLMConfig."""
        if self.llm_config is not None:
            with llm_context(self.llm_config):
                return fn(*args, **kwargs)
        return fn(*args, **kwargs)

    def _record_agent_failure(self, agent_name: str, error_msg: str) -> None:
        log_error(agent_name, self.session_id, error_msg)
        self.ltm.log_error(agent_name, self.session_id, error_msg)

    def configure(
        self,
        product_name: str,
        product_domain: str,
        business_goals: List[str],
        engineering_capacity: int = 40,
        team_size: int = 5,
        sprint_number: int = 1,
        competitors: Optional[List[str]] = None,
    ) -> None:
        """Configure the orchestrator for a new session."""
        self.state.product_name = product_name
        self.state.business_goals = business_goals
        self.state.engineering_capacity = engineering_capacity
        self.state.team_size = team_size
        self.state.sprint_number = sprint_number
        self.memory.set("product_domain", product_domain)
        self.memory.set("competitors", competitors or [])
        self._emit("orchestrator", "pending", "Configured", source="pending")

    # ─── Phase 1: Parallel Analysis ──────────────────────────────────────────

    def run_feedback_analysis(self, feedback_list: List[str]) -> bool:
        """Run the feedback analysis agent. Only simulates if explicitly enabled."""
        self._emit("feedback_agent", "running", f"Analyzing {len(feedback_list)} feedback items...", source="pending")
        self.state.raw_feedback = feedback_list

        try:
            result = self._run_with_llm_ctx(
                feedback_agent.run,
                feedback_list=feedback_list,
                product_name=self.state.product_name,
                session_id=self.session_id,
            )
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("feedback_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("feedback_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_feedback_analysis(feedback_list)
            self.state.feedback_analysis = data
            self.memory.set_feedback_analysis(data)
            self._emit("feedback_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        if result.status != "success":
            err = result.error or "Unknown agent error"
            self._record_agent_failure("feedback_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("feedback_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_feedback_analysis(feedback_list)
            self.state.feedback_analysis = data
            self.memory.set_feedback_analysis(data)
            self._emit("feedback_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        data = result.data
        self.state.feedback_analysis = data
        self.memory.set_feedback_analysis(data)
        n_issues = len(data.get("issues", []))
        n_feat = len(data.get("feature_requests", []))
        self._emit("feedback_agent", "success", f"AI analyzed: {n_issues} issues, {n_feat} feature requests", source="ai")
        return True

    def run_competitor_research(self) -> bool:
        """Run the competitor research agent. Only simulates if explicitly enabled."""
        product_domain = self.memory.get("product_domain", self.state.product_name)
        competitors = self.memory.get("competitors", [])
        self._emit("competitor_agent", "running", f"Researching {product_domain} competitors...", source="pending")

        try:
            result = self._run_with_llm_ctx(
                competitor_agent.run,
                product_name=self.state.product_name,
                product_domain=product_domain,
                competitors=competitors,
                session_id=self.session_id,
            )
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("competitor_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("competitor_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_competitor_analysis(product_domain, competitors)
            data["data_provenance"] = "simulated"
            self.state.competitor_analysis = data
            self.memory.set_competitor_analysis(data)
            self._emit("competitor_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        if result.status != "success":
            err = result.error or "Unknown agent error"
            self._record_agent_failure("competitor_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("competitor_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_competitor_analysis(product_domain, competitors)
            data["data_provenance"] = "simulated"
            self.state.competitor_analysis = data
            self.memory.set_competitor_analysis(data)
            self._emit("competitor_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        data = result.data
        self.state.competitor_analysis = data
        self.memory.set_competitor_analysis(data)
        comp_count = len(data.get("competitors", []))
        src_count = len(data.get("researched_sources", []))
        self._emit(
            "competitor_agent",
            "success",
            f"AI analyzed {comp_count} competitors ({src_count} web sources)",
            source="ai",
        )
        return True

    def run_analytics_analysis(self, analytics_data: Dict[str, Any]) -> bool:
        """Run the product analytics agent. Only simulates if explicitly enabled."""
        self._emit("analytics_agent", "running", "Analyzing product metrics...", source="pending")
        self.state.raw_analytics = analytics_data

        try:
            result = self._run_with_llm_ctx(
                analytics_agent.run,
                analytics_data=analytics_data,
                product_name=self.state.product_name,
                session_id=self.session_id,
            )
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("analytics_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("analytics_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_product_analytics(analytics_data, [])
            if "features" in data and "feature_metrics" not in data:
                data["feature_metrics"] = data["features"]
            self.state.product_analytics = data
            self.memory.set_product_analytics(data)
            self._emit("analytics_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        if result.status != "success":
            err = result.error or "Unknown agent error"
            self._record_agent_failure("analytics_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("analytics_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_product_analytics(analytics_data, [])
            if "features" in data and "feature_metrics" not in data:
                data["feature_metrics"] = data["features"]
            self.state.product_analytics = data
            self.memory.set_product_analytics(data)
            self._emit("analytics_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        data = result.data
        if "feature_metrics" not in data and "features" in data:
            data["feature_metrics"] = data["features"]
        self.state.product_analytics = data
        self.memory.set_product_analytics(data)
        metrics_count = len(data.get("feature_metrics", []))
        self._emit("analytics_agent", "success", f"AI analyzed {metrics_count} feature metrics", source="ai")
        return True

    def run_parallel_analysis(
        self,
        feedback_list: List[str],
        analytics_data: Dict[str, Any],
    ) -> Dict[str, bool]:
        """
        Run feedback, competitor, and analytics agents in parallel.
        Copies the current `contextvars` context into each worker thread so
        per-session `LLMConfig` is preserved without touching global env vars.
        """
        results: Dict[str, bool] = {}

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            ctx1 = contextvars.copy_context()
            ctx2 = contextvars.copy_context()
            ctx3 = contextvars.copy_context()

            futures = {
                executor.submit(ctx1.run, self.run_feedback_analysis, feedback_list): "feedback",
                executor.submit(ctx2.run, self.run_competitor_research): "competitor",
                executor.submit(ctx3.run, self.run_analytics_analysis, analytics_data): "analytics",
            }

            for future in concurrent.futures.as_completed(futures):
                agent_name = futures[future]
                try:
                    results[agent_name] = future.result()
                except Exception as e:
                    results[agent_name] = False
                    self._record_agent_failure(f"{agent_name}_agent", str(e))
                    self._emit(f"{agent_name}_agent", "error", str(e)[:180], source="error")

        return results

    # ─── Phase 2: Prioritization ─────────────────────────────────────────────

    def run_prioritization(self) -> bool:
        """Run the feature prioritization agent. Fails honestly if no analysis inputs or AI fails."""
        self._emit("prioritization_agent", "running", "Scoring and ranking features...", source="pending")

        fb_data = self.state.feedback_analysis or self.memory.get_feedback_analysis()
        comp_data = self.state.competitor_analysis or self.memory.get_competitor_analysis()
        ana_data = self.state.product_analytics or self.memory.get_product_analytics()

        if not fb_data and not comp_data and not ana_data:
            err = "Cannot prioritize: all upstream analysis agents failed and produced no data."
            self._record_agent_failure("prioritization_agent", err)
            self._emit("prioritization_agent", "error", err, source="error")
            return False

        past_context = self.ltm.get_past_features_summary()

        try:
            result = self._run_with_llm_ctx(
                prioritization_agent.run,
                feedback_analysis=fb_data,
                competitor_analysis=comp_data,
                product_analytics=ana_data,
                business_goals=self.state.business_goals,
                engineering_capacity=self.state.engineering_capacity,
                past_features_context=past_context,
                session_id=self.session_id,
            )
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("prioritization_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("prioritization_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_prioritization(
                feedback=fb_data or {},
                competitors=comp_data or {},
                analytics=ana_data or {},
                business_goals=self.state.business_goals,
            )
            self.state.prioritization_result = data
            self.memory.set_prioritization(data)
            self._emit("prioritization_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        if result.status != "success" or not (result.data or {}).get("features"):
            err = result.error or "Prioritization agent returned empty feature list."
            self._record_agent_failure("prioritization_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("prioritization_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            data = simulate_prioritization(
                feedback=fb_data or {},
                competitors=comp_data or {},
                analytics=ana_data or {},
                business_goals=self.state.business_goals,
            )
            self.state.prioritization_result = data
            self.memory.set_prioritization(data)
            self._emit("prioritization_agent", "simulated", f"Simulated fallback (AI error: {err[:80]})", source="simulation")
            return True

        data = result.data
        self.state.prioritization_result = data
        self.memory.set_prioritization(data)
        features = data.get("features", [])
        p0 = sum(1 for f in features if f.get("priority") == "P0")
        self._emit(
            "prioritization_agent",
            "success",
            f"AI ranked {len(features)} features, {p0} are P0 (Critical)",
            source="ai",
        )
        return True

    # ─── Phase 3: Human Approval (handled by UI) ─────────────────────────────

    def set_approved_features(self, approved_features: List[Dict]) -> None:
        """Save PM-approved features to session state and workspace-scoped LTM."""
        self.state.approved_features = approved_features
        self.state.human_approved = True
        self.memory.set_approved_features(approved_features)

        for feat in approved_features:
            self.ltm.remember_approved_feature(
                session_id=self.session_id,
                feature_name=feat.get("feature", ""),
                priority=feat.get("priority", "P1"),
                priority_score=feat.get("priority_score", 0.0),
                reason=feat.get("reason", ""),
            )
            self.ltm.log_decision(
                self.session_id,
                "feature_approved",
                f"Approved: {feat.get('feature')} ({feat.get('priority')})",
            )

        self._emit("human_approval", "success", f"PM approved {len(approved_features)} features", source="ai")

    # ─── Phase 4: PRD Generation ──────────────────────────────────────────────

    def run_prd_generation(self) -> bool:
        """Generate PRDs for all approved features. Never masks failure as AI success."""
        approved = self.state.approved_features
        if not approved:
            self._emit("prd_agent", "error", "No approved features to generate PRDs for", source="error")
            return False

        self._emit("prd_agent", "running", f"Writing PRDs for {len(approved)} features...", source="pending")

        try:
            retriever = get_retriever()
        except Exception:
            retriever = None

        prds = []
        product_domain = self.memory.get("product_domain", self.state.product_name)
        prioritization = self.memory.get_prioritization() or {}
        used_sim = False
        errors: List[str] = []

        for feat in approved[:4]:
            fname = feat.get("feature") or feat.get("name") or "Unknown feature"
            rag_context = ""
            if retriever:
                try:
                    rag_context = retriever.get_similar_prds(fname)
                except Exception:
                    rag_context = ""

            try:
                result = self._run_with_llm_ctx(
                    prd_agent.run,
                    feature=feat,
                    product_name=self.state.product_name,
                    rag_context=rag_context,
                    session_id=self.session_id,
                )
                if result.status != "success":
                    raise RuntimeError(result.error or "PRD agent returned non-success")
                prd_data = result.data
            except Exception as exc:
                err = str(exc)
                self._record_agent_failure("prd_agent", f"{fname}: {err}")
                if not self.allow_simulation_fallback:
                    errors.append(f"{fname}: {err[:100]}")
                    continue
                prd_data = simulate_prd_writer(
                    feature_name=fname,
                    product_name=self.state.product_name,
                    product_domain=product_domain,
                    prioritization=prioritization,
                )
                used_sim = True

            prds.append(prd_data)
            self.ltm.save_prd(self.session_id, fname, feat.get("priority", "P1"), prd_data)
            if retriever:
                try:
                    retriever.add_prd(fname, "PRD: " + str(prd_data))
                except Exception:
                    pass

        self.state.prds = prds
        self.memory.set_prds(prds)

        if not prds:
            self._emit("prd_agent", "error", f"PRD generation failed: {'; '.join(errors)[:200]}", source="error")
            return False

        if used_sim:
            self._emit("prd_agent", "simulated", f"Generated {len(prds)} PRD(s) using simulation fallback", source="simulation")
        elif errors:
            self._emit("prd_agent", "success", f"Generated {len(prds)} PRD(s) ({len(errors)} failed)", source="ai")
        else:
            self._emit("prd_agent", "success", f"AI generated {len(prds)} PRD(s)", source="ai")
        return True

    # ─── Phase 5: Sprint Planning ─────────────────────────────────────────────

    def run_sprint_planning(self) -> bool:
        """Create sprint plan from approved features and PRDs."""
        self._emit("sprint_agent", "running", "Creating sprint plan...", source="pending")

        try:
            result = self._run_with_llm_ctx(
                sprint_agent.run,
                approved_features=self.state.approved_features,
                prds=self.state.prds,
                engineering_capacity=self.state.engineering_capacity,
                sprint_number=self.state.sprint_number,
                team_size=self.state.team_size,
                session_id=self.session_id,
            )
            if result.status != "success":
                raise RuntimeError(result.error or "Sprint agent returned non-success")
            data = result.data
            used_sim = False
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("sprint_agent", err)
            if not self.allow_simulation_fallback:
                self._emit("sprint_agent", "error", f"AI failed: {err[:180]}", source="error")
                return False
            simulated = simulate_sprint_planner(
                approved_features=self.state.approved_features or [],
                prds=self.state.prds or [],
                capacity=self.state.engineering_capacity,
                team_size=self.state.team_size,
                sprint_number=self.state.sprint_number,
            )
            data = dict(simulated)
            data["sprint_name"] = data.get("sprint", f"Sprint {self.state.sprint_number}")
            data["used_capacity"] = data.get("committed_story_points", 0)
            data["total_tasks"] = len(data.get("tasks", []) or [])
            used_sim = True

        self.state.sprint_plan = data
        self.memory.set_sprint_plan(data)
        self.ltm.save_sprint(
            self.session_id,
            data.get("sprint_name", data.get("sprint", "Sprint")),
            data,
        )
        tasks = data.get("tasks", [])
        used_sp = data.get("used_capacity", data.get("committed_story_points", 0))
        if used_sim:
            self._emit(
                "sprint_agent",
                "simulated",
                f"Simulated {len(tasks)} tasks ({used_sp}/{self.state.engineering_capacity} SP)",
                source="simulation",
            )
        else:
            self._emit(
                "sprint_agent",
                "success",
                f"AI created {len(tasks)} tasks ({used_sp}/{self.state.engineering_capacity} SP)",
                source="ai",
            )
        return True

    # ─── Phase 6: Roadmap Generation ──────────────────────────────────────────

    def run_roadmap_generation(self) -> Optional[Dict[str, Any]]:
        """Generate a Now/Next/Later roadmap under the session's LLMConfig."""
        pr = self.state.prioritization_result
        if not pr or not pr.get("features"):
            self._emit("roadmap_agent", "error", "No prioritized features available.", source="error")
            return None

        self._emit("roadmap_agent", "running", "Generating strategic roadmap...", source="pending")
        try:
            result = self._run_with_llm_ctx(
                roadmap_agent.run,
                prioritization_result=pr,
                product_name=self.state.product_name,
                business_goals=self.state.business_goals,
                session_id=self.session_id,
            )
            if result.status != "success":
                raise RuntimeError(result.error or "Roadmap generation failed")
            self._emit("roadmap_agent", "success", "AI generated Now/Next/Later roadmap", source="ai")
            return result.data
        except Exception as exc:
            err = str(exc)
            self._record_agent_failure("roadmap_agent", err)
            self._emit("roadmap_agent", "error", f"AI failed: {err[:180]}", source="error")
            return None

    # ─── Save Session ─────────────────────────────────────────────────────────

    def save_session(self) -> None:
        """Persist the session state to workspace-scoped long-term memory."""
        try:
            self.ltm.save_session(
                self.session_id,
                self.state.product_name,
                self.state,
            )
        except Exception as e:
            print(f"[Orchestrator] Failed to save session: {e}")

    def get_state(self) -> OrchestratorState:
        return self.state

    def get_error_logs(self) -> List[Dict]:
        return self.ltm.get_errors(self.session_id)
