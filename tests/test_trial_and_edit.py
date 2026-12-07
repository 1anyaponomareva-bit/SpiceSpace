"""7.12.2026: 2 days with Space before paying, Anya's own account always open, steps changed by hand."""
import asyncio
import json
import os
import sys
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import first_evening as fe  # noqa: E402
import main  # noqa: E402
import steps  # noqa: E402

D = date(2026, 12, 8)


class Trial(unittest.TestCase):
    def test_days_0_1_2_are_open(self):
        flags = {fe.FLAG: "x", fe.FLAG_TRIAL: D.isoformat()}
        prof = {"cycle_flags": flags}
        got = [main._profile_in_trial(prof, D + timedelta(days=i)) for i in range(-1, 5)]
        self.assertEqual(got, [False, True, True, True, False, False])

    def test_people_before_keep_no_free_days(self):
        prof = {"cycle_flags": {fe.FLAG: "x"}}
        self.assertFalse(main._profile_in_trial(prof, D))

    def test_week_touches_start_on_day_3(self):
        got = [fe.week_touch_kind(i, trial=True) for i in range(8)]
        self.assertEqual(got, ["", "", "", "day3", "step", "step", "day6", ""])
        self.assertEqual(fe.week_touch_kind(2), "day3")  # without the 2 days, as before

    def test_offer_text(self):
        t = fe.trial_offer_text("ru", "Аня", 3, 4)
        self.assertTrue(t.startswith("Аня, наши 2 дня позади. За эти дни ты отметила 3 из 4 шагов"))
        self.assertIn("до завтрашнего вечера", t)
        self.assertNotIn("бесплатн", t.lower())
        t = fe.trial_offer_text("ru", "", 0, 4)
        self.assertTrue(t.startswith("Наши 2 дня позади. План у тебя есть"))
        self.assertNotIn("—", t + str(fe.t("ru", "trial_start")))

    def test_bonus_holds_till_the_next_day(self):
        flags = {fe.FLAG_BONUS: D.isoformat()}
        self.assertTrue(fe.bonus_applies(flags, "3m", D + timedelta(days=1)))
        self.assertFalse(fe.bonus_applies(flags, "3m", D + timedelta(days=2)))


class Offer(unittest.TestCase):
    def run_offer(self, day, flags_extra=None, marks=None):
        flags = {fe.FLAG: "x", fe.FLAG_TRIAL: D.isoformat(),
                 "planner": json.dumps({"step": "гулять каждый день; спать до 01:00 каждый день"}, ensure_ascii=False)}
        flags.update(flags_extra or {})
        st = steps.load(flags)
        if marks:
            m = steps.marks_of({})
            for i, (off, idx) in enumerate(marks):
                m = steps.set_mark(m, D + timedelta(days=off), st[idx]["id"], "true", D + timedelta(days=2))
            flags[steps.MARKS_KEY] = json.dumps(m)
        prof = {"name": "Аня", "cycle_flags": flags, "language_code": "ru"}
        sent, marked = [], {}
        bot = mock.Mock()

        async def send(**kw):
            sent.append(kw["text"])
        bot.send_message = send
        with mock.patch.object(main.lava_pay, "enabled", lambda: True), \
                mock.patch.object(main.lava_pay, "load_offers", mock.AsyncMock()), \
                mock.patch.object(main.lava_pay, "available_plans", lambda: ["3m", "1m"]), \
                mock.patch.object(main.lava_pay, "shown_price", lambda p, l: "990 ₽"), \
                mock.patch.object(main.lava_pay, "plan_rub", lambda p: 2500 if p == "3m" else 990), \
                mock.patch.object(main, "_profile_is_premium_active", lambda p, d: False), \
                mock.patch.object(main, "_pay_mark", lambda *a: None), \
                mock.patch.object(main.db_store, "mark_cycle_flag", lambda c, k, v=True: marked.__setitem__(k, v)):
            asyncio.run(main._fe_trial_offer(bot, 77, prof, D + timedelta(days=day), {}))
        return sent, marked

    def test_evening_of_day_2_with_results(self):
        sent, marked = self.run_offer(2, marks=[(1, 0), (1, 1), (2, 0)])
        self.assertEqual(len(sent), 1)
        self.assertIn("3 из 4 шагов", sent[0])
        self.assertEqual(marked[fe.FLAG_BONUS], (D + timedelta(days=2)).isoformat())
        self.assertIn(fe.FLAG_TRIAL_OFFER, marked)

    def test_not_on_other_days_and_not_twice(self):
        self.assertEqual(self.run_offer(1)[0], [])
        self.assertEqual(self.run_offer(3)[0], [])
        self.assertEqual(self.run_offer(2, {fe.FLAG_TRIAL_OFFER: "x"})[0], [])


