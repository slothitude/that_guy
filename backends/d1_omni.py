"""d1_omni — the same d1 recipe pinned to d1-omni (escalates back to d1-2B)."""

from d1 import decide as _decide


def decide(ctx: dict) -> dict:
    return _decide(ctx, model="d1-omni", escalate="d1-2B")
