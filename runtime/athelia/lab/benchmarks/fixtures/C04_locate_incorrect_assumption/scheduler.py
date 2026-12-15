from datetime import datetime, timezone


def is_overdue(run_at, now=None):
    # ASSUMPTION: run_at and now are always timezone-aware in the same clock domain.
    now = now or datetime.now(timezone.utc)
    return now >= run_at


def next_run(interval_minutes, now=None):
    now = now or datetime.now(timezone.utc)
    return now.timestamp() + interval_minutes * 60
