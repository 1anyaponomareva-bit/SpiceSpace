"""The new first evening (Anya, 29.11.2026; scenario «2026-11-30-первый-вечер-сценарий.md»).

After the 12-week goal card is confirmed, Space walks her through, almost all with buttons:
her «why» in her own words -> «in 12 weeks you are the one who…» -> one key action -> the
moment of the day -> how often -> two versions of the step (15 minutes / a 2-minute minimum)
-> the hard-week check -> what knocks her off -> something to prepare tonight -> the minimum
today. Then the usual morning / evening time questions, and at the end the planner as a gift,
«how it goes from here» with «Взлетаем 🚀» and the offer right away. No free days: who does
not pay keeps week 1 of the planner for good and gets one message a day during week 1.

Texts marked RU are Anya's, word for word; English follows their meaning.
State lives in the onboarding state: st["fe"] is True for people who started on this version,
st["fe_step"] the sub-step, st["fe_data"] the answers. main.py and onboarding_flow.py call in."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import date

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)

# FIRST_EVENING=0 brings back the old onboarding for people who start after that
ON = os.getenv("FIRST_EVENING", "1").strip() != "0"
FLAG = "fe_on"  # cycle flag: started on the first evening, no free days
FLAG_HM = "fe_hm"  # the time of her step, for the week-1 messages without access
FLAG_BONUS = "fe_bonus"  # the day the first-evening offer was shown (+2 weeks to 3 months)
FLAG_BONUS_USED = "fe_bonus_used"
FLAG_STOP = "fe_stop"  # «Не сейчас» on day 6: no more week-1 messages
BONUS_DAYS = 14

GREETING_RU = (
    "Привет 👋 Я Спейс 🤍\n\n"
    "Помогаю довести до конца одну цель, которую ты уже не раз начинала.\n\n"
    "Сегодня за 10 минут соберём твой план на 12 недель и сделаем первый шаг. "
    "А дальше я каждый день пишу первой.\n\n"
    "Как тебя зовут?"
)
GREETING_EN = (
    "Hi 👋 I'm Space 🤍\n\n"
    "I help you finish one goal you've started more than once.\n\n"
    "Today, in 10 minutes, we'll put together your 12-week plan and take the first step. "
    "After that, I write to you first every day.\n\n"
    "What's your name?"
)

SPHERES = (
    ("health", "Здоровье, тело, красота", "Health, body, beauty"),
    ("work", "Работа и реализация", "Work and purpose"),
    ("money", "Деньги", "Money"),
    ("love", "Отношения и семья", "Relationships and family"),
    ("inner", "Внутреннее состояние", "Inner state"),
    ("other", "Другое ✍️", "Something else ✍️"),
)
WHEN = (
    ("morning", "Утром до всех дел", "In the morning before everything"),
    ("lunch", "В обед", "At lunch"),
    ("after_work", "После работы", "After work"),
    ("evening", "Вечером, когда всё затихнет", "In the evening when it's quiet"),
    ("bed", "Перед сном", "Before bed"),
    ("own", "Своё ✍️", "My own ✍️"),
)
# «в обед» etc. as a clock time for the week-1 message; morning / evening use her slots
WHEN_HM = {"lunch": "13:00", "after_work": "18:30"}
FREQ = (
    ("daily", "Каждый день", "Every day"),
    ("3_4", "3-4 раза", "3-4 times"),
    ("weekdays", "По будням", "On weekdays"),
)
DERAIL = (
    ("tired", "Устаю к вечеру", "I'm tired by evening"),
    ("phone", "Залипаю в телефон", "I get stuck on my phone"),
    ("others", "Срочные дела и другие люди", "Urgent things and other people"),
    ("too_much", "Беру слишком много сразу", "I take on too much at once"),
    ("mood", "Пропадает настроение", "I lose the mood"),
    ("own", "Другое ✍️", "Something else ✍️"),
)

T = {
    "ru": {
        "note": (
            "Приятно познакомиться, {name} 🤍\n\n"
            "И сразу честно: я ИИ, не психолог и не врач. Не лечу и не ставлю диагнозы: если что-то болит "
            "или очень тяжело на душе, лучше к специалисту. А вот помочь с привычками и дойти до цели - "
            "тренировки, питание, уход, деньги, работа - это ко мне. Спейс для тех, кому уже есть 18."
        ),
        "spheres": "Давай выберем одну цель, которую ты доведёшь до конца за 12 недель. С какой части жизни начнём?",
        "first_q": "Что в этом хочется изменить в первую очередь?",
        "dream_q": "Представь, что прошло 12 недель и всё получилось. Как выглядит твой день? Что изменилось?",
        "action_q": "Звучит классно! А чтобы к этому прийти, что начнёшь делать?",
        "other_q": "Напиши своими словами, о чём речь 🤍 Можно коротко.",
        "sum_goal": "🎯 Цель\n{goal}",
        "sum_plan": "👣 План на неделю\n{plan}",
        "sum_min": "🌙 В тяжёлый день\n{step_min}",
        "sum_why": "🤍 Зачем\n{why}",
        "sum_q": "Всё так?",
        "sum_fix_ask": "Напиши, что поправить 🤍 Например: «в тяжёлый день: записать одну идею для ролика» или «убери рекламу».",
        "hard_day_word": "В тяжёлый день",
        "why_identity": (
            "Записала главное:\n\n"
            "🤍 Зачем: «{why}». Буду напоминать это в тяжёлые дни.\n"
            "✨ Через 12 недель ты - та, кто {identity}.\n\n"
            "Всё так?"
        ),
        "fix_why": "Поправлю «зачем»",
        "fix_identity": "Поправлю, кем стану",
        "derail_ok": "Поняла. В такие дни хватит минимума, и он засчитывается.",
        "derail_known": "Ты говорила, что обычно мешает {derail}. В такие дни хватит минимума, и он засчитывается.",
        "why_confirm": (
            "Ты сказала: «{why}». Это твоё «зачем», я буду напоминать его в тяжёлые дни. Оставим так?"
        ),
        "why_ask": "А почему это важно именно тебе, именно сейчас?",
        "why_write": "Напиши, как правильно для тебя 🤍",
        "identity": "Получается, через 12 недель ты - та, кто {identity}",
        "fix_ask": "Напиши, как правильнее 🤍",
        "action": "Какое одно действие, если делать его регулярно, сильнее всего приблизит тебя к этому?",
        "action_own": "Напиши своё действие 🤍",
        "when": "В какой момент дня у тебя точно есть {minutes} минут?",
        "when_plan": "В какой момент дня тебе удобнее всего, чтобы я напоминала про план?",
        "when_own": "Напиши, в какое время тебе удобно 🤍",
        "freq": "Сколько раз в неделю?",
        "versions": (
            "Обычно: {step} - {minutes} минут.\n"
            "В тяжёлый день: {step_min} - 2 минуты, и это тоже засчитывается."
        ),
        "scale": "Представь самую тяжёлую неделю: завал, болеешь, всё валится из рук. Такой шаг потянешь?",
        "derail_hard": "Представь самую тяжёлую неделю. Что скорее всего собьёт тебя с плана?",
        "prep_line": "\n\nИ чтобы завтра было проще начать: {prep}.",
        "smaller_done": "Сделала меньше 🤍",
        "versions_plan": (
            "Твой план на неделю:\n{plan}\n\n"
            "В тяжёлый день: {step_min} - 2 минуты, и это тоже засчитывается."
        ),
        "versions_plan_own": "Твой план на неделю:\n{plan}\n\nВ тяжёлый день: {step_min}, и это тоже засчитывается.",
        "versions_own": "Обычно: {step} - {minutes} минут.\nВ тяжёлый день: {step_min}, и это тоже засчитывается.",
        "min_today_own": "А минимум сделаешь сегодня? {step_min}",
        "scale_plan": "Представь самую тяжёлую неделю: завал, болеешь, всё валится из рук. Такой план потянешь?",
        "derail_said": (
            "Ты говорила, что обычно мешает {derail}. Если так будет - делаешь минимум: {step_min}, "
            "2 минуты, и это засчитывается. Договорились?"
        ),
        "derail_ask": "Что чаще всего сбивает тебя с планов?",
        "derail_own": "Напиши, что обычно сбивает 🤍",
        "derail_deal": (
            "Если так будет - делаешь минимум: {step_min}, 2 минуты, и это засчитывается. Договорились?"
        ),
        "prep": "Чтобы завтра было проще начать: что можно подготовить прямо сейчас, чтобы оно лежало на виду?",
        "prep_own": "Своё ✍️",
        "prep_none": "Тут нечего готовить",
        "prep_own_ask": "Напиши, что подготовишь 🤍",
        "min_today": "А минимум сделаешь сегодня? {step_min}",
        "min_now_wait": "Давай! Нажми, когда сделаешь 👇",
        "min_done": "Первая отметка в твоём планере 🤍",
        "min_tomorrow": "Хорошо. Завтра {when} я напомню.",
        "when_default": "утром",
        "gift": "Я собрала твой планер на эту неделю - там всё, о чём мы договорились. Открой его по кнопке ниже - как откроешь, через минуту я напишу, что дальше.",
        "program_intro": "Как обещала, твоя программа 💪 Она есть и в планере.",
        # Anya, 30.11.2026 (2): the end in steps - the PDF gift, the program to accept, the planner in the app
        "next_btn": "Идём дальше 👉",
        "prog_ok": "Принимаю ✅",
        "prog_edit": "✏️ Изменить",
        "prog_edit_ask": "Напиши, что поменять в программе 🤍 Например: «без прыжков» или «добавь растяжку».",
        "prog_edited": "Поправила 👇",
        "picture_offer": "Хочешь украсить свой планер? 🖼 Поставь на главную картинку, которая тебя вдохновляет: свою или одну из готовых.",
        "prog_q": "Подходит такая программа? Напиши «да» или что поменять 🤍",
        "prog_q_again": "Так подходит? Если да, напиши «да» 🤍",
        "prog_nudge": "Я тебя жду 🤍 Программа подходит? Напиши «да» или что поменять, осталось совсем чуть-чуть.",
        "planner_ready": (
            "Твой план на эту неделю уже в приложении 📱 Там ты будешь каждый день отмечать шаги, "
            "первый день уже отмечен 🤍\n\nОткрой планер по кнопке ниже - как откроешь, через минуту я напишу, что дальше."
        ),
        "planner_ready_prog": (
            "Твой план на эту неделю и программа уже в приложении 📱 Там ты будешь каждый день отмечать шаги, "
            "первый день уже отмечен 🤍\n\nОткрой планер по кнопке ниже - как откроешь, через минуту я напишу, что дальше."
        ),
        # Anya, 30.11.2026: the planner and the PDF gift in one message; nudges until she opens the planner
        "gift_with_pdf": (
            "Готово, твой план собран 🎁\n\n"
            "📄 Файл - это мой подарок: планер на все 12 недель, уже заполненный твоей целью и твоим «зачем». "
            "Его можно распечатать или заполнять в телефоне. Посмотришь его потом, он никуда не денется.\n\n"
            "📱 А сейчас нажми «Открыть мой планер» ниже. Там ты будешь каждый день отмечать шаги, первый день уже отмечен 🤍\n\n"
            "Как откроешь, через минуту я напишу, что дальше."
        ),
        "planner_nudge1": "Загляни в свой планер 🤍 Там уже отмечен твой первый день.",
        "planner_nudge_reply": "Сначала открой свой планер по кнопке 🤍 Как откроешь, через минуту я напишу, что дальше.",
        "planner_nudge2": "Твой планер ждёт тебя. Открой, когда будет минутка - там всё, о чём мы договорились 🤍",
        "plan_goal": "🎯 Цель: {goal}",
        "plan_step": "👣 Шаг: {step}, {minutes} минут, {freq}",
        "plan_plan": "👣 План: {plan}",
        "plan_min": "🌙 В тяжёлый день: {step_min}, 2 минуты",
        "plan_when": "⏰ Когда: {when}",
        "next": (
            "Теперь о том, как дальше.\n\n"
            "Я пишу первой каждый день и напоминаю про твой шаг. Не контролирую каждый шаг и не ругаю. "
            "Если пропустишь, приду с минимумом, чтобы не было второго пропуска подряд. "
            "Нам главное двигаться в сторону намеченной цели!\n\n"
            "Через 7 дней, {weekday}, разберём твою неделю: что было хорошего, сколько процентов плана "
            "получилось (85% - это уже отлично) и что сделать, чтобы стало ещё лучше. Как тебе такой план?"
        ),
        "fly": "Взлетаем 🚀",
        "times_after_pay": "Теперь я пишу тебе два раза в день 🤍 Когда удобно? Утром дам шаг на день, вечером спрошу, как прошло.",
        "times_saved": "Записала: утром в {mt}, вечером в {et} 🤍",
        "times_other": "Время можно поставить любое в приложении: на главной кнопка «Изменить» 👇",
        "offer": (
            "{first}{mine}\n\n"
            "Придумать план легко, сложно делать его каждый день. Обычно всё ломается на 3-4 день: "
            "дела, усталость, «начну с понедельника».\n\n"
            "Для этого я и здесь: каждый день пишу первой, в тяжёлый день даю минимум, после пропуска "
            "помогаю вернуться, а раз в неделю разбираем, как прошло.\n\n"
            "3 месяца - это весь путь до цели{cheaper}. Если решишь сегодня, дарю ещё 2 недели. "
            "Отменить можно в любой момент."
        ),
        "offer_first_done": "План у тебя есть, и первый шаг уже сделан 🤍",
        "offer_mine": "\n\n🎯 {goal}\n🤍 Зачем: {why}",
        "offer_mine_goal": "\n\n🎯 {goal}",
        "offer_cheaper": ", и это дешевле, чем 3 раза по месяцу",
        "offer_first_tomorrow": "План у тебя есть, и завтра первый шаг 🤍",
        "gift_pdf": (
            "А теперь подарок 🎁\n\n"
            "Я заполнила для тебя планер на все 12 недель: твоя цель, твоё «зачем» и план первой "
            "недели уже там. Его можно распечатать и повесить на видное место или заполнять прямо в телефоне.\n\n"
            "И если хочешь, покажи его одному близкому человеку: когда кто-то знает про твою цель, держаться легче."
        ),
        "buy_3m": "3 месяца · {price} + 2 недели в подарок",
        "buy_1m": "Месяц · {price}",
        "think": "Подумаю",
        # Anya, 30.11.2026: after «Подумаю» a question with buttons (no chat without access): why not now
        "stop_q": "Можно спрошу? Что сейчас останавливает?",
        "stop_price": "Дорого",
        "stop_doubt": "Сомневаюсь, что получится",
        "stop_later": "Просто не сейчас",
        "stop_price_reply": (
            "Понимаю 🤍 Если посчитать, месяц со мной - это около {per_day} в день, меньше чашки кофе. "
            "За это я каждый день рядом: напоминаю про шаг, подстраиваю план в тяжёлые дни и разбираю "
            "с тобой каждую неделю. Если решишь, кнопки ниже."
        ),
        "stop_price_reply_nonum": (
            "Понимаю 🤍 Если посчитать, месяц со мной в день стоит меньше чашки кофе. "
            "За это я каждый день рядом: напоминаю про шаг, подстраиваю план в тяжёлые дни и разбираю "
            "с тобой каждую неделю. Если решишь, кнопки ниже."
        ),
        "stop_doubt_reply": (
            "Так думают почти все, и это нормально 🤍 Обычно бросают не потому, что не могут, а потому что "
            "на 3-4 день остаются одни. Для этого я и нужна: шаги по 15 минут, в тяжёлый день хватит минимума, "
            "а 85% за неделю - уже отлично. Идеально не нужно. Если решишь, кнопки ниже."
        ),
        "stop_later_reply": "Хорошо, я не тороплю 🤍 Планер твой, про шаг я напомню. Когда захочешь, просто напиши мне.",
        "think_reply": (
            "Конечно 🤍 План и планер на эту неделю твои, они никуда не денутся. Пока без доступа я "
            "напоминаю про шаг один раз в день, {when}."
        ),
        "week_step": (
            "Сегодня твой шаг: {step}. Если день тяжёлый, хватит минимума: {step_min}. "
            "Отметь в планере, когда сделаешь."
        ),
        "week_day3": (
            "Первые дни всегда самые тяжёлые, как раскрутить карусель: потом идёт легче. Если хочешь, "
            "чтобы я вела тебя дальше и заполняла планер на следующие недели, оформи доступ."
        ),
        "week_day6": (
            "Завтра твоя первая неделя заканчивается. Обычно в этот день я разбираю неделю и заполняю "
            "планер на следующую. Сделаем это вместе?"
        ),
        "paywall": "{name}, чтобы я была с тобой каждый день, нужен доступ 🌙 Оформить можно кнопкой ниже.",
        # Anya, 7.12.2026: 2 days with Space before paying («ты вообще не понимаешь за что платишь»)
        "trial_start": (
            "Теперь о том, как дальше 🤍\n\n"
            "Следующие 2 дня мы пробуем вместе. Утром я напишу первой и напомню про твои шаги, "
            "вечером спрошу, как прошло. Шаги отмечай в планере. А если захочешь что-то поменять "
            "в плане, просто напиши мне.\n\n"
            "Через 2 дня вечером решишь, идём ли дальше.\n\n"
            "Когда тебе удобно, чтобы я писала?"
        ),
        "trial_offer": (
            "{name}, наши 2 дня позади. {result}\n\n"
            "Обычно всё ломается на 3-4 день: дела, усталость, «начну с понедельника». "
            "Как раз дальше я нужна больше всего: пишу первой, в тяжёлый день даю минимум, после пропуска "
            "помогаю вернуться, а раз в неделю разбираем, как прошло.\n\n"
            "3 месяца - это весь путь до цели{cheaper}. Если решишь до завтрашнего вечера, дарю ещё 2 недели. "
            "Отменить можно в любой момент."
        ),
        "trial_result": "За эти дни ты отметила {done} из {total} шагов 🤍",
        "trial_result_none": "План у тебя есть, и шаги никуда не делись 🤍",
        "did": "Сделала",
        "did_min": "Сегодня минимум",
        "not_now": "Не сейчас",
        "marked": "Отметила в планере 🤍",
        "yes": "Да",
        "yes_so": "Да, так",
        "fix": "Поправлю",
        "write_other": "Напишу по-другому",
        "less": "Давай меньше",
        "even_less": "Ещё меньше",
        "now": "Сделаю сейчас",
        "tomorrow": "Начну завтра",
        "weekdays": ("в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу",
                     "в воскресенье"),
    },
    "en": {
        "note": (
            "Nice to meet you, {name} 🤍\n\n"
            "And to be honest right away: I'm an AI, not a therapist or a doctor. I don't treat or diagnose: "
            "if something hurts or feels really heavy, a specialist is better. But habits and reaching your goal - "
            "workouts, food, self-care, money, work - that's me. Space is for people who are 18+."
        ),
        "spheres": "Let's pick one goal you'll see through in 12 weeks. Which part of life shall we start with?",
        "first_q": "What would you like to change in this first?",
        "dream_q": "Imagine 12 weeks have passed and everything worked out. What does your day look like? What has changed?",
        "action_q": "Sounds great! And to get there, what are you ready to start doing?",
        "other_q": "Tell me in your own words what it's about 🤍 Short is fine.",
        "sum_goal": "🎯 Goal\n{goal}",
        "sum_plan": "👣 Plan for the week\n{plan}",
        "sum_min": "🌙 On a hard day\n{step_min}",
        "sum_why": "🤍 Why\n{why}",
        "sum_q": "Is that right?",
        "sum_fix_ask": "Tell me what to change 🤍 For example: «on a hard day: note down one video idea» or «drop the ads».",
        "hard_day_word": "On a hard day",
        "why_identity": (
            "Here's the main thing:\n\n"
            "🤍 Why: «{why}». I'll remind you of it on hard days.\n"
            "✨ In 12 weeks you are someone who {identity}.\n\n"
            "Is that right?"
        ),
        "fix_why": "Fix the «why»",
        "fix_identity": "Fix who I'll be",
        "derail_ok": "Got it. On those days the minimum is enough, and it counts.",
        "derail_known": "You said what usually gets in the way is {derail}. On those days the minimum is enough, and it counts.",
        "why_confirm": "You said: «{why}». That's your «why», I'll remind you of it on hard days. Keep it?",
        "why_ask": "And why does this matter to you, right now?",
        "why_write": "Write it the way that's right for you 🤍",
        "identity": "So in 12 weeks you're someone who {identity}",
        "fix_ask": "Write it the way that feels right 🤍",
        "action": "What one action, done regularly, would bring you closest to this?",
        "action_own": "Write your own action 🤍",
        "when": "When in your day do you surely have {minutes} minutes?",
        "when_plan": "When in your day is it best for me to remind you about the plan?",
        "when_own": "Write what time works for you 🤍",
        "freq": "How many times a week?",
        "versions": (
            "Usually: {step} - {minutes} minutes.\n"
            "On a hard day: {step_min} - 2 minutes, and that counts too."
        ),
        "scale": "Picture your hardest week: swamped, sick, everything falling apart. Could you still do this step?",
        "derail_hard": "Picture your hardest week. What would most likely knock you off the plan?",
        "prep_line": "\n\nAnd to make starting tomorrow easier: {prep}.",
        "smaller_done": "Made it smaller 🤍",
        "versions_plan": (
            "Your plan for the week:\n{plan}\n\n"
            "On a hard day: {step_min} - 2 minutes, and it counts too."
        ),
        "versions_plan_own": "Your plan for the week:\n{plan}\n\nOn a hard day: {step_min}, and it counts too.",
        "versions_own": "Usually: {step} - {minutes} minutes.\nOn a hard day: {step_min}, and it counts too.",
        "min_today_own": "And will you do the minimum today? {step_min}",
        "scale_plan": "Picture your hardest week: swamped, sick, everything falling apart. Could you still keep this plan?",
        "derail_said": (
            "You said what usually gets in the way is {derail}. If that happens, you do the minimum: "
            "{step_min}, 2 minutes, and it counts. Deal?"
        ),
        "derail_ask": "What most often throws you off your plans?",
        "derail_own": "Write what usually throws you off 🤍",
        "derail_deal": "If that happens, you do the minimum: {step_min}, 2 minutes, and it counts. Deal?",
        "prep": "To make starting tomorrow easier: what can you get ready right now so it's in plain sight?",
        "prep_own": "My own ✍️",
        "prep_none": "Nothing to prepare",
        "prep_own_ask": "Write what you'll get ready 🤍",
        "min_today": "And will you do the minimum today? {step_min}",
        "min_now_wait": "Go! Tap when it's done 👇",
        "min_done": "The first mark in your planner 🤍",
        "min_tomorrow": "Okay. Tomorrow {when} I'll remind you.",
        "when_default": "in the morning",
        "gift": "I've put together your planner for this week - everything we agreed on is there. Open it with the button below - once you do, I'll write what's next in a minute.",
        "program_intro": "As promised, here is your program 💪 It's in your planner too.",
        "next_btn": "Let's go on 👉",
        "prog_ok": "Looks good ✅",
        "prog_edit": "✏️ Change",
        "prog_edit_ask": "Tell me what to change in the program 🤍 For example: «no jumping» or «add stretching».",
        "prog_edited": "Updated 👇",
        "picture_offer": "Want to decorate your planner? 🖼 Put a picture that inspires you on the home page: your own or one of ours.",
        "prog_q": "Does this program work for you? Write «yes» or what to change 🤍",
        "prog_q_again": "Does it work now? If yes, write «yes» 🤍",
        "prog_nudge": "I'm waiting for you 🤍 Does the program work? Write «yes» or what to change, just a little left.",
        "planner_ready": (
            "This week's plan is already in the app 📱 That's where you'll mark your steps every day, "
            "day one is already marked 🤍\n\nOpen the planner with the button below - once you do, I'll write what's next in a minute."
        ),
        "planner_ready_prog": (
            "This week's plan and the program are already in the app 📱 That's where you'll mark your steps every day, "
            "day one is already marked 🤍\n\nOpen the planner with the button below - once you do, I'll write what's next in a minute."
        ),
        "gift_with_pdf": (
            "Done, your plan is ready 🎁\n\n"
            "📄 The file is my gift: a planner for all 12 weeks, already filled in. You can look at it later.\n\n"
            "📱 Now tap «Open my planner» below. That's where you'll mark your steps every day, day one is already marked 🤍\n\n"
            "Once you open it, I'll write what's next in a minute."
        ),
        "planner_nudge1": "Take a look at your planner 🤍 Your first day is already marked there.",
        "planner_nudge_reply": "First open your planner with the button 🤍 Once you do, I'll write what's next in a minute.",
        "planner_nudge2": "Your planner is waiting for you. Open it when you have a minute - everything we agreed on is there 🤍",
        "plan_goal": "🎯 Goal: {goal}",
        "plan_step": "👣 Step: {step}, {minutes} minutes, {freq}",
        "plan_plan": "👣 Plan: {plan}",
        "plan_min": "🌙 On a hard day: {step_min}, 2 minutes",
        "plan_when": "⏰ When: {when}",
        "next": (
            "Now, how it goes from here.\n\n"
            "I write to you first every day and remind you of your step. I don't police every step and I don't scold. "
            "If you miss a day, I'll come with the minimum so there's no second miss in a row. "
            "What matters is that we keep moving toward your goal!\n\n"
            "In 7 days, {weekday}, we'll review your week: what was good, what share of the plan you did (85% is already great), "
            "and what would make it better. How does that sound?"
        ),
        "fly": "Let's fly 🚀",
        "times_after_pay": "Now I write to you twice a day 🤍 When suits you? In the morning I'll send the step for the day, in the evening I'll ask how it went.",
        "times_saved": "Got it: mornings at {mt}, evenings at {et} 🤍",
        "times_other": "You can set any time in the app: the «Change» button on the main screen 👇",
        "offer": (
            "{first}\n\n"
            "To have me with you for all 12 weeks, all the way to your goal, get access.\n\n"
            "3 months is exactly the whole path. If you decide today, I'll add 2 more weeks as a gift: "
            "for the review and the plan for your next cycle."
        ),
        "offer_first_done": "Week one is already in your planner, and the first step is done 🤍",
        "offer_first_tomorrow": "Week one is already in your planner, the first step is tomorrow 🤍",
        "buy_3m": "3 months · {price} + 2 weeks free",
        "buy_1m": "Month · {price}",
        "think": "I'll think about it",
        "stop_q": "Can I ask? What's stopping you right now?",
        "stop_price": "Too expensive",
        "stop_doubt": "Not sure I can do it",
        "stop_later": "Just not now",
        "stop_price_reply": (
            "I get it 🤍 A month with me comes to about {per_day} a day, less than a coffee. For that I'm with "
            "you every day: I remind you of your step, adjust the plan on hard days and go through every week "
            "with you. If you decide, the buttons are below."
        ),
        "stop_price_reply_nonum": (
            "I get it 🤍 A month with me costs less than a coffee a day. For that I'm with you every day: "
            "I remind you of your step, adjust the plan on hard days and go through every week with you. "
            "If you decide, the buttons are below."
        ),
        "stop_doubt_reply": (
            "Almost everyone feels that way, and it's okay 🤍 People usually quit not because they can't, but "
            "because on day 3-4 they're on their own. That's what I'm for: 15-minute steps, the minimum on a "
            "hard day, and 85% of a week is already great. It doesn't have to be perfect. If you decide, the "
            "buttons are below."
        ),
        "stop_later_reply": "Okay, no rush 🤍 The planner is yours, I'll remind you of your step. When you're ready, just write to me.",
        "think_reply": (
            "Of course 🤍 Your plan and this week's planner are yours, they're not going anywhere. "
            "Without access I remind you about your step once a day, {when}."
        ),
        "week_step": (
            "Today's step: {step}. If it's a hard day, the minimum is enough: {step_min}. "
            "Mark it in your planner when it's done."
        ),
        "week_day3": (
            "The first days are always the hardest, like getting a carousel spinning: then it's easier. "
            "If you'd like me to keep guiding you and fill in your planner for the next weeks, get access."
        ),
        "week_day6": (
            "Your first week ends tomorrow. On that day I usually review the week and fill in the planner "
            "for the next one. Shall we do it together?"
        ),
        "paywall": "{name}, to have me with you every day, you need access 🌙 You can get it with the button below.",
        "trial_start": (
            "Now, how it goes from here 🤍\n\n"
            "For the next 2 days we try it together. In the morning I'll write first and remind you about your steps, "
            "in the evening I'll ask how it went. Mark your steps in the planner. If you want to change "
            "something in the plan, just write to me.\n\n"
            "In 2 days, in the evening, you'll decide whether we go on.\n\n"
            "When would you like me to write?"
        ),
        "trial_offer": (
            "{name}, our 2 days are behind us. {result}\n\n"
            "Things usually break on day 3-4: errands, tiredness, «I'll start on Monday». "
            "That's exactly when I'm needed most: I write first, give you a minimum on hard days, help you "
            "get back after a miss, and once a week we review how it went.\n\n"
            "3 months is the whole path to your goal. If you decide by tomorrow evening, I'll add 2 more weeks. "
            "You can cancel any time."
        ),
        "trial_result": "In these days you marked {done} of {total} steps 🤍",
        "trial_result_none": "You have your plan, and your steps are waiting 🤍",
        "did": "Done",
        "did_min": "Minimum today",
        "not_now": "Not now",
        "marked": "Marked in your planner 🤍",
        "yes": "Yes",
        "yes_so": "Yes, that's it",
        "fix": "I'll fix it",
        "write_other": "I'll write it differently",
        "less": "Make it smaller",
        "even_less": "Even smaller",
        "now": "I'll do it now",
        "tomorrow": "I'll start tomorrow",
        "weekdays": ("on Monday", "on Tuesday", "on Wednesday", "on Thursday", "on Friday", "on Saturday",
                     "on Sunday"),
    },
}


def is_on(profile: object) -> bool:
    """Started on the first evening: no free days."""
    flags = profile.get("cycle_flags") if isinstance(profile, dict) else None
    return isinstance(flags, dict) and bool(flags.get(FLAG))


def _ru(lang: str) -> bool:
    return str(lang or "").lower().startswith("ru")


def t(lang: str, key: str, **kw) -> object:
    v = T["ru" if _ru(lang) else "en"][key]
    return v.format(**kw) if kw and isinstance(v, str) else v


def greeting(lang: str) -> str:
    return GREETING_RU if _ru(lang) else GREETING_EN


def _label(options: tuple, code: str, lang: str) -> str:
    for c, ru, en in options:
        if c == code:
            return ru if _ru(lang) else en
    return ""


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text, callback_data=f"fe:{code}") for text, code in row] for row in rows]
    )


def _options_kb(options: tuple, prefix: str, lang: str, per_row: int = 1) -> InlineKeyboardMarkup:
    btns = [(ru if _ru(lang) else en, f"{prefix}:{c}") for c, ru, en in options]
    return _kb([btns[i:i + per_row] for i in range(0, len(btns), per_row)])


def spheres_keyboard(lang: str) -> InlineKeyboardMarkup:
    return _options_kb(SPHERES, "sph", lang, 2)


def sphere_text(code: str, lang: str) -> str:
    """The sphere as if she typed it; «Другое» has no text (she writes her own)."""
    return "" if code == "other" else _label(SPHERES, code, lang)


def _yes_fix(lang: str, step: str, *, yes: str = "yes", fix: str = "fix") -> InlineKeyboardMarkup:
    return _kb([[(t(lang, yes), f"{step}:y"), (t(lang, fix), f"{step}:n")]])


# ---------------------------------------------------------------- model help

_EXTRACT_SYSTEM = """From the first-evening dialog, take what SHE said. Reply with JSON only:
{"why": "...", "identity": "...", "derail": "...", "actions": ["...", "...", "..."], "tactics": ["...", "..."], "step": "...", "minutes": 0, "freq": "...", "freq_code": "...", "when_code": "...", "when": "..."}
why: why it matters to her, in her words (trim filler, never make it nicer): her answer to why now if she gave one, else what she said will change for her or how she will feel in her dream ("утром бодрая и нравлюсь себе в зеркале"). Empty only if she said nothing like that.
identity: the end of the sentence "in 12 weeks you are the one who …": what kind of person she becomes by doing this every day: a trait or a way of acting (Clear: identity), lower case, no full stop, second person feminine in Russian ("доводит начатое до конца", "делает своё, даже когда не хочется", "держит слово, данное себе"). Never repeat the goal, its result or numbers (not "зарабатывает 100 000 ₽"), and never repeat her why or her feelings (they are shown next to it). Empty if nothing fits.
derail: what she said usually gets in the way, in her words, as a noun phrase after "what usually gets in the way is" ("усталость к вечеру"). Empty if she did not say.
actions: 2-3 short concrete actions she would REPEAT (several times a week), not bans and never one-time tasks (choose, buy, find, sign up, set up a program or an account), built from her goal and her words, each up to 6 words, infinitive in Russian ("заниматься дома", "откладывать с зарплаты"). The first one is the main regular action of the goal card.
program: if Space promised to make a program or plan for her (or she has none for a key action), what to make, with every detail she gave: the action, where, how often, how long, her focus areas, her level ("домашние тренировки 3 раза в неделю по 30 минут без инвентаря, живот и бёдра, новичок"). Else empty.
tactics: every regular action of the goal card with its details, as she agreed, infinitive, up to 10 words each ("заниматься дома 3 раза в неделю по 30 минут", "делать массаж от целлюлита через день", "есть меньше сладкого"). Up to 4, the main one first. Never one-time tasks.
step: the main regular action of the goal card, infinitive, without numbers, up to 7 words ("заниматься в зале по программе"). Empty if the card has no regular action.
minutes: minutes for one time if the card or she named them (an hour = 60), else 0.
freq: how often, in her words from the card or the dialog ("3 раза в неделю"), else empty.
freq_code: "daily" for every day, "weekdays" for weekdays, "3_4" for a few times a week, else empty.
when_code: "morning", "lunch", "after_work", "evening" or "bed" if she named the time of day, else empty; when: her words for it, else empty.
Never invent facts. Use her language."""

_VERSIONS_SYSTEM = """Make two versions of one regular step. Reply with JSON only:
{"step": "...", "step_min": "...", "prep": ["...", "..."]}
step: the action as she agreed, short (up to 7 words), infinitive in Russian, without the duration.
step_min: what she does on a hard day with zero energy: the first 2 minutes of her main action, "open it and start" (the 2-minute rule), up to 10 words. One action, never two joined with «или» / "or". Never the whole action (not "one video", "one workout", "one call", not filming, a full workout or a meeting), nothing that needs preparation or other people, and not something her plan already has on other days. Stay in the topic of her action. For creative or content work the minimum is thinking and noting, never producing: no filming, recording, editing or posting (e.g. "придумать одну идею для ролика", "найти один хук на неделю", "набросать план сценария в заметке"). Examples: "открыть заметку и записать одну идею для ролика", "посмотреть отснятое и выбрать один кусок", "надеть кроссовки и выйти на крыльцо", "сделать 5 приседаний", "записать одну трату", "прочитать одну страницу". Never invent a task she said is already done.
prep: 1-2 things she can get ready tonight so the step is in plain sight tomorrow (up to 5 words each, like "положить коврик у кровати").
Keep her words. Never add bans, numbers she did not give, or advice. Use her language."""


def _json(text: str) -> dict:
    m = re.search(r"\{[\s\S]*\}", str(text or ""))
    if not m:
        return {}
    try:
        out = json.loads(m.group(0))
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def _clean(v: object, limit: int = 300) -> str:
    return " ".join(str(v or "").split()).strip(" .«»\"")[:limit]


async def _ask_model(system: str, prompt: str, model_names: list[str], feature: str, max_tokens: int = 350) -> dict:
    from onboarding_flow import generate_json_reply

    def call() -> dict:
        for mid in model_names or []:
            try:
                text, _ = generate_json_reply(
                    mid, [{"role": "user", "content": prompt}], system=system, max_tokens=max_tokens, feature=feature
                )
                out = _json(text)
                if out:
                    return out
            except Exception as e:
                log.warning("first evening %s model %s: %s", feature, mid, e)
        return {}

    return await asyncio.to_thread(call)


def _dialog_text(st: dict) -> str:
    lines = []
    for key in ("vision_turns", "goal_turns"):
        for turn in st.get(key) or []:
            if isinstance(turn, dict) and turn.get("content"):
                who = "SHE" if turn.get("role") == "user" else "SPACE"
                lines.append(f"{who}: {str(turn['content'])[:600]}")
    return "\n".join(lines[-24:])


_NO_ANSWER_RE = re.compile(r"(не знаю|незнаю|хз|не понимаю|не уверена|сложно сказать|i don'?t know|no idea|idk|не)?")


async def extract(st: dict, model_names: list[str]) -> dict:
    prompt = f"Goal card she confirmed: {st.get('main_goal')}\n\nDialog:\n{_dialog_text(st)}"
    out = await _ask_model(_EXTRACT_SYSTEM, prompt, model_names, "onb_fe_extract")
    actions = [_clean(a, 80) for a in (out.get("actions") or []) if _clean(a, 80)][:3]
    why = _clean(out.get("why"), 400)
    if _NO_ANSWER_RE.fullmatch(why.lower().strip(" .!?…")):  # 29.11.2026: «Не знаю» became her «why»
        why = ""
    res = {
        "why": why,
        "identity": _clean(out.get("identity"), 200),
        "derail": _clean(out.get("derail"), 160),
        "actions": actions,
    }
    # 29.11.2026: the goal talk already settled the action, how often and how long: not asked twice
    program = _clean(out.get("program"), 300)
    if program:
        res["program_need"] = program
    tactics = [_clean(x, 120) for x in (out.get("tactics") or []) if _clean(x, 120)][:4]
    if len(tactics) >= 2:  # one goal, several actions: Space leads the whole plan
        res["tactics"] = tactics
    card_step = _clean(out.get("step"), 120)
    if card_step:
        res["card_step"] = card_step
    try:
        minutes = int(out.get("minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if 1 <= minutes <= 240:
        res["minutes"] = minutes
    freq = _clean(out.get("freq"), 60)
    if freq:
        res["freq"] = freq
        code = str(out.get("freq_code") or "").strip()
        res["freq_code"] = code if code in ("daily", "weekdays", "3_4") else "own"
    when_code = str(out.get("when_code") or "").strip()
    if when_code in {c for c, _, _ in WHEN if c != "own"}:
        res["when_code"] = when_code
        res["when"] = _clean(out.get("when"), 80) or when_code
    return res


_PROGRAM_SYSTEM = """You are Space. Make the program you promised her, ready to use from tomorrow, so she does not have to look for anything. Reply with JSON only: {"program": "..."}
The program is a Telegram message in her language, plain text, no markdown, no headings with #, short lines, a few emoji as markers are fine. Up to 1100 characters.
For workouts: a 2-minute warm-up, then 5-7 concrete exercises that work best for her focus areas, each with reps or seconds and sets (for example "ягодичный мостик - 15 раз × 3"), for her level and place (home without equipment unless she said otherwise), how long it takes, and how to make it a bit harder at weeks 5 and 9. Popular safe exercises only.
For learning or work: what to do each session for weeks 1-4, 5-8, 9-12, with free kinds of resources (no links, no brand names).
For money: a simple scheme step by step.
No diets, calorie counting, weight or body numbers, no medical promises. For workouts end with one short line: if something hurts or there are health issues, check with a doctor first.
Use only what she said; where she said nothing, choose the simplest safe option."""


async def program(data: dict, model_names: list[str], lang: str) -> str:
    """The program Space promised in the goal talk (empty when none is needed)."""
    need = _clean(data.get("program_need"), 300)
    if not need:
        return ""
    prompt = f"Language: {'Russian' if _ru(lang) else 'English'}\nGoal: {data.get('goal')}\nWhat to make: {need}"
    out = await _ask_model(_PROGRAM_SYSTEM, prompt, model_names, "onb_fe_program", max_tokens=1200)
    text = str(out.get("program") or "").strip()
    return text[:1500]


_PROGRAM_EDIT_SYSTEM = """You are Space. She asked to change the program you made for her. Apply her correction exactly and keep everything she did not mention. Reply with JSON only: {"program": "..."}
Same format: a Telegram message in her language, plain text, no markdown, short lines, a few emoji as markers are fine, up to 1100 characters. No diets, calorie counting, weight or body numbers, no medical promises; for workouts keep the last line about checking with a doctor."""


async def program_edit(current: str, edit: str, model_names: list[str], lang: str) -> str:
    """«✏️ Изменить» under the program (30.11.2026): the program with her correction."""
    prompt = (f"Language: {'Russian' if _ru(lang) else 'English'}\nThe program now:\n{current}\n\n"
              f"Her correction: {edit}")
    out = await _ask_model(_PROGRAM_EDIT_SYSTEM, prompt, model_names, "onb_fe_program_edit", max_tokens=1200)
    return str(out.get("program") or "").strip()[:1500]


_AGREE_RE = re.compile(
    r"^\W*(да+|ага|угу|ок|окей|ok|okay|yes|yep|sure|подходит|устраивает|норм|нормально|супер|отлично|класс|"
    r"хорошо|принимаю|согласна|согласен|давай|го|идеально|то что надо|👍|✅|❤️|🔥)\b", re.I)
_CHANGE_RE = re.compile(r"\bно\b|\bбез\b|добав|убер|убра|измен|поменя|замен|вместо|меньше|больше|\bне\b|but|without|"
                        r"add|remove|change|less|more|instead", re.I)


def agrees(text: str) -> bool:
    """«да», «подходит», «ок», «👍» under the program = «Принимаю ✅»; «да, но без прыжков» is a change."""
    t = str(text or "").strip()
    if not t or len(t.split()) > 6:
        return False
    if t.strip(" !.") and all(ch in "👍✅❤️🔥👌🙌💯 !." for ch in t):  # an emoji alone
        return True
    return bool(_AGREE_RE.search(t)) and not _CHANGE_RE.search(t)


def next_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "next_btn"), callback_data="fe:next")]])


def program_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "prog_edit"), callback_data="fe:prog:edit"),
                                  InlineKeyboardButton(t(lang, "prog_ok"), callback_data="fe:prog:ok")]])


_EDIT_SYSTEM = """She asked to change her weekly plan. Apply her correction exactly and keep everything she did not mention.
Reply with JSON only: {"tactics": ["...", "..."], "step": "...", "step_min": "..."}
tactics: the plan items after her correction (same format: infinitive with how often and how long, up to 10 words each); empty list if the plan has one action.
step: the main action, infinitive, without numbers, up to 7 words.
step_min: what she does on a hard day, up to 12 words, one action, never several joined with «или». If she gave her own words for it, use them (if she named several, the easiest one). If she only said the minimum is too hard or wrong without giving her own, make a new one: the first 2 minutes of her main action ("open it and start"), never the whole action, nothing that needs preparation or other people, e.g. "открыть заметку и записать одну идею для ролика", "надеть кроссовки и выйти на крыльцо".
Never keep an old version she asked to replace. Use her language."""

_HARD_RE = re.compile(r"тяж[её]л|hard day|minimum|минимум", re.I)


async def apply_edit(data: dict, model_names: list[str], edit: str) -> dict:
    """«Поправлю» on the plan (29.11.2026: her hard-day wording was ignored and the same text came back)."""
    plan = "\n".join(f"- {x}" for x in data.get("tactics") or []) or f"- {data.get('step')}"
    prompt = (f"Goal: {data.get('goal')}\nPlan:\n{plan}\nHard day: {data.get('step_min')}\n"
              f"Her correction: {edit}")
    out = await _ask_model(_EDIT_SYSTEM, prompt, model_names, "onb_fe_edit")
    res: dict = {}
    tactics = [_clean(x, 120) for x in (out.get("tactics") or []) if _clean(x, 120)][:4]
    if len(tactics) >= 2:
        res["tactics"] = tactics
    if _clean(out.get("step"), 120):
        res["step"] = _clean(out.get("step"), 120)
    new_min = _clean(out.get("step_min"), 160)
    own = _own_min_words(edit)
    if _HARD_RE.search(edit) and own and (not new_min or new_min == _clean(data.get("step_min"), 160)):
        new_min = own  # she gave her own words for the hard day: they win, whatever the model did
    if _HARD_RE.search(edit) and not own and (not new_min or new_min == _clean(data.get("step_min"), 160)
                                             or _COMPLAINT_RE.search(new_min)):
        # 30.11.2026: she only said the minimum is too hard - a new one by the 2-minute rule
        new_min = (await versions({**data, "step_min": ""}, model_names, edit)).get("step_min") or ""
    new_min = one_min(new_min, str(res.get("step") or data.get("step") or ""))
    if new_min:
        res["step_min"] = new_min
        if own:
            res["min_own"] = True
    return res


_COMPLAINT_RE = re.compile(r"сложн|тяжел|тяжёл|слишком|много|не то|не подходит|too hard|too much", re.I)


def _own_min_words(edit: str) -> str:
    """Her own wording of the hard day («в тяжёлый день: X»), not a complaint about the old one."""
    words = edit.split(":", 1)[1] if ":" in edit else re.sub(r"^\s*в\s+тяж\w*\s+\w+\s*", "", edit, flags=re.I)
    words = _clean(words, 160)
    if not words or words == _clean(edit, 160) and not re.match(r"\s*в\s+тяж", edit, re.I):
        return ""
    return "" if _COMPLAINT_RE.search(words) else words


def one_min(step_min: str, step: str) -> str:
    """One action (the first of «A или B»), never the whole step itself."""
    m = _clean(re.split(r"\s+(?:или|or)\s+", str(step_min or ""), maxsplit=1)[0], 160)
    if not m or (step and m.lower() == _clean(step, 160).lower()):
        return min_fallback(step)
    return m


def min_fallback(step: str) -> str:
    """The model gave nothing: not the whole step, only its start."""
    step = _clean(step, 100)
    if not step:
        return ""
    if re.search(r"[а-яё]", step, re.I):
        return f"просто начать и 2 минуты: {step[0].lower() + step[1:]}"
    return f"just start, 2 minutes: {step[0].lower() + step[1:]}"


async def versions(data: dict, model_names: list[str], edit: str = "") -> dict:
    plan = "; ".join(data.get("tactics") or [])
    prompt = (
        f"Goal: {data.get('goal')}\nAction she chose: {data.get('action')}\n"
        + (f"Her plan: {plan}\n" if plan else "")
        + f"When: {data.get('when')}\nHow often: {data.get('freq')}"
        + (f"\nHer correction: {edit}" if edit else "")
        + (f"\n\nThe talk:\n{data.get('talk')}" if data.get("talk") else "")
    )
    out = await _ask_model(_VERSIONS_SYSTEM, prompt, model_names, "onb_fe_versions")
    step = _clean(out.get("step"), 120) or _clean(data.get("action"), 120)
    step_min = one_min(_clean(out.get("step_min"), 120), step)  # 30.11.2026: never the whole step
    prep = [_clean(p, 60) for p in (out.get("prep") or []) if _clean(p, 60)][:2]
    return {"step": step, "step_min": step_min, "prep": prep}


# ---------------------------------------------------------------- the steps

def is_plan(data: dict) -> bool:
    """Several actions under one goal (Anya, 29.11.2026)."""
    return len(data.get("tactics") or []) >= 2


def plan_lines(data: dict) -> str:
    return "\n".join(f"• {x}" for x in data.get("tactics") or [])


async def _send(st: dict, bot, cid: int, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    st["fe_last"] = str(text)  # /start in the middle repeats it
    await bot.send_message(chat_id=cid, text=text, reply_markup=kb)


def _data(st: dict) -> dict:
    d = st.get("fe_data")
    if not isinstance(d, dict):
        d = {}
        st["fe_data"] = d
    return d


async def start(bot, cid: int, st: dict, model_names: list[str], lang: str) -> None:
    """Right after the 12-week goal card was confirmed."""
    from onboarding_flow import OB_FE

    st["step"] = OB_FE
    data = _data(st)
    data["goal"] = str(st.get("main_goal") or "").strip()
    st["_models"] = list(model_names or [])
    data["talk"] = _dialog_text(st)[-3000:]
    data.update(await extract(st, model_names))
    if is_plan(data) and not data.get("card_step"):
        data["card_step"] = data["tactics"][0]
    data["action"] = data.get("card_step") or (data.get("actions") or [""])[0] or data["goal"]
    data.update(await versions(data, model_names))
    data.setdefault("minutes", 15)
    await _show_summary(bot, cid, st, lang)


def summary_body(data: dict, lang: str) -> str:
    """Goal, plan for the week, the hard day, why: one message (30.11.2026)."""
    goal = re.sub(r"\s*(Подходит такая цель\?|Does this goal [^?]*\?)\s*$", "", str(data.get("goal") or "").strip())
    if is_plan(data):
        plan = plan_lines(data)
    else:
        unit = "минут" if _ru(lang) else "minutes"
        plan = f"• {data.get('step')}, {data.get('minutes') or 15} {unit}" + (
            f", {str(data.get('freq')).lower()}" if data.get("freq") else "")
    # 30.11.2026: the goal was just confirmed on the card: not repeated here
    parts = [str(t(lang, "sum_plan", plan=plan))]
    if data.get("step_min"):
        parts.append(str(t(lang, "sum_min", step_min=data["step_min"])))
    if data.get("why"):
        parts.append(str(t(lang, "sum_why", why=data["why"])))
    return "\n\n".join(parts)


async def _show_summary(bot, cid, st, lang):
    st["fe_step"] = "summary"
    await _send(st, bot, cid, summary_body(_data(st), lang) + "\n\n" + str(t(lang, "sum_q")),
                _kb([[(t(lang, "yes"), "sum:y"), (t(lang, "fix"), "sum:n")]]))


async def _ask_why_confirm(bot, cid, st, lang):
    data = _data(st)
    st["fe_step"] = "why_confirm"
    if data.get("identity") and not _same_as_goal(data["identity"], f"{data.get('goal')} {data.get('why')}"):
        data["idn_shown"] = True  # 29.11.2026: why and who she'll be in one message, not two questions
        await _send(st, bot, cid, t(lang, "why_identity", why=data["why"], identity=data["identity"]),
                    _kb([[(t(lang, "yes"), "why:y")], [(t(lang, "fix_why"), "why:n")],
                         [(t(lang, "fix_identity"), "idn:n")]]))
        return
    data["identity"] = ""
    await _send(st, bot, cid, t(lang, "why_confirm", why=data["why"]),
                _yes_fix(lang, "why", fix="write_other"))


def _same_as_goal(identity: str, goal: object) -> bool:
    """«та, кто зарабатывает 100 000 ₽» just repeats the goal: not shown (29.11.2026)."""
    words = [w for w in re.findall(r"\w{4,}", str(identity or "").lower())]
    if not words:
        return True
    low = str(goal or "").lower()
    same = sum(1 for w in words if w[:5] in low)
    return same / len(words) >= 0.5 or bool(re.search(r"\d", str(identity or "")))


async def _ask_identity(bot, cid, st, lang):
    data = _data(st)
    if not data.get("identity") or data.get("idn_shown") or _same_as_goal(data["identity"], f"{data.get('goal')} {data.get('why')}"):
        await _ask_action(bot, cid, st, lang)
        return
    st["fe_step"] = "identity"
    await _send(st, bot, cid, t(lang, "identity", identity=data["identity"]), _yes_fix(lang, "idn"))


async def _ask_action(bot, cid, st, lang):
    data = _data(st)
    if is_plan(data) and not data.get("card_step"):
        data["card_step"] = data["tactics"][0]
    if data.get("card_step"):  # the goal card already has her regular action
        data["action"] = data["card_step"]
        await _ask_when(bot, cid, st, lang)
        return
    st["fe_step"] = "action"
    actions = _data(st).get("actions") or []
    rows = [[(a, f"act:{i}")] for i, a in enumerate(actions)]
    rows.append([(t(lang, "prep_own"), "act:own")])
    await _send(st, bot, cid, t(lang, "action"), _kb(rows))


async def _ask_when(bot, cid, st, lang):
    if _data(st).get("when_code"):
        await _ask_freq(bot, cid, st, lang)
        return
    st["fe_step"] = "when"
    data = _data(st)
    text = t(lang, "when_plan") if is_plan(data) else t(lang, "when", minutes=int(data.get("minutes") or 15))
    await _send(st, bot, cid, text, _options_kb(WHEN, "when", lang))


async def _ask_freq(bot, cid, st, lang):
    data = _data(st)
    if (data.get("freq") or is_plan(data)) and data.get("card_step"):
        await _make_versions(bot, cid, st, lang, st.get("_models") or [])
        return
    st["fe_step"] = "freq"
    await _send(st, bot, cid, t(lang, "freq"), _options_kb(FREQ, "frq", lang))


async def _make_versions(bot, cid, st, lang, model_names, edit=""):
    data = _data(st)
    if edit and data.get("step_min"):
        data.update(await apply_edit(data, model_names, edit))
    else:
        data.update(await versions(data, model_names, edit))
    data.setdefault("minutes", 15)
    await _show_versions(bot, cid, st, lang)


async def _show_versions(bot, cid, st, lang):
    data = _data(st)
    st["fe_step"] = "versions"
    await _send(st, bot, cid, versions_text(data, lang), _yes_fix(lang, "ver"))


def versions_text(data: dict, lang: str) -> str:
    own = "_own" if data.get("min_own") else ""  # her own hard-day plan: not «2 minutes»
    if is_plan(data):
        return str(t(lang, "versions_plan" + own, plan=plan_lines(data), step_min=data["step_min"]))
    return str(t(lang, "versions" + own, step=data["step"], minutes=data["minutes"], step_min=data["step_min"]))


async def _ask_scale(bot, cid, st, lang):
    st["fe_step"] = "scale"
    await _send(st, bot, cid, t(lang, "scale_plan" if is_plan(_data(st)) else "scale"), _kb([[(t(lang, "yes"), "scl:y"), (t(lang, "less"), "scl:n")]]))


def smaller(data: dict) -> bool:
    """«Давай меньше»: first fewer minutes (15 -> 10 -> 5), then fewer days. False when nothing is left.
    A plan of several actions loses its last action first."""
    if is_plan(data) and len(data["tactics"]) > 2:
        data["tactics"] = data["tactics"][:-1]
        return True
    if is_plan(data):
        data["step"] = data.get("card_step") or data.get("step") or data["tactics"][0]
        data.pop("tactics")
        return True
    minutes = int(data.get("minutes") or 15)
    if minutes > 5:
        data["minutes"] = 10 if minutes > 10 else 5
        return True
    if data.get("freq_code") in ("daily", "weekdays"):
        data["freq_code"] = "3_4"
        data["freq"] = _label(FREQ, "3_4", data.get("lang") or "ru")
        return True
    return False


async def _show_smaller(bot, cid, st, lang):
    data = _data(st)
    st["fe_step"] = "scale"
    await _send(
        st, bot, cid,
        versions_text(data, lang),
        _kb([[(t(lang, "yes"), "scl:y"), (t(lang, "even_less"), "scl:n")]]),
    )


async def _ask_derail(bot, cid, st, lang):
    data = _data(st)
    if data.get("derail"):  # she already said it: no question, a line in the next message
        await _ask_min_today(bot, cid, st, lang, lead=str(t(lang, "derail_known", derail=data["derail"])))
        return
    st["fe_step"] = "derail_ask"
    await _send(st, bot, cid, t(lang, "derail_hard"), _options_kb(DERAIL, "drs", lang))


async def _ask_prep(bot, cid, st, lang):
    data = _data(st)
    st["fe_step"] = "prep"
    rows = [[(p, f"prp:{i}")] for i, p in enumerate(data.get("prep") or [])]
    rows.append([(t(lang, "prep_own"), "prp:own")])
    rows.append([(t(lang, "prep_none"), "prp:none")])
    await _send(st, bot, cid, t(lang, "prep"), _kb(rows))


async def _ask_min_today(bot, cid, st, lang, lead: str = ""):
    st["fe_step"] = "min_today"
    data = _data(st)
    text = str(t(lang, "min_today_own" if data.get("min_own") else "min_today", step_min=data["step_min"]))
    if lead:
        text = f"{lead}\n\n{text}"
    await _send(st, bot, cid, text,
                _kb([[(t(lang, "now"), "min:now"), (t(lang, "tomorrow"), "min:later")]]))


def when_phrase(data: dict, lang: str) -> str:
    """«утром до всех дел» for «Завтра … я напомню»; her own words as they are."""
    code = data.get("when_code")
    if code and code != "own":
        return _label(WHEN, code, lang)[:1].lower() + _label(WHEN, code, lang)[1:]
    return data.get("when") or t(lang, "when_default")


async def _to_times(bot, cid, st, lang):
    import onboarding_flow as ob

    st["fe_step"] = ""
    st["weekly_goal"] = weekly_goal(_data(st))
    st["step"] = ob.OB_MORNING_TIME
    # Anya, 29.11.2026: no time question tonight; the usual times until she pays and picks her own
    st.setdefault("morning_time", "09:00")
    st.setdefault("evening_time", "21:00")
    st["fe_finish"] = True


async def on_button(bot, cid: int, st: dict, code: str, model_names: list[str], lang: str) -> None:
    """fe:<step>:<choice> during the first evening."""
    data = _data(st)
    data["lang"] = lang
    kind, _, val = code.partition(":")
    step = st.get("fe_step") or ""
    if kind == "sum" and step == "summary":
        if val == "y":
            await _ask_min_today(bot, cid, st, lang)
        else:
            st["fe_step"] = "summary_fix"
            await _send(st, bot, cid, t(lang, "sum_fix_ask"))
        return
    if kind == "why" and step == "why_confirm":
        if val == "y":
            await _ask_identity(bot, cid, st, lang)
        else:
            st["fe_step"] = "why_write"
            await _send(st, bot, cid, t(lang, "why_write"))
    elif kind == "idn" and step == "why_confirm" and val == "n":  # «Поправлю, кем стану» in the joint message
        st["fe_step"] = "identity_fix"
        await _send(st, bot, cid, t(lang, "fix_ask"))
    elif kind == "idn" and step == "identity":
        if val == "y":
            await _ask_action(bot, cid, st, lang)
        else:
            st["fe_step"] = "identity_fix"
            await _send(st, bot, cid, t(lang, "fix_ask"))
    elif kind == "act" and step == "action":
        if val == "own":
            st["fe_step"] = "action_own"
            await _send(st, bot, cid, t(lang, "action_own"))
            return
        actions = data.get("actions") or []
        if val.isdigit() and int(val) < len(actions):
            data["action"] = actions[int(val)]
            await _ask_when(bot, cid, st, lang)
    elif kind == "when" and step == "when":
        if val == "own":
            st["fe_step"] = "when_own"
            await _send(st, bot, cid, t(lang, "when_own"))
            return
        data["when_code"], data["when"] = val, _label(WHEN, val, lang)
        await _ask_freq(bot, cid, st, lang)
    elif kind == "frq" and step == "freq":
        data["freq_code"], data["freq"] = val, _label(FREQ, val, lang)
        await _make_versions(bot, cid, st, lang, model_names)
    elif kind == "ver" and step == "versions":
        if val == "y":
            await _ask_derail(bot, cid, st, lang)
        else:
            st["fe_step"] = "versions_fix"
            await _send(st, bot, cid, t(lang, "fix_ask"))
    elif kind == "scl" and step == "scale":
        if val == "y" or not smaller(data):
            await _ask_derail(bot, cid, st, lang)
        else:
            await _show_smaller(bot, cid, st, lang)
    elif kind == "drl" and step == "derail_confirm":
        if val == "y":
            await _ask_min_today(bot, cid, st, lang)
        else:
            st["fe_step"] = "derail_own"
            await _send(st, bot, cid, t(lang, "derail_own"))
    elif kind == "drs" and step == "derail_ask":
        if val == "own":
            st["fe_step"] = "derail_own"
            await _send(st, bot, cid, t(lang, "derail_own"))
            return
        data["derail"] = _label(DERAIL, val, lang)
        lead = str(t(lang, "derail_ok"))
        if val == "too_much" and smaller(data):  # «Беру слишком много сразу»: make it smaller right away
            lead = f"{t(lang, 'smaller_done')}\n{versions_text(data, lang)}"
        await _ask_min_today(bot, cid, st, lang, lead=lead)
    elif kind == "prp" and step == "prep":
        if val == "own":
            st["fe_step"] = "prep_own"
            await _send(st, bot, cid, t(lang, "prep_own_ask"))
            return
        prep = data.get("prep") or []
        data["prep_pick"] = prep[int(val)] if val.isdigit() and int(val) < len(prep) else ""
        await _ask_min_today(bot, cid, st, lang)
    elif kind == "min" and step == "min_today":
        if val == "now":
            st["fe_step"] = "min_wait"
            await _send(st, bot, cid, t(lang, "min_now_wait"), _kb([[(t(lang, "did"), "min:did")]]))
        else:
            await _send(st, bot, cid, t(lang, "min_tomorrow", when=when_phrase(data, lang)))
            await _to_times(bot, cid, st, lang)
    elif kind == "min" and val == "did" and step == "min_wait":
        data["min_done"] = date.today().isoformat()
        await _send(st, bot, cid, t(lang, "min_done"))
        await _to_times(bot, cid, st, lang)


_DONE_RE = re.compile(r"\b(сделал|готово|done|did it|получилось)", re.I)


async def on_text(bot, cid: int, st: dict, raw: str, model_names: list[str], lang: str) -> bool:
    """A typed answer during the first evening. True when it was taken."""
    data = _data(st)
    data["lang"] = lang
    text = _clean(raw, 400)
    step = st.get("fe_step") or ""
    if not text:
        return False
    if step in ("summary", "summary_fix"):
        if re.search(r"\bзачем\b|\bwhy\b", text, re.I) and ":" in text:
            data["why"] = _clean(text.split(":", 1)[1], 400)
        else:
            data.update(await apply_edit(data, model_names, text))
        await _show_summary(bot, cid, st, lang)
        return True
    if step == "min_today" and not re.search(r"\b(завтра|не сейчас|потом|нет|no|later|tomorrow)\b", text, re.I):
        if _DONE_RE.search(text) or re.search(r"\b(да|сейчас|сделаю|yes|now|ok|ок)\b", text, re.I):
            st["fe_step"] = "min_wait"
            await _send(st, bot, cid, t(lang, "min_now_wait"), _kb([[(t(lang, "did"), "min:did")]]))
            return True
        # 30.11.2026: «Мне не надо его поправлять, бот готов» is a correction, not «tomorrow»
        data.update(await apply_edit(data, model_names, f"{t(lang, 'hard_day_word')}: {text}"))
        await _ask_min_today(bot, cid, st, lang)
        return True
    if step in ("why_ask", "why_write", "why_confirm"):
        if _NO_ANSWER_RE.fullmatch(text.lower().strip(" .!?…")):  # «не знаю» is not her «why»
            data["why"] = ""
            await _ask_identity(bot, cid, st, lang)
            return True
        data["why"] = text
        if step == "why_ask":
            await _ask_why_confirm(bot, cid, st, lang)
        else:  # her own wording instead of the button: that is her «why»
            await _ask_identity(bot, cid, st, lang)
    elif step in ("identity", "identity_fix"):
        data["identity"] = text
        await _ask_action(bot, cid, st, lang)
    elif step in ("action", "action_own"):
        data["action"] = text
        await _ask_when(bot, cid, st, lang)
    elif step in ("when", "when_own"):
        data["when_code"], data["when"] = "own", text
        await _ask_freq(bot, cid, st, lang)
    elif step == "freq":
        data["freq_code"], data["freq"] = "own", text
        await _make_versions(bot, cid, st, lang, model_names)
    elif step in ("versions", "versions_fix"):
        await _make_versions(bot, cid, st, lang, model_names, edit=text)
    elif step == "scale":
        await _ask_derail(bot, cid, st, lang)
    elif step in ("derail_ask", "derail_own", "derail_confirm"):
        data["derail"] = text
        await _ask_min_today(bot, cid, st, lang, lead=str(t(lang, "derail_ok")))
    elif step in ("prep", "prep_own"):
        data["prep_pick"] = text
        await _ask_min_today(bot, cid, st, lang)
    elif step == "min_today":
        await _send(st, bot, cid, t(lang, "min_tomorrow", when=when_phrase(data, lang)))
        await _to_times(bot, cid, st, lang)
    elif step == "min_wait":
        if _DONE_RE.search(text):
            data["min_done"] = date.today().isoformat()
            await _send(st, bot, cid, t(lang, "min_done"))
        await _to_times(bot, cid, st, lang)
    else:
        return False
    return True


# ---------------------------------------------------------------- the end of the evening

def weekly_goal(data: dict) -> str:
    if is_plan(data):
        return _clean("; ".join(data["tactics"]), 400)
    step = _clean(data.get("step"), 200)
    if not step:
        return ""
    word = "мин" if _ru(data.get("lang") or "ru") else "min"
    return f"{step}, {data.get('minutes') or 15} {word}, {str(data.get('freq') or '').lower()}".strip(", ")


def planner_fields(data: dict, lang: str) -> dict:
    """For cycle_flags["planner"] (planner.FIELDS)."""
    out = {
        "why": data.get("why"),
        "identity": data.get("identity"),
        "step": "; ".join(data["tactics"]) if is_plan(data) else
        f"{data.get('step')}, {data.get('minutes') or 15} " + ("минут" if _ru(lang) else "minutes")
        if data.get("step") else "",
        "step_min": data.get("step_min"),
        "when": data.get("when"),
        "weekdays": data.get("freq"),
        "derail": (
            f"{data['derail']} - {'делаю минимум' if _ru(lang) else 'I do the minimum'}: {data.get('step_min')}"
            if data.get("derail") and data.get("step_min") else data.get("derail")
        ),
    }
    return {k: _clean(v, 400) for k, v in out.items() if _clean(v, 400)}


def step_hm(data: dict, morning: str, evening: str) -> str:
    code = data.get("when_code") or ""
    if code in WHEN_HM:
        return WHEN_HM[code]
    if code in ("evening", "bed"):
        return evening
    if code == "own":
        m = re.search(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", str(data.get("when") or ""))
        if m:
            return f"{int(m.group(1)):02d}:{m.group(2)}"
        low = str(data.get("when") or "").lower()
        if any(w in low for w in ("вечер", "evening", "сном", "bed", "ночь", "night")):
            return evening
        if any(w in low for w in ("обед", "lunch", "днём", "днем", "afternoon")):
            return "13:00"
    return morning


def plan_text(data: dict, lang: str) -> str:
    lines = []
    if data.get("goal"):
        lines.append(t(lang, "plan_goal", goal=_clean(data["goal"], 300)))
    if is_plan(data):
        lines.append(t(lang, "plan_plan", plan="; ".join(data["tactics"])))
    elif data.get("step"):
        lines.append(t(lang, "plan_step", step=data["step"], minutes=data.get("minutes") or 15,
                       freq=str(data.get("freq") or "").lower()))
    if data.get("step_min"):
        lines.append(t(lang, "plan_min", step_min=data["step_min"]))
    if data.get("when"):
        lines.append(t(lang, "plan_when", when=when_phrase(data, lang)))
    return "\n".join(lines)


def gift_text(data: dict, lang: str) -> str:
    """The summary was just shown: the gift message does not repeat it (30.11.2026)."""
    return str(t(lang, "gift"))


def next_text(lang: str, mt: str, et: str, start: date) -> str:
    return str(t(lang, "next", mt=mt, et=et, weekday=t(lang, "weekdays")[start.weekday()]))


def fly_keyboard(lang: str) -> InlineKeyboardMarkup:
    return _kb([[(t(lang, "fly"), "fly")]])


def offer_text(min_done: bool, lang: str, goal: str = "", why: str = "", cheaper: bool = False) -> str:
    """StoryBrand: her own goal and why back to her, the problem, Space as the guide, the plan, the call."""
    first = t(lang, "offer_first_done" if min_done else "offer_first_tomorrow")
    goal = re.sub(r"\s*(Подходит такая цель\?|Does this goal [^?]*\?)\s*$", "", _clean(goal, 400))
    why = _clean(why, 200)
    mine = ""  # 30.11.2026: the goal was in too many messages; the offer does not repeat it
    extra = t(lang, "offer_cheaper") if cheaper and _ru(lang) else ""
    text = str(t(lang, "offer", first=first, mine=mine, cheaper=extra))
    return text


def offer_keyboard(lang: str, prices: dict, plans: list[str], *, bonus: bool, think: bool = True,
                   not_now: bool = False) -> InlineKeyboardMarkup:
    """The tariffs go straight to the usual lava checkout (lava:buy:<plan>)."""
    rows = []
    if "3m" in plans:
        label = t(lang, "buy_3m", price=prices.get("3m", "")) if bonus else _label_plain(lang, "3m", prices)
        rows.append([InlineKeyboardButton(label, callback_data="lava:buy:3m")])
    if "1m" in plans:
        rows.append([InlineKeyboardButton(t(lang, "buy_1m", price=prices.get("1m", "")), callback_data="lava:buy:1m")])
    if think:
        rows.append([InlineKeyboardButton(t(lang, "think"), callback_data="fe:think")])
    if not_now:
        rows.append([InlineKeyboardButton(t(lang, "not_now"), callback_data="fe:notnow")])
    return InlineKeyboardMarkup(rows)


STOP_CODES = ("price", "doubt", "later")
FLAG_STOP_WHY = "fe_stop_why"  # why she did not pay after «Подумаю» (for the funnel)


def stop_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, f"stop_{c}"), callback_data=f"fe:stop:{c}")]
                                 for c in STOP_CODES])


def _label_plain(lang: str, plan: str, prices: dict) -> str:
    return ("3 месяца · {p}" if _ru(lang) else "3 months · {p}").format(p=prices.get(plan, ""))


def bonus_applies(flags: dict, plan: str, paid_on: date) -> bool:
    """+2 weeks: 3 months paid on the first evening (or the next day, when checkout ran past midnight)."""
    if plan != "3m" or not isinstance(flags, dict) or flags.get(FLAG_BONUS_USED):
        return False
    try:
        shown = date.fromisoformat(str(flags.get(FLAG_BONUS) or "")[:10])
    except ValueError:
        return False
    return 0 <= (paid_on - shown).days <= 1


def week_touch_kind(day_index: int, trial: bool = False) -> str:
    """Week 1 without access, one message a day (day_index 0 = the first evening):
    'step', 'day3' (with the offer), 'day6' (the review together?) or ''.
    trial: she had the 2 days (7.12.2026), the touches start on day 3, the first day without access."""
    if trial:
        if day_index == 3:
            return "day3"
        if day_index == 6:
            return "day6"
        return "step" if 4 <= day_index <= 5 else ""
    if day_index == 2:
        return "day3"
    if day_index == 5:
        return "day6"
    if 1 <= day_index <= 6:
        return "step"
    return ""


def week_touch(kind: str, fields: dict, lang: str) -> str:
    step = _clean(fields.get("step"), 200)
    step_min = _clean(fields.get("step_min"), 200)
    if kind == "day6":
        return str(t(lang, "week_day6"))
    body = str(t(lang, "week_step", step=step, step_min=step_min)) if step else ""
    if kind == "day3":
        return f"{body}\n\n{t(lang, 'week_day3')}".strip()
    return body


FLAG_TIMES = "fe_times"  # she picked her morning / evening times after paying

# Anya, 7.12.2026: 2 days with Space before paying. fe_trial = the day of the first evening when the
# 2 days began (only people who got them; nobody earlier). Days 0, 1, 2 have access; on the evening
# of day 2 the offer with her results. FE_TRIAL=0 brings back «no free days» for new evenings.
TRIAL_ON = os.getenv("FE_TRIAL", "1").strip() != "0"
FLAG_TRIAL = "fe_trial"
FLAG_TRIAL_OFFER = "fe_trial_offer"
TRIAL_DAYS = 3  # the first evening + 2 days


def trial_day(flags: object, today: date) -> int | None:
    """Days since the 2 days began (0 = the first evening); None if she never had them."""
    if not isinstance(flags, dict):
        return None
    try:
        start = date.fromisoformat(str(flags.get(FLAG_TRIAL) or "")[:10])
    except ValueError:
        return None
    return (today - start).days


def in_trial(flags: object, today: date) -> bool:
    d = trial_day(flags, today)
    return d is not None and 0 <= d < TRIAL_DAYS


def trial_offer_text(lang: str, name: str, done: int, total: int, cheaper: bool = False) -> str:
    result = t(lang, "trial_result", done=done, total=total) if total and done else t(lang, "trial_result_none")
    extra = t(lang, "offer_cheaper") if cheaper and _ru(lang) else ""
    text = str(t(lang, "trial_offer", name=name or "", result=result, cheaper=extra))
    if text.startswith(", "):  # no name
        text = text[2:3].upper() + text[3:]
    return text.strip()


def times_keyboard(lang: str) -> InlineKeyboardMarkup:
    from onboarding_flow import TIME_PRESETS, time_preset_label
    rows = [[InlineKeyboardButton(time_preset_label(c, lang), callback_data=f"fe:tm:{c}")] for c, _, _ in TIME_PRESETS]
    rows.append([InlineKeyboardButton(time_preset_label("other", lang), callback_data="fe:tm:other")])
    return InlineKeyboardMarkup(rows)


def mark_keyboard(lang: str) -> list[list[InlineKeyboardButton]]:
    return [[InlineKeyboardButton(t(lang, "did"), callback_data="fe:wk:done"),
             InlineKeyboardButton(t(lang, "did_min"), callback_data="fe:wk:min")]]
