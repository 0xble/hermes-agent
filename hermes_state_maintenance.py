"""Retention setting shared by the CLI and gateway."""

from typing import Optional


def cron_retention_days(sessions_cfg) -> Optional[int]:
    """``sessions.cron_retention_days`` as whole days, or None (unset, malformed, non-finite or
    negative: off). Never raises: a bad value must not skip the general prune with it."""
    import math
    value = sessions_cfg.get("cron_retention_days")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
    except OverflowError:  # an int too large for a float
        return None
    return int(value)
