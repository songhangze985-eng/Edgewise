"""Session difficulty codes and their stored question-bank labels."""

import json
from pathlib import Path

DIFFICULTY_LABELS: dict[str, str] = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
