from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.models.schemas import UserInDB
from app.services.answer_validity import assess_answer
from app.services.hr_scorer import apply_hr_consistency, score_hr_answer
from app.services.logic_scorer import score_logic_answer
from app.services.negotiation_engine import load_negotiation_script, process_negotiation_turn
from app.services.professional_scorer import score_professional_answer
from app.services.research_service import stage_first_valid_answer
from app.services.reverse_question_scorer import score_reverse_batch
from app.services.round_scoring import recompute_round_score
from app.services.session_research_delivery import update_practice_with_events
from app.services.structured_scorer import score_structured_answer


def _store_delivery_fields(
    question: dict,
    *,
    speech: dict | None,
    delivery: dict | None,
    presence: dict | None = None,
) -> None:
    if speech is not None:
        question["speech"] = speech
    if delivery is not None:
        question["delivery"] = delivery
    if presence is not None:
        question["presence"] = presence


async def score_interview_answer(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    *,
    round_index: int,
    question_index: int,
    answer_text: str,
    stt_failed: bool = False,
    declined_personal: bool = False,
    speech: dict | None = None,
    delivery: dict | None = None,
    presence: dict | None = None,
    take_no: int | None = None,
    takes_used: int | None = None,
) -> dict:
    received_at = datetime.now(timezone.utc)

    async def apply(session):
        rounds = session.get("rounds") or []
        if round_index >= len(rounds):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid round index")
        questions = rounds[round_index].get("questions") or []
        if question_index >= len(questions):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid question index")

        question = questions[question_index]
        qtype = question.get("type") or "professional"
        if declined_personal and qtype == "hr" and question.get("declinable"):
            question["answer"] = None
            question["declined"] = True
            question["score"] = None
            question["logic_score"] = None
            question["logic_rule_version"] = None
            question["answer_valid"] = True
            question["invalid_reason"] = None
            recompute_round_score(rounds[round_index])
            session["rounds"] = rounds
            session["updated_at"] = datetime.now(timezone.utc).isoformat()
            return {
                "round_index": round_index,
                "question_index": question_index,
                "type": qtype,
                "score": None,
                "declined": True,
            }, []

        question["answer"] = answer_text
        question["declined"] = False
        _store_delivery_fields(question, speech=speech, delivery=delivery, presence=presence)
        session_meta = session.get("metadata") or {}
        interview_lang = session_meta.get("lang") or question.get("lang")
        if session_meta.get("mode") == "one_way" or session_meta.get("interview_mode") == "one_way":
            if take_no is not None:
                question["final_take_no"] = take_no
            if takes_used is not None:
                question["takes_used"] = takes_used
            elif take_no is not None:
                question["takes_used"] = take_no

        validity = assess_answer(answer_text, stt_failed=stt_failed)
        question["answer_valid"] = validity["answer_valid"]
        question["invalid_reason"] = validity["invalid_reason"]

        events: list[tuple[str, dict[str, Any]]] = []
        if not validity["answer_valid"]:
            events.append(("question.invalid", {
                "round_index": round_index,
                "question_index": question_index,
                "reason": validity["invalid_reason"],
                "type": qtype,
            }))
        if qtype == "structured" and (validity["answer_valid"] or validity["score"] is not None):
            structured_cfg = session_meta.get("structured") or {}
            panel_size = int(structured_cfg.get("panel_size") or 5)
            structured_result = score_structured_answer(
                answer_text,
                structured_category=question.get("structured_category"),
                question_title=question.get("title") or "",
                panel_size=panel_size,
                session_id=session_id,
                question_index=question_index,
            )
            question["structured_score"] = structured_result
            question["structured_rule_version"] = structured_result["structured_rule_version"]
            question["score"] = float(structured_result["panel_final"])
            question["logic_score"] = None
            question["logic_rule_version"] = None
            events.append(("structured.category_score", {
                "round_index": round_index,
                "question_index": question_index,
                "category": structured_result.get("category"),
                "panel_final": structured_result.get("panel_final"),
                "simulated": True,
            }))
        elif not validity["answer_valid"]:
            if validity["score"] is None:
                question["score"] = None
                question["logic_score"] = None
                question["logic_rule_version"] = None
            elif qtype in ("general", "resume_specific", "hr"):
                logic = score_logic_answer(
                    answer_text,
                    question_title=question.get("title") or "",
                    keywords=question.get("keywords") or [],
                    lang=interview_lang,
                )
                question["logic_score"] = logic
                question["logic_rule_version"] = logic["logic_rule_version"]
                question["score"] = float(logic["total"])
                if qtype == "hr":
                    meta = session.setdefault("metadata", {})
                    signals = meta.setdefault("hr_consistency_signals", {})
                    adj = apply_hr_consistency(
                        {"theme": question.get("theme"), "answer": answer_text},
                        signals,
                    )
                    question["score"] = max(0.0, min(100.0, float(logic["total"]) + adj))
                    meta["hr_consistency_signals"] = signals
            else:
                question["score"] = float(validity["score"])
                question["logic_score"] = None
                question["logic_rule_version"] = None
        elif qtype == "hr":
            meta = session.setdefault("metadata", {})
            signals = meta.setdefault("hr_consistency_signals", {})
            hr_result = score_hr_answer(
                answer_text,
                question_title=question.get("title") or "",
                keywords=question.get("keywords") or [],
                theme=question.get("theme") or "motivation",
                session_signals=signals,
                declined=False,
            )
            question["logic_score"] = hr_result.get("logic_score")
            question["logic_rule_version"] = hr_result.get("logic_rule_version")
            question["score"] = hr_result.get("score")
            meta["hr_consistency_signals"] = signals
        elif qtype in ("general", "resume_specific"):
            logic = score_logic_answer(
                answer_text,
                question_title=question.get("title") or "",
                keywords=question.get("keywords") or [],
                lang=interview_lang,
            )
            question["logic_score"] = logic
            question["logic_rule_version"] = logic["logic_rule_version"]
            question["score"] = float(logic["total"])
        else:
            score, _reason = score_professional_answer(answer_text)
            question["score"] = score
            question["logic_score"] = None
            question["logic_rule_version"] = None

        from app.services.single_interview_taxonomy import evaluate_subtype_answer_signals

        subtype_eval = evaluate_subtype_answer_signals(
            answer_text,
            subtype=question.get("taxonomy_subtype"),
            question_title=question.get("title") or "",
        )
        question["taxonomy_evaluation"] = subtype_eval
        if validity["answer_valid"] and isinstance(question.get("score"), (int, float)):
            question["score"] = round(
                min(100.0, float(question["score"]) + min(6.0, float(subtype_eval.get("rubric_bonus") or 0.0))),
                1,
            )

        recompute_round_score(rounds[round_index])
        session["rounds"] = rounds
        session["updated_at"] = datetime.now(timezone.utc).isoformat()

        payload: dict[str, Any] = {
            "round_index": round_index,
            "question_index": question_index,
            "type": qtype,
            "score": question["score"],
            "logic_score": question.get("logic_score"),
            "taxonomy_evaluation": subtype_eval,
        }
        if qtype == "structured":
            payload["structured_score"] = question.get("structured_score")
        if validity["answer_valid"] and current_user.id == session["user_id"]:
            await stage_first_valid_answer(redis, session, received_at, round_index, question_index)
        return payload, events

    _, response = await update_practice_with_events(redis, session_id, current_user, apply)
    return response


