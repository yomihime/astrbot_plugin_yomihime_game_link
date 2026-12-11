"""Keep optional bitmap work off the Host event loop with a bounded backlog."""

import asyncio
from threading import BoundedSemaphore

_slots = BoundedSemaphore(2)


async def render_bitmap(renderer, *args, **options):
    """Return the renderer's text projection when both workers are busy."""
    if options.get("image") is False:
        return renderer(*args, **options)
    if not _slots.acquire(blocking=False):
        return renderer(*args, **{**options, "image": False})
    work = asyncio.create_task(asyncio.to_thread(renderer, *args, **options))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # Keep the slot and the old plugin generation until its painter exits.
        await asyncio.gather(work, return_exceptions=True)
        raise
    finally:
        _slots.release()
