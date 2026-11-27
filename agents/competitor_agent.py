"""
Competitor Research Agent — Researches competitors using live web search
(dynamic current year, no hardcoded 2024) and generates structured competitive
intelligence with explicit source links, retrieval dates, and provenance tracking.
"""
from __future__ import annotations
from datetime import datetime, timezone
import time
from typing import Dict, List, Optional

from models.schemas import CompetitorAnalysis, AgentResult
from tools.openai_tool import chat_json
from tools.search_tool import search_web, format_search_results
from tools.error_handler import log_error


SYSTEM_PROMPT = """You are an expert competitive intelligence analyst and Product Strategist.
Your task is to analyze web search results about competitors and produce structured, evidence-based insights.

You must return a valid JSON object with this exact structure:
{
  "product_name": "<product name>",
  "analysis_summary": "<2-3 sentence executive summary clearly stating what came from live search vs general market knowledge>",
  "market_gaps": ["gap1", "gap2", "gap3"],
  "threats": ["threat1", "threat2"],
  "opportunities": ["opportunity1", "opportunity2"],
  "competitors": [
    {
      "name": "<competitor name>",
      "strengths": ["strength1", "strength2"],
      "weaknesses": ["weakness1", "weakness2"],
      "pricing": "<pricing model or tier>",
      "recent_launches": ["feature1", "feature2"]
    }
  ],
  "competitor_features": [
    {
      "competitor_name": "<name>",
      "feature": "<feature name>",
      "description": "<brief description>",
      "availability": true,
      "quality": "<Excellent | Good | Average | Poor>"
    }
  ]
}

Rules:
- Focus on features relevant to the target product
- Identify market gaps that the target product could exploit
- Ground claims in the provided search results; never invent fake URLs
- Clearly distinguish between verified search findings and AI-inferred market assumptions in analysis_summary
- List up to 5 competitors and up to 15 competitor features
"""


def run(
    product_name: str,
    product_domain: str,
    competitors: Optional[List[str]] = None,
    session_id: str = "unknown",
) -> AgentResult:
    """
    Research competitors for a product and return structured analysis with
    researched_sources, researched_at timestamp, and data_provenance.
    """
    start_time = time.time()
    agent_name = "competitor_agent"
    current_year = datetime.now().year
    researched_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    try:
        search_context: List[str] = []
        raw_sources: List[Dict[str, str]] = []

        # General market search using current year
        general_results = search_web(
            f"best {product_domain} software alternatives {current_year} features comparison",
            max_results=6,
        )
        if general_results:
            search_context.append(f"## Market Overview\n{format_search_results(general_results)}")
            raw_sources.extend(general_results)

        # Specific competitor research
        if competitors:
            for competitor in competitors[:3]:
                comp_results = search_web(
                    f"{competitor} {product_domain} features pricing {current_year}",
                    max_results=4,
                )
                if comp_results:
                    search_context.append(f"## {competitor}\n{format_search_results(comp_results)}")
                    raw_sources.extend(comp_results)
                time.sleep(0.3)

        # Recent trends
        trend_results = search_web(
            f"{product_domain} new features trends {current_year}",
            max_results=4,
        )
        if trend_results:
            search_context.append(f"## Market Trends\n{format_search_results(trend_results)}")
            raw_sources.extend(trend_results)

        has_live_search = len(raw_sources) > 0
        search_text = "\n\n".join(search_context) if search_context else "No live web search results were retrieved."

        # Deduplicate sources by URL
        seen_urls = set()
        deduped_sources: List[Dict[str, str]] = []
        for s in raw_sources:
            url = s.get("url", "").strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                deduped_sources.append({
                    "title": s.get("title", "Source")[:160],
                    "url": url,
                    "retrieved_at": s.get("retrieved_at", researched_at),
                    "query": s.get("query", ""),
                })

        competitor_list_str = ", ".join(competitors) if competitors else "identify the main competitors"
        provenance_note = (
            "Live web search results are provided below. Ground your analysis in them."
            if has_live_search
            else "Live web search returned 0 results. Explicitly state in analysis_summary that these findings are AI-inferred market assumptions, not live web data."
        )

        user_prompt = f"""Product Name: {product_name}
Product Domain: {product_domain}
Current Year: {current_year}
Competitors to analyze: {competitor_list_str}
Data Provenance Note: {provenance_note}

--- WEB SEARCH RESULTS (Retrieved: {researched_at}) ---
{search_text[:6000]}
--- END SEARCH RESULTS ---

Generate a comprehensive competitive analysis JSON object."""

        result_json = chat_json(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=3000,
        )

        result_json["product_name"] = product_name
        result_json["researched_sources"] = deduped_sources[:15]
        result_json["researched_at"] = researched_at
        result_json["data_provenance"] = "mixed" if has_live_search else "ai_inferred"

        analysis = CompetitorAnalysis(**result_json)

        elapsed = int((time.time() - start_time) * 1000)
        return AgentResult(
            agent=agent_name,
            status="success",
            source="ai",
            data=analysis.model_dump(),
            execution_time_ms=elapsed,
        )

    except Exception as e:
        elapsed = int((time.time() - start_time) * 1000)
        error_msg = str(e)
        log_error(agent_name, session_id, error_msg)
        return AgentResult(
            agent=agent_name,
            status="error",
            source="error",
            error=error_msg,
            execution_time_ms=elapsed,
        )
