"""Steps of the goal (Anya, 7.12.2026): a checklist of regular steps, each on its own weekdays."""

import json
import unittest
from datetime import date, timedelta
from unittest import mock

from fastapi import HTTPException

import main
import steps

START = date(2026, 11, 30)  # a Monday
PLAN = {
    "step": "заниматься дома 3 раза в неделю по 30 минут; делать массаж через день; спать до 23:30 каждый день",
    "step_min": "одно упражнение 2 минуты",
    "weekdays": "3-4 раза",
}


def flags(marks=None, plan=PLAN):
    out = {"planner": json.dumps(plan, ensure_ascii=False)}
    if marks is not None:
        out[steps.MARKS_KEY] = json.dumps(marks, ensure_ascii=False)
    return out


class Derive(unittest.TestCase):
    def test_plan_actions_become_steps_with_their_days(self):
        st = steps.load(flags())
        self.assertEqual([s["title"] for s in st],
                         ["Заниматься дома по 30 минут", "Делать массаж", "Спать до 23:30"])
        self.assertEqual([s["days"] for s in st], [[0, 2, 4], [0, 2, 4, 6], [0, 1, 2, 3, 4, 5, 6]])
        self.assertEqual(st[0]["min"], "одно упражнение 2 минуты")
        self.assertNotIn("min", st[1])
        self.assertEqual(len({s["id"] for s in st}), 3)
        self.assertEqual(steps.load(flags()), st)  # same ids every time: marks stay on their step

    def test_one_step_takes_the_plan_frequency_and_time(self):
        st = steps.load(flags(plan={"step": "откликаться 15 минут", "weekdays": "По будням", "when": "в 19:00"}))
        self.assertEqual([(s["title"], s["days"], s["time"]) for s in st],
                         [("Откликаться 15 минут", [0, 1, 2, 3, 4], "19:00")])

    def test_nothing_known_means_every_day_and_no_plan_no_steps(self):
        self.assertEqual(steps.load(flags(plan={"step": "читать"}))[0]["days"], list(steps.ALL))
        self.assertEqual(steps.load({}), [])
        self.assertEqual(steps.load({"planner": "{broken"}), [])

    def test_her_own_list_wins(self):
        own = [{"id": "t1", "title": "Теннис", "days": [1, 3], "time": "18:00"}, {"title": "", "days": [1]}]
        st = steps.load({**flags(), steps.STATE: json.dumps(own, ensure_ascii=False)})
        self.assertEqual(st, [{"id": "t1", "title": "Теннис", "days": [1, 3], "time": "18:00"}])

    def test_days_words(self):
        self.assertEqual(steps.days_of("по вторникам и четвергам"), (1, 3))
        self.assertEqual(steps.days_of("2 раза в неделю"), (1, 3))
        self.assertEqual(steps.days_of("ежедневно"), steps.ALL)
        self.assertEqual(steps.days_of("3 times a week"), (0, 2, 4))
        self.assertIsNone(steps.days_of("есть меньше сладкого"))
        # Anya 7.12: «три раза в день» is every day
        self.assertEqual(steps.days_of("есть три раза в день без пропусков"), steps.ALL)
        self.assertEqual(steps.days_of("пить воду 2 раза в день"), steps.ALL)
        self.assertEqual(steps.days_of("ходить 10 000 шагов в день по часам"), steps.ALL)
        self.assertEqual(steps.days_of("eat 3 times a day"), steps.ALL)
        self.assertEqual(steps.days_of("тренировка 3 раза в неделю по 1 разу в день"), (0, 2, 4))

    def test_her_plan_7_12(self):
        st = steps.load(flags(plan={
            "step": "ходить 10 000 шагов в день по часам; делать растяжку по 20 минут каждый день; есть три раза в день без пропусков",
            "weekdays": "3-4 раза",
        }))
        self.assertEqual([s["days"] for s in st], [list(steps.ALL)] * 3)

    def test_when_label(self):
        self.assertEqual(steps.when_label([0, 2, 4]), "пн, ср, пт")
        self.assertEqual(steps.when_label(steps.ALL), "каждый день")
        self.assertEqual(steps.when_label(steps.WORKDAYS, "en"), "on weekdays")


