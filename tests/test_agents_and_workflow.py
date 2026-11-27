"""
Agent & Workflow Integration Tests:
1. Individual tests for all 7 agents (Feedback, Competitor, Analytics,
   Prioritization, PRD, Sprint, Roadmap).
2. Competitor search dynamic current year + source links + provenance check.
3. Orchestrator honest failure propagation (no fake AI success on error).
4. Optional live Gemini 2.5 Flash smoke test when GOOGLE_API_KEY is present.
"""
from __future__ import annotations
from datetime import datetime
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents import (
    feedback_agent,
    competitor_agent,
    analytics_agent,
    prioritization_agent,
    prd_agent,
    sprint_agent,
    roadmap_agent,
)
from agents.orchestrator import Orchestrator
from tools.openai_tool import LLMConfig


def test_all_seven_agents_individually():
    """Verify each of the 7 agents parses, validates, and returns AgentResult."""
    with patch("agents.feedback_agent.chat_json", return_value={
        "total_feedback": 2,
        "overall_sentiment": "Mixed",
        "top_themes": ["Performance"],
        "analysis_summary": "Users report slow exports.",
        "issues": [{
            "category": "Performance", "issue": "Slow CSV export",
            "frequency": 12, "impact": "High", "sentiment": "Negative",
            "sample_quotes": ["CSV takes too long"]
        }],
        "feature_requests": [{
            "feature": "Dark Mode", "frequency": 8, "impact": "Medium", "customer_segment": "all"
        }],
    }):
        fb_res = feedback_agent.run(["Slow CSV", "Need dark mode"], "TestApp", "s1")
        assert fb_res.status == "success"
        assert fb_res.data["total_feedback"] == 2

    with patch("agents.competitor_agent.search_web", return_value=[{
        "title": "CompetitorX Pricing",
        "url": "https://example.com/competitorx",
        "body": "Pricing starts at $20/mo",
        "retrieved_at": "2026-11-28 00:00 UTC",
        "query": "CompetitorX",
    }]), patch("agents.competitor_agent.chat_json", return_value={
        "product_name": "TestApp",
        "analysis_summary": "Grounded in live search.",
        "market_gaps": ["Offline sync"],
        "threats": ["Low-cost entrants"],
        "opportunities": ["Enterprise SSO"],
        "competitors": [{
            "name": "CompetitorX", "strengths": ["Fast UI"],
            "weaknesses": ["No API"], "pricing": "$20/mo", "recent_launches": ["AI Search"]
        }],
        "competitor_features": [],
    }):
        comp_res = competitor_agent.run("TestApp", "analytics", ["CompetitorX"], "s1")
        assert comp_res.status == "success"
        assert comp_res.data["data_provenance"] == "mixed"
        assert len(comp_res.data["researched_sources"]) == 1
        assert comp_res.data["researched_sources"][0]["url"] == "https://example.com/competitorx"

    with patch("agents.analytics_agent.chat_json", return_value={
        "product_name": "TestApp",
        "period": "Q4",
        "overall_dau": 1000,
        "overall_mau": 5000,
        "overall_retention": 62.5,
        "analytics_summary": "Reports have high usage and 4% errors.",
        "high_impact_areas": ["Reports"],
        "risk_areas": ["CSV Export"],
        "feature_metrics": [{
            "feature": "Reports", "usage_percent": 80.0, "error_rate": 4.0,
            "retention_impact": "High", "trend": "Increasing"
        }],
    }):
        ana_res = analytics_agent.run({"features": [{"name": "Reports"}]}, "TestApp", "s1")
        assert ana_res.status == "success"
        assert len(ana_res.data["feature_metrics"]) == 1

    with patch("agents.prioritization_agent.chat_json", return_value={
        "methodology": "Weighted 5-factor",
        "recommendation_summary": "Fix CSV export first.",
        "features": [{
            "feature": "Async CSV Export",
            "description": "Background export worker",
            "customer_impact": 9, "business_value": 8,
            "strategic_alignment": 8, "urgency": 9, "feasibility": 8,
            "priority_score": 8.45, "priority": "P0",
            "reason": "High error rate", "estimated_effort": "1 sprint",
            "dependencies": [], "source": "combined"
        }],
    }):
        pri_res = prioritization_agent.run(
            fb_res.data, comp_res.data, ana_res.data, ["Improve retention"], 40, "", "s1"
        )
        assert pri_res.status == "success"
        assert pri_res.data["p0_count"] == 1

    with patch("agents.prd_agent.chat_json", return_value={
        "feature_name": "Async CSV Export",
        "priority": "P0",
        "problem_statement": "Large CSV exports time out.",
        "background": "12% error rate in analytics.",
        "user_personas": ["Analyst"],
        "user_stories": [{
            "persona": "Analyst", "action": "export 50k rows",
            "benefit": "no timeout", "acceptance_criteria": ["Given 50k rows, When exported, Then succeeds"]
        }],
        "goals": ["Error rate < 0.5%"],
        "non_goals": ["XLSX pivot tables"],
        "functional_requirements": ["FR-1: Async job queue"],
        "non_functional_requirements": ["NFR-1: P95 < 5s"],
        "success_metrics": ["Error rate < 0.5%"],
        "dependencies": ["Worker queue"],
        "risks": ["Queue backlog — Mitigation: autoscaling"],
        "acceptance_criteria": ["Given 50k rows, When exported, Then email link delivered"],
        "technical_considerations": "Use background worker.",
        "timeline_estimate": "1 sprint",
    }):
        prd_res = prd_agent.run(pri_res.data["features"][0], "TestApp", "", "", "s1")
        assert prd_res.status == "success"
        assert prd_res.data["feature_name"] == "Async CSV Export"

    with patch("agents.sprint_agent.chat_json", return_value={
        "sprint_name": "Sprint 1",
        "sprint_number": 1,
        "duration_weeks": 2,
        "total_capacity": 40,
        "used_capacity": 13,
        "sprint_goal": "Ship Async CSV Export",
        "features_covered": ["Async CSV Export"],
        "definition_of_done": ["Tests pass"],
        "risks": ["Redis load"],
        "tasks": [{
            "task": "Build worker", "description": "Queue worker",
            "story_points": 8, "assignee": "Backend Team", "team": "Backend",
            "priority": "Must Have", "dependencies": [], "acceptance_criteria": ["Passes unit tests"]
        }, {
            "task": "E2E tests", "description": "Verify export",
            "story_points": 5, "assignee": "QA Team", "team": "QA",
            "priority": "Must Have", "dependencies": ["Build worker"], "acceptance_criteria": ["CI green"]
        }],
    }):
        spr_res = sprint_agent.run(pri_res.data["features"], [prd_res.data], 40, 1, 5, "s1")
        assert spr_res.status == "success"
        assert spr_res.data["used_capacity"] == 13

    with patch("agents.roadmap_agent.chat_json", return_value={
        "product_name": "TestApp",
        "roadmap_period": f"Q1-Q2 {datetime.now().year}",
        "roadmap_summary": "Reliability first.",
        "now": {"theme": "Stability", "objective": "Fix exports", "features": ["Async CSV Export"], "expected_impact": "Lower churn", "kpis": ["Error < 0.5%"]},
        "next": {"theme": "UX", "objective": "Dark mode", "features": ["Dark Mode"], "expected_impact": "Higher CSAT", "kpis": ["CSAT > 4.3"]},
        "later": {"theme": "Scale", "objective": "Mobile", "features": ["Mobile App"], "expected_impact": "New users", "kpis": ["MAU +20%"]},
        "risks": ["Scope creep"],
        "dependencies": ["Design"],
    }):
        rm_res = roadmap_agent.run(pri_res.data, "TestApp", ["Improve retention"], "s1")
        assert rm_res.status == "success"
        assert "now" in rm_res.data


