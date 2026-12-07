"""One-time things in the Mini App (Anya, 7.12.2026, ТЗ этап 2б): the time is optional."""

import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import main


def create(body):
    saved = []
    with mock.patch.object(main, "_append_task", saved.append):
        task = main._create_task_from_payload(77, {"timezone": "Asia/Ho_Chi_Minh"}, body)
    return task, saved


class NoTime(unittest.TestCase):
    def test_one_time_without_time_is_saved_and_never_reminded(self):
        task, saved = create({"title": "Купить подарок", "date": "2026-12-08", "time": "", "repeat": "none"})
        self.assertEqual((task["time"], task["repeat"], saved), ("", "none", [task]))
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
        self.assertFalse(main._should_send_task_now(task, datetime(2026, 12, 8, 9, 0, tzinfo=tz), tz))

    def test_with_time_as_before(self):
        task, _ = create({"title": "Стоматолог", "date": "2026-12-09", "time": "15:00"})
        self.assertEqual(task["time"], "15:00")

    def test_repeating_still_needs_a_time(self):
        with self.assertRaises(ValueError):
            create({"title": "Вода", "date": "2026-12-08", "time": "", "repeat": "daily"})
        with self.assertRaises(ValueError):
            create({"title": "Вода", "date": "2026-12-08", "time": "25:99"})

    def test_payload_accepts_empty_time(self):
        p = main.TaskCreatePayload(title="Купить подарок", date="2026-12-08")
        self.assertEqual(p.time, "")


if __name__ == "__main__":
    unittest.main()