class Owner(unittest.TestCase):
    def test_owner_always_open(self):
        prof = {"user_id": main.ADMIN_TELEGRAM_ID, "cycle_flags": {fe.FLAG: "x"}}
        with mock.patch.object(main, "SUBSCRIPTIONS_ENABLED", True):
            self.assertTrue(main._profile_has_daily_access(prof, D))
            self.assertTrue(main._planner_paid(prof, D))
            self.assertFalse(main._profile_has_daily_access({"user_id": 5, "cycle_flags": {fe.FLAG: "x"}}, D))


class Edit(unittest.TestCase):
    CUR = [{"id": "s1", "title": "Гулять", "days": [0, 1, 2, 3, 4, 5, 6], "time": "09:00", "min": "5 минут"},
           {"id": "s2", "title": "Растяжка", "days": [0, 2, 4], "time": ""}]

    def test_change_add_remove(self):
        out = steps.edited(self.CUR, [{"id": "s1", "title": "гулять 8000 шагов", "days": [0, 1, 2, 3, 4]},
                                      {"title": "спать до 01:00", "days": [0, 1, 2, 3, 4, 5, 6]}], salt="a")
        self.assertEqual([s["title"] for s in out], ["Гулять 8000 шагов", "Спать до 01:00"])
        self.assertEqual(out[0]["id"], "s1")
        self.assertEqual((out[0]["time"], out[0]["min"]), ("09:00", "5 минут"))
        self.assertTrue(out[1]["id"].startswith("n"))
        self.assertNotIn(out[1]["id"], {"s1", "s2"})

    def test_bad_input(self):
        for bad in ([{"title": "", "days": [1]}], [{"title": "x", "days": []}], "x",
                    [{"title": f"s{i}", "days": [1]} for i in range(9)]):
            with self.assertRaises(ValueError):
                steps.edited(self.CUR, bad)

    def test_endpoint_saves_her_list(self):
        prof = {"cycle_flags": {"planner": json.dumps({"step": "гулять каждый день"}, ensure_ascii=False)}}
        sid = steps.load(prof["cycle_flags"])[0]["id"]
        written = {}

        def mark_flag(uid, key, value):
            written[key] = json.loads(value)
            return {**prof, "cycle_flags": {**prof["cycle_flags"], key: value}}

        body = {"steps": [{"id": sid, "title": "Гулять", "days": [0, 1, 2]}, {"title": "Спать до 01:00", "days": [0, 1, 2, 3, 4, 5, 6]}]}
        with mock.patch.object(main, "_auth_telegram_id", lambda r, t: "77"), \
                mock.patch.object(main, "_resolve_user_profile", lambda t: prof), \
                mock.patch.object(main.db_store, "mark_cycle_flag", mark_flag), \
                mock.patch.object(main, "_planner_payload", lambda t, p: {"ok": True}):
            self.assertEqual(main.planner_steps_endpoint(mock.Mock(), None, body), {"ok": True})
            with self.assertRaises(main.HTTPException):
                main.planner_steps_endpoint(mock.Mock(), None, {"steps": []})
        self.assertEqual([s["title"] for s in written[steps.STATE]], ["Гулять", "Спать до 01:00"])
        self.assertEqual(written[steps.STATE][0]["id"], sid)


if __name__ == "__main__":
    unittest.main()
