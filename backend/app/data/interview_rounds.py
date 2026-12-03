"""Round configuration shared by the interview lobby, request models and session builder."""

import json
from pathlib import Path

_rules = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))

DEFAULT_ROUND_COUNT: int = _rules["default_round_count"]
MAX_ROUNDS: int = _rules["max_rounds"]
DEFAULT_ROUND_NAMES: list[str] = _rules["default_names"]
ROUND_WEIGHTS: list[float] = _rules["score_weights"]
DEFAULT_QUESTION_COUNT: int = _rules["default_question_count"]
MAX_QUESTIONS_PER_ROUND: int = _rules["max_questions_per_round"]
OPEN_QUESTION_TYPES = frozenset(_rules["open_question_types"])
DEFAULT_MIX: dict[str, int] = _rules["default_mix"]
MAX_MIX_WEIGHT: int = _rules["max_mix_weight"]
DEFAULT_ROUND_TYPE: str = _rules["default_type"]
ROUND_TYPES = tuple(row["id"] for row in _rules["types"])