class DayMark(unittest.TestCase):
    def setUp(self):
        self.st = steps.load(flags())
        self.mon = START  # all three planned
        self.tue = START + timedelta(days=1)  # only sleep

    def mark(self, marks, day, i, tc):
        return steps.set_mark(marks, day, self.st[i]["id"], tc, day)

    def test_all_done_true_some_partial_pauses_false(self):
        m = steps.marks_of({})
        m = self.mark(m, self.mon, 0, "true")
        self.assertEqual(steps.resolve_day(m, self.st, self.mon, None)[0], "partial")
        m = self.mark(self.mark(m, self.mon, 1, "true"), self.mon, 2, "true")
        self.assertEqual(steps.resolve_day(m, self.st, self.mon, None)[0], "true")
        p = self.mark(steps.marks_of({}), self.tue, 2, "false")
        self.assertEqual(steps.resolve_day(p, self.st, self.tue, None)[0], "false")
        mn = self.mark(steps.marks_of({}), self.tue, 2, "partial")
        self.assertEqual(steps.resolve_day(mn, self.st, self.tue, None)[0], "partial")

    def test_a_day_mark_from_elsewhere_is_never_lowered(self):
        m = self.mark(steps.marks_of({}), self.mon, 0, "true")
        final, m = steps.resolve_day(m, self.st, self.mon, "true")  # the evening said «сделала»
        self.assertEqual(final, "true")
        m = self.mark(m, self.mon, 0, None)
        self.assertEqual(steps.resolve_day(m, self.st, self.mon, "true")[0], "true")

    def test_own_writes_follow_the_steps_down(self):
        m = self.mark(steps.marks_of({}), self.mon, 0, "true")
        final, m = steps.resolve_day(m, self.st, self.mon, None)
        m = self.mark(m, self.mon, 0, None)
        self.assertEqual(steps.resolve_day(m, self.st, self.mon, final)[0], None)

    def test_old_marks_are_dropped(self):
        m = steps.set_mark(steps.marks_of({}), START, "a", "true", START)
        m = steps.set_mark(m, START + timedelta(days=200), "a", "true", START + timedelta(days=200))
        self.assertEqual(list(m["d"]), [(START + timedelta(days=200)).isoformat()])


class Week(unittest.TestCase):
    def test_tracker_and_percent_of_the_whole_week(self):
        st = steps.load(flags())
        today = START + timedelta(days=2)  # Wednesday
        m = steps.marks_of({})
        m = steps.set_mark(m, START, st[0]["id"], "true", today)
        m = steps.set_mark(m, START, st[2]["id"], "partial", today)
        wk = steps.week(st, m, START, today, lambda d: (today - d).days in (0, 1), "ru")
        # planned: 3 + 4 + 7 = 14; got 1 + 0.5
        self.assertEqual(wk["pct"], round(100 * 1.5 / 14))
        train = wk["steps"][0]
        self.assertEqual(train["when"], "пн, ср, пт")
        self.assertEqual([c["planned"] for c in train["cells"]], [True, False, True, False, True, False, False])
        self.assertEqual(train["cells"][0]["mark"], "done")
        self.assertEqual([c["can_mark"] for c in train["cells"]], [False, False, True, False, False, False, False])
        self.assertTrue(train["cells"][2]["today"] and train["cells"][4]["future"])

    def test_today_list_only_planned(self):
        st = steps.load(flags())
        tue = START + timedelta(days=1)
        self.assertEqual([s["title"] for s in steps.today_list(st, steps.marks_of({}), tue)], ["Спать до 23:30"])

    def test_streak_counts_minimum_and_today_not_marked_does_not_break(self):
        d = lambda i: (START + timedelta(days=i)).isoformat()
        marks = {d(0): "true", d(1): "partial", d(2): "false", d(3): "true", d(4): "partial"}
        self.assertEqual(steps.streak(marks, START + timedelta(days=5), START), 2)
        self.assertEqual(steps.streak(marks, START + timedelta(days=4), START), 2)
        self.assertEqual(steps.streak(marks, START + timedelta(days=3), START), 1)  # day 2 paused: broken
        self.assertEqual(steps.streak({}, START, START), 0)


