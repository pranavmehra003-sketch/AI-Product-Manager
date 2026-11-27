"""
Web Search Tool — DuckDuckGo search wrapper for competitor research.
Uses `ddgs` (with `duckduckgo_search` fallback), dynamic current year,
and attaches retrieval timestamps and source URLs to every result.
"""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Dict, List
import time


def _get_ddgs_class():
    try:
        from ddgs import DDGS
        return DDGS
    except ImportError:
        from duckduckgo_search import DDGS
        return DDGS


def search_web(query: str, max_results: int = 8) -> List[Dict[str, str]]:
    """
    Search the web using DuckDuckGo and return structured results with
    title, url, body, retrieved_at, and query.
    Returns an empty list on error.
    """
    try:
        DDGS = _get_ddgs_class()
        retrieved_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        results: List[Dict[str, str]] = []
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=max_results):
                url = r.get("href") or r.get("url") or ""
                results.append({
                    "title": r.get("title", ""),
                    "url": url,
                    "body": r.get("body", ""),
                    "retrieved_at": retrieved_at,
                    "query": query,
                })
        return results
    except Exception as e:
        print(f"[Search] Warning: DuckDuckGo search failed for '{query}': {e}")
        return []


def search_competitor(product_name: str, competitor_name: str) -> List[Dict[str, str]]:
    """Search for current competitor information using the current year."""
    year = datetime.now().year
    queries = [
        f"{competitor_name} product features pricing {year}",
        f"{competitor_name} vs {product_name} comparison {year}",
        f"{competitor_name} new features release {year}",
    ]
    all_results: List[Dict[str, str]] = []
    for query in queries:
        results = search_web(query, max_results=4)
        all_results.extend(results)
        time.sleep(0.3)
    return all_results[:12]


def search_market_trends(product_domain: str) -> List[Dict[str, str]]:
    """Search for current market trends in a product domain."""
    year = datetime.now().year
    queries = [
        f"{product_domain} market trends {year}",
        f"best {product_domain} software features {year}",
        f"{product_domain} product gaps opportunities",
    ]
    all_results: List[Dict[str, str]] = []
    for query in queries:
        results = search_web(query, max_results=4)
        all_results.extend(results)
        time.sleep(0.3)
    return all_results[:12]


def format_search_results(results: List[Dict[str, str]]) -> str:
    """Format search results as readable text with URLs and retrieval dates."""
    if not results:
        return "No search results found."

    formatted = []
    for i, r in enumerate(results, 1):
        title = r.get("title", "N/A")
        url = r.get("url", "N/A")
        retrieved_at = r.get("retrieved_at", "unknown date")
        body = r.get("body", "No description")[:300]
        formatted.append(
            f"{i}. **{title}**\n"
            f"   URL: {url}\n"
            f"   Retrieved: {retrieved_at}\n"
            f"   {body}"
        )

    return "\n\n".join(formatted)
