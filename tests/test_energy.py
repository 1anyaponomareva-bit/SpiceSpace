"""«Сколько у тебя сегодня сил?» for new people only (Anya, 25.11.2026)."""

import asyncio
import re
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import energy
import main
import onboarding_flow as ob

MSK = ZoneInfo("Europe/Moscow")
T0 = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)  # 12:00 in Moscow


def iso(dt):
    return dt.isoformat(timespec="seconds")


class Texts(unittest.TestCase):
    def every(self):
        out = [energy.QUESTION, energy.OFFER, energy.FOLLOW_UP, energy.WARM, energy.MEDICAL, *energy.ZERO,
               *energy.FOLLOW_UP_REPLY.values()]
        for cat in energy.DEEDS.values():
            for level in ("yes", "low"):
                self.assertEqual(len(set(cat[level])), 3)
                out += cat[level]
        return out

    def test_rules_of_the_house(self):
        for t in self.every():
            self.assertNotIn("—", t)
            self.assertNotRegex(t.lower(), r"бесплат|\bнадо\b|должн|мамоч|калори")

    def test_food_deeds_have_no_diet(self):
        for t in energy.DEEDS["food"]["yes"] + energy.DEEDS["food"]["low"]:
            self.assertNotRegex(t, r"порци|меньше|вес\b|голод|дефицит")


class Category(unittest.TestCase):
    def test_goals(self):
        for goal, cat in {
            "Похудеть на 5 кг": "food", "минус 7 к лету": "food", "перестать есть сладкое": "food",
            "Накачать пресс": "body", "ходить в зал 3 раза": "body", "Найти новую работу": "work",
            "накопить 300 тысяч": "money", "запустить блог о дизайне": "business",
            "ложиться спать до 23": "sleep", "наладить отношения с мужем": "love",
            "выучить английский": "other", "": "other", "закончить диплом": "other",
        }.items():
            self.assertEqual(energy.category(goal), cat, goal)

    def test_weekly_goal_only_when_the_main_one_says_nothing(self):
        self.assertEqual(energy.category("стать спокойнее", "ложиться спать вовремя"), "sleep")
        self.assertEqual(energy.category("найти работу", "3 тренировки"), "work")

    def test_medical(self):
        for t in ("питание при ГСД", "я беременна", "у меня диабет", "было РПП", "пью таблетки"):
            self.assertTrue(energy.medical(t), t)
        for t in ("похудеть к лету", "больше гулять"):
            self.assertFalse(energy.medical(t), t)


class Answer(unittest.TestCase):
    def test_deeds_do_not_repeat_for_three_days(self):
        state, seen = {"shown": "a"}, set()
        for i in range(3):
            state, text, offer = energy.answer({**state, "shown": str(i)}, "low", "work", False)
            seen.add(text)
            self.assertTrue(offer)
        self.assertEqual(len(seen), 3)

    def test_zero_gives_nothing_to_do(self):
        _, text, offer = energy.answer({}, "zero", "food", False)
        self.assertFalse(offer)
        self.assertIn(text, energy.ZERO)

    def test_illness(self):
        for cat in ("food", "body"):
            self.assertEqual(energy.answer({}, "yes", cat, True)[1:], (energy.MEDICAL, False))
        self.assertTrue(energy.answer({}, "yes", "work", True)[2])


class Evening(unittest.TestCase):
    def test_silent_two_evenings(self):
        s = energy.shown({}, T0, 0)
        self.assertEqual(energy.silent_now(s, []), 1)
        self.assertEqual(energy.evening_kind(s, 1, date(2026, 11, 28), MSK), "question")
        s = energy.shown(s, T0 + timedelta(days=1), 1)
        self.assertEqual(energy.silent_now(s, []), 2)
        self.assertEqual(energy.evening_kind(s, 2, date(2026, 11, 29), MSK), "warm")
        s["warm"] = "2026-11-29"
        self.assertEqual(energy.evening_kind(s, 2, date(2026, 11, 30), MSK), "none")
        self.assertEqual(energy.evening_kind(s, 2, date(2026, 12, 1), MSK), "warm")

    def test_any_reply_brings_it_back(self):
        s = energy.shown(energy.shown({}, T0, 0), T0 + timedelta(days=1), 1)
        self.assertEqual(energy.silent_now(s, [iso(T0 + timedelta(days=1, hours=2))]), 0)
        s2, _, _ = energy.answer(s, "low", "other", False)
        self.assertEqual(energy.silent_now(s2, []), 0)
        self.assertEqual(energy.silent_now(s, [iso(T0)]), 2)  # an older message does not count

    def test_asked_once_a_day(self):
        s = energy.shown({}, T0, 0)
        self.assertEqual(energy.evening_kind(s, 1, date(2026, 11, 27), MSK), "none")


