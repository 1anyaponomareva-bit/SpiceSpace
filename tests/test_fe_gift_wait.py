"""Anya, 30.11.2026: the PDF gift and «Мой планер» in one message, the first evening marked done,
the next message only after she opened the planner, nudges until then."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import onboarding_flow as ob


def _run(opened: bool, pdf_ok: bool = True):
    bot = mock.AsyncMock()
    pdf = mock.AsyncMock(return_value=pdf_ok)
    fly = mock.AsyncMock()
    ctx = SimpleNamespace(bot=bot, bot_data={"fe_pdf": pdf, "fe_fly": fly, "fe_opened": lambda cid: opened})
    msg = mock.AsyncMock()
    st = {"fe_data": {"goal": "Тренироваться дома", "step": "Тренировка 15 минут"}}
    marks = []

    async def no_sleep(_s):
        return None

    with mock.patch.object(ob.db, "mark_cycle_flag", return_value=None), \
         mock.patch.object(ob.db, "patch_daily_summary", side_effect=lambda *a, **k: marks.append(k)), \
         mock.patch.object(ob, "FE_NEXT_DELAY_S", 0), mock.patch.object(ob, "FE_OPEN_POLL_S", 300), \
         mock.patch.object(ob, "FE_WAIT_OPEN_MAX_S", 3600 * 3), mock.patch.object(ob.asyncio, "sleep", no_sleep):
        asyncio.run(ob._complete_first_evening(ctx, msg, 7, st, {"main_goal": "x"}, {}, "ru",
                                               ZoneInfo("Europe/Moscow"), False))
    return bot, pdf, fly, msg, marks


class GiftAndWait(unittest.TestCase):
    def test_one_message_with_the_pdf_and_the_button(self):
        bot, pdf, fly, msg, marks = _run(opened=True)
        pdf.assert_awaited_once()
        self.assertIn("reply_markup", pdf.await_args.kwargs)
        self.assertIn("подарок", pdf.await_args.kwargs["caption"])
        msg.reply_text.assert_not_awaited()  # no separate planner message
        fly.assert_awaited_once()
        bot.send_message.assert_not_awaited()  # opened: no nudges
        self.assertEqual(marks[0]["task_completed"], "true")

    def test_not_opened_gets_two_nudges_then_goes_on(self):
        bot, pdf, fly, msg, marks = _run(opened=False)
        texts = [c.kwargs["text"] for c in bot.send_message.await_args_list]
        self.assertEqual(len(texts), 2)
        self.assertIn("планер", texts[0])
        fly.assert_awaited_once()

    def test_no_pdf_falls_back_to_the_planner_message(self):
        bot, pdf, fly, msg, marks = _run(opened=True, pdf_ok=False)
        msg.reply_text.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()


class ProgramLines(unittest.TestCase):
    def test_program_keeps_lines_and_is_not_cut(self):
        import json
        import planner
        prog = "Программа 💪\n\n🔥 Разминка\nКруги плечами\n\n1. Мостик\n2. Приседания\n" + "x" * 900
        out = planner.fields({planner.STATE: json.dumps({"program": prog})})
        self.assertIn("\n1. Мостик\n2. Приседания", out["program"])
        self.assertGreater(len(out["program"]), 900)
