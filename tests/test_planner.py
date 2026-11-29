"""«Мой планер» (Anya, 29.11.2026): filled only from what she said and marked."""

import json
import unittest
from datetime import date, timedelta
from unittest import mock

from fastapi import HTTPException

import main
import planner

START = date(2026, 11, 20)  # a Friday: the planner week runs Fri-Thu, from her own start


def build(today, *, paid=True, flags=None, days=None, summaries=None, weekly="Отправить 5 резюме"):
    prof = {"main_goal": "Найти работу", "weekly_goal": weekly, "cycle_flags": flags or {}}
    return planner.build(prof, start=START, today=today, days=days or {}, week_summaries=summaries or [],
                         paid=paid, lang="ru")


class Build(unittest.TestCase):
    def test_first_week_from_profile_and_days(self):
        today = START + timedelta(days=2)
        out = build(today, days={
            START.isoformat(): {"task": "Обновить резюме", "mark": "true"},
            (START + timedelta(days=1)).isoformat(): {"task": "Найти 3 вакансии", "mark": "partial"},
        })
        self.assertEqual(out["current_week"], 1)
        self.assertEqual(out["goal"], "Найти работу")
        wk = out["weeks"][0]
        self.assertEqual(wk["goal"], "Отправить 5 резюме")
        self.assertEqual([d["dow"] for d in wk["days"]], ["Пт", "Сб", "Вс", "Пн", "Вт", "Ср", "Чт"])
        self.assertEqual([d["mark"] for d in wk["days"][:3]], ["done", "min", ""])
        self.assertEqual(wk["days"][0]["task"], "Обновить резюме")
        self.assertEqual([d["can_mark"] for d in wk["days"][:4]], [False, True, True, False])
        self.assertTrue(wk["days"][2]["today"] and wk["days"][3]["future"])
        self.assertNotIn("result", wk)

    def test_nothing_made_up(self):
        wk = build(START, weekly="")["weeks"][0]
        self.assertEqual(wk["goal"], "")
        for k in ("step", "step_min", "when", "weekdays", "derail"):
            self.assertNotIn(k, wk)
        self.assertEqual(build(START)["why"], "")

    def test_new_first_evening_fields_show_up(self):
        flags = {planner.STATE: json.dumps({"why": "хочу спокойствия", "step": "откликаться 15 минут",
                                            "step_min": "открыть сайт вакансий", "junk": "x"}, ensure_ascii=False)}
        out = build(START, flags=flags)
        self.assertEqual(out["why"], "хочу спокойствия")
        self.assertEqual(out["weeks"][0]["step_min"], "открыть сайт вакансий")
        self.assertNotIn("junk", out["weeks"][0])

    def test_past_week_from_snapshot_and_review(self):
        flags = {planner.snapshot_key(1): json.dumps({"goal": "Первая неделя"}, ensure_ascii=False)}
        out = build(START + timedelta(days=9), flags=flags, weekly="Вторая неделя", summaries=[
            {"week_start": START.isoformat(), "achievements": "отправила 4", "challenges": "усталость"},
        ])
        w1, w2 = out["weeks"]
        self.assertEqual((w1["goal"], w2["goal"]), ("Первая неделя", "Вторая неделя"))
        self.assertEqual(w1["result"], {"good": "отправила 4", "hard": "усталость"})
        self.assertTrue(w2["current"] and not w1["current"])

    def test_not_paid_keeps_week_one_only(self):
        flags = {planner.snapshot_key(2): json.dumps({"goal": "оплаченная неделя"}, ensure_ascii=False)}
        out = build(START + timedelta(days=22), paid=False, flags=flags)
        self.assertEqual([w["locked"] for w in out["weeks"]], [False, False, True, True])
        self.assertEqual(out["weeks"][1]["goal"], "оплаченная неделя")
        self.assertNotIn("days", out["weeks"][3])
        self.assertNotIn("goal", out["weeks"][3])

    def test_mark_window(self):
        today = START + timedelta(days=5)
        self.assertTrue(planner.mark_allowed(START, today, today))
        self.assertTrue(planner.mark_allowed(START, today, today - timedelta(days=1)))
        self.assertFalse(planner.mark_allowed(START, today, today - timedelta(days=2)))
        self.assertFalse(planner.mark_allowed(START, today, today + timedelta(days=1)))
        self.assertFalse(planner.mark_allowed(START, START, START - timedelta(days=1)))

    def test_snapshot_keeps_the_week_goal(self):
        snap = json.loads(planner.snapshot({"weekly_goal": "цель", "cycle_flags": {}}))
        self.assertEqual(snap, {"goal": "цель"})