class FollowUp(unittest.TestCase):
    def check(self, after, local_hour, slots=("09:00", "21:00"), times=()):
        s = energy.take({"shown": "x"}, T0)
        local = datetime(2026, 11, 27, local_hour, 30, tzinfo=MSK)
        return energy.follow_up(s, T0 + after, local, list(slots), list(times))

    def test_once_after_two_hours(self):
        self.assertEqual(self.check(timedelta(hours=1, minutes=59), 14), "")
        self.assertEqual(self.check(timedelta(hours=2), 14), "send")
        self.assertEqual(energy.follow_up({"take_at": iso(T0), "fu": "send"}, T0 + timedelta(hours=3),
                                          datetime(2026, 11, 27, 15, 0, tzinfo=MSK), [], []), "")
        self.assertEqual(energy.follow_up({}, T0, datetime(2026, 11, 27, 15, 0, tzinfo=MSK), [], []), "")

    def test_not_at_night_not_next_to_other_messages(self):
        self.assertEqual(self.check(timedelta(hours=2), 23), "")
        self.assertEqual(self.check(timedelta(hours=2), 8), "")
        self.assertEqual(self.check(timedelta(hours=2), 20), "")  # 20:30, evening at 21:00
        self.assertEqual(self.check(timedelta(hours=5), 14), "drop")

    def test_not_when_she_wrote(self):
        self.assertEqual(self.check(timedelta(hours=2), 14, times=[iso(T0 + timedelta(hours=1))]), "drop")


class OnlyNew(unittest.TestCase):
    def test_flag_and_language(self):
        self.assertFalse(energy.is_on({"language_code": "ru", "cycle_flags": {}}))
        self.assertFalse(energy.is_on({"language_code": "en", "cycle_flags": {energy.ON: True}}))
        self.assertTrue(energy.is_on({"language_code": "ru", "cycle_flags": {energy.ON: True}}))
        self.assertFalse(energy.is_on(None))

    def test_switch_and_crisis(self):
        p = {"language_code": "ru", "cycle_flags": {energy.ON: True}}
        self.assertTrue(main._energy_on(1, p))
        with mock.patch.object(main, "ENERGY_ENABLED", False):
            self.assertFalse(main._energy_on(1, p))
        with mock.patch.object(main.safety, "in_crisis_window", return_value=True):
            self.assertFalse(main._energy_on(1, p))

    def end(self, lang="ru", own_trial="", hour=15):
        sent, fn = [], mock.AsyncMock(return_value=True)

        class Msg:
            async def reply_text(self, text, reply_markup=None, **kw):
                sent.append(text)

        prof = {"name": "Аня", "main_goal": "Цель", "weekly_goal": "Неделя", "morning_time": "09:00",
                "evening_time": "21:00", "timezone": "Europe/Moscow", "language_code": lang,
                "trial_start_date": own_trial, "cycle_flags": {"tz_set": True}}

        class DT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 11, 27, hour, 0, tzinfo=tz)

        st = {"age_note": True, "src_ask_end": True, "lang": lang, "language_code": lang}
        with mock.patch.object(ob, "persist_profile", return_value=prof), \
                mock.patch.object(ob, "datetime", DT), \
                mock.patch.object(ob, "needs_tz_question", return_value=False), \
                mock.patch.object(ob.db, "update_profile"), mock.patch.object(ob.db, "mark_cycle_flag"), \
                mock.patch.object(ob.db, "save_history_turn"), \
                mock.patch.object(ob, "next_step_message", side_effect=mock.AsyncMock(return_value="OLD")), \
                mock.patch.object(ob.asyncio, "sleep", new=mock.AsyncMock()):
            asyncio.run(ob._complete_onboarding(
                SimpleNamespace(message=Msg()),
                SimpleNamespace(bot_data={"energy_end": fn}, bot=mock.Mock()), 5, st, {}, {}, {}, set(), []))
        return sent, fn

    def test_new_person_gets_the_question(self):
        sent, fn = self.end()
        fn.assert_awaited_once()
        self.assertTrue(fn.await_args.args[3])  # «откуда узнала» waits for her answer
        self.assertNotIn("OLD", sent)
        self.assertNotIn(ob.source_question("ru"), sent)

    def test_everyone_else_as_before(self):
        for kw in ({"own_trial": "2026-11-10"}, {"lang": "en"}, {"hour": 23}):
            sent, fn = self.end(**kw)
            fn.assert_not_awaited()
            self.assertIn("OLD", sent, kw)


