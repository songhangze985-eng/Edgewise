from app.data.interview_rounds import OPEN_QUESTION_TYPES
from app.services.logic_scorer import score_logic_answer
from app.services.professional_scorer import score_professional_answer


def apply_standard_answer_score(question: dict, answer_text: str, validity: dict, *, lang: str | None) -> None:
    logic = None
    if not validity["answer_valid"] and validity["score"] is None:
        score = None
    elif question.get("type") in OPEN_QUESTION_TYPES:
        logic = score_logic_answer(
            answer_text,
            question_title=question.get("title") or "",
            keywords=question.get("keywords") or [],
            lang=lang,
        )
        score = float(logic["total"])
    elif validity["answer_valid"]:
        score, _ = score_professional_answer(answer_text)
    else:
        score = float(validity["score"])

    question["score"] = score
    question["logic_score"] = logic
    question["logic_rule_version"] = logic["logic_rule_version"] if logic is not None else None
