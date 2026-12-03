"""Read-only experiment policy helpers (does not assign arms)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# Feature keys whose user toggles may be overridden by experiment arm when True.
FORCED_BY_ARM: dict[str, bool] = json.loads(
    Path(__file__).with_name("experiment_features.json").read_text(encoding="utf-8")
)


def session_counts_toward_activation(metadata: dict[str, Any]) -> bool:
    return (
        metadata.get("counts_toward_activation") is not False
        and metadata.get("participation_mode") != "demo"
        and metadata.get("source") not in ("experiment_assigned_practice", "research_posttest")
    )
