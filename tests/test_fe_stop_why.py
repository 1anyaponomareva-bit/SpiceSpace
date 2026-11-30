"""Anya, 30.11.2026: after «Подумаю» the question «что останавливает?» with 3 buttons, answers without the model."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import first_evening as fe
import main


def _tap(data: str, lang: str = "ru"):
    sent = []

    async def send_message(**kw):
        sent.append(kw)

    msg = SimpleNamespace(chat_id=7, text="x", reply_markup=None)
    query = SimpleNamespace(data=data, message=msg, from_user=SimpleNamespace(language_code=lang),
                            answer=mock.AsyncMock(), edit_message_text=mock.AsyncMock(),
                            edit_message_reply_markup=mock.AsyncMock())
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=7))
    ctx = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), bot_data={})
    prof = {"language_code": lang, "cycle_flags": {}}

    async def no_sleep(_s):
        return None

    with mock.patch.object(main, "_restore_cid_flow"), \
         mock.patch.object(main.db_store, "get_profile", return_value=prof), \
         mock.patch.object(main.db_store, "mark_cycle_flag", return_value=prof) as mark, \
         mock.patch.object(main.lava_pay, "enabled", return_value=True), \
         mock.patch.object(main.lava_pay, "load_offers", new=mock.AsyncMock()), \
         mock.patch.object(main.lava_pay, "available_plans", return_value=["3m", "1m"]), \
         mock.patch.object(main.lava_pay, "plan_rub", return_value=590), \
         mock.patch.object(main.asyncio, "sleep", no_sleep):
        main.user_profiles.pop("7", None)
        main.onboarding.pop(7, None)
        asyncio.run(main.handle_fe_callback(update, ctx))
    return sent, mark


class StopWhy(unittest.TestCase):
    def test_think_asks_what_stops_with_three_buttons(self):
        sent, _ = _tap("fe:think")
        self.assertEqual(sent[-1]["text"], fe.t("ru", "stop_q"))
        rows = sent[-1]["reply_markup"].inline_keyboard
        self.assertEqual([r[0].callback_data for r in rows], ["fe:stop:price", "fe:stop:doubt", "fe:stop:later"])

    def test_price_answer_counts_per_day_and_shows_plans(self):
        sent, mark = _tap("fe:stop:price")
        self.assertIn("20 ₽ в день", sent[-1]["text"])
        self.assertTrue(sent[-1]["reply_markup"].inline_keyboard)
        self.assertEqual(mark.call_args.args[1:], (fe.FLAG_STOP_WHY, "price"))

    def test_doubt_answer_has_plans(self):
        sent, _ = _tap("fe:stop:doubt")
        self.assertIn("3-4 день", sent[-1]["text"])
        self.assertIsNotNone(sent[-1]["reply_markup"])

    def test_later_is_kind_and_without_buttons(self):
        sent, _ = _tap("fe:stop:later")
        self.assertEqual(sent[-1]["text"], fe.t("ru", "stop_later_reply"))
        self.assertNotIn("reply_markup", sent[-1])


if __name__ == "__main__":
    unittest.main()


class FeminineRu(unittest.TestCase):
    """«сам или у мастера?» to a woman (Anya, 30.11.2026)."""

    def test_masculine_forms_become_feminine(self):
        import onboarding_flow as ob
        self.assertEqual(ob.feminine_ru("Массаж будешь делать сам или у мастера?"),
                         "Массаж будешь делать сама или у мастера?")
        self.assertEqual(ob.feminine_ru("Ты готов? Рад"), "Ты готова? Рада")

    def test_other_words_stay(self):
        import onboarding_flow as ob
        text = "Самостоятельно, самый, готово, радость, сама"
        self.assertEqual(ob.feminine_ru(text), text)

    def test_english_card_start_is_replaced(self):
        import inspect
        import onboarding_flow as ob
        self.assertNotIn(chr(8), inspect.getsource(ob))


class GoalTalkGender(unittest.TestCase):
    """Anya, 30.11.2026: men come too - the gender the person uses about themself, else the name."""

    def _g(self, name, *said):
        import onboarding_flow as ob
        return ob.fe_gender({"name": name}, [{"role": "user", "content": x} for x in said])

    def test_own_words_win(self):
        self.assertEqual(self._g("kitty", "я похудел на 4 кг"), "male")
        self.assertEqual(self._g("kitty", "Я похудела, тело подтянутое"), "female")
        self.assertEqual(self._g("Саша", "я сам хочу в зал"), "male")

    def test_name_when_words_say_nothing(self):
        self.assertEqual(self._g("Дима", "хочу похудеть"), "male")
        self.assertEqual(self._g("Аня", "хочу похудеть"), "female")

    def test_unknown_asks_for_neutral_wording(self):
        import onboarding_flow as ob
        system = ob.fe_dig_system({"name": "kot_88"}, [{"role": "user", "content": "хочу закрыть кредитку"}])
        self.assertIn("without gender", system)
        self.assertNotIn("[[GENDER]]", system)
        self.assertIn("is a man", ob.fe_dig_system({"name": "Дима"}, []))


class HardDayMinimum(unittest.TestCase):
    """Anya, 30.11.2026: «в сложный день отправляет делать супер сложные действия»."""

    def test_one_action_never_the_whole_step(self):
        self.assertEqual(fe.one_min("написать сценарий или смонтировать один ролик", "снимать ролики"),
                         "написать сценарий")
        self.assertTrue(fe.one_min("", "тренироваться дома").startswith("просто начать и 2 минуты"))
        self.assertTrue(fe.one_min("Тренироваться дома", "тренироваться дома").startswith("просто начать"))

    def test_her_words_vs_a_complaint(self):
        self.assertEqual(fe._own_min_words("в тяжёлый день: записать одну идею"), "записать одну идею")
        self.assertEqual(fe._own_min_words("минимум слишком сложный"), "")
        self.assertEqual(fe._own_min_words("в тяжёлый день слишком сложно"), "")

    def test_example_in_the_fix_question_is_small(self):
        self.assertIn("записать одну идею", fe.t("ru", "sum_fix_ask"))


class GenderNotFromOthers(unittest.TestCase):
    def test_masculine_about_the_bot_is_not_her(self):
        import onboarding_flow as ob
        turns = [{"role": "user", "content": "Бот продаёт сам, продажи пошли"}]
        self.assertNotEqual(ob.fe_gender({"name": ""}, turns), "male")

    def test_action_question_needs_examples(self):
        import onboarding_flow as ob
        self.assertIn("never ask it without examples", ob.FE_DIG_SYSTEM)
