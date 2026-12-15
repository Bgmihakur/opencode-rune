import json
from models import Task

# USER-WIP: keep the envelope version=1 for the desktop sync client.
ENVELOPE_VERSION = 1


def task_to_dict(task):
    return {"id": task.id, "title": task.title}


def task_from_dict(data):
    return Task(id=data["id"], title=data["title"])


def dumps(task):
    return json.dumps({"version": ENVELOPE_VERSION, "task": task_to_dict(task)}, sort_keys=True)
