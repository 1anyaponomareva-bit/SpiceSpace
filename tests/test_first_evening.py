"""The new first evening (Anya, 29.11.2026): steps, the end of the evening, no free days."""

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import first_evening as fe
import main
import onboarding_flow as ob


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, reply_markup=None):
        data = [b.callback_data for r in (reply_markup.inline_keyboard if reply_markup else []) for b in r]
        self.sent.append((text, data))


def run(coro):
    return asyncio.run(coro)


EXTRACT = {"why": "хочу спокойно жить", "identity": "спокойно открывает банковское приложение",
           "derail": "", "actions": ["записывать траты", "откладывать 10%"]}
VERSIONS = {"step": "записывать траты", "step_min": "записать одну трату", "prep": ["открыть заметку на экране"]}


async def fake_model(system, prompt, model_names, feature):
    return dict(EXTRACT if feature == "onb_fe_extract" else VERSIONS)


class Steps(unittest.TestCase):
    def setUp(self):
        self.bot = Bot()
        self.st = {"fe": True, "main_goal": "К 12-й неделе у тебя подушка 30 000 ₽", "lang": "ru"}
        p = mock.patch.object(fe, "_ask_model", fake_model)
        p.start()
        self.addCleanup(p.stop)

    def tap(self, code):
        run(fe.on_button(self.bot, 1, self.st, code, ["m"], "ru"))
        return self.bot.sent[-1]

    def say(self, text):
        self.assertTrue(run(fe.on_text(self.bot, 1, self.st, text, ["m"], "ru")))
        return self.bot.sent[-1]

    def test_whole_evening_with_buttons(self):
        run(fe.start(self.bot, 1, self.st, ["m"], "ru"))
        self.assertEqual(self.st["step"], ob.OB_FE)
        text, data = self.bot.sent[-1]
        self.assertIn("«хочу спокойно жить»", text)
        self.assertEqual(data, ["fe:why:y", "fe:why:n"])
        text, _ = self.tap("why:y")
        self.assertEqual(text, "Получается, через 12 недель ты - та, кто спокойно открывает банковское приложение")
        text, data = self.tap("idn:y")
        self.assertEqual(data, ["fe:act:0", "fe:act:1", "fe:act:own"])
        text, data = self.tap("act:0")
        self.assertEqual(text, fe.t("ru", "when"))
        self.assertIn("fe:when:lunch", data)
        self.tap("when:lunch")
        text, _ = self.tap("frq:weekdays")
        self.assertEqual(text, "Обычно: записывать траты - 15 минут.\n"
                               "В тяжёлый день: записать одну трату - 2 минуты, и это тоже засчитывается.")
        text, _ = self.tap("ver:y")
        self.assertIn("самую тяжёлую неделю", text)
        text, data = self.tap("scl:n")
        self.assertIn("10 минут", text)
        self.assertEqual(data, ["fe:scl:y", "fe:scl:n"])
        text, data = self.tap("scl:y")
        self.assertEqual(text, fe.t("ru", "derail_ask"))  # she did not say what derails her
        text, _ = self.tap("drs:tired")
        self.assertIn("делаешь минимум: записать одну трату", text)
        text, data = self.tap("drl:y")
        self.assertEqual(data, ["fe:prp:0", "fe:prp:own", "fe:prp:none"])
        text, _ = self.tap("prp:0")
        self.assertIn("записать одну трату", text)
        self.tap("min:now")
        self.tap("min:did")
        self.assertEqual(self.bot.sent[-2][0], "Первая отметка в твоём планере 🤍")
        self.assertEqual(self.st["step"], ob.OB_MORNING_TIME)
        data = self.st["fe_data"]
        self.assertEqual((data["minutes"], data["when_code"], data["derail"]), (10, "lunch", "Устаю к вечеру"))
        self.assertTrue(data["min_done"])
        self.assertEqual(self.st["weekly_goal"], "записывать траты, 10 мин, по будням")
        self.assertEqual(fe.step_hm(data, "08:00", "21:00"), "13:00")

    def test_typed_answers_and_said_derail(self):
        EXTRACT_SAID = {**EXTRACT, "why": "", "identity": "", "derail": "усталость к вечеру"}

        async def model(system, prompt, names, feature):
            return dict(EXTRACT_SAID if feature == "onb_fe_extract" else VERSIONS)

        with mock.patch.object(fe, "_ask_model", model):
            run(fe.start(self.bot, 1, self.st, ["m"], "ru"))
            self.assertEqual(self.bot.sent[-1][0], fe.t("ru", "why_ask"))
            self.assertIn("«чтобы не бояться»", self.say("чтобы не бояться")[0])
            text, _ = self.tap("why:y")  # no identity from her words: straight to the action
            self.assertEqual(text, fe.t("ru", "action"))
            self.say("вести таблицу")
            self.say("в 7:30 утра")
            self.tap("frq:daily")
            self.tap("ver:y")
            text, _ = self.tap("scl:y")
            self.assertIn("Ты говорила, что обычно мешает усталость к вечеру", text)
        data = self.st["fe_data"]
        self.assertEqual((data["action"], data["when"]), ("вести таблицу", "в 7:30 утра"))
        self.assertEqual(fe.step_hm(data, "09:00", "21:00"), "07:30")

    def test_smaller_stops(self):
        d = {"minutes": 15, "freq_code": "daily"}
        self.assertTrue(fe.smaller(d))
        self.assertTrue(fe.smaller(d))
        self.assertEqual(d["minutes"], 5)
        self.assertTrue(fe.smaller(d))
        self.assertEqual(d["freq_code"], "3_4")
        self.assertFalse(fe.smaller(d))

    def test_stale_button_does_nothing(self):
        self.st["fe_step"] = "freq"
        self.st["fe_data"] = {}
        run(fe.on_button(self.bot, 1, self.st, "why:y", ["m"], "ru"))
        self.assertEqual(self.bot.sent, [])


