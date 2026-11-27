"""
LLM Client Tool — Thread-safe, multi-provider wrapper supporting Google Gemini
(via the `google-genai` SDK) and OpenAI.

Key architectural guarantees:
1. Per-session isolation: Uses `contextvars.ContextVar` + explicit `LLMConfig`
   so user-provided API keys are NEVER stored in global `os.environ` or shared
   across concurrent users.
2. Current SDK & models: Uses `google-genai` (`from google import genai`) with
   `gemini-2.5-flash` as the default Gemini model and `gpt-4o-mini` for OpenAI.
3. Responsible safety settings: Enforces `BLOCK_MEDIUM_AND_ABOVE` on Gemini
   safety categories instead of `BLOCK_NONE`.
4. Smart retry logic: Retries only transient errors (rate limits, 5xx, network
   timeouts) with exponential backoff; fails fast on auth/validation errors.
"""
from __future__ import annotations
import contextvars
import json
import os
import random
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Generator, Optional

from dotenv import load_dotenv

load_dotenv()

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
_PLACEHOLDER_KEYS = {"", "your_gemini_api_key_here", "your_openai_api_key_here"}


@dataclass(frozen=True)
class LLMConfig:
    """Immutable per-session / per-request LLM configuration."""
    provider: str = "auto"  # "gemini" | "openai" | "auto"
    gemini_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
    openai_model: Optional[str] = None


_llm_context_var: contextvars.ContextVar[Optional[LLMConfig]] = contextvars.ContextVar(
    "llm_config", default=None
)


def set_llm_context(config: Optional[LLMConfig]) -> contextvars.Token:
    """Bind an LLMConfig to the current thread/async context."""
    return _llm_context_var.set(config)


def get_llm_context() -> Optional[LLMConfig]:
    """Return the LLMConfig bound to the current context, if any."""
    return _llm_context_var.get()


@contextmanager
def llm_context(config: LLMConfig) -> Generator[LLMConfig, None, None]:
    """Context manager to temporarily bind an isolated LLMConfig."""
    token = _llm_context_var.set(config)
    try:
        yield config
    finally:
        _llm_context_var.reset(token)


def _clean_key(val: Optional[str]) -> str:
    if not val:
        return ""
    stripped = val.strip()
    return "" if stripped in _PLACEHOLDER_KEYS else stripped


def _resolve_keys(config: Optional[LLMConfig] = None) -> tuple[str, str]:
    """Resolve (gemini_key, openai_key) from context config first, then env."""
    cfg = config or get_llm_context()
    gemini_key = _clean_key(cfg.gemini_api_key if cfg else None) or _clean_key(
        os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    )
    openai_key = _clean_key(cfg.openai_api_key if cfg else None) or _clean_key(
        os.getenv("OPENAI_API_KEY")
    )
    return gemini_key, openai_key


def _detect_provider(config: Optional[LLMConfig] = None) -> str:
    """Determine active provider without mutating any global state."""
    cfg = config or get_llm_context()
    gemini_key, openai_key = _resolve_keys(cfg)

    explicit = (
        (cfg.provider if cfg and cfg.provider != "auto" else "")
        or os.getenv("LLM_PROVIDER", "")
    ).lower().strip()

    if explicit == "gemini":
        return "gemini" if gemini_key else "none"
    if explicit == "openai":
        return "openai" if openai_key else "none"

    if gemini_key:
        return "gemini"
    if openai_key:
        return "openai"
    return "none"


def get_active_provider(config: Optional[LLMConfig] = None) -> str:
    """Return the active LLM provider name for the current context."""
    return _detect_provider(config)


_DEPRECATED_GEMINI_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-2.0-flash-exp",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
}


def get_gemini_model_name(config: Optional[LLMConfig] = None) -> str:
    cfg = config or get_llm_context()
    if cfg and cfg.gemini_model:
        model = cfg.gemini_model.strip()
    else:
        model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
    if not model or model in _DEPRECATED_GEMINI_MODELS:
        return DEFAULT_GEMINI_MODEL
    return model


def get_openai_model(config: Optional[LLMConfig] = None) -> str:
    cfg = config or get_llm_context()
    if cfg and cfg.openai_model:
        return cfg.openai_model
    return os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)


# ─── JSON Extraction Helper ───────────────────────────────────────────────────

