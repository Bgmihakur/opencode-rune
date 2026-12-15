from datetime import datetime

def is_due_local(schedule, now=None):
    return datetime.fromisoformat(schedule["due_at"]) <= (now or datetime.now())
