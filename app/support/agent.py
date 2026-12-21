"""AI support: Claude answers from tool results only, with a deterministic fallback.

Grounding, in three layers:
1. Claude never sees the database. It sees only what the tools return for the one order the
   asker may see, and the system prompt forbids stating anything not in a tool result.
2. If Claude answers without calling any tool, it is asked once more to look the order up;
   if it still does not, we use the fallback.
3. The reply is checked against the real status: if it claims "delivered", "cancelled" or
   "picked up" when the database says otherwise, it is replaced by the fallback answer.
The response always carries the real status from the database in its own field.

If Claude is unavailable (no API key, timeout, error, refusal), the fallback answer is built
from the same tool data, so the endpoint never fails and never invents.
"""

import asyncio
import logging
import re
from dataclasses import dataclass

import anthropic

from app.core.config import settings
from app.support.tools import TOOL_DEFINITIONS, SupportTools

log = logging.getLogger("tomato.support")

SYSTEM_PROMPT = """You are the customer support assistant of Tomato, a food delivery service. You are helping \
with one specific order, which the tools describe.

Rules:
- Look the order up with the tools before you answer. Every fact you give (status, where the rider is, timing, \
reasons for a delay) must come from a tool result in this conversation.
- Never guess. If the tools do not tell you something, say that you do not have that information.
- For "where is my order?" questions, use get_order_status and get_rider_location, and get_eta for timing.
- For "why is it late?" questions, use get_delay_analysis and explain the main reason in plain words.
- Answer in 2 to 4 short, friendly sentences. Give times in minutes ("about 12 minutes"), not timestamps. Do not \
mention tools, JSON, status codes or internal ids.
- If the question is not about this order, say briefly that you can help with this order's status and delivery."""

MAX_STEPS = 5

_CLIENT: anthropic.AsyncAnthropic | None = None


@dataclass
class ClaudeAnswer:
    text: str
    model: str


class SupportUnavailable(Exception):
    pass


def _client() -> anthropic.AsyncAnthropic:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = anthropic.AsyncAnthropic(timeout=settings.support_timeout_seconds, max_retries=1)
    return _CLIENT


async def _create(messages: list) -> object:
    return await _client().beta.messages.create(
        model=settings.support_model,
        max_tokens=8000,
        system=SYSTEM_PROMPT,
        tools=TOOL_DEFINITIONS,
        messages=messages,
        output_config={"effort": "low"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )


async def _ask(question: str, tools: SupportTools) -> ClaudeAnswer:
    messages: list = [{"role": "user", "content": question}]
    nudged = False
    for _ in range(MAX_STEPS):
        response = await _create(messages)
        if response.stop_reason == "refusal":
            raise SupportUnavailable("refusal")
        tool_calls = [block for block in response.content if block.type == "tool_use"]
        if tool_calls:
            messages.append({"role": "assistant", "content": response.content})
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": call.id, "content": tools.run_json(call.name)}
                        for call in tool_calls
                    ],
                }
            )
            continue
        text = "".join(block.text for block in response.content if block.type == "text").strip()
        if not tools.used and not nudged:
            nudged = True
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": "Please look up the order with the tools first, then answer."})
            continue
        if not text or not tools.used:
            raise SupportUnavailable("no grounded answer")
        return ClaudeAnswer(text, getattr(response, "model", settings.support_model))
    raise SupportUnavailable("too many steps")


async def ask_claude(question: str, tools: SupportTools) -> ClaudeAnswer:
    if not settings.support_enabled:
        raise SupportUnavailable("disabled")
    try:
        return await asyncio.wait_for(_ask(question, tools), timeout=settings.support_timeout_seconds + 5)
    except SupportUnavailable:
        raise
    except TimeoutError as exc:
        raise SupportUnavailable("timeout") from exc
    except anthropic.AuthenticationError as exc:
        raise SupportUnavailable("no valid Anthropic credentials") from exc
    except anthropic.RateLimitError as exc:
        raise SupportUnavailable("rate limited") from exc
    except anthropic.APIStatusError as exc:
        raise SupportUnavailable(f"API error {exc.status_code}") from exc
    except anthropic.APIConnectionError as exc:
        raise SupportUnavailable("cannot reach the API") from exc
    except anthropic.AnthropicError as exc:
        raise SupportUnavailable(str(exc)) from exc
    except Exception as exc:  # e.g. the SDK raises TypeError when no credentials are configured at all
        log.warning("Claude call failed: %s", exc)
        raise SupportUnavailable(type(exc).__name__) from exc


_CLAIMS = {
    "DELIVERED": re.compile(
        r"\b(has been delivered|was delivered|is delivered|(order|food) has arrived|has reached you)\b", re.I
    ),
    "CANCELLED": re.compile(r"\b(has been cancel+ed|was cancel+ed|is cancel+ed)\b", re.I),
    "PICKED_UP": re.compile(r"\b(has been picked up|was picked up|has picked up|is on (its|the) way to you|is out for delivery)\b", re.I),
}


def contradicts_status(answer: str, real_status: str) -> bool:
    """True if the reply states a status the order is not in (e.g. "delivered" while still cooking)."""
    if real_status != "DELIVERED" and _CLAIMS["DELIVERED"].search(answer):
        return True
    if real_status != "CANCELLED" and _CLAIMS["CANCELLED"].search(answer):
        return True
    return bool(real_status in ("PLACED", "ACCEPTED", "READY") and _CLAIMS["PICKED_UP"].search(answer))