def test_competitor_search_uses_dynamic_year_not_2024():
    """Ensure search queries use current year and never hardcoded 2024."""
    captured_queries = []

    def spy_search(query: str, max_results: int = 6):
        captured_queries.append(query)
        return []

    with patch("agents.competitor_agent.search_web", side_effect=spy_search), \
         patch("agents.competitor_agent.chat_json", return_value={
             "product_name": "TestApp",
             "analysis_summary": "AI inferred.",
             "market_gaps": [], "threats": [], "opportunities": [],
             "competitors": [], "competitor_features": [],
         }):
        res = competitor_agent.run("TestApp", "crm software", ["HubSpot"], "s1")

    assert res.status == "success"
    assert res.data["data_provenance"] == "ai_inferred"
    current_year = str(datetime.now().year)
    assert all("2024" not in q for q in captured_queries)
    assert any(current_year in q for q in captured_queries)


def test_orchestrator_does_not_mask_failures_as_success(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "orch_test.db"))
    orch = Orchestrator(
        workspace_id="ws_test_fail",
        llm_config=LLMConfig(provider="gemini", gemini_api_key="invalid-key"),
        allow_simulation_fallback=False,
    )
    orch.configure("TestApp", "analytics", ["Grow"], 40, 5, 1, [])

    with patch("agents.feedback_agent.chat_json", side_effect=RuntimeError("API Down")):
        ok = orch.run_feedback_analysis(["App crashes"])
    assert ok is False
    assert orch.state.agent_statuses["feedback_agent"].status == "error"
    assert orch.state.agent_sources["feedback_agent"] == "error"

    # Prioritization must fail honestly if all upstream analyses are empty
    assert orch.run_prioritization() is False
    assert orch.state.agent_statuses["prioritization_agent"].status == "error"


def test_orchestrator_simulation_mode_marks_status_simulated(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "orch_sim.db"))
    orch = Orchestrator(
        workspace_id="ws_test_sim",
        llm_config=LLMConfig(provider="gemini", gemini_api_key="invalid-key"),
        allow_simulation_fallback=True,
    )
    orch.configure("TestApp", "analytics", ["Grow"], 40, 5, 1, [])

    with patch("agents.feedback_agent.chat_json", side_effect=RuntimeError("Quota exceeded")):
        ok = orch.run_feedback_analysis(["Reports are slow"])
    assert ok is True
    assert orch.state.agent_statuses["feedback_agent"].status == "simulated"
    assert orch.state.agent_sources["feedback_agent"] == "simulation"


@pytest.mark.skipif(
    not (os.getenv("GOOGLE_API_KEY") and "your_" not in os.getenv("GOOGLE_API_KEY", "")),
    reason="GOOGLE_API_KEY not configured for live integration test",
)
def test_live_gemini_feedback_agent():
    """Live integration test against Google Gemini 3.8 Flash via google-genai SDK."""
    res = feedback_agent.run(
        ["CSV export crashes on large files", "Please add dark mode"],
        product_name="SprintCraft Live Test",
        session_id="live_test",
    )
    assert res.status == "success", f"Live Gemini call failed: {res.error}"
    assert res.data["total_feedback"] == 2
    assert len(res.data["issues"]) >= 1
