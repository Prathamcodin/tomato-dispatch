"""The watchdog: python -m app.watch, a process and container of its own, so that it can still speak up when the API or the
dispatch worker cannot.

Every half minute it runs the checks of app/ops/health.py, asks the API over HTTP like a customer would, and looks at how
many answers were server errors. A problem that is there twice in a row is sent to ALERT_URL, again every six hours for as
long as it lasts, and once more when it has been away for two minutes. Alerts never contain anything about a person.

It cannot tell anybody that the whole server is gone. For that it calls HEARTBEAT_URL after every look without a critical
problem: a free service such as healthchecks.io raises the alarm when the calls stop.
"""

import asyncio
import contextlib
import json
import logging
import signal
import time
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx

from app.core import metrics
from app.core.config import settings
from app.core.db import close_db, init_db
from app.core.logging import setup_logging
from app.core.redis import close_redis, get_redis, init_redis
from app.ops.health import Problem, find_problems

log = logging.getLogger("tomato.watch")

EVERY_SECONDS = 30
REPEAT_SECONDS = 6 * 3600
LOOKS_BEFORE_ALERT = 2  # a restart or a hiccup is over by the second look
LOOKS_BEFORE_OVER = 4  # and what comes and goes all night is one message, not a hundred
AT_ONCE = {"RULE_BROKEN"}
ERRORS, ERROR_SHARE = 5, 0.02  # in one look: at least so many server errors, and this share of all answers


class Alarms:
    """Remembers what is wrong, and says what is worth a message."""

    def __init__(self) -> None:
        self.looks: dict[str, int] = {}  # with this problem, in a row
        self.quiet: dict[str, int] = {}  # without it, in a row, once somebody was told
        self.told: dict[str, float] = {}

    def due(self, problems: Iterable[Problem], now: float) -> tuple[list[Problem], list[str]]:
        """(problems to tell about, codes of problems that are over)"""
        current = {problem.code: problem for problem in problems}
        self.looks = {code: self.looks.get(code, 0) + 1 for code in current}
        self.quiet = {code: self.quiet.get(code, 0) + 1 for code in self.told if code not in current}
        news = [
            problem
            for code, problem in current.items()
            if (self.looks[code] >= LOOKS_BEFORE_ALERT or code in AT_ONCE) and now - self.told.get(code, -REPEAT_SECONDS) >= REPEAT_SECONDS
        ]
        return news, [code for code, looks in self.quiet.items() if looks >= LOOKS_BEFORE_OVER]

    def sent(self, news: Iterable[Problem], over: Iterable[str], now: float) -> None:
        """Only after the message went out: one that did not is due again at the next look."""
        for problem in news:
            self.told[problem.code] = now
        for code in over:
            self.told.pop(code, None)


def message(news: list[Problem], over: list[str]) -> str:
    lines = [f"{'PROBLEM' if p.critical else 'Warning'} {p.code}: {p.message}" for p in news]
    return "\n".join(lines + [f"OK again: {code}" for code in over])


def payload(url: str, body: str) -> dict:
    """The same words in the shape the receiver expects. Plain text for everybody else, such as ntfy.sh."""
    host = urlsplit(url).hostname or ""
    if host.endswith(("discord.com", "discordapp.com")):
        return {"json": {"content": body}}
    if host.endswith("slack.com"):
        return {"json": {"text": body}}
    return {"content": body.encode(), "headers": {"Title": "Tomato", "Content-Type": "text/plain; charset=utf-8"}}


async def send(client: httpx.AsyncClient, body: str) -> bool:
    if not settings.alert_url:
        return True  # the log line has to do
    try:
        (await client.post(settings.alert_url, **payload(settings.alert_url, body))).raise_for_status()
        return True
    except httpx.HTTPError as exc:  # never the address: whoever knows it can send alerts too
        log.warning("alert not delivered, trying again: %s", type(exc).__name__)
        return False


class Watch:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.alarms = Alarms()
        self.answers: tuple[int, int] | None = None

    async def api(self) -> list[Problem]:
        try:
            (await self.client.get(f"{settings.watch_api_url}/healthz")).raise_for_status()
        except httpx.HTTPError as exc:
            return [Problem("API_DOWN", f"The API does not answer ({type(exc).__name__})")]
        return []

    async def errors(self) -> list[Problem]:
        try:
            failed, total = await metrics.server_errors(get_redis())
        except Exception:
            return []  # Redis is away, which is a problem of its own
        before, self.answers = self.answers, (failed, total)
        if before is None or total < before[1]:  # the first look, or Redis lost its numbers
            return []
        failed, total = failed - before[0], total - before[1]
        if failed >= ERRORS and failed >= total * ERROR_SHARE:
            return [Problem("SERVER_ERRORS", f"{failed} of the last {total} answers were server errors")]
        return []

    async def look(self) -> list[Problem]:
        found = await asyncio.gather(find_problems(), self.api(), self.errors())
        problems, now = [problem for part in found for problem in part], time.monotonic()
        news, over = self.alarms.due(problems, now)
        if news or over:
            log.log(logging.ERROR if news else logging.INFO, "alert", extra={"data": {"text": message(news, over)}})
            if await send(self.client, message(news, over)):
                self.alarms.sent(news, over, now)
        if settings.heartbeat_url and not any(problem.critical for problem in problems):
            with contextlib.suppress(httpx.HTTPError):
                await self.client.get(settings.heartbeat_url)
        return problems


async def main() -> None:
    setup_logging()
    init_db()
    init_redis()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("watchdog started", extra={"data": {"alerts": bool(settings.alert_url), "heartbeat": bool(settings.heartbeat_url)}})
    async with httpx.AsyncClient(timeout=10) as client:
        watch = Watch(client)
        while not stop.is_set():
            try:
                problems = await watch.look()
                log.debug("looked: %s", json.dumps([problem.code for problem in problems]))
            except Exception:
                log.exception("a look failed; the next one follows")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), EVERY_SECONDS)
    await close_redis()
    await close_db()


if __name__ == "__main__":
    asyncio.run(main())
