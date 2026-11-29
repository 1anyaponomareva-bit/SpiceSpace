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
        # 29.11.2026: why and who she'll be in one message
        self.assertIn("«хочу спокойно жить»", text)
        self.assertIn("та, кто спокойно открывает банковское приложение", text)
        self.assertEqual(data, ["fe:why:y", "fe:why:n", "fe:idn:n"])
        text, data = self.tap("why:y")
        self.assertEqual(data, ["fe:act:0", "fe:act:1", "fe:act:own"])
        text, data = self.tap("act:0")
        self.assertEqual(text, fe.t("ru", "when", minutes=15))
        self.assertIn("fe:when:lunch", data)
        self.tap("when:lunch")
        text, _ = self.tap("frq:weekdays")
        self.assertEqual(text, "Обычно: записывать траты - 15 минут.\n"
                               "В тяжёлый день: записать одну трату - 2 минуты, и это тоже засчитывается.")
        # 29.11.2026 (books): «the hardest week» and «what knocks you off» are one question;
        # «I take on too much» makes the step smaller; «what to get ready» is a tip, not a question
        text, data = self.tap("ver:y")
        self.assertEqual(text, fe.t("ru", "derail_hard"))
        self.assertIn("fe:drs:too_much", data)
        text, data = self.tap("drs:too_much")  # smaller step and «minimum today?» in one message
        self.assertIn("10 минут", text)
        self.assertIn("А минимум сделаешь сегодня? Это 2 минуты: записать одну трату", text)
        self.assertEqual(data, ["fe:min:now", "fe:min:later"])
        self.tap("min:now")
        self.tap("min:did")
        # 29.11.2026: no time question after the minimum, the evening ends
        self.assertEqual(self.bot.sent[-1][0], "Первая отметка в твоём планере 🤍")
        self.assertEqual(self.st["step"], ob.OB_MORNING_TIME)
        self.assertTrue(self.st["fe_finish"])
        data = self.st["fe_data"]
        self.assertEqual((data["minutes"], data["when_code"], data["derail"]), (10, "lunch", "Беру слишком много сразу"))
        self.assertTrue(data["min_done"])
        self.assertEqual(self.st["weekly_goal"], "записывать траты, 10 мин, по будням")
        self.assertEqual(fe.step_hm(data, "08:00", "21:00"), "13:00")

    def test_typed_answers_and_said_derail(self):
        EXTRACT_SAID = {**EXTRACT, "why": "", "identity": "", "derail": "усталость к вечеру"}

        async def model(system, prompt, names, feature):
            return dict(EXTRACT_SAID if feature == "onb_fe_extract" else VERSIONS)

        with mock.patch.object(fe, "_ask_model", model):
            run(fe.start(self.bot, 1, self.st, ["m"], "ru"))
            # 29.11.2026: no «why» and no identity from her words: no new question, straight to the action
            self.assertEqual(self.bot.sent[-1][0], fe.t("ru", "action"))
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
        self.assertIn("каждый день и напоминаю про твой шаг", text)
        self.assertIn("Через 7 дней, в пятницу, разберём", text)

    def test_offer(self):
        self.assertTrue(fe.offer_text(True, "ru").startswith("План у тебя есть, и первый шаг уже сделан 🤍"))
        self.assertTrue(fe.offer_text(False, "ru").startswith("План у тебя есть, и завтра первый шаг 🤍"))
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


def test_dream_first_then_goal():
    """Anya, 29.11.2026: like the focus group in May: the sphere, the dream, then the goal; no sub-topics."""
    import onboarding_flow as ob
    assert not hasattr(fe, "SUB")
    assert fe.t("ru", "spheres").startswith("Давай выберем одну цель")
    for lang in ("ru", "en"):
        assert ob.fe_next_dig_question(fe.t(lang, "spheres"), lang) == fe.t(lang, "dream_q")
        assert ob.fe_next_dig_question(fe.t(lang, "dream_q"), lang) == ""
    turns = [{"role": "assistant", "content": fe.t("ru", "spheres")}, {"role": "user", "content": "Здоровье"},
             {"role": "assistant", "content": fe.t("ru", "dream_q")}, {"role": "user", "content": "a"}]
    assert ob.fe_dig_answers(turns) == 1
    for word in ("DREAM", "weight", "{final_question}", "never ask what stops her", "Я слышу"):
        assert word in ob.FE_DIG_SYSTEM


