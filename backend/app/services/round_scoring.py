def recompute_round_score(round_data: dict) -> None:
    """Update completion count and score from saved answers or negotiation turns."""
    if round_data.get("type") == "negotiation":
        neg = round_data.get("negotiation") or {}
        if neg.get("outcome") and isinstance(round_data.get("score"), (int, float)):
            round_data["completed_count"] = len(neg.get("turns") or [])
            return
        turns = neg.get("turns") or []
        turn_scores = [
            float(t.get("evaluation", {}).get("turn_score"))
            for t in turns
            if isinstance(t.get("evaluation", {}).get("turn_score"), (int, float))
        ]
        round_data["completed_count"] = len(turns)
        round_data["score"] = round(sum(turn_scores) / len(turn_scores), 1) if turn_scores else None
        return

    scores = [
        float(q["score"])
        for q in round_data.get("questions") or []
        if q.get("answer") is not None
        and str(q.get("answer")).strip()
        and isinstance(q.get("score"), (int, float))
    ]
    declined = [
        q
        for q in round_data.get("questions") or []
        if q.get("declined") and q.get("score") is None
    ]
    round_data["completed_count"] = len(scores) + len(declined)
    round_data["score"] = round(sum(scores) / len(scores), 1) if scores else None
