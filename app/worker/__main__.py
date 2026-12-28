"""CLI entry point: python -m app.worker [--once | --loop]."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import get_db_manager
from app.worker.runner import DurableWorker

logger = logging.getLogger(__name__)


async def _run_cli(once: bool) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    db = get_db_manager()
    worker = DurableWorker(db=db, settings=settings)
    logger.info(
        "Worker CLI starting",
        extra={
            "mode": "once" if once else "loop",
            "app_env": settings.app_env,
            "dialect": db.dialect_name,
        },
    )
    try:
        if once:
            counts = await worker.run_once()
            print(json.dumps({"status": "ok", **counts}))
        else:
            await worker.run_loop()
    finally:
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Ziva durable inbox/outbox worker.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="Drain due events once and exit.")
    group.add_argument("--loop", action="store_true", help="Run continuous worker loop.")
    args = parser.parse_args()
    asyncio.run(_run_cli(once=args.once))


if __name__ == "__main__":
    main()