def test_dig_no_card_too_early():
    """A card the model sends after one answer is held back: «what are you ready to start doing» instead."""
    import onboarding_flow as ob
    st = {"fe": True, "step": ob.OB_VISION_DIALOG}
    turns = [{"role": "assistant", "content": fe.t("ru", "dream_q")}, {"role": "user", "content": "подтянутое тело"}]
    card = {"message": "К 12-й неделе ты тренируешься.\nПодходит такая цель?", "ready_for_goal": True}
    sent = []

    class M:
        async def reply_text(self, text, reply_markup=None):
            sent.append(text)

    async def dialog(*a, **k):
        return dict(card)

    ctx = type("C", (), {"bot": mock.AsyncMock()})()
    with mock.patch.object(ob, "_claude_vision_dialog", dialog):
        asyncio.run(ob._fe_dig_turn(ctx, M(), 1, st, turns, fe.t("ru", "dream_q"), ["m"], "ru"))
    assert sent == [fe.t("ru", "action_q")]
    assert st["step"] == ob.OB_VISION_DIALOG


def test_card_details_not_asked_twice():
    """Anya, 29.11.2026: the action, how often and how long from the goal talk are not asked again."""
    sent = []

    class B:
        async def send_message(self, chat_id, text, reply_markup=None, **kw):
            sent.append(text)

    st = {"fe": True, "fe_data": {"card_step": "ходить в зал по программе", "minutes": 60,
                                  "freq": "3 раза в неделю", "freq_code": "3_4", "lang": "ru"}}

    async def fake_versions(data, model_names, edit=""):
        return {"step": data["action"], "step_min": "дойти до зала", "prep": []}

    with mock.patch.object(fe, "versions", fake_versions):
        asyncio.run(fe._ask_action(B(), 1, st, "ru"))
        assert st["fe_step"] == "when" and "60 минут" in sent[-1]
        asyncio.run(fe.on_button(B(), 1, st, "when:morning", [], "ru"))
    assert st["fe_step"] == "versions"
    assert "60 минут" in sent[-1] and "ходить в зал" in sent[-1]


def test_one_goal_several_actions():
    """Anya, 29.11.2026: sport, massage and food are one goal; Space leads the whole plan."""
    data = {"tactics": ["заниматься дома 3 раза в неделю по 30 минут", "делать массаж через день",
                        "есть меньше сладкого"], "step": "заниматься дома", "step_min": "одно упражнение",
            "minutes": 30, "lang": "ru"}
    assert fe.is_plan(data)
    text = fe.versions_text(data, "ru")
    assert "массаж" in text and "сладкого" in text and "одно упражнение" in text
    assert "массаж" in fe.weekly_goal(data)
    assert "массаж" in fe.planner_fields(data, "ru")["step"]
    assert "массаж" in fe.plan_text(data, "ru")
    assert fe.smaller(data) and len(data["tactics"]) == 2
    assert fe.smaller(data) and not fe.is_plan(data) and data["step"].startswith("заниматься дома")
    import onboarding_flow as ob
    assert "never split them" in ob.FE_DIG_SYSTEM


def test_space_makes_the_program():
    """Anya, 29.11.2026: no «go and find a program»: Space makes it and it sits in the planner."""
    import onboarding_flow as ob
    import planner
    assert "never send her to look for one" in ob.FE_DIG_SYSTEM
    assert "program" in planner.FIELDS
    assert asyncio.run(fe.program({"goal": "x"}, [], "ru")) == ""

    async def fake(system, prompt, models, feature, max_tokens=350):
        assert feature == "onb_fe_program" and "живот" in prompt
        return {"program": "Разминка 2 минуты\nЯгодичный мостик - 15 раз × 3"}

    with mock.patch.object(fe, "_ask_model", fake):
        out = asyncio.run(fe.program({"goal": "x", "program_need": "дома, живот"}, ["m"], "ru"))
    assert "мостик" in out


