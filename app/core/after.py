"""Work that follows a committed change: refresh caches, publish live events, queue jobs.

The change is already saved, so a failure here must never turn into an error for the caller. Anything missed
is repaired from Postgres by the worker's reconcile loop.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable

from redis.exceptions import RedisError

from app.core.redis import note_redis_failure, redis_is_away

log = logging.getLogger("tomato.after_commit")

Step = Callable[[], Awaitable[object]]


async def run_after_commit(what: str, steps: Iterable[Step]) -> None:
    if redis_is_away():
        log.warning("after-commit work skipped (%s): Redis is away", what)
        return
    for step in steps:
        try:
            await step()
        except (RedisError, OSError) as exc:  # the remaining steps need Redis too
            note_redis_failure()
            log.warning("after-commit work skipped (%s): %s: %s", what, type(exc).__name__, exc)
            return
        except Exception:
            log.warning("after-commit step failed (%s)", what, exc_info=True)
