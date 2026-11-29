from __future__ import annotations

from typing import Any, Literal

from app.core.mongo_client import mongo_store


async def preserve_counter_receipt(
    previous: dict[str, Any], *, phase: Literal["dispatching", "triggering_survey"],
) -> None:
    """Preserve the last increment before its evidence is replaced by a new event."""
    checkpoint = "counter_saved" if phase == "dispatching" else "survey_count_saved"
    await mongo_store.collection("system_indexes").update_one(
        {
            "_id": previous["receipt_id"], "doc_type": "research_event_receipt",
            "event_id": previous["event_id"], "status": "processing", "phase": phase,
        },
        {"$set": {checkpoint: True}},
        upsert=False,
    )
