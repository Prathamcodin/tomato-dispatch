"""The language models that support can ask: Gemini and Groq. Both have a free plan, and both speak the same protocol (chat completions), so
one small client is enough and no library has to be loaded.

Free plans are small: Groq's allows some hundred requests a day. So there are two of them, and whoever says "too many" is left alone
for a while. The keys are only in the settings and in the header of the request, never in a log or an address.
"""

import json
import logging
import time
from dataclasses import dataclass

import httpx

from app.core.config import settings

log = logging.getLogger("tomato.support")

PAUSE_AFTER_LIMIT_SECONDS = 60.0
LONGEST_PAUSE_SECONDS = 3600.0
PAUSE_AFTER_REFUSED_KEY_SECONDS = 600.0


class ProviderError(Exception):
    """This one cannot help right now."""


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    key: str
    model: str


_paused_until: dict[str, float] = {}
_client: httpx.AsyncClient | None = None


def configured() -> list[Provider]:
    """In the order in which they are asked."""
    if not settings.support_enabled:
        return []
    known = [
        Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", settings.gemini_api_key, settings.gemini_model),
        Provider("groq", "https://api.groq.com/openai/v1/chat/completions", settings.groq_api_key, settings.groq_model),
    ]
    return [provider for provider in known if provider.key]


def available() -> list[Provider]:
    now = time.monotonic()
    return [provider for provider in configured() if _paused_until.get(provider.name, 0.0) <= now]


def _pause(provider: Provider, seconds: float) -> None:
    _paused_until[provider.name] = time.monotonic() + min(max(seconds, 1.0), LONGEST_PAUSE_SECONDS)


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=settings.support_timeout_seconds / 2)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


def _seconds_to_wait(response: httpx.Response) -> float:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return PAUSE_AFTER_LIMIT_SECONDS


async def chat(provider: Provider, messages: list[dict], **more: object) -> dict:
    """One request. Returns the message it answers with."""
    try:
        response = await get_client().post(provider.url, headers={"Authorization": f"Bearer {provider.key}"},
                                           json={"model": provider.model, "messages": messages, **more})  # fmt: skip
    except httpx.HTTPError as exc:
        raise ProviderError(f"{provider.name} cannot be reached: {type(exc).__name__}") from exc
    status = response.status_code
    if status == 429:
        _pause(provider, _seconds_to_wait(response))
        raise ProviderError(f"{provider.name}: the free plan's limit is reached for now")
    if status >= 400:
        if status in (401, 403):
            _pause(provider, PAUSE_AFTER_REFUSED_KEY_SECONDS)
        if status < 500:  # our key or our request is wrong, and customers would silently get the plain answer: make it loud
            log.error("%s refused the request: %s %s", provider.name, status, response.text[:300].replace(provider.key, "(key)"))
        raise ProviderError(f"{provider.name}: error {status}")
    try:
        choice = response.json()["choices"][0]
        message = choice["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ProviderError(f"{provider.name}: not an answer") from exc
    if choice.get("finish_reason") not in ("stop", "tool_calls") or not isinstance(message, dict):  # cut off, or withheld: nothing in it counts
        raise ProviderError(f"{provider.name} stopped early: {choice.get('finish_reason')}")
    return message


async def chat_json(provider: Provider, messages: list[dict], name: str, schema: dict) -> dict:
    """An answer in the agreed format."""
    wanted = {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}
    message = await chat(provider, messages, response_format=wanted)
    try:
        answer = json.loads(message.get("content") or "")
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{provider.name}: not in the agreed format") from exc
    if not isinstance(answer, dict) or not set(schema["required"]) <= set(answer):
        raise ProviderError(f"{provider.name}: not in the agreed format")
    return answer