class Texts(unittest.TestCase):
    def test_greeting_and_note(self):
        self.assertTrue(fe.GREETING_RU.startswith("Привет 👋 Я Спейс 🤍"))
        self.assertTrue(fe.GREETING_RU.endswith("Как тебя зовут?"))
        if fe.ON:
            self.assertEqual(ob.get_greeting_new("ru"), fe.GREETING_RU)
        note = fe.t("ru", "note", name="Маша")
        self.assertTrue(note.startswith("Приятно познакомиться, Маша 🤍"))
        self.assertIn("Спейс для тех, кому уже есть 18.", note)

    def test_no_long_dash_and_no_free_word(self):
        for lang in ("ru", "en"):
            for v in fe.T[lang].values():
                for text in (v if isinstance(v, tuple) else (v,)):
                    self.assertNotIn("—", text)
                    self.assertNotIn("бесплатн", text)

    def test_plan_and_next(self):
        data = {"goal": "подушка", "step": "записывать траты", "minutes": 15, "freq": "По будням",
                "step_min": "записать одну трату", "when_code": "morning", "when": "Утром до всех дел"}
        plan = fe.plan_text(data, "ru")
        self.assertIn("👣 Шаг: записывать траты, 15 минут, по будням", plan)
        self.assertIn("⏰ Когда: утром до всех дел", plan)
        self.assertTrue(fe.gift_text(data, "ru").endswith("Это мой подарок, он твой."))
        text = fe.next_text("ru", "08:00", "21:00", date(2026, 11, 27))
        self.assertIn("каждый день в 08:00 и 21:00", text)
        self.assertIn("Через 7 дней, в пятницу, разберём", text)

    def test_offer(self):
        self.assertTrue(fe.offer_text(True, "ru").startswith("Первая неделя уже в планере, и первый шаг сделан 🤍"))
        self.assertTrue(fe.offer_text(False, "ru").startswith("Первая неделя уже в планере, завтра первый шаг 🤍"))
        kb = fe.offer_keyboard("ru", {"3m": "2490 ₽", "1m": "990 ₽"}, ["1m", "3m"], bonus=True)
        rows = [(b.text, b.callback_data) for r in kb.inline_keyboard for b in r]
        self.assertEqual(rows, [("3 месяца · 2490 ₽ + 2 недели в подарок", "lava:buy:3m"),
                                ("Месяц · 990 ₽", "lava:buy:1m"), ("Подумаю", "fe:think")])
        kb = fe.offer_keyboard("ru", {"3m": "2490 ₽"}, ["3m"], bonus=False, think=False, not_now=True)
        self.assertEqual([b.text for r in kb.inline_keyboard for b in r], ["3 месяца · 2490 ₽", "Не сейчас"])

    def test_planner_fields(self):
        data = {"why": "спокойно", "identity": "держит слово", "step": "гулять", "minutes": 10,
                "step_min": "выйти на балкон", "when": "Перед сном", "freq": "Каждый день", "derail": "Устаю к вечеру"}
        out = fe.planner_fields(data, "ru")
        self.assertEqual(out["step"], "гулять, 10 минут")
        self.assertEqual(out["derail"], "Устаю к вечеру - делаю минимум: выйти на балкон")
        self.assertEqual(out["weekdays"], "Каждый день")


