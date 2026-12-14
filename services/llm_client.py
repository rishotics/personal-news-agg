"""Provider-agnostic LLM calls used by every section.

Two entry points, same contract regardless of provider:
  summarize(system_prompt, content)           -> str   (text in, text out)
  search_and_summarize(system_prompt, query)  -> str   (with live web search)

The provider is picked by LLM_PROVIDER ("openai" or "anthropic"). If unset,
OpenAI is used when OPENAI_API_KEY is present, otherwise Anthropic.
"""
import logging

from config import ANTHROPIC_MODEL, LLM_PROVIDER, OPENAI_MODEL

logger = logging.getLogger(__name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        if LLM_PROVIDER == "openai":
            import openai

            _client = openai.OpenAI()
        else:
            import anthropic

            _client = anthropic.Anthropic()
        logger.info("LLM provider: %s (%s)", LLM_PROVIDER, _model())
    return _client


def _model() -> str:
    return OPENAI_MODEL if LLM_PROVIDER == "openai" else ANTHROPIC_MODEL


# --- OpenAI (Responses API) -------------------------------------------------

def _openai_call(system_prompt: str, user_input: str, max_tokens: int, web_search: bool) -> str:
    kwargs = {
        "model": OPENAI_MODEL,
        "instructions": system_prompt,
        "input": user_input,
        # Reasoning tokens share max_output_tokens with the visible answer.
        # These are curation calls, so keep reasoning light and give headroom
        # so a section isn't truncated mid-JSON.
        "reasoning": {"effort": "low"},
        "max_output_tokens": max_tokens + 8000,
    }
    if web_search:
        kwargs["tools"] = [{"type": "web_search"}]
    response = _get_client().responses.create(**kwargs)
    if getattr(response, "status", None) == "incomplete":
        logger.warning("OpenAI response incomplete: %s", getattr(response, "incomplete_details", None))
    return response.output_text


# --- Anthropic (Messages API) -----------------------------------------------

def _anthropic_call(system_prompt: str, user_input: str, max_tokens: int, web_search: bool) -> str:
    kwargs = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_tokens,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_input}],
    }
    if web_search:
        kwargs["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}]
    else:
        # Thinking shares the max_tokens budget; keep it off for plain curation.
        kwargs["thinking"] = {"type": "disabled"}
    response = _get_client().messages.create(**kwargs)
    return "\n".join(b.text for b in response.content if hasattr(b, "text"))


def _call(system_prompt: str, user_input: str, max_tokens: int, web_search: bool) -> str:
    fn = _openai_call if LLM_PROVIDER == "openai" else _anthropic_call
    try:
        return fn(system_prompt, user_input, max_tokens, web_search)
    except Exception as e:
        status = getattr(e, "status_code", None)
        if status and status >= 500:
            logger.warning("LLM API %s, retrying once: %s", status, e)
            return fn(system_prompt, user_input, max_tokens, web_search)
        raise


def search_and_summarize(system_prompt: str, query: str, max_tokens: int = 8192) -> str:
    """Find and summarize information using the provider's web search tool."""
    try:
        return _call(system_prompt, query, max_tokens, web_search=True)
    except Exception as e:
        logger.error("search_and_summarize failed: %s", e)
        raise


def summarize(system_prompt: str, content: str, max_tokens: int = 6144) -> str:
    """Send content to the LLM for summarization/curation."""
    return _call(system_prompt, content, max_tokens, web_search=False)