def test_dont_know_is_not_her_why():
    """Anya, 29.11.2026: «Не знаю» was shown back as her «why»."""
    for txt in ("Не знаю", "не знаю...", "хз", ""):
        assert fe._NO_ANSWER_RE.fullmatch(txt.lower().strip(" .!?…"))
    assert not fe._NO_ANSWER_RE.fullmatch("хочу нравиться себе")


def test_no_time_question_tonight():
    """Anya, 29.11.2026: without access Space writes once a day; times are asked after paying."""
    import onboarding_flow as ob
    sent = []

    class B:
        async def send_message(self, chat_id, text, reply_markup=None, **kw):
            sent.append(text)

    st = {"fe": True, "fe_data": {"step": "x", "minutes": 15, "freq": "Каждый день"}}
    asyncio.run(fe._to_times(B(), 1, st, "ru"))
    assert sent == [] and st["fe_finish"] and st["step"] == ob.OB_MORNING_TIME
    assert (st["morning_time"], st["evening_time"]) == ("09:00", "21:00")
    rows = fe.times_keyboard("ru").inline_keyboard
    assert rows[0][0].callback_data == "fe:tm:8-20" and rows[-1][0].callback_data == "fe:tm:other"
    assert "{mt}" not in fe.T["ru"]["next"]


def test_offer_by_the_books():
    """29.11.2026: her own goal and why, no «everyone quits» as a norm, cancel any time, the price reason."""
    text = fe.offer_text(True, "ru", goal="К 12-й неделе ты бегаешь.\n\nПодходит такая цель?", why="хочу силы",
                         cheaper=True)
    assert "🎯 К 12-й неделе ты бегаешь." in text and "Зачем: хочу силы" in text
    assert "Подходит такая цель" not in text and "Обычно всё заканчивается" not in text
    assert "Отменить можно в любой момент" in text and "дешевле, чем 3 раза по месяцу" in text
    assert "85%" in fe.T["ru"]["next"] and "1 до 10" not in fe.T["ru"]["next"]
    assert "близкому человеку" in fe.t("ru", "gift_pdf")


def test_no_repeats_after_the_goal():
    """29.11.2026: «who you'll be» never repeats the goal; «what knocks you off» goes into «minimum today»."""
    assert fe._same_as_goal("зарабатывает на своём боте 100 000 ₽ в месяц", "К 12-й неделе ты зарабатываешь на своём боте")
    assert not fe._same_as_goal("доводит начатое до конца", "К 12-й неделе ты зарабатываешь на своём боте")
    sent = []

    class B:
        async def send_message(self, chat_id, text, reply_markup=None, **kw):
            sent.append((text, [b.callback_data for r in getattr(reply_markup, "inline_keyboard", []) or [] for b in r]))

    st = {"fe_step": "derail_ask", "fe_data": {"step": "снимать видео", "step_min": "снять одно видео", "minutes": 15,
                                               "lang": "ru"}}
    asyncio.run(fe.on_button(B(), 1, st, "drs:others", [], "ru"))
    text, codes = sent[-1]
    assert text.startswith("Поняла. В такие дни хватит минимума") and "А минимум сделаешь сегодня?" in text
    assert codes == ["fe:min:now", "fe:min:later"] and "Договорились" not in text


def test_plan_fix_uses_her_words():
    """29.11.2026: «В тяжелые дни: написать сценарий, проанализировать данные» was ignored."""
    data = {"goal": "бот", "tactics": ["дорабатывать бота по 2 часа в день", "выкладывать контент каждый день"],
            "step": "дорабатывать бота", "step_min": "открыть бота и поправить одну деталь"}

    async def same(system, prompt, models, feature, max_tokens=350):  # the model gives the old text back
        return {"tactics": data["tactics"], "step": "дорабатывать бота", "step_min": data["step_min"]}

    with mock.patch.object(fe, "_ask_model", same):
        res = asyncio.run(fe.apply_edit(data, ["m"], "В тяжелые дни: написать сценарий для ролика, проанализировать данные"))
    assert res["step_min"] == "написать сценарий для ролика, проанализировать данные"
