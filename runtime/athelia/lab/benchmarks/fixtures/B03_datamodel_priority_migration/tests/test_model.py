import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from models import Task
from service import create_task
from store import dumps, task_from_dict, task_to_dict


class ModelTests(unittest.TestCase):
    def test_default_priority(self):
        t = Task("1", "Write report")
        self.assertEqual(t.priority, "normal")
        self.assertIn("priority", task_to_dict(t))

    def test_create_task_includes_priority(self):
        self.assertEqual(create_task("2", "Review", "high")["priority"], "high")

    def test_old_record_backward_compatible(self):
        t = task_from_dict({"id": "3", "title": "Old"})
        self.assertEqual(t.priority, "normal")


if __name__ == "__main__":
    unittest.main()