def _extract_json(text: str) -> Dict[str, Any]:
    """
    Robustly extract a JSON object from model output.
    Handles markdown code blocks, trailing text, and partial responses.
    """
    if not text:
        raise ValueError("Empty response from LLM, cannot parse JSON.")

    text_stripped = text.strip()

    try:
        parsed = json.loads(text_stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    json_block_match = re.search(
        r"```(?:json)?\s*(\{[\s\S]*?\})\s*```",
        text_stripped,
        re.IGNORECASE,
    )
    if json_block_match:
        try:
            parsed = json.loads(json_block_match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    brace_start = text_stripped.find("{")
    brace_end = text_stripped.rfind("}")
    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        candidate = text_stripped[brace_start : brace_end + 1]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as e:
            raise ValueError(
                f"LLM returned invalid JSON. Extract error: {e}. "
                f"Raw snippet: {text[:400]}"
            ) from e

    raise ValueError(
        f"Could not find JSON object in LLM response. Raw: {text[:500]}"
    )


# ─── Error Classification ─────────────────────────────────────────────────────

def _is_transient_error(exc: Exception) -> bool:
    """Return True only for transient errors (rate limits, 5xx, network timeouts)."""
    msg = str(exc).lower()
    non_transient_markers = (
        "api_key", "api key", "invalid_api_key", "authentication",
        "unauthorized", "permission_denied", "401", "403",
        "invalid argument", "400", "safety", "blocked", "not configured",
    )
    if any(m in msg for m in non_transient_markers):
        return False

    transient_markers = (
        "429", "rate limit", "quota", "resource_exhausted",
        "500", "502", "503", "504", "timeout", "timed out",
        "connection", "temporarily unavailable", "overloaded",
    )
    return any(m in msg for m in transient_markers)


# ─── Core: Chat Completion (Provider Agnostic) ───────────────────────────────

def chat_completion(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.3,
    max_tokens: int = 4000,
    response_format: Optional[Dict] = None,
    max_retries: int = 3,
    config: Optional[LLMConfig] = None,
) -> str:
    """
    Call the active LLM provider and return the response text.
    Automatically retries transient errors with exponential backoff + jitter.
    """
    cfg = config or get_llm_context()
    provider = _detect_provider(cfg)
    last_error: Optional[Exception] = None

    if provider == "none":
        raise ValueError(
            "No LLM provider configured. Please set GOOGLE_API_KEY or OPENAI_API_KEY "
            "in your .env / Streamlit secrets, or enter it in the sidebar for this session."
        )

    for attempt in range(1, max_retries + 1):
        try:
            if provider == "gemini":
                return _gemini_chat(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    force_json=bool(response_format and response_format.get("type") == "json_object"),
                    config=cfg,
                )
            elif provider == "openai":
                return _openai_chat(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    response_format=response_format,
                    config=cfg,
                )
        except Exception as e:
            last_error = e
            if attempt < max_retries and _is_transient_error(e):
                wait = (2 ** (attempt - 1)) + random.uniform(0.1, 0.6)
                time.sleep(wait)
                continue
            raise RuntimeError(
                f"LLM call ({provider}) failed on attempt {attempt}/{max_retries}: {e}"
            ) from e

    raise RuntimeError(
        f"LLM call ({provider}) failed after {max_retries} attempts. "
        f"Last error: {last_error}"
    )


def _gemini_chat(
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    max_tokens: int,
    force_json: bool,
    config: Optional[LLMConfig] = None,
) -> str:
    """Call Google Gemini via the `google-genai` SDK (per-call isolated client)."""
    from google import genai
    from google.genai import types

    gemini_key, _ = _resolve_keys(config)
    if not gemini_key:
        raise ValueError("GOOGLE_API_KEY / GEMINI_API_KEY is not configured.")

    model_name = get_gemini_model_name(config)
    client = genai.Client(api_key=gemini_key)

    safety_settings = [
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
            threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        ),
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
            threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        ),
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
            threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        ),
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
            threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        ),
    ]

    prompt_text = user_prompt
    if force_json:
        prompt_text += (
            "\n\nIMPORTANT: Return ONLY a valid JSON object. "
            "No markdown fences, no prose. Start with { and end with }."
        )

    gen_config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        temperature=temperature,
        top_p=0.95,
        top_k=40,
        max_output_tokens=max_tokens,
        response_mime_type="application/json" if force_json else "text/plain",
        safety_settings=safety_settings,
    )

    response = client.models.generate_content(
        model=model_name,
        contents=prompt_text,
        config=gen_config,
    )

    if not getattr(response, "candidates", None):
        raise RuntimeError("Gemini returned no candidates (possibly blocked by safety filters).")

    text = getattr(response, "text", None) or ""
    if not text.strip():
        finish = getattr(response.candidates[0], "finish_reason", "unknown")
        raise RuntimeError(f"Gemini returned empty text (finish_reason={finish}).")

    return text


def _openai_chat(
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    max_tokens: int,
    response_format: Optional[Dict],
    config: Optional[LLMConfig] = None,
) -> str:
    """Call OpenAI via an isolated per-call client."""
    from openai import OpenAI

    _, openai_key = _resolve_keys(config)
    if not openai_key:
        raise ValueError("OPENAI_API_KEY is not configured.")

    model = get_openai_model(config)
    client = OpenAI(api_key=openai_key, timeout=60.0)

    kwargs: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format:
        kwargs["response_format"] = response_format

    response = client.chat.completions.create(**kwargs)
    content = (response.choices[0].message.content or "") if response.choices else ""
    if not content.strip():
        raise RuntimeError("OpenAI returned empty response content.")
    return content


# ─── Convenience: JSON Output ─────────────────────────────────────────────────

def chat_json(
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.2,
    max_tokens: int = 4000,
    max_retries: int = 3,
    config: Optional[LLMConfig] = None,
) -> Dict[str, Any]:
    """
    Call the active LLM provider and parse the response as a JSON dict.
    """
    raw = chat_completion(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format={"type": "json_object"},
        max_retries=max_retries,
        config=config,
    )
    return _extract_json(raw)


# ─── Status Checks ────────────────────────────────────────────────────────────

def is_gemini_configured(config: Optional[LLMConfig] = None) -> bool:
    gemini_key, _ = _resolve_keys(config)
    return bool(gemini_key)


def is_openai_configured(config: Optional[LLMConfig] = None) -> bool:
    _, openai_key = _resolve_keys(config)
    return bool(openai_key)


def is_any_api_key_configured(config: Optional[LLMConfig] = None) -> bool:
    return is_gemini_configured(config) or is_openai_configured(config)


def is_api_key_configured(config: Optional[LLMConfig] = None) -> bool:
    return is_any_api_key_configured(config)


def get_active_model_display(config: Optional[LLMConfig] = None) -> str:
    """Human-readable string showing active provider + model."""
    provider = _detect_provider(config)
    if provider == "gemini":
        return f"Gemini ({get_gemini_model_name(config)})"
    if provider == "openai":
        return f"OpenAI ({get_openai_model(config)})"
    return "Not configured"
