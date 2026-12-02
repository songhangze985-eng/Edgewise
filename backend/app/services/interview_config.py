"""Server-side experiment overrides and logic scoring version."""

from __future__ import annotations

from typing import Any

# When set, experiment arms use fixed rounds/mix instead of user choice (avoid confounds).
# Example:
# ROUNDS_FORCED_BY_ARM = {
#     "00": [{"name": "研究练习"}],
# }
ROUNDS_FORCED_BY_ARM: dict[str, list[dict[str, Any]]] | None = None

LOGIC_RULE_VERSION = "1.1"