class Flow(unittest.TestCase):
    def setUp(self):
        self.prof = {
            "name": "Катя", "language_code": "ru", "main_goal": "Найти работу", "weekly_goal": "резюме",
            "timezone": "Europe/Moscow", "morning_time": "09:00", "evening_time": "21:00",
            "trial_start_date": datetime.now(MSK).date().isoformat(), "cycle_flags": {energy.ON: True},
        }
        self.hist = []

        def mark(cid, flags):
            self.prof["cycle_flags"] = {**self.prof["cycle_flags"], **flags}
            return dict(self.prof)

        for p in (
            mock.patch.object(main.db_store, "get_profile", side_effect=lambda c: dict(self.prof)),
            mock.patch.object(main.db_store, "mark_cycle_flags", side_effect=mark),
            mock.patch.object(main.db_store, "mark_cycle_flag"),
            mock.patch.object(main.db_store, "load_history", side_effect=lambda *a: list(self.hist)),
            mock.patch.object(main.db_store, "save_history_turn"),
            mock.patch.object(main, "_touch_user_message_date"),
            mock.patch.object(main, "histories", {}), mock.patch.object(main, "user_profiles", {}),
            mock.patch.object(main.asyncio, "sleep", new=mock.AsyncMock()),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.bot = mock.MagicMock()
        self.bot.send_message = mock.AsyncMock()

    def tap(self, data):
        u, c = mock.MagicMock(), mock.MagicMock()
        u.callback_query.data = data
        u.callback_query.message.chat_id = 7
        u.callback_query.answer = mock.AsyncMock()
        u.callback_query.edit_message_reply_markup = mock.AsyncMock()
        c.bot = self.bot
        asyncio.run(main.handle_energy_callback(u, c))

    def texts(self):
        return [c.kwargs["text"] for c in self.bot.send_message.await_args_list]

    def test_whole_path(self):
        msg = mock.MagicMock()
        msg.reply_text = mock.AsyncMock()
        self.assertTrue(asyncio.run(main._energy_end(msg, 7, dict(self.prof), True)))
        self.assertEqual(msg.reply_text.await_args.args[0], energy.QUESTION)
        self.tap("energy:low")
        self.assertTrue(self.texts()[0].startswith("вот маленькое дело"))
        self.assertEqual(self.texts()[1], ob.source_question("ru"))
        self.tap("energy:yes")  # a second tap changes nothing
        self.assertEqual(len(self.texts()), 2)
        self.tap("energy_take:1")
        f = self.prof["cycle_flags"]
        self.assertEqual((f["energy_ans_d1"], f["energy_take_d1"]), ("low", True))
        s = energy.load(f)
        s["take_at"] = iso(datetime.now(timezone.utc) - timedelta(hours=2, minutes=5))
        f[energy.STATE] = energy.dump(s)
        noon = datetime.now(MSK).replace(hour=14, minute=0)
        asyncio.run(main._energy_follow_up(self.bot, 7, dict(self.prof), noon))
        self.assertEqual(self.texts()[-1], energy.FOLLOW_UP)
        asyncio.run(main._energy_follow_up(self.bot, 7, dict(self.prof), noon))
        self.assertEqual(self.texts().count(energy.FOLLOW_UP), 1)
        self.tap("energy_fu:yes")
        self.tap("energy_fu:yes")
        self.assertEqual(self.texts().count(energy.FOLLOW_UP_REPLY["yes"]), 1)
        st = energy.stats({"7": self.prof})
        self.assertEqual((st["people"], st["low_d1"], st["took_d1"], st["done_2h_d1"]), (1, 1, 1, 1))

    def test_illness_said_in_chat(self):
        self.prof["main_goal"] = "Похудеть"
        self.hist = [{"role": "user", "parts": ["у меня ГСД"], "ts": ""}]
        self.prof["cycle_flags"][energy.STATE] = energy.dump(energy.shown({}, datetime.now(timezone.utc), 0))
        self.tap("energy:yes")
        self.assertEqual(self.texts(), [energy.MEDICAL])

    def test_distress_gives_nothing_to_do(self):
        self.prof["cycle_flags"][energy.STATE] = energy.dump(energy.shown({}, datetime.now(timezone.utc), 0))
        with mock.patch.object(main.safety, "detect_distress", return_value=True):
            self.tap("energy:yes")
        self.assertIn(self.texts()[0], energy.ZERO)

    def test_old_people_have_no_buttons(self):
        self.prof["cycle_flags"] = {}
        self.tap("energy:yes")
        self.assertEqual(self.texts(), [])

    def test_evening_question_then_warm(self):
        now = datetime.now(timezone.utc)
        local = datetime.now(MSK)
        with mock.patch.object(main, "_save_scheduled_turn", new=mock.AsyncMock()), \
                mock.patch.object(main.db_store, "get_daily_summary", return_value={}), \
                mock.patch.object(main, "_evening_message_text", new=mock.AsyncMock()), \
                mock.patch.object(main, "pending_evening", {}):
            self.assertEqual(asyncio.run(main._energy_evening(self.bot, 7, dict(self.prof), local)), "question")
            s = {"shown": iso(now - timedelta(days=1)), "silent": 1}
            self.prof["cycle_flags"][energy.STATE] = energy.dump(s)
            self.assertTrue(asyncio.run(main._energy_skip_morning(7, dict(self.prof))))
            self.assertEqual(asyncio.run(main._energy_evening(self.bot, 7, dict(self.prof), local)), "warm")
            self.assertEqual(asyncio.run(main._energy_evening(self.bot, 7, dict(self.prof), local)), "none")


class Calendar(Flow):
    """Anya, 25.11.2026: the marks of the day are not to be taken away."""

    def evening(self, task="Отправить резюме", state=None):
        if state is not None:
            self.prof["cycle_flags"][energy.STATE] = energy.dump(state)
        self.pending = {}
        self.summary = mock.AsyncMock()
        with mock.patch.object(main, "_save_scheduled_turn", new=mock.AsyncMock()), \
                mock.patch.object(main.db_store, "get_daily_summary", return_value={"task": task} if task else {}), \
                mock.patch.object(main, "_evening_message_text", new=self.summary), \
                mock.patch.object(main, "pending_evening", self.pending):
            kind = asyncio.run(main._energy_evening(self.bot, 7, dict(self.prof), datetime.now(MSK), ["m"]))
        call = self.bot.send_message.await_args
        data = [b.callback_data for r in call.kwargs["reply_markup"].inline_keyboard for b in r] if call else []
        return kind, call.kwargs["text"] if call else "", data

    def test_marks_and_question_together(self):
        _, text, data = self.evening()
        self.assertIn("Отправить резюме", text)
        self.assertIn(energy.QUESTION, text)
        self.assertEqual(data[:6], ["task_done", "task_partial", "task_missed", "energy:yes", "energy:low", "energy:zero"])
        self.assertIn(7, self.pending)  # a written answer counts as the day's result, as before
        self.summary.assert_awaited_once()

    def test_no_task_only_the_question(self):
        _, text, data = self.evening(task="")
        self.assertEqual(text, energy.QUESTION)
        self.assertNotIn("task_done", data)

    def test_first_day_still_asks_about_the_task(self):
        _, text, data = self.evening(state=energy.shown({}, datetime.now(timezone.utc), 0))
        self.assertNotIn(energy.QUESTION, text)
        self.assertEqual(data[:3], ["task_done", "task_partial", "task_missed"])

    def test_first_day_without_a_task_nothing(self):
        kind, text, _ = self.evening(task="", state=energy.shown({}, datetime.now(timezone.utc), 0))
        self.assertEqual((kind, text), ("none", ""))

    def test_one_tap_keeps_the_other_row(self):
        _, _, _ = self.evening()
        q = mock.MagicMock()
        q.message.reply_markup = self.bot.send_message.await_args.kwargs["reply_markup"]
        left = main._markup_without(q, "energy")
        self.assertEqual(left.inline_keyboard[0][0].callback_data, "task_done")
        left = main._markup_without(q, "task_")
        self.assertEqual(left.inline_keyboard[0][0].callback_data, "energy:yes")
        q.message.reply_markup = left
        self.assertIsNone(main._markup_without(q, "energy"))

    def test_energy_tap_marks_no_day(self):
        self.prof["cycle_flags"][energy.STATE] = energy.dump(energy.shown({}, datetime.now(timezone.utc), 0))
        with mock.patch.object(main, "_apply_task_outcome_to_profile") as marked:
            self.tap("energy:zero")
        marked.assert_not_called()


class Wiring(unittest.TestCase):
    def test_price_message_stays_in_the_evening(self):
        src = open(main.__file__, encoding="utf-8").read()
        i = src.index("await _energy_evening(bot, cid, profile, now_local, model_chain)\n                                except")
        block = src[i:i + 900]
        self.assertIn("_maybe_send_trial_evening_message(", block)
        self.assertLess(block.index("_maybe_send_trial_evening_message("), re.search(r"\n {32}continue", block).start())


if __name__ == "__main__":
    unittest.main()
