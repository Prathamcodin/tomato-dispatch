"""Entry point for a standalone dispatch worker: python -m app.worker"""

import asyncio
import contextlib
import signal

from app.core.db import close_db, init_db
from app.core.logging import setup_logging
from app.core.redis import close_redis, init_redis
from app.dispatch.worker import run_worker


async def main() -> None:
    setup_logging()
    init_db()
    init_redis()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            loop.add_signal_handler(sig, stop.set)
    try:
        await run_worker(stop)
    finally:
        await close_redis()
        await close_db()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
