import asyncio
from unittest.mock import patch


async def overlap_document_writes(collection, delayed, meanwhile, *, document_id=None):
    """Pause the first write after it reads the document, then commit the other operation."""
    reached, release = asyncio.Event(), asyncio.Event()
    write = collection.update_one
    hold_first = True

    async def paused_write(query, *args, **kwargs):
        nonlocal hold_first
        if hold_first and (document_id is None or query.get("_id") == document_id):
            hold_first = False
            reached.set()
            await release.wait()
        return await write(query, *args, **kwargs)

    with patch.object(collection, "update_one", side_effect=paused_write):
        task = asyncio.create_task(delayed())
        try:
            await asyncio.wait_for(reached.wait(), timeout=2)
            await meanwhile()
        finally:
            release.set()
            result = await asyncio.gather(task, return_exceptions=True)
    return result[0]
