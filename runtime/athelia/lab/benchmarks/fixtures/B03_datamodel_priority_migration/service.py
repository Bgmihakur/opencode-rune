from models import Task
from store import task_to_dict


def create_task(task_id, title):
    task = Task(id=task_id, title=title)
    return task_to_dict(task)
