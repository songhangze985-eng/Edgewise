from __future__ import annotations

from typing import Any

OPEN_TYPES = frozenset({"general", "resume_specific"})


def find_session_question(
    session: dict[str, Any],
    qid: str,
    *,
    round_index: int | None,
    question_index: int | None,
) -> tuple[int, int, dict[str, Any]] | None:
    rounds = session.get("rounds") or []
    if round_index is not None and question_index is not None:
        if round_index < len(rounds):
            questions = rounds[round_index].get("questions") or []
            if question_index < len(questions):
                q = questions[question_index]
                if q.get("id") == qid:
                    return round_index, question_index, q
        return None

    for ri, rnd in enumerate(rounds):
        for qi, q in enumerate(rnd.get("questions") or []):
            if q.get("id") == qid:
                return ri, qi, q
    return None


def is_assigned_practice(session: dict[str, Any]) -> bool:
    meta = session.get("metadata") or {}
    return meta.get("source") == "experiment_assigned_practice"
