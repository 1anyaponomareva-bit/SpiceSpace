"""Anya, 30.11.2026: the PDF gift and «Мой планер» in one message, the first evening marked done,
the next message only after she opened the planner (kept in the profile flags, survives a restart)."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import onboarding_flow as ob


def _run(pdf_ok: bool = True, program_need: bool = False):
    bot = mock.AsyncMock()
    pdf = mock.AsyncMock(return_value=pdf_ok)
    wait = mock.AsyncMock()  # the next step: the 1.5-minute timer (PDF sent) or step 2 at once (no PDF)
    step2 = mock.AsyncMock()
    ctx = SimpleNamespace(bot=bot, bot_data={"fe_pdf": pdf, "fe_gift_timer": wait, "fe_step2": step2})
    msg = mock.AsyncMock()
    st = {"fe_data": {"goal": "Тренироваться дома", "step": "Тренировка 15 минут",
                      "program_need": "дома, ноги" if program_need else ""}}
    marks, flags = [], {}

    def flag(cid, key, value=None):
        flags[key] = value

    with mock.patch.object(ob.db, "mark_cycle_flag", side_effect=flag), \
         mock.patch.object(ob.db, "patch_daily_summary", side_effect=lambda *a, **k: marks.append(k)), \
         mock.patch.object(ob.fe, "program", new=mock.AsyncMock(return_value="1. Мостик\n2. Приседания")), \
         mock.patch.object(ob, "FE_BACKGROUND", False):
        asyncio.run(ob._complete_first_evening(ctx, msg, 7, st, {"main_goal": "x"}, {}, "ru",
                                               ZoneInfo("Europe/Moscow"), False))
    _run.step2 = step2
    return bot, pdf, wait, msg, marks, flags


class GiftAndWait(unittest.TestCase):
    """Anya, 30.11.2026 (2): step 1 is only the PDF gift with «Идём дальше»."""

    def test_pdf_gift_with_go_on_button(self):
        bot, pdf, wait, msg, marks, flags = _run()
        pdf.assert_awaited_once()
        self.assertEqual(pdf.await_args.kwargs["caption"], ob.fe.t("ru", "gift_pdf"))
        kb = pdf.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(kb[0][0].callback_data, "fe:next")
        msg.reply_text.assert_not_awaited()
        wait.assert_awaited_once()  # «Идём дальше» by itself after 1.5 min
        _run.step2.assert_not_awaited()
        bot.send_message.assert_not_awaited()  # nothing else right away
        self.assertEqual(marks[0]["task_completed"], "true")
        self.assertIn("fe_end", flags)

    def test_program_is_made_and_kept_not_sent(self):
        bot, pdf, wait, msg, marks, flags = _run(program_need=True)
        self.assertIn("Мостик", flags["planner"])
        self.assertEqual(flags["fe_prog_need"], "1")
        bot.send_message.assert_not_awaited()

    def test_no_pdf_goes_to_step_two_at_once(self):
        bot, pdf, wait, msg, marks, flags = _run(pdf_ok=False)
        _run.step2.assert_awaited_once()
        wait.assert_not_awaited()
        msg.reply_text.assert_not_awaited()


class AfterOpen(unittest.TestCase):
    def setUp(self):
        import main
        self.main = main
        main._fe_go_ids.clear()

    def test_opening_starts_the_next_step_once(self):
        m = self.main
        prof = {"cycle_flags": {"fe_wait": "2026-11-30T00:00:00+00:00"}}
        with mock.patch.object(m.db_store, "mark_cycle_flag") as mark, \
             mock.patch.object(m, "_bot_loop", object()), \
             mock.patch.object(m, "telegram_app", SimpleNamespace(bot=object())), \
             mock.patch.object(m.asyncio, "run_coroutine_threadsafe") as run:
            run.side_effect = lambda coro, loop: coro.close()
            m._note_fe_opened("7", prof)
            m._note_fe_opened("7", prof)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(mark.call_args.args[1], "fe_go")

    def test_not_waiting_does_nothing(self):
        m = self.main
        with mock.patch.object(m.asyncio, "run_coroutine_threadsafe") as run:
            m._note_fe_opened("7", {"cycle_flags": {}})
            m._note_fe_opened("8", {"cycle_flags": {"fe_wait": "x", "fe_go": "y"}})
        run.assert_not_called()

    def test_after_open_sends_the_offer(self):
        m = self.main
        bot = mock.AsyncMock()

        async def no_sleep(_s):
            return None

        with mock.patch.object(m, "_fe_fly", new=mock.AsyncMock()) as fly, \
             mock.patch.object(m.asyncio, "sleep", no_sleep):
            asyncio.run(m._fe_after_open(bot, 7))
        bot.send_message.assert_not_awaited()  # the program is accepted before, in step 2
        fly.assert_awaited_once()


class Steps(unittest.TestCase):
    """Anya, 30.11.2026 (2): PDF -> program to accept -> the planner in the app -> the offer."""

    def setUp(self):
        import main
        self.m = main
        main._fe_step2_ids.clear()
        self.flags = {}

    def _prof(self):
        return {"language_code": "ru", "cycle_flags": dict(self.flags)}

    def _mark(self, cid, key, value=None):
        self.flags[key] = value
        return self._prof()

    def _go(self, coro_fn):
        m = self.m
        bot = mock.AsyncMock()

        async def no_sleep(_s):
            return None

        with mock.patch.object(m.db_store, "get_profile", side_effect=lambda cid: self._prof()), \
             mock.patch.object(m.db_store, "mark_cycle_flag", side_effect=self._mark), \
             mock.patch.object(m, "_fe_wait_open", new=mock.AsyncMock()), \
             mock.patch.object(m.asyncio, "sleep", no_sleep), \
             mock.patch.object(m.asyncio, "create_task", side_effect=lambda c: c.close()):
            asyncio.run(coro_fn(bot))
        return bot

    def test_step2_shows_the_program_with_two_buttons(self):
        self.flags = {"planner": json.dumps({"program": "1. Мостик"}), "fe_prog_need": "1"}
        bot = self._go(lambda b: self.m._fe_step2(b, 7))
        kw = bot.send_message.await_args.kwargs
        self.assertIn("Мостик", kw["text"])
        datas = [x.callback_data for x in kw["reply_markup"].inline_keyboard[0]]
        self.assertEqual(datas, ["fe:prog:edit", "fe:prog:ok"])
        self.assertIn("fe_prog", self.flags)
        self.assertNotIn("fe_wait", self.flags)  # the planner only after «Принимаю»

    def test_step2_without_program_goes_to_the_planner(self):
        bot = self._go(lambda b: self.m._fe_step2(b, 7))
        self.assertEqual(bot.send_message.await_args.kwargs["text"], self.m.fe.t("ru", "planner_ready"))
        self.assertIn("fe_wait", self.flags)

    def test_step2_runs_once(self):
        self.flags = {"fe_next": "x"}
        bot = self._go(lambda b: self.m._fe_step2(b, 7))
        bot.send_message.assert_not_awaited()

    def test_words_under_the_program_change_it(self):
        self.flags = {"fe_end": "x", "fe_next": "x", "fe_prog": "x", "fe_ev": "x",
                      "planner": json.dumps({"program": "1. Прыжки"}), self.m.fe.FLAG: "2026-11-30"}
        msg = SimpleNamespace(text="без прыжков", get_bot=lambda: None)
        with mock.patch.object(self.m.fe, "program_edit", new=mock.AsyncMock(return_value="1. Мостик")), \
             mock.patch.object(self.m, "telegram_app", SimpleNamespace(bot=None, bot_data={})):
            m = self.m
            bot = mock.AsyncMock()
            msg = SimpleNamespace(text="без прыжков", get_bot=lambda: bot)
            with mock.patch.object(m.db_store, "get_profile", side_effect=lambda cid: self._prof()), \
                 mock.patch.object(m.db_store, "mark_cycle_flag", side_effect=self._mark):
                out = asyncio.run(m._fe_end_in_progress(msg, 7, self._prof(), "ru"))
        self.assertTrue(out)
        self.assertIn("Мостик", bot.send_message.await_args.kwargs["text"])
        self.assertIn("Мостик", self.flags["planner"])


class NoOldPaywallBeforeOffer(unittest.TestCase):
    """She typed «OK» between the gift and the offer and got the old «нужен доступ» (30.11.2026)."""

    def _call(self, flags):
        import main
        main._fe_go_ids.clear()
        prof = {"cycle_flags": {"fe_ev": "2026-11-30", **flags}}
        prof["cycle_flags"][main.fe.FLAG] = "2026-11-30"
        msg = mock.AsyncMock()
        with mock.patch.object(main.db_store, "get_profile", return_value=prof), \
             mock.patch.object(main, "_bot_reply", new=mock.AsyncMock()) as reply:
            out = asyncio.run(main._fe_end_in_progress(msg, 7, prof, "ru"))
        return out, reply

    def test_not_opened_gets_a_nudge_not_the_paywall(self):
        out, reply = self._call({"fe_wait": "x"})
        self.assertTrue(out)
        self.assertIn("планер", reply.await_args.args[1])

    def test_opened_waits_quietly(self):
        out, reply = self._call({"fe_wait": "x", "fe_go": "y"})
        self.assertTrue(out)
        reply.assert_not_awaited()

    def test_after_the_offer_the_paywall_works_again(self):
        out, reply = self._call({"fe_wait": "x", "fe_go": "y", "fe_offer": "z"})
        self.assertFalse(out)


class ProgramLines(unittest.TestCase):
    def test_program_keeps_lines_and_is_not_cut(self):
        import planner
        prog = "Программа 💪\n\n🔥 Разминка\nКруги плечами\n\n1. Мостик\n2. Приседания\n" + "x" * 900
        out = planner.fields({planner.STATE: json.dumps({"program": prog})})
        self.assertIn("\n1. Мостик\n2. Приседания", out["program"])
        self.assertGreater(len(out["program"]), 900)


if __name__ == "__main__":
    unittest.main()


class ProgramWords(unittest.TestCase):
    """Anya, 30.11.2026: «да» under the program works like «Принимаю», other words are a change."""

    def test_agrees(self):
        fe = ob.fe
        for t in ("да", "Да!", "ок", "подходит", "👍", "супер спасибо", "давай"):
            self.assertTrue(fe.agrees(t), t)
        for t in ("да, но без прыжков", "без прыжков", "добавь растяжку", "норм, только меньше", "🤔"):
            self.assertFalse(fe.agrees(t), t)

    def test_yes_under_the_program_goes_to_the_planner(self):
        import main
        flags = {"fe_end": "x", "fe_next": "x", "fe_prog": "x", main.fe.FLAG: "2026-11-30",
                 "planner": json.dumps({"program": "1. Мостик"})}
        bot = mock.AsyncMock()
        msg = SimpleNamespace(text="да", get_bot=lambda: bot)

        def mark(cid, key, value=None):
            flags[key] = value

        prof = lambda cid=None: {"language_code": "ru", "cycle_flags": dict(flags)}  # noqa: E731
        with mock.patch.object(main.db_store, "get_profile", side_effect=prof), \
             mock.patch.object(main.db_store, "mark_cycle_flag", side_effect=mark), \
             mock.patch.object(main, "_fe_wait_open", new=mock.AsyncMock()), \
             mock.patch.object(main.asyncio, "create_task", side_effect=lambda c: c.close()):
            out = asyncio.run(main._fe_end_in_progress(msg, 7, prof(), "ru"))
        self.assertTrue(out)
        self.assertIn("fe_prog_ok", flags)
        self.assertIn("fe_wait", flags)
        self.assertEqual(bot.send_message.await_args.kwargs["text"], main.fe.t("ru", "planner_ready_prog"))


class StalledOnboarding(unittest.TestCase):
    def test_wait_text_exists(self):
        self.assertIn("я тебя жду", ob.s("onboarding_reminder_wait", "ru"))


class PictureAfterOffer(unittest.TestCase):
    """Anya, 30.11.2026: one message - one action; the picture comes on its own after the offer."""

    def test_picture_message_once_with_one_button(self):
        import main
        flags = {}

        def mark(cid, key, value=None):
            flags[key] = value

        async def no_sleep(_s):
            return None

        bot = mock.AsyncMock()
        with mock.patch.object(main.db_store, "get_profile", side_effect=lambda cid: {"cycle_flags": dict(flags)}), \
             mock.patch.object(main.db_store, "mark_cycle_flag", side_effect=mark), \
             mock.patch.object(main.asyncio, "sleep", no_sleep):
            asyncio.run(main._fe_picture_later(bot, 7, "ru"))
            asyncio.run(main._fe_picture_later(bot, 7, "ru"))
        self.assertEqual(bot.send_message.await_count, 1)
        kw = bot.send_message.await_args.kwargs
        self.assertEqual(kw["text"], main.fe.t("ru", "picture_offer"))
        rows = kw["reply_markup"].inline_keyboard
        self.assertEqual(len(rows), 1)
        self.assertIn("pick=1", rows[0][0].web_app.url)

    def test_app_message_has_only_the_planner(self):
        self.assertNotIn("картинк", ob.fe.t("ru", "planner_ready_prog"))


class SecondRunToday(unittest.TestCase):
    """Anya, 30.11.2026 17:07: the second run of the evening got stuck after the PDF."""

    def test_new_evening_forgets_the_last_run(self):
        import main
        main._fe_step2_ids.add(7)
        main._fe_go_ids.add(7)
        main._fe_new_evening(7)
        self.assertNotIn(7, main._fe_step2_ids)
        self.assertNotIn(7, main._fe_go_ids)

    def test_completion_calls_it(self):
        new = mock.Mock()
        bot = mock.AsyncMock()
        ctx = SimpleNamespace(bot=bot, bot_data={"fe_new": new, "fe_pdf": mock.AsyncMock(return_value=True),
                                                 "fe_gift_timer": mock.AsyncMock()})
        with mock.patch.object(ob.db, "mark_cycle_flag"), mock.patch.object(ob.db, "patch_daily_summary"), \
             mock.patch.object(ob, "FE_BACKGROUND", False):
            asyncio.run(ob._complete_first_evening(ctx, mock.AsyncMock(), 7, {"fe_data": {"goal": "x", "step": "y"}},
                                                   {"main_goal": "x"}, {}, "ru", ZoneInfo("Europe/Moscow"), False))
        new.assert_called_once_with(7)