async def post_negotiation_turn(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    *,
    round_index: int,
    message: str,
) -> dict:
    def apply(session):
        rounds = session.get("rounds") or []
        if round_index >= len(rounds):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid round index")
        round_data = rounds[round_index]
        if round_data.get("type") != "negotiation":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Round is not a negotiation round")

        negotiation = dict(round_data.get("negotiation") or {})
        result = process_negotiation_turn(negotiation, message)
        round_data["negotiation"] = negotiation
        if result.get("done") and result.get("round_score") is not None:
            round_data["score"] = result["round_score"]
        recompute_round_score(round_data)
        if result.get("done") and round_data.get("score") is None and result.get("round_score") is not None:
            round_data["score"] = result["round_score"]
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        events = [("negotiation.turn", {
            "round_index": round_index,
            "turn_index": len(negotiation.get("turns") or []) - 1,
            "state": result.get("state"),
            "done": result.get("done"),
        })]
        if result.get("done"):
            events.append(("negotiation.turns", {
                "round_index": round_index,
                "turn_count": len(negotiation.get("turns") or []),
                "outcome": result.get("outcome"),
            }))
        return {
            "round_index": round_index,
            "negotiation": negotiation,
            "hr_reply": result.get("hr_reply"),
            "state": result.get("state"),
            "offer": result.get("offer"),
            "done": result.get("done"),
            "evaluation": result.get("evaluation"),
            "round_score": round_data.get("score"),
            "disclaimer": result.get("disclaimer"),
        }, events

    _, response = await update_practice_with_events(redis, session_id, current_user, apply)
    return response


async def submit_reverse_qa(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    *,
    round_index: int,
    questions: list[str],
) -> dict:
    def apply(session):
        rounds = session.get("rounds") or []
        if round_index >= len(rounds):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid round index")
        round_data = rounds[round_index]
        if not round_data.get("reverse_qa"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Reverse Q&A not enabled for this round")

        cleaned = [(q or "").strip() for q in questions if (q or "").strip()][:3]
        if cleaned:
            items = score_reverse_batch(cleaned)
        else:
            script = load_negotiation_script()
            samples = list(script.get("sample_reverse_questions") or [])[:3]
            items = [{"question": s, "category": "sample", "score": None} for s in samples]

        round_data["reverse_qa_items"] = items
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        return {
            "round_index": round_index,
            "items": items,
            "skipped": len(cleaned) == 0,
            "sample_only": len(cleaned) == 0,
        }, [("reverse_qa.count", {
            "round_index": round_index,
            "count": len(cleaned),
            "skipped": len(cleaned) == 0,
        })]

    _, response = await update_practice_with_events(redis, session_id, current_user, apply)
    return response
