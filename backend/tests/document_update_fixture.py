import asyncio
from unittest.mock import patch


async def overlap_document_writes(collection, delayed, meanwhile):
    """Pause the first write after it reads the document, then commit the other operation."""
    reached, release = asyncio.Event(), asyncio.Event()
    write = collection.update_one
    hold_first = True

    async def paused_write(*args, **kwargs):
        nonlocal hold_first
        if hold_first:
            hold_first = False
            reached.set()
            await release.wait()
        return await write(*args, **kwargs)

    with patch.object(collection, "update_one", side_effect=paused_write):
        task = asyncio.create_task(delayed())
        try:
            await asyncio.wait_for(reached.wait(), timeout=2)
            await meanwhile()
        finally:
            release.set()
            result = await asyncio.gather(task, return_exceptions=True)
    return result[0]