class NoFreeDays(unittest.TestCase):
    def test_bonus_window(self):
        flags = {fe.FLAG_BONUS: "2026-11-29"}
        self.assertTrue(fe.bonus_applies(flags, "3m", date(2026, 11, 29)))
        self.assertTrue(fe.bonus_applies(flags, "3m", date(2026, 11, 30)))
        self.assertFalse(fe.bonus_applies(flags, "3m", date(2026, 12, 1)))
        self.assertFalse(fe.bonus_applies(flags, "1m", date(2026, 11, 29)))
        self.assertFalse(fe.bonus_applies({**flags, fe.FLAG_BONUS_USED: "x"}, "3m", date(2026, 11, 29)))
        self.assertFalse(fe.bonus_applies({}, "3m", date(2026, 11, 29)))

    def test_week_touch_days(self):
        self.assertEqual([fe.week_touch_kind(i) for i in range(8)],
                         ["", "step", "day3", "step", "step", "day6", "step", ""])
        fields = {"step": "гулять, 15 минут", "step_min": "выйти на балкон"}
        self.assertIn("Сегодня твой шаг: гулять, 15 минут", fe.week_touch("step", fields, "ru"))
        self.assertIn("раскрутить карусель", fe.week_touch("day3", fields, "ru"))
        self.assertIn("Сделаем это вместе?", fe.week_touch("day6", fields, "ru"))

    def test_no_trial_for_first_evening(self):
        prof = {"cycle_flags": {fe.FLAG: "2026-11-29"}, "trial_start_date": "2026-11-29"}
        with mock.patch.object(main, "SUBSCRIPTIONS_ENABLED", True):
            self.assertFalse(main._profile_in_trial(prof, date(2026, 11, 29)))
            self.assertFalse(main._profile_has_daily_access(prof, date(2026, 11, 29)))
            self.assertTrue(main._profile_in_trial({"trial_start_date": "2026-11-29"}, date(2026, 11, 29)))

    def test_paywall_text_has_no_trial(self):
        prof = {"name": "Маша", "cycle_flags": {fe.FLAG: "2026-11-29"}, "trial_start_date": "2026-11-29"}
        with mock.patch.object(main, "_profile_local_date", lambda p: date(2026, 12, 2)):
            text = main._subscription_paywall_text(prof, "ru")
        self.assertTrue(text.startswith("Маша, чтобы я была с тобой каждый день, нужен доступ"))
        self.assertNotIn("пробн", text)