class MarkEndpoint(unittest.TestCase):
    def call(self, body, *, today=START + timedelta(days=3), paid=True):
        applied, patched = [], []
        prof = {"cycle_start_date": START.isoformat(), "weekly_goal": "", "cycle_flags": {}}
        with mock.patch.object(main, "_auth_telegram_id", lambda r, t: "77"), \
                mock.patch.object(main, "_resolve_user_profile", lambda t: prof), \
                mock.patch.object(main, "_profile_local_date", lambda p: today), \
                mock.patch.object(main, "_planner_paid", lambda p, d: paid), \
                mock.patch.object(main, "_apply_task_outcome_to_profile",
                                  lambda cid, p, tc, telegram_id=None: applied.append(tc)), \
                mock.patch.object(main.db_store, "patch_daily_summary",
                                  lambda uid, d, **kw: patched.append((d, kw["task_completed"]))), \
                mock.patch.object(main, "_compute_weekly_score", lambda p, t: 0), \
                mock.patch.object(main, "_week_scores_array", lambda p, t: [0] * 12), \
                mock.patch.object(main.db_store, "update_profile", lambda *a: None), \
                mock.patch.object(main, "_planner_payload", lambda t, p: {"ok": True}):
            out = main.planner_mark_endpoint(mock.Mock(), None, body)
        return out, applied, patched

    def test_today_goes_through_the_evening_path(self):
        today = START + timedelta(days=3)
        _, applied, patched = self.call({"date": today.isoformat(), "mark": "min"})
        self.assertEqual((applied, patched), (["partial"], []))

    def test_yesterday_is_written_to_its_day(self):
        y = START + timedelta(days=2)
        _, applied, patched = self.call({"date": y.isoformat(), "mark": "pause"})
        self.assertEqual((applied, patched), ([], [(y, "false")]))

    def test_refused(self):
        for body in ({"date": (START + timedelta(days=1)).isoformat(), "mark": "done"},
                     {"date": (START + timedelta(days=4)).isoformat(), "mark": "done"},
                     {"date": (START + timedelta(days=3)).isoformat(), "mark": "maybe"},
                     {"date": "x", "mark": "done"}):
            with self.assertRaises(HTTPException):
                self.call(body)

    def test_locked_week(self):
        today = START + timedelta(days=8)
        with self.assertRaises(HTTPException) as e:
            self.call({"date": today.isoformat(), "mark": "done"}, today=today, paid=False)
        self.assertEqual(e.exception.status_code, 403)
        _, applied, _ = self.call({"date": today.isoformat(), "mark": "done"}, today=today, paid=True)
        self.assertEqual(applied, ["true"])


class Buttons(unittest.TestCase):
    def test_planner_button_opens_the_tab(self):
        btn = main.ob.planner_button("https://x.up.railway.app", 5, "ru")
        self.assertEqual(btn.text, "📒 Открыть мой планер")
        self.assertTrue(btn.web_app.url.endswith("&tab=planner"))

    def test_command_registered(self):
        app = mock.Mock()
        main._register_telegram_handlers(app)
        cmds = [c.args[0].commands for c in app.add_handler.call_args_list
                if hasattr(c.args[0], "commands")]
        self.assertTrue(any("planner" in c for c in cmds))


if __name__ == "__main__":
    unittest.main()
