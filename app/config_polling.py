import asyncio
from collections.abc import Callable

from fastapi import Request
from sqlalchemy.orm import Session


async def wait_for_change(
    request: Request,
    db: Session,
    previous: int | None,
    wait: int,
    read_value: Callable[[], int],
) -> None:
    if previous is None or wait == 0:
        return

    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while read_value() == previous:
        # Return the database connection to the pool between checks.
        db.rollback()
        remaining = deadline - loop.time()
        if remaining <= 0 or await request.is_disconnected():
            return
        await asyncio.sleep(min(0.5, remaining))
