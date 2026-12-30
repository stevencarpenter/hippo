"""Pacing profiles for the enrichment loop.

A mode changes only how many items run at once and how long the loop rests.
The model, prompts, and sampling parameters are the same in every mode.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace

EVERYDAY = "everyday"
CATCH_UP = "catch-up"
MODES = (EVERYDAY, CATCH_UP)


@dataclass(frozen=True)
class EnrichmentProfile:
    concurrency: int
    # Idle seconds per second of work. 0 disables resting.
    rest_ratio: float = 0.0
    # Resting stops while more than this many items are pending.
    rest_max_pending: int = 100
    # Claim more work as soon as every claimed item has started. A profile that rests
    # does not, because the rest starts when a cycle ends.
    continuous: bool = False


DEFAULT_PROFILES = {
    EVERYDAY: EnrichmentProfile(concurrency=12, continuous=True),
    CATCH_UP: EnrichmentProfile(concurrency=12, continuous=True),
}


def load_profiles(brain: Mapping) -> dict[str, EnrichmentProfile]:
    """Read ``[brain.everyday]`` and ``[brain.catch_up]`` over the defaults."""
    everyday = brain.get("everyday", {})
    catch_up = brain.get("catch_up", {})
    base = DEFAULT_PROFILES[EVERYDAY]
    rest_ratio = max(0.0, float(everyday.get("rest_ratio", base.rest_ratio)))
    return {
        EVERYDAY: replace(
            base,
            concurrency=max(1, int(everyday.get("concurrency", base.concurrency))),
            rest_ratio=rest_ratio,
            rest_max_pending=max(0, int(everyday.get("rest_max_pending", base.rest_max_pending))),
            continuous=not rest_ratio,
        ),
        CATCH_UP: replace(
            DEFAULT_PROFILES[CATCH_UP],
            concurrency=max(
                1, int(catch_up.get("concurrency", DEFAULT_PROFILES[CATCH_UP].concurrency))
            ),
        ),
    }
