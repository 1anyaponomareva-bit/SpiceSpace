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
    wait = mock.AsyncMock()
    ctx = SimpleNamespace(bot=bot, bot_data={"fe_pdf": pdf, "fe_wait": wait})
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
    return bot, pdf, wait, msg, marks, flags


class GiftAndWait(unittest.TestCase):
    def test_one_message_with_the_pdf_and_the_button(self):
        bot, pdf, wait, msg, marks, flags = _run()
        pdf.assert_awaited_once()
        self.assertIn("reply_markup", pdf.await_args.kwargs)
        self.assertIn("что дальше", pdf.await_args.kwargs["caption"])
        msg.reply_text.assert_not_awaited()  # no separate planner message
        wait.assert_awaited_once()  # nudges until she opens it
        bot.send_message.assert_not_awaited()  # nothing else right away
        self.assertEqual(marks[0]["task_completed"], "true")
        self.assertIn("fe_wait", flags)  # the wait survives a restart

    def test_program_is_made_and_kept_not_sent(self):
        bot, pdf, wait, msg, marks, flags = _run(program_need=True)
        self.assertIn("Мостик", flags["planner"])
        self.assertEqual(flags["fe_prog_need"], "1")
        bot.send_message.assert_not_awaited()

    def test_no_pdf_falls_back_to_the_planner_message(self):
        bot, pdf, wait, msg, marks, flags = _run(pdf_ok=False)
        msg.reply_text.assert_awaited_once()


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

    def test_after_open_sends_the_program_then_the_offer(self):
        m = self.main
        prof = {"language_code": "ru",
                "cycle_flags": {"planner": json.dumps({"program": "1. Мостик"}), "fe_prog_need": "1"}}
        bot = mock.AsyncMock()

        async def no_sleep(_s):
            return None

        with mock.patch.object(m.db_store, "get_profile", return_value=prof), \
             mock.patch.object(m.db_store, "mark_cycle_flag"), \
             mock.patch.object(m, "_fe_fly", new=mock.AsyncMock()) as fly, \
             mock.patch.object(m.asyncio, "sleep", no_sleep):
            asyncio.run(m._fe_after_open(bot, 7))
        self.assertIn("Мостик", bot.send_message.await_args.kwargs["text"])
        fly.assert_awaited_once()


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