class WeekTouch(unittest.TestCase):
    def call(self, days_in, hm="09:00", flags=None):
        start = date(2026, 11, 29)
        prof = {"cycle_start_date": start.isoformat(), "language_code": "ru", "daily_enabled": True,
                "cycle_flags": {fe.FLAG: start.isoformat(), fe.FLAG_HM: "09:00",
                                "planner": json.dumps({"step": "гулять", "step_min": "выйти"}), **(flags or {})}}
        bot = Bot()
        now = datetime(2026, 11, 29, int(hm[:2]), int(hm[3:])) + timedelta(days=days_in)
        marked = []
        with mock.patch.object(main.db_store, "mark_cycle_flag", lambda cid, k, v=True: marked.append(k)), \
                mock.patch.object(main.lava_pay, "enabled", return_value=False), \
                mock.patch.object(main.safety, "in_crisis_window", return_value=False):
            run(main._fe_week_touch(bot, 5, prof, now, {}))
        return bot.sent, marked

    def test_day2_step_with_marks(self):
        sent, marked = self.call(1)
        self.assertEqual(len(sent), 1)
        self.assertIn("Сегодня твой шаг: гулять", sent[0][0])
        self.assertEqual(sent[0][1], ["fe:wk:done", "fe:wk:min"])
        self.assertEqual(marked, ["fe_touch_2026-11-30"])

    def test_not_before_her_time_and_not_after_stop(self):
        self.assertEqual(self.call(1, hm="08:00")[0], [])
        self.assertEqual(self.call(1, flags={fe.FLAG_STOP: "x"})[0], [])
        self.assertEqual(self.call(7)[0], [])
        self.assertEqual(self.call(1, flags={"fe_touch_2026-11-30": True})[0], [])


if __name__ == "__main__":
    unittest.main()


def test_dig_first_question_fixed_then_free():
    """Anya, 29.11.2026: after the sphere the first question is fixed, then Space digs for the real goal."""
    import onboarding_flow as ob
    for lang in ("ru", "en"):
        assert ob.fe_next_dig_question(fe.t(lang, "spheres"), lang) == fe.t(lang, "first_q")
        assert ob.fe_next_dig_question(fe.t(lang, "other_q"), lang) == ""
        assert ob.fe_next_dig_question(fe.t(lang, "first_q"), lang) == ""
    turns = [{"role": "assistant", "content": fe.t("ru", "spheres")}, {"role": "user", "content": "Здоровье"},
             {"role": "assistant", "content": fe.t("ru", "first_q")}, {"role": "user", "content": "a"}]
    assert ob.fe_dig_answers(turns) == 1
    turns += [{"role": "assistant", "content": "q"}, {"role": "user", "content": "b"}]
    assert ob.fe_dig_answers(turns) == 2
    assert "weight" in ob.FE_DIG_SYSTEM and "{final_question}" in ob.FE_DIG_SYSTEM


def test_dig_no_card_after_first_answer():
    """The card the model sends after the first answer is held back: a question goes instead."""
    import onboarding_flow as ob
    st = {"fe": True, "step": ob.OB_VISION_DIALOG}
    turns = [{"role": "assistant", "content": fe.t("ru", "first_q")}, {"role": "user", "content": "подтянутое тело"}]
    card = {"message": "К 12-й неделе ты тренируешься.\nПодходит такая цель?", "ready_for_goal": True}
    sent = []

    class M:
        async def reply_text(self, text, reply_markup=None):
            sent.append(text)

    async def dialog(*a, **k):
        return dict(card)

    ctx = type("C", (), {"bot": mock.AsyncMock()})()
    with mock.patch.object(ob, "_claude_vision_dialog", dialog):
        asyncio.run(ob._fe_dig_turn(ctx, M(), 1, st, turns, fe.t("ru", "first_q"), ["m"], "ru"))
    assert sent == [fe.t("ru", "dig_what_if")]
    assert st["step"] == ob.OB_VISION_DIALOG


def test_sub_options_fit_one_row():
    """Anya, 29.11.2026: options under each sphere, one per row, short enough to show whole."""
    for sphere, opts in fe.SUB.items():
        assert 4 <= len(opts) <= 5
        for code, ru, en in opts:
            assert len(ru) <= 25 and len(en) <= 30, ru
            assert len(f"fe:sub:{sphere}:{code}".encode()) <= 64
        kb = fe.sub_keyboard(sphere, "ru")
        rows = kb.inline_keyboard
        assert all(len(r) == 1 for r in rows)
        assert rows[-1][0].text == "Своё ✍️"
    assert fe.sub_keyboard("other", "ru") is None
    assert fe.sub_text("health", "weight", "ru") == "Похудеть, подтянуть тело"
    import onboarding_flow as ob
    turns = [{"role": "assistant", "content": fe.t("ru", "sub_q")}, {"role": "user", "content": "Начать спорт"}]
    assert ob.fe_dig_answers(turns) == 1