class StepEndpoint(unittest.TestCase):
    def call(self, body, *, today=START + timedelta(days=2), paid=True, current=None):
        written, patched, bumped = {}, [], []
        prof = {"cycle_start_date": START.isoformat(), "cycle_flags": flags()}
        st = steps.load(prof["cycle_flags"])
        body = {**body, "step": st[body.pop("i")]["id"]} if "i" in body else body

        def mark_flag(uid, key, value):
            written[key] = json.loads(value)
            return {**prof, "cycle_flags": {**prof["cycle_flags"], key: value}}

        with mock.patch.object(main, "_auth_telegram_id", lambda r, t: "77"), \
                mock.patch.object(main, "_resolve_user_profile", lambda t: prof), \
                mock.patch.object(main, "_profile_local_date", lambda p: today), \
                mock.patch.object(main, "_planner_paid", lambda p, d: paid), \
                mock.patch.object(main.db_store, "get_daily_summary", lambda uid, d: {"task_completed": current}), \
                mock.patch.object(main.db_store, "mark_cycle_flag", mark_flag), \
                mock.patch.object(main.db_store, "patch_daily_summary",
                                  lambda uid, d, **kw: patched.append((d, kw["task_completed"]))), \
                mock.patch.object(main, "_bump_streak_on_mark", lambda p, d: bumped.append(d)), \
                mock.patch.object(main, "_compute_weekly_score", lambda p, t: 0), \
                mock.patch.object(main, "_week_scores_array", lambda p, t: [0] * 12), \
                mock.patch.object(main.db_store, "update_profile", lambda *a: None), \
                mock.patch.object(main, "_planner_payload", lambda t, p: {"ok": True}):
            out = main.planner_step_endpoint(mock.Mock(), None, body)
        return out, written, patched, bumped

    def test_minimum_today_goes_to_the_day_and_the_streak(self):
        today = START + timedelta(days=2)
        out, written, patched, bumped = self.call({"date": today.isoformat(), "i": 0, "mark": "min"})
        self.assertEqual(out, {"ok": True})
        self.assertEqual(patched, [(today, "partial")])
        self.assertEqual(bumped, [today])
        self.assertEqual(list(written[steps.MARKS_KEY]["d"][today.isoformat()].values()), ["partial"])

    def test_pause_does_not_bump_the_streak(self):
        today = START + timedelta(days=2)
        _, _, patched, bumped = self.call({"date": today.isoformat(), "i": 0, "mark": "pause"})
        self.assertEqual((patched, bumped), ([(today, "false")], []))

    def test_day_already_done_elsewhere_is_not_rewritten(self):
        today = START + timedelta(days=2)
        _, _, patched, _ = self.call({"date": today.isoformat(), "i": 0, "mark": "done"}, current="true")
        self.assertEqual(patched, [])

    def test_refused(self):
        today = START + timedelta(days=2)
        for body in ({"date": today.isoformat(), "i": 0, "mark": "wow"},
                     {"date": (today - timedelta(days=2)).isoformat(), "i": 0, "mark": "done"},
                     {"date": (today + timedelta(days=1)).isoformat(), "i": 0, "mark": "done"},
                     {"date": (today - timedelta(days=1)).isoformat(), "i": 0, "mark": "done"},  # Tue: no training
                     {"date": today.isoformat(), "step": "nope", "mark": "done"}):
            with self.assertRaises(HTTPException) as cm:
                self.call(dict(body))
            self.assertEqual(cm.exception.status_code, 400, body)

    def test_week_two_locked_without_payment(self):
        today = START + timedelta(days=9)  # Wednesday of week 2
        with self.assertRaises(HTTPException) as cm:
            self.call({"date": today.isoformat(), "i": 0, "mark": "done"}, today=today, paid=False)
        self.assertEqual(cm.exception.status_code, 403)


class Payload(unittest.TestCase):
    def test_steps_added_to_the_planner(self):
        today = START + timedelta(days=2)
        prof = {"cycle_flags": flags(), "language_code": "ru"}
        payload = {"weeks": [{"n": 1, "start": START.isoformat(), "current": True, "locked": False, "pct": 50}]}
        with mock.patch.object(main, "ui_lang", lambda p: "ru"):
            out = main._planner_with_steps(payload, prof, start=START, today=today,
                                           days={START.isoformat(): {"mark": "true"},
                                                 (START + timedelta(days=1)).isoformat(): {"mark": "partial"}})
        self.assertEqual(out["path"], {"day": 3, "of": 84, "streak": 2, "left": 81})
        self.assertEqual(len(out["today_steps"]), 3)
        self.assertEqual(len(out["weeks"][0]["steps"]), 3)
        self.assertEqual(out["weeks"][0]["pct"], 0)

    def test_no_steps_keeps_the_old_planner(self):
        payload = {"weeks": [{"n": 1, "start": START.isoformat(), "current": True, "locked": False, "pct": 50}]}
        with mock.patch.object(main, "ui_lang", lambda p: "ru"):
            out = main._planner_with_steps(payload, {"cycle_flags": {}}, start=START, today=START, days={})
        self.assertEqual((out["today_steps"], out["weeks"][0]["pct"]), ([], 50))
        self.assertNotIn("steps", out["weeks"][0])


if __name__ == "__main__":
    unittest.main()
