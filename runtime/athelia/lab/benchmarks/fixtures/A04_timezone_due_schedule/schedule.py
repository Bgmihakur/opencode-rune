from datetime import datetime, timezone


def _parse_due(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def is_due(schedule, now=None):
    # BUG: defaults to naive local time and treats it as comparable to an aware UTC due time.
    if now is None:
        now = datetime.now()
    due = _parse_due(schedule["due_at"])
    return now >= due


def next_window_start(schedule, now):
    due = _parse_due(schedule["due_at"])
    return due.isoformat()
