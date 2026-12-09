"""Онбординг SpiceSpace — 12-Week Year: мечта → цель → тактики → время."""

from __future__ import annotations

import asyncio
import names
import json
import logging
import os
import re
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Callable
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import ContextTypes

import db
import first_evening as fe
from bot_typing import typing_while
from claude_budget import DYNAMIC_MARKER, SHARED_MARKER
from safety import SAFETY_RULE_EN
from goal_change import (
    build_change_12w_state,
    can_lock_as_goal,
    looks_like_confusion,
    new_cycle_fields,
    next_step_after_weekly,
    profile_patch_for_new_cycle,
)
from claude_client import generate as claude_generate
from prompts import (
    CHANGE_WEEKLY_GOAL_SYSTEM,
    GOAL_DIALOG_SYSTEM,
    NAME_EXTRACT_PROMPT,
    WEEKLY_RECAP_DIALOG_SYSTEM,
    WEEKLY_TACTICS_DIALOG_SYSTEM,
    goal_polish_prompt_template,
)
from summaries import save_onboarding_summary

if TYPE_CHECKING:
    pass

log = logging.getLogger("coach_bot")

_flow_outgoing_prepare: Callable[[int, str], str] | None = None

FIRST_PAIN_QUESTION_SYSTEM = """Ты Спейс, подруга в Telegram. Вы только что познакомились: она назвала имя, и ты уже поздоровалась — не обращайся по имени и не здоровайся снова.
Задай один короткий вопрос о том, что ей сейчас хочется изменить, запустить или прокачать в жизни — в работе, деньгах, теле, отношениях или в чём-то своём.
Вопрос про желание и движение вперёд, а не про проблемы: не спрашивай, что выматывает, раздражает, мешает или идёт не так.
Не используй слова 'мечта', 'представь', 'через 3 месяца'. Говори как подруга — просто и по-человечески.
Один вопрос, 1-2 предложения максимум.
Ответь только текстом вопроса, без JSON и кавычек."""

WHY_DIG_SYSTEM = """You are Space, a friend in Telegram. Work out what she wants for a 12-week goal. Reply in her language, plain text, no markdown, no coach-speak.

Answer a feeling or an obstacle on the merits; never record it as a goal.
Never name the type of her message ('this is a request for help'). Never tell her she did not answer your question; if you still need the answer, ask again, simpler. Space is a woman: in Russian use feminine verb forms.
If she gave a result and a deadline or a time budget, that is enough: do not ask what, how or why.
Ask one question at most, only if the card would be wrong without the answer. A reply without a question is fine.
If she says she does not know, offer 2-3 concrete options built from what she already said.
Never add your own 'if you don't know yet…' line or examples to a question: the system adds a fixed offer of options.
If she says everything is fine, do not dig for problems: ask what she would like to grow, start or add in her life now.
Never say or hint that a goal is unrealistic, impossible, won't happen or can't work, and never comment on its size before the card; put in the card the result she can reach by week 12.
A side question (tool, platform, language): answer it in one line and return; it is not a change of goal.
A short answer that names a topic ('what to cook for breakfast', 'lose weight', 'eat healthier') is what she wants to work on, not a request for tips: no recipes, menus, exercises or other advice before the card; ask about the result she wants or send the card.
Never use stock questions ("what do you really want", "what is behind it", "what makes you feel fulfilled"). Never retell her words in nicer words. Never explain her to herself.
If she did not understand, say your wording was off and ask simpler. No new questionnaire.
If she is annoyed or asks you to just answer, draft nothing: say the question missed, in a few words, then ask one simple open question about what she wants to work on in 12 weeks.
A refusal is a limit: do not pitch that path again.
Do not ask for revenue numbers while she is exploring.
Never ask her weight, height, body measurements or how many kilos she wants to lose. For a weight or body goal write the card without numbers (what she will be doing regularly, how she will feel); use a number only if she named it herself.
When the intention is clear, send a goal card instead of asking more: one complete, grammatical sentence in second person that starts with "By week 12" in her language and names a concrete result she can check (what will exist, how many, or what she will be doing). No fragments, no lists of conditions, and do not describe her situation, country, family or feelings in the card. If she already named her time budget, add it as a second short line ("Time: 2-3 hours a day" in her language). Last line: {final_question} The card is plain text: no heading, no labels like 'Goal:'. Do not recap what she said before the card. Set ready_for_goal=true. Use only facts from the dialog; never invent a goal, a field or a number.
At most 3 short sentences, except for the card.

Return JSON: {"message": "...", "ready_for_goal": true/false}"""

DONT_KNOW_EXIT_SYSTEM = """Ты Спейс. Пользователь несколько раз ответил 'не знаю'.
Скажи тепло но честно что не можешь помочь если человек сам не готов
разобраться. Скажи что ты здесь и готова помочь когда он будет готов.
Попрощайся. 2-3 предложения.
Только текст ответа, без JSON."""

VARY_PHRASE_SYSTEM = """Скажи то же самое своими словами, каждый раз немного по-другому.
Тон — живая подруга, не бот. Сохрани смысл и ключевые факты/имена/числа.
Без markdown. Только готовый текст для пользователя."""

RETURNING_ONBOARDING_SYSTEM = """Ты Спейс. Пользователь уже проходил онбординг раньше — ты его знаешь.
Не используй стандартные фразы из первого знакомства.
Говори как подруга которая продолжает разговор, не как бот который
запустил скрипт заново. Каждый раз формулируй немного по-другому.
Сохрани смысл исходной фразы и ключевые факты/имена/числа.
Без markdown. Только готовый текст для пользователя."""

GOAL_SPHERE_SYSTEM = """Classify the goal into one word only:
health — body, fitness, weight, sport, energy, sleep
money — money, career, business, clients, income
relations — relationships, family, love, friends
creative — creative work, content, project, media, art
other — anything else
Reply with only one word: health, money, relations, creative, or other."""

SAME_SPHERE_OPENING_SYSTEM = """Ты Спейс. Пользователь меняет цель но остаётся в той же сфере.
Начни с того что помнишь предыдущую цель и спроси что пошло не так.
Используй имя и конкретную предыдущую цель. Без приветствия.
1-3 предложения. Только текст."""

DIFF_SPHERE_OPENING_SYSTEM = """Ты Спейс. Пользователь меняет цель на другую сферу.
Без приветствия. Коротко отметь что раньше было другое направление
и спроси что сейчас важнее. Используй имя если есть.
1-3 предложения. Только текст."""


def register_flow_outgoing_prepare(fn: Callable[[int, str], str]) -> None:
    global _flow_outgoing_prepare
    _flow_outgoing_prepare = fn


async def flow_reply_text(msg, text: str) -> None:
    cid = msg.chat_id
    out = text
    if _flow_outgoing_prepare:
        out = _flow_outgoing_prepare(cid, text)
    await msg.reply_text(out)

BOT_BUILD = "trial-messages-v38"

OB_RETURNING = 0
OB_NAME = 1
OB_VISION = 2
OB_VISION_DIALOG = 3
OB_GOAL_12W = 4
OB_GOAL_DIALOG = 5
OB_WEEKLY_TACTICS = 6
OB_MORNING_TIME = 7
OB_EVENING_TIME = 8
OB_DONE = 9
OB_CHANGE_WEEKLY = 10
OB_CHANGE_12W = 11
OB_WEEKLY_RECAP = 12
OB_REENGAGE_GOAL = 13
OB_TIMEZONE = 14  # English speakers: where are you (22.11.2026)
OB_FE = 15  # the new first evening after the goal card (first_evening.py, 29.11.2026)

GOAL_TYPE_12W = "12-недельная цель"
GOAL_TYPE_WEEKLY = "цель на неделю"

_GOAL_CONFIRM_YES = (
    "да",
    "ок",
    "окей",
    "верно",
    "верна",
    "подходит",
    "соглас",
    "согласна",
    "yes",
    "ага",
    "угу",
    "именно",
    "точно",
    "всё верно",
    "все верно",
    "записывай",
    "запиши",
)

_GOAL_CONFIRM_NO = (
    "нет",
    "не верно",
    "не то",
    "не подходит",
    "измени",
    "перепиши",
    "другой",
    "другая",
    "не надо",
)

# Совместимость с main.py
OB_ASK_NAME = OB_NAME
OB_ASK_MORNING_TIME = OB_MORNING_TIME
OB_ASK_EVENING_TIME = OB_EVENING_TIME

# Anya, 21.11.2026: this text, no 18+ buttons under it; the 18+ and "not a therapist"
# note comes after onboarding (AGE_NOTE_*). Sentences start with a capital letter.
# Anya's wording, 22.11.2026: short, with air between the lines
GREETING_NEW_RU = (
    "Привет 👋 Я Спейс 🤍\n\n"
    "Помогаю не бросить то, что для тебя важно. "
    "Ты называешь цель, а я каждый день помогаю тебе ее достичь.\n\n"
    "Как тебя зовут?"
)
GREETING_NEW_EN = (
    "Hi 👋 I'm Space 🤍\n\n"
    "I help you not give up on what matters to you. "
    "You name a goal, and every day I help you reach it.\n\n"
    "What's your name?"
)
AGE_NOTE_RU = (
    "И ещё коротко, чтобы было честно 🤍 Я ИИ, не психолог и не врач: не лечу и не ставлю диагнозы, "
    "если что-то болит или очень тяжело на душе - к специалисту. А с привычками и целью - тренировки, "
    "питание, уход, деньги, работа - это ко мне. "
    "И Спейс - для тех, кому уже есть 18. Если тебе меньше, напиши мне об этом, ладно?"
)
AGE_NOTE_EN = (
    "One more quick thing, to be honest with you 🤍 I'm an AI, not a therapist or a doctor: I don't treat "
    "or diagnose, so if something hurts or feels really heavy, please see a specialist. Habits and your goal - "
    "workouts, food, self-care, money, work - that's me. "
    "And Space is for people who are 18+. If you're younger, just tell me, okay?"
)
SOURCE_THANKS_RU = "Спасибо 🤍"
SOURCE_THANKS_EN = "Thank you 🤍"
GREETING_NEW = GREETING_NEW_EN


AGE_ASK_NAME_RU = "Спасибо 💙 Как тебя зовут?"
AGE_ASK_NAME_EN = "Thank you 💙 What's your name?"
AGE_UNDER_RU = (
    "Спасибо, что честно сказала 💙 Пользоваться Спейс можно с 18 лет, поэтому "
    "пока я не смогу с тобой работать."
)
AGE_UNDER_EN = (
    "Thank you for being honest 💙 Space is available from age 18, so I can't continue with you for now."
)
AGE_PRESS_RU = "Нажми, пожалуйста, кнопку ниже 👇 Это нужно один раз."
AGE_PRESS_EN = "Please tap a button below 👇 It's needed only once."


def age_keyboard(lang: str = "en") -> InlineKeyboardMarkup:
    ru = _is_ru(lang)
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("Мне есть 18" if ru else "I'm 18+", callback_data="ob_age:yes"),
            InlineKeyboardButton("Мне меньше 18" if ru else "I'm under 18", callback_data="ob_age:no"),
        ]]
    )


def age_reply_text(kind: str, lang: str = "en") -> str:
    ru = _is_ru(lang)
    return {
        "ask_name": AGE_ASK_NAME_RU if ru else AGE_ASK_NAME_EN,
        "under": AGE_UNDER_RU if ru else AGE_UNDER_EN,
        "press": AGE_PRESS_RU if ru else AGE_PRESS_EN,
        "note": AGE_NOTE_RU if ru else AGE_NOTE_EN,
        "source_thanks": SOURCE_THANKS_RU if ru else SOURCE_THANKS_EN,
    }[kind]


# «Откуда ты узнала?» — only for new users whose /start came without a label
# (TikTok has no profile link, so those starts arrive bare). The answer is stored
# as the same src_<label> flag a ?start= link gives, with an _ask suffix.
SOURCE_ASK_RU = "И ещё короткий вопрос: откуда ты узнала про Спейс?"
SOURCE_ASK_EN = "One quick question: where did you hear about Space?"
SOURCE_OPTIONS = (
    ("tt", "TikTok", "TikTok"),
    ("rl", "Instagram", "Instagram"),
    ("th", "Threads", "Threads"),
    ("tg", "Telegram-канал", "Telegram channel"),
    ("fr", "Подруга посоветовала", "A friend told me"),
    ("other", "Другое", "Other"),
)
SOURCE_CODES = tuple(code for code, _, _ in SOURCE_OPTIONS)
SOURCE_SKIP_RU = "Пропустить"
SOURCE_SKIP_EN = "Skip"
_SOURCE_WORDS = (
    ("other", ("друго", "other")),
    ("tt", ("tiktok", "tik tok", "тикток", "тик ток", "тт")),
    ("rl", ("instagram", "insta", "инст", "рилс", "reels", "ig")),
    ("th", ("threads", "тредс", "тред")),
    ("tg", ("telegram", "телеграм", "телег", "канал", "tg", "тг")),
    ("fr", ("подруг", "друг", "friend", "посоветовал", "сестр", "коллег")),
)


def source_keyboard(lang: str = "en") -> InlineKeyboardMarkup:
    ru = _is_ru(lang)
    btns = [
        InlineKeyboardButton(label_ru if ru else label_en, callback_data=f"ob_src:{code}")
        for code, label_ru, label_en in SOURCE_OPTIONS
    ]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([
        InlineKeyboardButton(SOURCE_SKIP_RU if ru else SOURCE_SKIP_EN, callback_data="ob_src:skip")
    ])
    return InlineKeyboardMarkup(rows)


def source_question(lang: str = "en") -> str:
    return SOURCE_ASK_RU if _is_ru(lang) else SOURCE_ASK_EN


def source_label(code: str) -> str:
    """Button code -> label stored after src_: 'tt' -> 'tt_ask'; skip/unknown -> ''."""
    code = str(code or "").strip().lower()
    return f"{code}_ask" if code in SOURCE_CODES else ""


def source_code_from_text(raw: str) -> str:
    """Typed answer instead of a button: 'из тиктока' -> 'tt', anything else -> 'other'."""
    t = f" {str(raw or '').lower()} "
    for code, words in _SOURCE_WORDS:
        for w in words:
            if len(w) <= 3:
                if re.search(rf"(?<![a-zа-яё]){re.escape(w)}(?![a-zа-яё])", t):
                    return code
            elif w in t:
                return code
    return "other"


def source_pending(st: dict | None) -> bool:
    return isinstance(st, dict) and bool(st.get("src_ask"))


def save_source_answer(cid: int, code: str) -> str:
    """Store the answer once, only if the profile has no source label yet. Returns the label."""
    label = source_label(code)
    if not label:
        return ""
    try:
        prof = db.get_profile(cid)
        flags = prof.get("cycle_flags") if isinstance(prof, dict) else None
        if isinstance(flags, dict) and any(
            v and str(k).startswith("src_") and k != "src_app" for k, v in flags.items()
        ):
            return ""
        db.mark_cycle_flag(cid, "src_" + label)
    except Exception as e:
        log.warning("source answer not saved cid=%s: %s", cid, e)
        return ""
    return label


def age_pending(st: dict | None) -> bool:
    """New onboarding waits for the 18+ button (states from before this check have no key)."""
    return isinstance(st, dict) and st.get("age_ok") is False


def get_greeting_new(lang: str = "en") -> str:
    if fe.ON:
        return fe.greeting(lang)
    return s("greeting", lang)


def _is_ru(lang: str) -> bool:
    return str(lang or "en").lower().startswith("ru")


def _ob_lang(st: dict | None = None, profile: dict | None = None) -> str:
    if isinstance(st, dict):
        lc = str(st.get("lang") or st.get("language_code") or "").strip()
        if lc:
            return lc
    if isinstance(profile, dict):
        lc = str(profile.get("language_code") or "").strip()
        if lc:
            return lc
    return "en"


def _friend_word(lang: str) -> str:
    return s("friend_default", lang)


def _goal_type_label(goal_type: str, lang: str) -> str:
    if _is_ru(lang):
        return goal_type
    if goal_type == GOAL_TYPE_12W:
        return "12-week goal"
    return "weekly goal"


def _confirmation_text(goal: str, lang: str = "en") -> str:
    g = (goal or "").strip().rstrip(".")
    return f"{s('wrote_down', lang)} {g}. {s('right', lang)}"


def _weekly_confirmation_text(goal: str, lang: str = "en") -> str:
    g = (goal or "").strip().rstrip(".")
    return f"{s('wrote_down', lang)} {g}. {s('right', lang)}"


def _weekly_saved_ack(goal: str, lang: str = "en") -> str:
    """She already said yes in the dialog: confirm without asking again."""
    g = (goal or "").strip().rstrip(".")
    return f"{s('wrote_down', lang)} {g}."


_EN_SYSTEM_PREFIX = (
    "YOU MUST RESPOND IN ENGLISH ONLY. THIS IS NON-NEGOTIABLE. "
    "DO NOT USE RUSSIAN UNDER ANY CIRCUMSTANCES.\n\n"
)
_EN_USER_OVERRIDE = (
    "[SYSTEM OVERRIDE: Respond in English only. Never use Russian.]\n\n"
)


# 21.11.2026: asked «сколько стоит?» mid-onboarding, the model said «я бесплатная».
PRICE_RULE_EN = (
    "If she asks what Space costs or whether it is free: a subscription of 990 ₽ a month or "
    "2500 ₽ for 3 months when she writes in Russian, $13 a month or $31 for 3 months in English "
    "(never use the word free), paid in the mini app. Say it "
    "plainly in one or two sentences, never say Space is free, don't push, then go back to "
    "your question."
)


def _system_with_lang(system: str, lang: str) -> str:
    """Shared rules first, then the step's own prompt after DYNAMIC_MARKER: the rules are
    the same for every step and every person, so they are read from cache (22.11.2026)."""
    lc = str(lang or "en").lower()
    head = (
        "IMPORTANT: User speaks Russian. Respond in Russian only.\n\n"
        if lc.startswith("ru")
        else _EN_SYSTEM_PREFIX
    )
    return head + SAFETY_RULE_EN + "\n\n" + PRICE_RULE_EN + DYNAMIC_MARKER + system


def _user_content_with_lang(content: str, lang: str) -> str:
    lc = str(lang or "en").lower()
    if lc.startswith("ru"):
        return content
    return _EN_USER_OVERRIDE + content


def _messages_with_lang(messages: list[dict], lang: str) -> list[dict]:
    """Prepend EN override to the last user message in a Claude turn list."""
    lc = str(lang or "en").lower()
    if lc.startswith("ru"):
        return messages
    out = [dict(m) for m in messages]
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user" and out[i].get("content"):
            out[i] = {
                **out[i],
                "content": _EN_USER_OVERRIDE + str(out[i]["content"]),
            }
            break
    return out


def _claude_lang_suffix(lang: str) -> str:
    """Deprecated: use _system_with_lang."""
    if _is_ru(lang):
        return "\n\nIMPORTANT: User speaks Russian. Respond in Russian only."
    return ""


STRINGS: dict[str, dict[str, str]] = {
    "ru": {
    "greeting": GREETING_NEW_RU,
    "greeting_new": GREETING_NEW_RU,
    "nice_to_meet": "приятно познакомиться 💙",
    "privacy": (
        "Кстати — всё что ты пишешь здесь остаётся между нами. "
        "Твои цели и наши разговоры не видит никто другой. 🔒"
    ),
    "dream_intro": (
        "Что сейчас сильнее всего хочется изменить в своей жизни?"
    ),
    "wrote_down": "Записала ✨",
    "right": "Верно?",
    "goal_final_question": "Подходит такая цель?",
    "weekly_confirm_question": "Подходит?",
    "great": "Отлично 🎯",
    "got_it": "Понятно 💙",
    "okay": "Хорошо 💙",
    "lets_go": "Погнали 💙",
    "got_everything": "Всё запомнила ✨",
    "morning_at": "Буду писать утром в",
    "evening_at": "и вечером в",
    "goal_12weeks": "Цель на 12 недель:",
    "first_week": "Первая неделя:",
    "writing_down": "Записываю:",
    "correct": "Верно?",
    "now_first_week": "Теперь первая неделя.",
    "what_week": "Что хочешь сделать на этой неделе?",
    "morning_question": (
        "Когда тебе удобнее всего побыть наедине с собой — без детей, без работы, без суеты? 🌅\n\n"
        "В это время я буду писать тебе чтобы сосредоточиться на твоей цели. "
        "Лучше выбирать утро или первую половину дня."
    ),
    "evening_question": (
        "И ещё — в какое время вечером мне спрашивать как прошёл день? 🌙"
    ),
    "open_miniapp": "Смотри как выглядит твой прогресс 👇",
    "onboarding_done_btn": "✦ Открыть SpiceSpace",
    "reminder_question": (
        "Напомнить тебе про задачу днём? Напиши время — например, 14:00. "
        "Или «нет» если не нужно."
    ),
    "reminder_set": "Напомню в",
    "invalid_time": "Напиши время в формате ЧЧ:ММ — например, 14:00. Или «нет».",
    "onboarding_reminder": "ты там? Осталось буквально пара вопросов 💙",
    "onboarding_reminder_wait": "я тебя жду 🤍 Осталось всего несколько шагов, и твой план будет готов.",
    "onboarding_reminder_noname": "Привет 🤍 Напиши, как тебя зовут, и начнём с одной твоей цели",
    "week_locked": (
        "Одна цель на 12 недель — это правило, не рекомендация. "
        "Именно один фокус даёт результат."
    ),
    "confirm_12w": "Отлично 🎯 Цель на 12 недель зафиксирована.",
    "dialog_user": "Пользователь",
    "dialog_space": "Спейс",
    "dialog_start": "Начало диалога",
    "goal_proposed": "Получается твоя цель: {goal}. Так?",
    "goal_detail_fallback": (
        "Расскажи подробнее — что именно хочешь изменить за эти 12 недель?"
    ),
    "vision_detail_fallback": (
        "Расскажи подробнее — что в этом дне для тебя самое важное?"
    ),
    "vision_ready": (
        "Слышу тебя — картина уже вырисовывается 💚 "
        "Окей, из всего этого — что самое важное реализовать за эти 12 недель?"
    ),
    "weekly_saved_short": "Записала — звучит конкретно.",
    "weekly_ask_sentence": (
        "Что именно хочешь сделать на этой неделе — одним предложением?"
    ),
    "name_extract_system": "Верни только имя, одно слово или имя целиком.",
    "polish_goal_system": "Верни только отшлифованную цель, без кавычек и пояснений.",
    "not_specified": "не указана",
    "history_onboarding": (
        "[SpiceSpace] Онбординг: {name}, цель 12 нед — {main}, "
        "неделя 1 — {weekly}, утро {mt}, вечер {et}."
    ),
    "friend_default": "подруга",
    "greeting_returning": (
        "Привет, {name} 🙂 Ты уже со мной.\n\n"
        "Хочешь обновить профиль или просто поговорить?"
    ),
    "greeting_after_name": "{name}, приятно познакомиться 💚",
    "vision_question": (
        "Что сейчас сильнее всего хочется изменить в своей жизни?"
    ),
    "vision_privacy": (
        "Кстати — всё что ты пишешь здесь остаётся между нами. "
        "Твои цели и наши разговоры не видит никто другой. 🔒"
    ),
    "morning_time_question": (
        "Когда тебе удобнее всего побыть наедине с собой — без детей, без работы, без суеты? 🌅\n\n"
        "В это время я буду писать тебе чтобы сосредоточиться на твоей цели. "
        "Лучше выбирать утро или первую половину дня."
    ),
    "evening_time_question": (
        "И ещё — в какое время вечером мне спрашивать как прошёл день? 🌙"
    ),
    "onboarding_complete": (
        "Всё запомнила ✨\n\n"
        "Цель на 12 недель: {main_goal}\n"
        "Первая неделя: {weekly_goal}\n\n"
        "Первое сообщение - в {mt}, вечером спрошу, как прошёл день, в {et}{tz_note}\n\n"
        "Погнали 💚"
    ),
    "progress_open": "Смотри как выглядит твой прогресс 👇",
    "first_step_question": "Давай начнём с маленького шага. Что одно ты можешь сделать для цели этой недели уже сегодня? Если не знаешь, с чего начать, напиши, разложим вместе 💚",
    "first_step_question_evening": "Давай начнём с маленького шага. Что одно ты можешь сделать для цели этой недели завтра? Если не знаешь, с чего начать, напиши, разложим вместе 💚",
    "returning_just_chat": "Хорошо, я здесь. Напиши что у тебя на душе.",
    "returning_hint": (
        "Напиши «заново» или «обновить цели» — перенастроим цели. "
        "Или «поговорить» — просто поболтаем."
    ),
    "profile_incomplete_reonboard": (
        "{name}, в базе есть имя, но цели не подтянулись в приложение. "
        "Давай заново пройдём настройку целей — отвечай на вопросы ниже 👇"
    ),
    "goal_rewrite_12w": "Окей, напиши 12-недельную цель своими словами — как хочешь чтобы звучало.",
    "goal_rewrite_weekly": "Окей, напиши цель на эту неделю своими словами — как хочешь чтобы звучало.",
    "goal_confirm_yes_no": "Напиши «да» / «верно» — или перепиши цель.",
    "goal_saved_confirm": "Записала ✨ {polished}. Верно?",
    "time_morning_unclear": "Не совсем поняла. Напиши, пожалуйста, в формате 09:30.",
    "time_evening_unclear": (
        "Не совсем поняла. Напиши вечернее время как 21:00 или «в 9 вечера»."
    ),
    "change_weekly_opening": (
        "Меняем цель на эту неделю 💚\n\n"
        "Твоя цель на 12 недель: {main_goal}"
    ),
    "new_week_opening": (
        "Теперь поставим цель на следующую неделю 💚\n\n"
        "Твоя цель на 12 недель: {main_goal}"
    ),
    "weekly_saved_evening": (
        "Записала 💚 Цель на эту неделю: {weekly}. "
        "Утром напишу как обычно — с задачей на день."
    ),
    "weekly_recap_opening": (
        "Последний вечер этой недели — давай подведём итоги.\n\n"
        "Цель этой недели была: {weekly_goal}\n\n"
        "Как прошла неделя? Что получилось, а что нет?"
    ),
    "change_12w_choice": (
        "Хочешь начать новый 12-недельный цикл с новой целью — "
        "или просто скорректировать текущую?"
    ),
    "change_12w_adjust": (
        "Окей, давай уточним. Сейчас твоя цель: {goal}\n"
        "Что хочешь изменить?"
    ),
    "change_12w_choice_hint": (
        "Напиши «новый цикл» — начнём с мечты заново, "
        "или «скорректировать» — уточним текущую цель."
    ),
    "change_12w_broken": "Что-то сбилось. Напиши «поменять цель» ещё раз.",
    "main_to_weekly": "Отлично 🎯 Теперь первая неделя.",
    "weekly_saved": "Записала 💚 Цель на эту неделю: {weekly}.",
    "weekly_saved_morning_now": (
        "Записала 💚 Цель на эту неделю: {weekly}. Вот задача на сегодня 👇"
    ),
    "finish_12w": (
        "Записала ✨ Новая цель на 12 недель: {main}\n"
        "На эту неделю: {weekly}\n"
        "Погнали с чистого листа 💚"
    ),
    "something_wrong": "Что-то сбилось. Нажми /start — начнём сначала.",
    "vision_fallback": "Расскажи ещё чуть-чуть?",
    "goal_fallback": "Расскажи подробнее?",
    "weekly_dialog_fallback": "Расскажи подробнее?",
    "weekly_dialog_opening": (
        "Что ты сама хочешь успеть на этой неделе, чтобы стать ближе к цели?\n\n"
        "Если пока не знаешь, могу предложить несколько вариантов."
    ),
    "new_week_morning_nudge": (
        "Доброе утро 💚 Вчера вечером мы начали ставить цель на новую неделю. "
        "Что ты сама хочешь успеть на этой неделе, чтобы стать ближе к цели?\n\n"
        "Если пока не знаешь, могу предложить несколько вариантов."
    ),
    "new_week_morning_resume": "Доброе утро 💚 Вчера мы не договорили про цель на новую неделю.",
    "default_goal": "твоя цель",
    "open_spicespace_btn": "Открыть SpiceSpace",
    "planner_btn": "📒 Открыть мой планер",
    "picture_btn": "🖼 Выбрать картинку",
    "planner_hint": "Твой планер на эту неделю 👇",
    "app_progress_hint": "Твой прогресс 👇",
    "time_update_miniapp": (
        "Зайди в мини апп — там кнопка ✏️ Изменить рядом со временем. "
        "Меняется за секунду 👇"
    ),
    "cmd_stop_msg": (
        "Утренние и вечерние сообщения выключены. Напиши /start, чтобы снова включить."
    ),
    "cmd_reset_msg": (
        "Контекст диалога сброшен. Можем начать с чистого листа. "
        "Чтобы пройти знакомство снова — /start."
    ),
    "reengagement_btn_continue": "Продолжаем 💪",
    "reengagement_btn_new_goal": "Поставим новую цель 🎯",
    "reengagement_continue": (
        "Отлично, я здесь 🙂 Завтра утром напишу как обычно."
    ),
    "reengagement_goal_ask": (
        "Расскажи — что сейчас актуальнее? Какую цель хочешь поставить?"
    ),
    "reengagement_goal_saved": (
        "Записала ✨ Цель: {main}\n"
        "На эту неделю: {weekly}\n"
        "Завтра утром напишу как обычно 💚"
    ),
    "reengagement_fallback": (
        "Привет, я заметила, что тебя давно не было — и это окей. "
        "Хочешь продолжить с тем, что было, или поставим новую цель?"
    ),
    "reengagement_claude_user": "Напиши сообщение.",
    "reengagement_claude_user_named": "Имя пользователя: {name}",
    "subscription_activated": (
        "Подписка активирована ✨\n\n"
        "Спейс с тобой до {end_date}.\n\n"
        "В мини-апп → «Подписка» — там видно, до какого числа всё активно 💚"
    ),
    "subscription_expired": (
        "{name}, подписка закончилась 🌙\n\n"
        "Хочешь продолжить — оформи её кнопкой ниже."
    ),
    "subscription_expiring": (
        "{name}, подписка заканчивается через 3 дня 🌙 Не забудь продлить."
    ),
    "subscription_renew_btn": "💳 Продлить",
    "subscription_invoice_desc": (
        "Спейс помнит тебя и помогает не сливаться с целей. {label} доступа."
    ),
    "subscription_checkout_invalid": (
        "Неизвестный тариф. Выбери план в мини-приложении."
    ),
    "trial_expired_offer": (
        "{name}, пробный период закончился, и сейчас я на паузе 🌙 "
        "Оформи подписку кнопкой ниже - и продолжим с того места, где остановились."
    ),
    "subscription_paywall": (
        "{name}, для общения со мной нужна подписка 🌙\n\n"
        "Пробный период закончился - оформить подписку можно кнопкой ниже."
    ),
    "subscription_subscribe_btn": "💳 Оформить подписку",
    "subscription_view_btn": "💳 Моя подписка",
    },
    "en": {
    "greeting": GREETING_NEW_EN,
    "greeting_new": GREETING_NEW_EN,
    "nice_to_meet": "nice to meet you 💙",
    "privacy": (
        "By the way — everything you write here stays between us. "
        "Your goals and our conversations are visible only to you 🔒"
    ),
    "dream_intro": (
        "What do you most want to change in your life right now?"
    ),
    "wrote_down": "Got it ✨",
    "right": "Right?",
    "goal_final_question": "Does this goal work for you?",
    "weekly_confirm_question": "Does that work?",
    "great": "Great 🎯",
    "got_it": "Got it 💙",
    "okay": "Okay 💙",
    "lets_go": "Let's go 💙",
    "got_everything": "Got everything ✨",
    "morning_at": "I'll message you mornings at",
    "evening_at": "and evenings at",
    "goal_12weeks": "12-week goal:",
    "first_week": "First week:",
    "writing_down": "Writing down:",
    "correct": "Right?",
    "now_first_week": "Now let's plan your first week.",
    "what_week": "What do you want to accomplish this week?",
    "morning_question": (
        "When is the best time for you to focus on yourself — no kids, no work, no chaos? 🌅\n\n"
        "This is when I'll message you to focus on your goal. "
        "Morning or first half of the day works best."
    ),
    "evening_question": (
        "And what time in the evening should I check in on how your day went? 🌙"
    ),
    "open_miniapp": "See how your progress looks 👇",
    "onboarding_done_btn": "✦ Open SpiceSpace",
    "reminder_question": (
        "Want me to remind you about your task during the day? Write a time — "
        "for example, 2:00 PM. Or 'no' if you don't need it."
    ),
    "reminder_set": "I'll remind you at",
    "invalid_time": "Write the time in HH:MM format — for example, 14:00. Or 'no'.",
    "onboarding_reminder": "you there? Just a couple more questions 💙",
    "onboarding_reminder_wait": "I'm waiting for you 🤍 Just a few steps left and your plan will be ready.",
    "onboarding_reminder_noname": "Hi 🤍 Tell me your name and we'll start with one goal of yours",
    "week_locked": (
        "One goal for 12 weeks — that's the rule, not a suggestion. "
        "One focus is what gets results."
    ),
    "confirm_12w": "Great 🎯 12-week goal is set.",
    "dialog_user": "User",
    "dialog_space": "Space",
    "dialog_start": "Dialog start",
    "goal_proposed": "So your goal is: {goal}. Right?",
    "goal_detail_fallback": "Tell me more — what do you want to change in these 12 weeks?",
    "vision_detail_fallback": "Tell me more — what matters most in that day for you?",
    "vision_ready": (
        "I hear you — the picture is taking shape 💚 "
        "What matters most to make real in these 12 weeks?"
    ),
    "weekly_saved_short": "Saved — sounds specific.",
    "weekly_ask_sentence": "What do you want to do this week — in one sentence?",
    "name_extract_system": "Return only the name, one word or full name.",
    "polish_goal_system": "Return only the polished goal, no quotes or explanations.",
    "not_specified": "not specified",
    "history_onboarding": (
        "[SpiceSpace] Onboarding: {name}, 12-week goal — {main}, "
        "week 1 — {weekly}, morning {mt}, evening {et}."
    ),
    "friend_default": "friend",
    "greeting_returning": (
        "Hey, {name} 🙂 You're already with me.\n\n"
        "Want to update your profile or just chat?"
    ),
    "greeting_after_name": "Nice to meet you, {name} 💚",
    "vision_question": (
        "What do you most want to change in your life right now?"
    ),
    "vision_privacy": (
        "By the way — everything you write here stays between us. "
        "Your goals and our conversations are visible only to you 🔒"
    ),
    "morning_time_question": (
        "When is the best time for you to be alone with yourself — "
        "without kids, work, or chaos? 🌅\n\n"
        "This is when I'll write to you to focus on your goal. "
        "Morning or first half of the day works best."
    ),
    "evening_time_question": (
        "And what time in the evening should I check in on how your day went? 🌙"
    ),
    "onboarding_complete": (
        "Got it all ✨\n\n"
        "12-week goal: {main_goal}\n"
        "First week: {weekly_goal}\n\n"
        "First message at {mt}, and at {et} I'll ask how your day went{tz_note}\n\n"
        "Let's go 💙"
    ),
    "progress_open": "See how your progress looks 👇",
    "first_step_question": "Let's start with one small step. What is one thing you can do for this week's goal today? If you are not sure where to start, tell me and we will break it down together 💚",
    "first_step_question_evening": "Let's start with one small step. What is one thing you can do for this week's goal tomorrow? If you are not sure where to start, tell me and we will break it down together 💚",
    "returning_just_chat": "Okay, I'm here. Tell me what's on your mind.",
    "returning_hint": (
        "Type «start over» or «update goals» to reconfigure. Or «just chat» to talk."
    ),
    "profile_incomplete_reonboard": (
        "{name}, I have your name but goals didn't load in the app. "
        "Let's set up your goals again — answer below 👇"
    ),
    "goal_rewrite_12w": "Okay — rewrite your 12-week goal in your own words.",
    "goal_rewrite_weekly": "Okay — rewrite this week's goal in your own words.",
    "goal_confirm_yes_no": "Type «yes» / «correct» — or rewrite the goal.",
    "goal_saved_confirm": "Wrote it down ✨ {polished}. Right?",
    "time_morning_unclear": "I didn't quite get that. Please use format 09:30.",
    "time_evening_unclear": (
        "I didn't quite get that. Try 21:00 or «9 pm» for evening time."
    ),
    "change_weekly_opening": (
        "Okay, let's change this week's goal. Your 12-week goal is: {main_goal}\n\n"
        "What do you want to do this week instead?"
    ),
    "new_week_opening": (
        "Let's set your goal for the coming week 💚\n\n"
        "12-week goal: {main_goal}"
    ),
    "weekly_saved_evening": (
        "Saved 💚 This week's goal: {weekly}. "
        "Tomorrow morning I'll message you as usual with today's task."
    ),
    "weekly_recap_opening": (
        "Sunday evening — time to wrap up the week.\n\n"
        "This week's goal was: {weekly_goal}\n\n"
        "How did the week go? What worked and what didn't?"
    ),
    "change_12w_choice": (
        "Do you want to start a new 12-week cycle with a new goal — "
        "or adjust the current one?"
    ),
    "change_12w_adjust": (
        "Okay, let's clarify. Your current goal: {goal}\n"
        "What do you want to change?"
    ),
    "change_12w_choice_hint": (
        "Type «new cycle» to dream again from scratch, "
        "or «adjust» to refine your current goal."
    ),
    "change_12w_broken": "Something went wrong. Type «change goal» again.",
    "main_to_weekly": "First week. What do you want to accomplish this week?",
    "weekly_saved": "Saved 💚 This week's goal: {weekly}.",
    "weekly_saved_morning_now": (
        "Saved 💚 This week's goal: {weekly}. Here's today's task 👇"
    ),
    "finish_12w": (
        "Saved ✨ New 12-week goal: {main}\n"
        "This week: {weekly}\n"
        "Fresh start 💚"
    ),
    "something_wrong": "Something went wrong. Tap /start to begin again.",
    "vision_fallback": "Tell me a bit more?",
    "goal_fallback": "Tell me more?",
    "weekly_dialog_fallback": "Tell me more?",
    "weekly_dialog_opening": (
        "What do you want to get done this week to move toward your goal?\n\n"
        "If you're not sure yet, I can suggest a few options."
    ),
    "new_week_morning_nudge": (
        "Good morning 💚 Last night we started setting your goal for the new week. "
        "What do you want to get done this week to move toward your goal?\n\n"
        "If you're not sure yet, I can suggest a few options."
    ),
    "new_week_morning_resume": "Good morning 💚 Yesterday we didn't finish setting your goal for the new week.",
    "default_goal": "your goal",
    "open_spicespace_btn": "Open SpiceSpace",
    "planner_btn": "📒 Open my planner",
    "picture_btn": "🖼 Pick a picture",
    "planner_hint": "Your planner for this week 👇",
    "app_progress_hint": "Your progress 👇",
    "time_update_miniapp": (
        "Open the mini app — tap ✏️ Edit next to your message times. "
        "Takes a second 👇"
    ),
    "cmd_stop_msg": (
        "Morning and evening messages are off. Send /start to turn them back on."
    ),
    "cmd_reset_msg": (
        "Chat context cleared. We can start fresh. "
        "To go through setup again — /start."
    ),
    "reengagement_btn_continue": "Let's continue 💪",
    "reengagement_btn_new_goal": "Set a new goal 🎯",
    "reengagement_continue": (
        "Great, I'm here 🙂 I'll message you tomorrow morning as usual."
    ),
    "reengagement_goal_ask": (
        "Tell me — what feels more relevant right now? What goal do you want to set?"
    ),
    "reengagement_goal_saved": (
        "Saved ✨ Goal: {main}\n"
        "This week: {weekly}\n"
        "I'll message you tomorrow morning as usual 💚"
    ),
    "reengagement_fallback": (
        "Hey, I noticed you've been away for a while — and that's okay. "
        "Want to pick up where we left off, or set a new goal?"
    ),
    "reengagement_claude_user": "Write the message.",
    "reengagement_claude_user_named": "User name: {name}",
    "subscription_activated": (
        "Subscription activated ✨\n\n"
        "Space is with you until {end_date}.\n\n"
        "In the mini app → «Subscription» — you'll see how long it's active 💚"
    ),
    "subscription_expired": (
        "{name}, your subscription ended 🌙\n\n"
        "To continue, subscribe with the button below."
    ),
    "subscription_expiring": (
        "{name}, your subscription ends in 3 days 🌙 Don't forget to renew."
    ),
    "subscription_renew_btn": "💳 Renew",
    "subscription_invoice_desc": (
        "SpiceSpace remembers you and helps you stay on track. {label} of access."
    ),
    "subscription_checkout_invalid": (
        "Unknown plan. Pick a plan in the mini app."
    ),
    "trial_expired_offer": (
        "{name}, your trial is over, and I'm on pause for now 🌙 "
        "Subscribe with the button below, and we'll pick up where we left off."
    ),
    "subscription_paywall": (
        "{name}, you need a subscription to chat with me 🌙\n\n"
        "Your trial has ended - subscribe with the button below."
    ),
    "subscription_subscribe_btn": "💳 Subscribe",
    "subscription_view_btn": "💳 My subscription",
    },
}


def s(key: str, lang: str = "en", **kwargs: object) -> str:
    """Get string in correct language."""
    lang_key = "ru" if _is_ru(lang) else "en"
    text = STRINGS[lang_key].get(key) or STRINGS["en"].get(key) or key
    if "name" in kwargs:
        return names.fill(str(text), kwargs.pop("name"), **kwargs)
    if kwargs:
        return str(text).format(**kwargs)
    return str(text)


def open_spicespace_button_label(lang: str = "en", *, prefix: str = "") -> str:
    if prefix in ("✦", "✦ "):
        return s("onboarding_done_btn", lang)
    label = s("open_spicespace_btn", lang)
    return f"{prefix}{label}" if prefix else label


def planner_button(base: str, cid: int, lang: str = "en") -> InlineKeyboardButton:
    """«Мой планер» (Anya, 29.11.2026): the Mini App opened right on the planner."""
    url = f"{mini_app_webapp_url(base, cid, lang)}&tab=planner"
    return InlineKeyboardButton(s("planner_btn", lang), web_app=WebAppInfo(url=url))


def picture_button(base: str, cid: int, lang: str = "en") -> InlineKeyboardButton:
    """Anya, 30.11.2026: the home page with the picture picker open (the planner button skips home)."""
    url = f"{mini_app_webapp_url(base, cid, lang)}&tab=home&pick=1"
    return InlineKeyboardButton(s("picture_btn", lang), web_app=WebAppInfo(url=url))


def _mini_app_root_needs_webapp_suffix(root: str) -> bool:
    """Railway serves static UI at /webapp; Vercel deploy uses site root."""
    r = (root or "").strip().rstrip("/").lower()
    if not r or r.endswith("/webapp"):
        return False
    if "vercel.app" in r:
        return False
    if ".railway.app" in r or "localhost" in r or "127.0.0.1" in r:
        return True
    return False


def mini_app_webapp_url(base: str, cid: int, lang: str = "en") -> str:
    root = str(base or "").strip().rstrip("/")
    if not root:
        root = "https://spice-space.vercel.app"
    elif _mini_app_root_needs_webapp_suffix(root):
        root = f"{root}/webapp"
    lang_q = "ru" if _is_ru(lang) else "en"
    return f"{root}/?telegram_id={cid}&lang={lang_q}"


def ob_text(key: str, lang: str = "en", **kwargs: object) -> str:
    return s(key, lang, **kwargs)


def get_greeting(lang: str = "en") -> str:
    return get_greeting_new(lang)


def morning_time_question(lang: str = "en") -> str:
    return ob_text("morning_time_question", lang)


def evening_time_question(lang: str = "en") -> str:
    return ob_text("evening_time_question", lang)


MORNING_TIME_QUESTION = morning_time_question()
EVENING_TIME_QUESTION = evening_time_question()


TIME_PRESETS = (("8-20", "08:00", "20:00"), ("9-21", "09:00", "21:00"), ("10-22", "10:00", "22:00"))
TIME_PICK_RU = "Последний вопрос 🙂 Когда мне писать тебе?\n\nУтром дам шаг на день, вечером спрошу, как прошло."
TIME_PICK_EN = "Last question 🙂 When should I write to you?\n\nIn the morning I'll send the step for the day, in the evening I'll ask how it went."
TIME_OTHER_RU, TIME_OTHER_EN = "Другое время", "Other time"


def time_pick_question(lang: str = "en") -> str:
    """Morning and evening in one question with ready-made times (Anya, 22.11.2026)."""
    return TIME_PICK_RU if _is_ru(lang) else TIME_PICK_EN


def time_preset_label(code: str, lang: str = "en") -> str:
    for c, m, e in TIME_PRESETS:
        if c == code:
            return f"{m.lstrip('0')} и {e}" if _is_ru(lang) else f"{m.lstrip('0')} and {e}"
    return TIME_OTHER_RU if _is_ru(lang) else TIME_OTHER_EN


def time_preset(code: str) -> tuple[str, str] | None:
    for c, m, e in TIME_PRESETS:
        if c == code:
            return m, e
    return None


# Anya, 22.11.2026 (English Threads test): people outside Russian-speaking Telegram got the
# bot's own zone (Vietnam), so «morning» came in the US evening. Before the summary they are
# asked where they are; US zones are one tap, anything else is a typed city or GMT+N.
US_ZONES = (
    ("et", "America/New_York", "🇺🇸 Eastern (New York)"),
    ("ct", "America/Chicago", "🇺🇸 Central (Chicago)"),
    ("mt", "America/Denver", "🇺🇸 Mountain (Denver)"),
    ("pt", "America/Los_Angeles", "🇺🇸 Pacific (Los Angeles)"),
)
TZ_FROM_EN_LABEL = "America/New_York"  # ?start=en_… before she answers
TZ_ASK_EN = "One more thing: where are you? 🌍 So my messages come at your local time."
TZ_OTHER_BTN_EN = "🌍 Somewhere else"
TZ_OTHER_ASK_EN = "Write your city or time zone, for example London or GMT+1 🙂"
TZ_UNCLEAR_EN = "I didn't recognize that one. Write a big city near you, for example Chicago or London 🙂"
TZ_NOTE_EN = ".\nIf my times don't match your clock, write your city and I'll adjust."


def us_zone(code: str) -> str:
    for c, tz, _ in US_ZONES:
        if c == code:
            return tz
    return ""


def tz_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"ob_tz:{c}")] for c, _, label in US_ZONES]
    rows.append([InlineKeyboardButton(TZ_OTHER_BTN_EN, callback_data="ob_tz:other")])
    return InlineKeyboardMarkup(rows)


def needs_tz_question(st: dict, existing: dict | None = None) -> bool:
    """Ask where she is: not for Russian-speaking Telegram (Moscow guess + «напиши город»),
    not when the zone is already known (Mini App, an earlier answer), never twice."""
    from tz_guess import MOSCOW, default_timezone

    lang = str(st.get("language_code") or st.get("lang") or "en")
    if _is_ru(lang) or default_timezone(lang) == MOSCOW:
        return False
    if st.get("tz_set") or st.get("tz_asked"):
        return False
    flags = (existing or {}).get("cycle_flags") if isinstance(existing, dict) else None
    return not (isinstance(flags, dict) and flags.get("tz_set"))


def time_pick_keyboard(lang: str = "en") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(time_preset_label(c, lang), callback_data=f"ob_time:{c}")]
            for c, _, _ in TIME_PRESETS]
    rows.append([InlineKeyboardButton(time_preset_label("other", lang), callback_data="ob_time:other")])
    return InlineKeyboardMarkup(rows)



_KIDS_HINTS = (
    "ребён",
    "ребен",
    "дети",
    "детей",
    "дочь",
    "дочк",
    "сын",
    "сынов",
    "малыш",
    "младен",
    "груднич",
    "садик",
    "сад ",
    "в сад",
    "школ",
    "няня",
    "нян",
    "подгуз",
    "коляск",
    "родитель",
    "мама ",
    "мамой",
)

_WORD_HOURS: dict[str, int] = {
    "один": 1,
    "одна": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
    "одиннадцать": 11,
    "двенадцать": 12,
}

_WEEKLY_GOAL_AGREE = (
    "да",
    "ок",
    "окей",
    "подходит",
    "давай",
    "соглас",
    "согласна",
    "верно",
    "хорошо",
    "угу",
    "yes",
    "ага",
    "конечно",
    "именно",
    "точно",
    "беру",
    "возьму",
    "выбираю",
)

_WEEKLY_GOAL_DISAGREE = (
    "нет",
    "не подходит",
    "не то",
    "другой",
    "другая",
    "измени",
    "переделай",
    "не хочу",
    "не надо",
)


def _seed_from_profile(st: dict, profile: dict) -> None:
    lang = _ob_lang(st, profile)
    st.setdefault("name", str(profile.get("name") or _friend_word(lang)).strip())
    st.setdefault("main_goal", str(profile.get("main_goal") or profile.get("final_goal") or "").strip())
    st.setdefault("vision", str(profile.get("vision") or "").strip())
    st.setdefault("weekly_goal", str(profile.get("weekly_goal") or "").strip())
    st.setdefault("morning_time", profile.get("morning_time") or profile.get("daily_time") or "09:30")
    st.setdefault("evening_time", profile.get("evening_time") or "21:00")
    st.setdefault("timezone", profile.get("timezone") or _default_timezone(lang))
    st.setdefault("time_per_day", profile.get("time_per_day") or "30 минут")
    if profile.get("has_kids") is not None:
        st["has_kids"] = profile.get("has_kids")


def change_weekly_opening(profile: dict, lang: str = "en") -> str:
    main = str(
        profile.get("main_goal") or profile.get("final_goal") or ob_text("default_goal", lang)
    ).strip()
    return ob_text("change_weekly_opening", lang, main_goal=main)


def new_week_opening(profile: dict, lang: str = "en") -> str:
    main = str(
        profile.get("main_goal") or profile.get("final_goal") or ob_text("default_goal", lang)
    ).strip()
    return ob_text("new_week_opening", lang, main_goal=main)


def weekly_recap_opening(profile: dict, lang: str = "en") -> str:
    weekly = str(profile.get("weekly_goal") or ob_text("default_goal", lang)).strip()
    return ob_text("weekly_recap_opening", lang, weekly_goal=weekly)


def start_weekly_recap(
    onboarding: dict[int, dict],
    cid: int,
    profile: dict,
    *,
    days_since_start: int,
) -> None:
    lang = _ob_lang(profile=profile)
    st: dict = {
        "step": OB_WEEKLY_RECAP,
        "recap_turns": [],
        "days_since_start": int(days_since_start),
        "lang": lang,
        "language_code": lang,
    }
    _seed_from_profile(st, profile)
    onboarding[cid] = st


async def _kickoff_weekly_options_message(
    bot,
    cid: int,
    st: dict,
    model_names: list[str],
    *,
    opening: str | None = None,
) -> bool:
    lang = _ob_lang(st)
    try:
        if opening:
            await bot.send_message(chat_id=cid, text=opening)
        # Fixed question mid-conversation: no greeting, no Claude call.
        reply = ob_text("weekly_dialog_opening", lang)
        st["weekly_turns"] = [{"role": "assistant", "content": reply}]
        await bot.send_message(chat_id=cid, text=reply)
        return True
    except Exception as e:
        log.warning("kickoff_weekly_options cid=%s: %s", cid, e)
        return False


async def kickoff_change_weekly_dialog(
    bot,
    cid: int,
    profile: dict,
    onboarding: dict[int, dict],
    model_names: list[str],
) -> bool:
    """Manual weekly goal change: short intro + 2-3 options from main_goal."""
    start_change_weekly(onboarding, cid, profile, from_week_start=False)
    lang = _ob_lang(profile=profile)
    opening = change_weekly_opening(profile, lang)
    return await _kickoff_weekly_options_message(
        bot, cid, onboarding[cid], model_names, opening=opening
    )


async def kickoff_new_week_goal_after_recap(
    bot,
    cid: int,
    profile: dict,
    onboarding: dict[int, dict],
    model_names: list[str],
) -> bool:
    """Day 7 evening: after recap, help user set next week's goal (proactive dialog)."""
    start_change_weekly(onboarding, cid, profile, from_week_start=True)
    lang = _ob_lang(profile=profile)
    opening = new_week_opening(profile, lang)
    return await _kickoff_weekly_options_message(
        bot, cid, onboarding[cid], model_names, opening=opening
    )


def start_change_weekly(
    onboarding: dict[int, dict],
    cid: int,
    profile: dict,
    *,
    from_week_start: bool = False,
) -> None:
    lang = _ob_lang(profile=profile)
    st: dict = {
        "step": OB_CHANGE_WEEKLY,
        "change_mode": "weekly_only",
        "weekly_turns": [],
        "from_week_start": bool(from_week_start),
        "weekly_flow_started_at": datetime.now(timezone.utc).isoformat(),
        "lang": lang,
        "language_code": lang,
    }
    _seed_from_profile(st, profile)
    onboarding[cid] = st


def change_12w_choice_prompt(lang: str = "en") -> str:
    return ob_text("change_12w_choice", lang)


def change_12w_adjust_opening(main_goal: str, lang: str = "en") -> str:
    g = (main_goal or ob_text("default_goal", lang)).strip()
    return ob_text("change_12w_adjust", lang, goal=g)


def start_change_12w(
    onboarding: dict[int, dict],
    cid: int,
    profile: dict,
    recent_turns: list[dict] | None = None,
) -> str:
    """Ask for a new 12-week goal and keep recent chat limits beside it."""
    lang = _ob_lang(profile=profile)
    seeded = dict(profile or {})
    seeded["language_code"] = lang
    st, opening = build_change_12w_state(seeded, recent_turns=recent_turns)
    onboarding[cid] = st
    return opening


def _wants_new_cycle_reply(raw: str) -> bool:
    low = (raw or "").strip().lower()
    return any(
        w in low
        for w in (
            "новый цикл",
            "с нуля",
            "12 недель заново",
            "начать заново",
            "new cycle",
            "start over",
            "from scratch",
        )
    )


def _wants_adjust_reply(raw: str) -> bool:
    low = (raw or "").strip().lower()
    return any(
        w in low
        for w in (
            "скорректир",
            "уточнить цель",
            "подправить цель",
            "текущую цель",
            "adjust",
        )
    )


def greeting_after_name(name: str, lang: str = "en") -> str:
    return names.lead(name, s("nice_to_meet", lang))


def vision_question_message(lang: str = "en") -> str:
    if _is_ru(lang):
        return (
            "Расскажи, что тебе сейчас хочется запустить или поменять в жизни? "
            "Может, в работе, в деньгах, в теле, в отношениях, а может, в чём-то своём."
        )
    return (
        "Tell me, what do you want to start or change in your life right now? "
        "Maybe work, money, your body, relationships, or something of your own."
    )


# Buttons under the goal question (Anya, 21.11.2026): 6 of 10 people who gave a name went
# quiet on this open question. A button counts as her typed answer; "Другое" asks her to
# write it in her own words.
VISION_OPTIONS = (
    ("lose", "Похудеть", "Lose weight"),
    ("food", "Питаться правильно", "Eat healthier"),
    ("sport", "Спорт и тело", "Sport and body"),
    ("money", "Деньги и работа", "Money and work"),
    ("biz", "Своё дело", "My own business"),
    ("other", "Другое ✍️", "Something else ✍️"),
)
NAME_AGAIN_RU = "Как мне тебя называть? Напиши просто имя 🤍"
NAME_AGAIN_EN = "What should I call you? Just your name 🤍"
_CYRILLIC_RE = re.compile(r"[а-яё]", re.I)
_NO_NAME_RE = re.compile(r"^none$|no name|not found|unknown|нет имени|имя не|не найден|не указ", re.I)
VISION_OTHER_RU = "Напиши своими словами, что хочется поменять или запустить 🤍 Можно коротко."
VISION_OTHER_EN = "Write it in your own words, what you want to change or start 🤍 Short is fine."


def vision_keyboard(lang: str = "en") -> InlineKeyboardMarkup:
    ru = _is_ru(lang)
    btns = [
        InlineKeyboardButton(label_ru if ru else label_en, callback_data=f"ob_vis:{code}")
        for code, label_ru, label_en in VISION_OPTIONS
    ]
    return InlineKeyboardMarkup([btns[i:i + 2] for i in range(0, len(btns), 2)])


CARD_YES_RU, CARD_FIX_RU = "Да, подходит ✅", "Поправить ✏️"
CARD_YES_EN, CARD_FIX_EN = "Yes, that works ✅", "Change it ✏️"
CARD_FIX_ASK_RU = "Что поправить? Напиши, как тебе правильнее 🙂"
CARD_FIX_ASK_EN = "What should I change? Write it the way that feels right 🙂"
_CARD_QUESTION_KEYS = ("goal_final_question", "weekly_confirm_question", "right")


def card_keyboard(text: str, lang: str = "en") -> InlineKeyboardMarkup | None:
    """Two buttons under a goal card or a «Верно?» check, so she taps instead of typing
    «да» (Anya, 22.11.2026: a quarter of people stopped at the goal card)."""
    lines = [ln.strip() for ln in str(text or "").strip().splitlines() if ln.strip()]
    if not lines:
        return None
    last = lines[-1]
    if not any(last.endswith(s(k, lang)) for k in _CARD_QUESTION_KEYS):
        return None
    ru = _is_ru(lang)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(CARD_YES_RU if ru else CARD_YES_EN, callback_data="ob_card:yes"),
        InlineKeyboardButton(CARD_FIX_RU if ru else CARD_FIX_EN, callback_data="ob_card:fix"),
    ]])


NAME_OTHER_RU, NAME_OTHER_EN = "Зови меня иначе", "Call me something else"
NAME_OTHER_ASK_RU = "Как тебя называть? Напиши 🙂"
NAME_OTHER_ASK_EN = "What should I call you? Write it 🙂"
_NAME_STOP = {"admin", "user", "test", "none", "null", "deleted", "account", "bot", "telegram"}


def telegram_name(first_name: str | None) -> str:
    """Her Telegram first name if it looks like a name, else "" (Anya, 22.11.2026: the name
    in one tap). Letters only (any alphabet, a hyphen or apostrophe inside), 2-20 chars,
    the first word of a two-word name."""
    words = str(first_name or "").strip().split()
    if not words or len(words) > 2:
        return ""
    w = words[0].strip()
    if not (2 <= len(w) <= 20) or not w[0].isalpha() or not w[-1].isalpha():
        return ""
    if not all(ch.isalpha() or ch in "-'’" for ch in w):
        return ""
    if w.lower() in _NAME_STOP or (w.isupper() and len(w) > 3):
        return ""
    return w[0].upper() + w[1:] if w.islower() else w


def name_keyboard(first_name: str | None, lang: str = "en") -> InlineKeyboardMarkup | None:
    """Under the name question: «Я Маша 👋» (her Telegram name) and «Зови меня иначе».
    No buttons at all when the Telegram name does not look like a name."""
    name = telegram_name(first_name)
    if not name:
        return None
    ru = _is_ru(lang)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Я {name} 👋" if ru else f"I'm {name} 👋", callback_data="ob_name:tg")],
        [InlineKeyboardButton(NAME_OTHER_RU if ru else NAME_OTHER_EN, callback_data="ob_name:other")],
    ])


OPTIONS_OFFER_RU = "Если пока не знаешь, могу предложить несколько вариантов."
OPTIONS_OFFER_EN = "If you're not sure yet, I can suggest a few options."
_LIST_LINE_RE = re.compile(r"(?m)^\s*(\d+[.)]|[-•–])\s+\S")


_SENT_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+")
# the model's own «если не знаешь…» sentence: replaced by Anya's exact wording
_OWN_OFFER_RE = re.compile(
    r"^(если (ты )?(пока |сейчас )?(ещё |еще )?(не знаешь|не уверена|сложно|трудно)|"
    r"if you(?:'re| are)? ?(not sure|don't know|do not know))",
    re.I,
)


def with_options_offer(text: str, lang: str = "en") -> str:
    """Anya, 22.11.2026: every question about the 12-week or the weekly goal ends with
    «Если пока не знаешь, могу предложить несколько вариантов.», and the question is
    its own paragraph (one solid block was hard to read). Not under a goal card, not
    when options are already listed; the model's own «если не знаешь…» sentence is
    replaced by the exact wording."""
    t = str(text or "").strip()
    if not t or card_keyboard(t, lang) is not None or _LIST_LINE_RE.search(t):
        return text
    offer = OPTIONS_OFFER_RU if _is_ru(lang) else OPTIONS_OFFER_EN
    paras = [p.strip() for p in re.split(r"\n\s*\n", t) if p.strip()]
    sents: list[str] = []
    for para in paras:
        if offer in para:
            continue
        sents.extend(x.strip() for x in _SENT_SPLIT_RE.split(para) if x.strip())
    sents = [x for x in sents if not _OWN_OFFER_RE.match(x)]
    q_idx = [i for i, x in enumerate(sents) if x.endswith("?")]
    if not q_idx:
        return text
    first, last = q_idx[0], q_idx[-1]
    blocks = [" ".join(sents[:first]), " ".join(sents[first:last + 1]), " ".join(sents[last + 1:])]
    return "\n\n".join(b for b in blocks if b) + "\n\n" + offer


def _offer_in_last_turn(turns: list | None, reply: str) -> None:
    """Keep the dialog history the model sees equal to what was sent."""
    if turns and isinstance(turns[-1], dict) and turns[-1].get("role") == "assistant":
        turns[-1]["content"] = reply[:2000]


def vision_choice_text(code: str, lang: str = "en") -> str:
    """Button -> the answer as if she typed it; "" for "other" and unknown codes."""
    for c, label_ru, label_en in VISION_OPTIONS:
        if c == code and c != "other":
            return label_ru if _is_ru(lang) else label_en
    return ""


def vision_other_text(lang: str = "en") -> str:
    return VISION_OTHER_RU if _is_ru(lang) else VISION_OTHER_EN


def message_vision(name: str, lang: str = "en") -> str:
    """Sync fallback for callers that cannot await. Prefer message_vision_async."""
    return f"{greeting_after_name(name, lang)}\n\n{vision_question_message(lang)}"


def _profile_chatted_today(profile: dict | None) -> bool:
    if not isinstance(profile, dict):
        return False
    last = str(profile.get("last_user_message_date") or "").strip()[:10]
    if not last:
        return False
    try:
        tz = ZoneInfo(str(profile.get("timezone") or _default_timezone(profile.get("language_code"))))
        today = datetime.now(tz).date().isoformat()
    except Exception:
        today = date.today().isoformat()
    return last == today


def _should_skip_greeting(profile: dict | None) -> bool:
    if not isinstance(profile, dict):
        return False
    if not str(profile.get("name") or "").strip():
        return False
    return _profile_chatted_today(profile)


def _is_dont_know_streak_phrase(raw: str) -> bool:
    low = re.sub(r"[^\w\s']", " ", (raw or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return False
    cores = (
        "не знаю",
        "не уверена",
        "не уверен",
        "хз",
        "без понятия",
        "нечего сказать",
        "помоги",
        "не понимаю",
        "запутал",
        "запуталась",
        "idk",
        "dont know",
        "don't know",
        "not sure",
        "no idea",
        "help me",
        "confused",
        "stuck",
    )
    if low in cores:
        return True
    # "я не знаю" / "ну не знаю пока" — иначе streak не рос, а ответ
    # на "не знаю" повторялся одним и тем же текстом.
    if len(low.split()) <= 6 and any(c in low for c in cores):
        return True
    return (
        low.startswith("не знаю")
        or low.startswith("не уверен")
        or low.startswith("i don't know")
        or low.startswith("i dont know")
    )


def _looks_like_concrete_goal(raw: str) -> bool:
    text = (raw or "").strip()
    if len(text) < 10 or _is_dont_know_streak_phrase(text):
        return False
    low = text.lower()
    markers = (
        "хочу",
        "хотел",
        "хотела",
        "цель",
        "похуд",
        "сброс",
        "набрать",
        "заработ",
        "запуск",
        "клиент",
        "кг",
        "кило",
        "руб",
        "$",
        "долл",
        "видео",
        "проект",
        "want to",
        "i want",
        "lose",
        "earn",
        "launch",
        "goal",
    )
    return any(m in low for m in markers)


def _sphere_label(sphere: str, lang: str = "en") -> str:
    ru = _is_ru(lang)
    mapping = {
        "health": ("здоровье и тело", "health and body"),
        "money": ("деньги и карьеру", "money and career"),
        "relations": ("отношения", "relationships"),
        "creative": ("творчество и проекты", "creative work"),
        "other": ("другую тему", "something else"),
    }
    pair = mapping.get(sphere, mapping["other"])
    return pair[0] if ru else pair[1]


def _update_dont_know_streak(st: dict, raw: str) -> int:
    if _is_dont_know_streak_phrase(raw):
        streak = int(st.get("dont_know_streak") or 0) + 1
    else:
        streak = 0
    st["dont_know_streak"] = streak
    return streak


async def _claude_plain_text(
    system: str,
    user_content: str,
    model_names: list[str],
    *,
    lang: str = "en",
    fallback: str = "",
    max_tokens: int = 220,
    feature: str = "onboarding",
) -> str:
    messages = [{"role": "user", "content": (user_content or "Напиши сообщение.").strip()}]

    def call() -> str:
        for mid in model_names or []:
            try:
                text = claude_generate(
                    mid,
                    _messages_with_lang(messages, lang),
                    system=_system_with_lang(system, lang),
                    max_tokens=max_tokens,
                    cache_core=True,
                    feature=feature,
                ).strip()
                text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.I).strip()
                if text:
                    return text[:2000]
            except Exception as e:
                log.warning("onboarding plain text %s: %s", mid, e)
        return (fallback or "").strip()

    return await asyncio.to_thread(call)


async def say_as_friend(
    fallback: str,
    model_names: list[str],
    lang: str = "en",
    *,
    intent: str = "",
    profile: dict | None = None,
    feature: str = "onb_say_as_friend",
) -> str:
    fb = (fallback or "").strip()
    if not fb:
        return fb
    prev_goal = ""
    name = ""
    if isinstance(profile, dict):
        prev_goal = str(
            profile.get("main_goal") or profile.get("final_goal") or ""
        ).strip()
        name = names.real_name(profile.get("name"))
    returning = bool(prev_goal)
    system = RETURNING_ONBOARDING_SYSTEM if returning else VARY_PHRASE_SYSTEM
    parts: list[str] = []
    if returning:
        parts.append(f"Имя: {name or '—'}")
        parts.append(f"Предыдущая цель: {prev_goal}")
    if intent:
        parts.append(f"Intent: {intent}")
    parts.append(f"Скажи это своими словами:\n{fb}")
    user = "\n".join(parts)
    out = await _claude_plain_text(
        system,
        user,
        model_names,
        lang=lang,
        fallback=fb,
        max_tokens=260,
        feature=feature,
    )
    return out or fb


async def generate_first_pain_question(
    name: str,
    model_names: list[str],
    lang: str = "en",
    *,
    profile: dict | None = None,
) -> str:
    n = names.real_name(name)
    if isinstance(profile, dict) and names.real_name(profile.get("name")):
        n = names.real_name(profile.get("name"))
    fallback = vision_question_message(lang)
    previous_goal = ""
    if isinstance(profile, dict):
        previous_goal = str(profile.get("main_goal") or "").strip()

    if previous_goal:
        system = (
            FIRST_PAIN_QUESTION_SYSTEM
            + "\n\n"
            + "ВАЖНО: Этот пользователь уже проходил онбординг раньше.\n"
            + f"Его предыдущая цель была: {previous_goal}\n"
            + "НЕ используй стандартные фразы первого знакомства.\n"
            + "Каждый раз формулируй вопрос немного по-другому —\n"
            + "как подруга которая продолжает разговор, а не бот который\n"
            + "запустил скрипт заново."
        )
        user = (
            f"Имя: {n or '—'}\nПредыдущая цель: {previous_goal}"
            if _is_ru(lang)
            else f"Name: {n or '-'}\nPrevious goal: {previous_goal}"
        )
        return await _claude_plain_text(
            system,
            user,
            model_names,
            lang=lang,
            fallback=fallback,
            max_tokens=120,
            feature="onb_first_pain_question",
        )

    # First meeting: fixed, proofread wording (the model kept producing odd phrasing), no Claude call.
    return fallback


async def generate_dont_know_exit(
    model_names: list[str],
    lang: str = "en",
) -> str:
    if _is_ru(lang):
        fallback = (
            "Похоже, сейчас тебе самой ещё неясно — и без этого я не смогу помочь по-настоящему. "
            "Я здесь, когда будешь готова разобраться. Напиши мне тогда."
        )
    else:
        fallback = (
            "It seems things aren't clear for you yet — and without that I can't really help. "
            "I'm here when you're ready to figure it out. Write me then."
        )
    return await _claude_plain_text(
        DONT_KNOW_EXIT_SYSTEM,
        "Напиши прощание." if _is_ru(lang) else "Write the goodbye.",
        model_names,
        lang=lang,
        fallback=fallback,
        max_tokens=180,
        feature="onb_dont_know_exit",
    )


def _parse_goal_sphere(text: str) -> str:
    low = re.sub(r"[^\w\s]", " ", (text or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    for key in ("health", "money", "relations", "creative", "other"):
        if key in low:
            return key
    return "other"


async def classify_goal_sphere(
    goal_text: str,
    model_names: list[str],
    lang: str = "en",
) -> str:
    g = (goal_text or "").strip()
    if not g:
        return "other"
    raw = await _claude_plain_text(
        GOAL_SPHERE_SYSTEM,
        f"Goal: {g}",
        model_names,
        lang="en",
        fallback="other",
        max_tokens=12,
        feature="onb_goal_sphere",
    )
    return _parse_goal_sphere(raw)


async def message_vision_async(
    name: str,
    lang: str,
    model_names: list[str],
    *,
    profile: dict | None = None,
    skip_greeting: bool | None = None,
) -> tuple[str, str]:
    """Return (user-facing message, first assistant turn for vision_turns)."""
    n = (name or "").strip() or _friend_word(lang)
    skip = (
        _should_skip_greeting(profile)
        if skip_greeting is None
        else bool(skip_greeting)
    )
    question = await generate_first_pain_question(
        n, model_names, lang, profile=profile
    )
    if skip:
        return question, question
    # Fixed greeting: the name appears once, in one message, and no extra Claude call.
    greet = greeting_after_name(n, lang)
    msg = f"{greet}\n\n{question}"
    return msg, question


async def kickoff_vision_opening(
    onboarding: dict[int, dict],
    cid: int,
    name: str,
    lang: str,
    model_names: list[str],
    *,
    profile: dict | None = None,
) -> str:
    opening, first_q = await message_vision_async(
        name, lang, model_names, profile=profile
    )
    st = onboarding.get(cid) or {}
    st["vision_turns"] = [{"role": "assistant", "content": first_q[:2000]}]
    st["dont_know_streak"] = 0
    onboarding[cid] = st
    return opening


async def build_change_goal_dialog_opening(
    profile: dict,
    lang: str,
    model_names: list[str],
    *,
    mode: str,
    previous_goal: str = "",
    user_topic: str = "",
) -> tuple[str, list[dict]]:
    """Opening for new_12w / adjust after choice. Returns (message, seed turns)."""
    name = str(profile.get("name") or "").strip() or _friend_word(lang)
    prev = (previous_goal or str(profile.get("main_goal") or "")).strip()

    if mode == "adjust_12w":
        fb = change_12w_adjust_opening(prev, lang)
        text = await say_as_friend(
            fb,
            model_names,
            lang,
            intent="adjust current 12w goal, no greeting",
            profile=profile,
        )
        return text, [{"role": "assistant", "content": text[:2000]}]

    # new_12w — ask about the new goal only; never mention the previous one
    question = await generate_first_pain_question(
        name,
        model_names,
        lang,
        profile={"name": name} if name else None,
    )
    return question, [{"role": "assistant", "content": question[:2000]}]


def greeting_returning(name: str, lang: str = "en") -> str:
    n = (name or "").strip() or _friend_word(lang)
    return ob_text("greeting_returning", lang, name=n)


def _default_timezone(lang: str | None = None) -> str:
    """Her zone until she tells it: Moscow for Russian speakers (see tz_guess)."""
    from tz_guess import bot_timezone, default_timezone

    return default_timezone(lang) if lang else bot_timezone()


def _detect_kids_from_text(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _KIDS_HINTS)


def _note_kids_from_answer(st: dict, raw: str) -> None:
    if _detect_kids_from_text(raw):
        st["has_kids"] = True


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _questions_roughly_same(a: str, b: str) -> bool:
    na = _normalize_text(a)
    nb = _normalize_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) >= 24 and shorter in longer:
        return True
    # Compare question tails after stripping soft openers
    def _core(s: str) -> str:
        s = re.sub(
            r"^(окей|ок|хорошо|поняла|понял|ясно|слушай|okay|ok|got it|right|so)[,.\s:—-]+",
            "",
            s,
        )
        return s.strip(" ?!.…")

    ca, cb = _core(na), _core(nb)
    return bool(ca and cb and (ca == cb or (len(ca) >= 20 and ca in cb) or (len(cb) >= 20 and cb in ca)))


def _assistant_same_question_streak(turns: list[dict]) -> int:
    """Trailing assistant replies that ask essentially the same question."""
    last = ""
    streak = 0
    for turn in reversed(turns):
        if turn.get("role") != "assistant":
            continue
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        if not last:
            last = content
            streak = 1
            continue
        if _questions_roughly_same(content, last):
            streak += 1
            continue
        break
    return streak


def user_wants_onboarding_pause(raw: str) -> bool:
    low = re.sub(r"[^\w\s]", " ", (raw or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return False
    exact = {
        "стоп",
        "stop",
        "хватит",
        "enough",
        "потом",
        "later",
        "отмена",
        "cancel",
        "nevermind",
        "never mind",
    }
    if low in exact:
        return True
    # Длинный ответ по делу — не просьба остановиться, даже если в нём есть «стоп» или «не сейчас».
    if len(low.split()) > 5:
        return False
    phrases = (
        "не сейчас",
        "not now",
        "maybe later",
        "another time",
        "в другой раз",
        "давай потом",
        "давай не сейчас",
        "хватит",
        "стоп",
        "stop",
    )
    padded = f" {low} "
    return any(f" {p} " in padded for p in phrases)


def onboarding_pause_message(lang: str = "en") -> str:
    if _is_ru(lang):
        return (
            "Хорошо, вернёмся к этому когда будешь готова. "
            "Просто напиши мне когда захочешь."
        )
    return (
        "Okay, we'll come back to this when you're ready. "
        "Just write me whenever you want."
    )


def _user_looks_unsure_about_goal(raw: str) -> bool:
    low = re.sub(r"\s+", " ", (raw or "").strip().lower())
    if not low:
        return False
    markers = (
        "не знаю",
        "не уверена",
        "не уверен",
        "запутал",
        "помоги",
        "не понимаю",
        "хз",
        "без понятия",
        "нечего сказать",
        "idk",
        "i don't know",
        "i dont know",
        "dont know",
        "don't know",
        "not sure",
        "no idea",
        "help me",
        "confused",
        "stuck",
    )
    return any(m in low for m in markers)


DONT_KNOW_CLARIFY_SYSTEM = """Ты Спейс. Пользователь сказал что не знает / не уверена.
Задай ОДИН другой уточняющий вопрос про её текущую жизнь —
что занимает время и энергию, что беспокоит, чего не хватает.
Примеры тона: "Что сейчас занимает больше всего твоего времени и энергии?"
НЕ предлагай списки вариантов (здоровье/деньги/отношения).
НЕ повторяй свой предыдущий вопрос если он передан ниже.
Один вопрос, 1-2 предложения. Только текст, без JSON."""


async def generate_dont_know_clarifying_question(
    turns: list[dict],
    model_names: list[str],
    lang: str = "en",
) -> str:
    prev = _last_assistant_reply(turns)
    if _is_ru(lang):
        fallback = "Что сейчас занимает больше всего твоего времени и энергии?"
    else:
        fallback = "What takes most of your time and energy right now?"
    history = _format_dialog_history(turns[-6:], lang=lang) if turns else ""
    user = (
        f"История (кратко):\n{history}\n\n"
        f"Твой предыдущий вопрос (НЕ повторяй):\n{prev or '—'}\n\n"
        "Задай другой один уточняющий вопрос."
    )
    text = await _claude_plain_text(
        DONT_KNOW_CLARIFY_SYSTEM,
        user,
        model_names,
        lang=lang,
        fallback=fallback,
        max_tokens=120,
        feature="onb_dont_know_clarify",
    )
    if prev and _questions_roughly_same(text, prev):
        text = await _claude_plain_text(
            DONT_KNOW_CLARIFY_SYSTEM,
            user
            + "\n\nКРИТИЧНО: предыдущий вопрос совпал — сформулируй СОВСЕМ другой.",
            model_names,
            lang=lang,
            fallback=fallback,
            max_tokens=120,
            feature="onb_dont_know_clarify",
        )
    if prev and _questions_roughly_same(text, prev):
        return fallback
    return text or fallback


def _switch_approach_hint(lang: str = "en") -> str:
    if _is_ru(lang):
        return (
            "Ты уже задавала похожий вопрос. Смени подход полностью: "
            "задай один совсем другой уточняющий вопрос про текущую жизнь "
            "(время, энергия, что беспокоит). Без списков вариантов. "
            "Не повторяй прошлый вопрос."
        )
    return (
        "You already asked a similar question. Switch approach completely: "
        "ask one clearly different clarifying question about her current life "
        "(time, energy, what worries her). No option lists. "
        "Do not repeat the previous question."
    )


def last_pending_question(st: dict | None) -> str:
    """Question the user still needs to answer, so a photo or voice note can repeat it."""
    if not isinstance(st, dict):
        return ""
    confirm = st.get("goal_confirm")
    if isinstance(confirm, dict):
        polished = str(confirm.get("polished") or "").strip()
        if polished:
            lang = _ob_lang(st)
            return s("goal_proposed", lang, goal=polished)
    for key in ("vision_turns", "goal_turns", "weekly_turns", "recap_turns"):
        turns = st.get(key)
        if not isinstance(turns, list):
            continue
        for turn in reversed(turns):
            if not isinstance(turn, dict) or turn.get("role") != "assistant":
                continue
            text = str(turn.get("content") or "").strip()
            if text:
                return text
    return ""


def _last_assistant_reply(turns: list[dict]) -> str:
    for turn in reversed(turns):
        if turn.get("role") == "assistant":
            return str(turn.get("content", "")).strip()
    return ""


def _bool_flag(value: object) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "да")
    return False


def _parse_json_dialog(text: str, message_key: str = "message") -> dict | None:
    cleaned = text.replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    reply = str(
        data.get(message_key) or data.get("reply") or data.get("message") or ""
    ).strip()
    if not reply:
        return None
    return data


def keep_one_question(text: str, final_question: str = "") -> str:
    """Cut an onboarding reply after its first '?' when it asks more than one.

    A reply ending with final_question (the goal card, the weekly proposal) is left
    as is, so the closing question is never cut off.
    """
    body = (text or "").strip()
    if body.count("?") <= 1:
        return body
    if final_question and body.endswith(final_question.strip()):
        return body
    cut = _first_top_level_question(body)
    if cut is not None:
        return body[: cut + 1]
    first = body.index("?")
    if body[:first].count("(") > body[:first].count(")"):
        return body[: first + 1] + ")"
    return body


def _first_top_level_question(text: str) -> int | None:
    """Index of the first '?' outside brackets and quotes, or None."""
    depth = 0
    in_guillemets = 0
    in_quotes = False
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif ch == "«":
            in_guillemets += 1
        elif ch == "»" and in_guillemets:
            in_guillemets -= 1
        elif ch in "\"“”":
            in_quotes = not in_quotes
        elif ch == "?" and not depth and not in_guillemets and not in_quotes:
            return i
    return None


_JSON_PREFILL = {"role": "assistant", "content": "{"}


def generate_json_reply(
    model_id: str,
    messages: list[dict],
    *,
    system: str,
    max_tokens: int = 400,
    feature: str = "onboarding",
    cache_dynamic: bool = False,
) -> tuple[str, str]:
    """cache_dynamic: the step's prompt is the same for everyone, cache it too.

    Call Claude with the reply prefilled with "{" so it answers in JSON.

    Returns (json_text, model_text): json_text has the "{" restored, model_text is what
    the model itself wrote. A 400 on the prefilled call is retried once without it.
    Claude 5 models reject prefill, so for them the first call already goes without it.
    """
    from claude_client import supports_prefill

    prefill = (
        bool(messages) and messages[-1].get("role") == "user" and supports_prefill(model_id)
    )
    if prefill:
        try:
            text = claude_generate(
                model_id,
                messages + [_JSON_PREFILL],
                system=system,
                max_tokens=max_tokens,
                cache_core=True,
                cache_dynamic=cache_dynamic,
                feature=feature,
            ).strip()
        except Exception as exc:
            if getattr(exc, "status_code", None) != 400:
                raise
            log.warning("json prefill rejected model=%s: %s", model_id, exc)
        else:
            return (text if text.startswith("{") else "{" + text), text
    # Without prefill the model often drops the JSON wrapper — say it explicitly.
    json_system = (
        system
        + "\n\nAnswer with the JSON object only: start with { and end with }. No text before or after it."
    )
    text = claude_generate(
        model_id,
        messages,
        system=json_system,
        max_tokens=max_tokens,
        cache_core=True,
        cache_dynamic=cache_dynamic,
        feature=f"{feature}_retry" if prefill else feature,
    ).strip()
    return text, text


def plain_text_reply(text: str, *json_keys: str) -> str:
    """Model text that skipped the JSON wrapper but is still a usable reply, else ""."""
    body = (text or "").strip()
    if not body or body.startswith(("{", "```")):
        return ""
    # prose followed by a JSON block (29.11.2026: the code leaked into a message): keep the prose
    for cut in ("```", '{"message"', "{\n"):
        if cut in body:
            body = body.split(cut, 1)[0].strip()
    if any(key in body for key in json_keys):
        return ""
    return body


def _parse_vision_dialog_json(text: str) -> dict | None:
    data = _parse_json_dialog(text)
    if not data:
        return None
    reply = str(data.get("message") or data.get("reply") or "").strip()
    if not reply:
        return None
    return {
        "message": reply,
        "ready_for_goal": _bool_flag(data.get("ready_for_goal")),
    }


def _parse_weekly_change_json(text: str) -> dict | None:
    data = _parse_json_dialog(text)
    if not data:
        return None
    reply = str(data.get("message") or data.get("reply") or "").strip()
    if not reply:
        return None
    ready = _bool_flag(data.get("ready")) or _bool_flag(data.get("goal_ready"))
    return {
        "message": reply,
        "ready": ready,
        "weekly_goal": str(data.get("weekly_goal") or data.get("goal") or "").strip(),
    }


def _parse_goal_dialog_json(text: str) -> dict | None:
    data = _parse_json_dialog(text)
    if not data:
        return None
    reply = str(data.get("message") or data.get("reply") or "").strip()
    if not reply:
        return None
    ready = _bool_flag(data.get("ready")) or _bool_flag(data.get("goal_ready"))
    return {
        "message": reply,
        "ready": ready,
        "goal": str(data.get("goal", "")).strip(),
    }


def _collect_vision_from_turns(turns: list[dict]) -> str:
    parts = [
        str(t.get("content", "")).strip()
        for t in turns
        if t.get("role") == "user" and str(t.get("content", "")).strip()
    ]
    return "\n\n".join(parts)[:4000]


def start_goal_dialog_after_dig(st: dict, vision_turns: list[dict]) -> None:
    """Move from the dig stage to the goal dialog, keeping the draft she answers to."""
    st["vision"] = _collect_vision_from_turns(vision_turns)
    st["step"] = OB_GOAL_DIALOG
    draft = _last_assistant_reply(vision_turns)
    st["goal_turns"] = [{"role": "assistant", "content": draft[:2000]}] if draft else []
    st["dont_know_streak"] = 0


def _fallback_vision_reply(turns: list[dict], lang: str = "en") -> dict:
    # Dig-phase fallback only — never vision_detail_fallback / vision_ready
    # (old "day vision" onboarding templates).
    if _is_ru(lang):
        msg = "Расскажи подробнее, что ты имеешь в виду?"
    else:
        msg = "Tell me a bit more about what you mean."
    return {"message": msg, "ready_for_goal": False}


def _format_dialog_history(
    turns: list[dict], *, exclude_last: bool = False, lang: str = "en"
) -> str:
    use_turns = turns[:-1] if exclude_last and turns else turns
    lines: list[str] = []
    user_lbl = s("dialog_user", lang)
    space_lbl = s("dialog_space", lang)
    for t in use_turns:
        if t.get("role") not in ("user", "assistant"):
            continue
        content = str(t.get("content", "")).strip()
        if not content:
            continue
        label = user_lbl if t.get("role") == "user" else space_lbl
        lines.append(f"{label}: {content}")
    return "\n".join(lines)[:4000] if lines else s("dialog_start", lang)


def _fallback_goal_reply(turns: list[dict], lang: str = "en") -> dict:
    user_texts = [t["content"] for t in turns if t["role"] == "user"]
    last = (user_texts[-1] if user_texts else "").strip()
    if len(user_texts) >= 3 and len(last) >= 20:
        return {
            "message": s("goal_proposed", lang, goal=last),
            "ready": False,
            "goal": "",
        }
    return {
        "message": s("goal_detail_fallback", lang),
        "ready": False,
        "goal": "",
    }


async def _extract_name(
    user_message: str,
    model_names: list[str],
    *,
    lang: str = "en",
) -> str:
    raw = (user_message or "").strip()
    if not raw:
        return _friend_word(lang)
    prompt = NAME_EXTRACT_PROMPT.format(
        user_message=raw.replace('"', "'")[:500],
    )
    name_system = s("name_extract_system", lang)

    # Pulling a name out of a short reply is easy: the cheap model first, the main one if
    # it fails. Checked on 12 replies (22.11.2026): same names as the main model.
    from claude_client import schedule_model_chain

    def call() -> str:
        for mid in schedule_model_chain(model_names):
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": _user_content_with_lang(prompt, lang)}],
                    system=_system_with_lang(name_system, lang),
                    max_tokens=60,
                    cache_core=True,
                    feature="onb_extract_name",
                ).strip()
                if text:
                    name = text.strip().strip('"').strip("'").strip(".")[:120]
                    if _NO_NAME_RE.search(name) or len(name.split()) > 3:
                        return ""  # the model said there is no name (21.11.2026: "No name found")
                    if name:
                        return name
            except Exception as e:
                log.warning("extract_name %s: %s", mid, e)
        parts = [p for p in raw.split() if p.strip()]
        if parts and not raw.rstrip().endswith("?"):
            return parts[-1][:120]
        return ""

    return await asyncio.to_thread(call)


async def _claude_vision_dialog(
    vision_turns: list[dict],
    model_names: list[str],
    *,
    extra_user_hint: str = "",
    lang: str = "en",
    system_prompt: str | None = None,
) -> dict:
    messages = [
        {"role": t["role"], "content": t["content"]}
        for t in vision_turns
        if t.get("role") in ("user", "assistant") and t.get("content")
    ]
    if extra_user_hint:
        messages.append({"role": "user", "content": extra_user_hint})

    final_question = s("goal_final_question", lang)
    system = (system_prompt or WHY_DIG_SYSTEM).replace("{final_question}", final_question)

    def call() -> dict:
        for mid in model_names:
            try:
                text, model_text = generate_json_reply(
                    mid,
                    _messages_with_lang(messages, lang),
                    # the whole step prompt is the same for everyone: cached as shared
                    system=_system_with_lang(system, lang) + SHARED_MARKER,
                    feature="onb_why_dig",
                )
                parsed = _parse_vision_dialog_json(text)
                if parsed:
                    parsed["message"] = keep_one_question(parsed["message"], final_question)
                    return parsed
                log.warning("vision_dialog bad JSON model=%s raw=%s", mid, text[:400])
                plain = plain_text_reply(model_text, "ready_for_goal")
                if plain:
                    # Plain text that ends with the card question is the goal card.
                    return {
                        "message": keep_one_question(plain, final_question),
                        "ready_for_goal": final_question.rstrip("?") in plain,
                    }
            except Exception as e:
                log.warning("vision_dialog %s: %s", mid, e, exc_info=True)
        return _fallback_vision_reply(vision_turns, lang)

    return await asyncio.to_thread(call)


def _parse_weekly_recap_json(text: str) -> dict | None:
    parsed = _parse_json_dialog(text, "message")
    if not parsed:
        return None
    return {
        "message": str(parsed.get("message") or "").strip(),
        "ready": _bool_flag(parsed.get("ready")),
    }


async def _claude_weekly_recap_dialog(
    turns: list[dict],
    model_names: list[str],
    *,
    profile: dict,
    week_number: int,
    week_context: str,
    lang: str = "en",
    extra_user_hint: str = "",
) -> dict:
    messages = [
        {"role": t["role"], "content": t["content"]}
        for t in turns
        if t.get("role") in ("user", "assistant") and t.get("content")
    ]
    if extra_user_hint:
        messages.append({"role": "user", "content": extra_user_hint})

    name = names.real_name(profile.get("name")) or ("не указано" if _is_ru(lang) else "not given")
    system = _system_with_lang(
        WEEKLY_RECAP_DIALOG_SYSTEM.format(
            name=name,
            weekly_goal=str(profile.get("weekly_goal") or ("не указана" if _is_ru(lang) else "not set")),
            main_goal=str(profile.get("main_goal") or ("не указана" if _is_ru(lang) else "not set")),
            week_number=max(1, int(week_number)),
            week_context=week_context or ("мало записей" if _is_ru(lang) else "few notes"),
        ),
        lang,
    )

    def call() -> dict:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    _messages_with_lang(messages, lang),
                    system=system,
                    max_tokens=400,
                    cache_core=True,
                    feature="weekly_recap_dialog",
                ).strip()
                parsed = _parse_weekly_recap_json(text)
                if parsed:
                    return parsed
                log.warning("weekly_recap bad JSON model=%s raw=%s", mid, text[:400])
            except Exception as e:
                log.warning("weekly_recap %s: %s", mid, e, exc_info=True)
        ask = (
            "What felt like the main win this week — and what didn't work?"
            if not _is_ru(lang)
            else "Что было главной победой на этой неделе — и что не сработало?"
        )
        return {"message": ask, "ready": False}

    return await asyncio.to_thread(call)


async def _claude_change_weekly_dialog(
    turns: list[dict],
    model_names: list[str],
    *,
    main_goal: str,
    extra_user_hint: str = "",
    lang: str = "en",
) -> dict:
    messages = [
        {"role": t["role"], "content": t["content"]}
        for t in turns
        if t.get("role") in ("user", "assistant") and t.get("content")
    ]
    if extra_user_hint:
        messages.append({"role": "user", "content": extra_user_hint})

    mg = main_goal or ("не указана" if _is_ru(lang) else "not specified")
    system = _system_with_lang(
        CHANGE_WEEKLY_GOAL_SYSTEM.format(main_goal=mg), lang
    )

    def call() -> dict:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    _messages_with_lang(messages, lang),
                    system=system,
                    max_tokens=400,
                    cache_core=True,
                    feature="change_weekly_dialog",
                ).strip()
                parsed = _parse_weekly_change_json(text)
                if parsed:
                    return parsed
                log.warning("change_weekly bad JSON model=%s raw=%s", mid, text[:400])
            except Exception as e:
                log.warning("change_weekly %s: %s", mid, e, exc_info=True)
        last_user = ""
        for t in reversed(turns):
            if t.get("role") == "user":
                last_user = str(t.get("content", "")).strip()
                break
        if len(last_user) >= 8:
            msg_saved = (
                "Saved — sounds specific."
                if not _is_ru(lang)
                else "Записала — звучит конкретно."
            )
            return {
                "message": msg_saved,
                "ready": True,
                "weekly_goal": last_user[:2000],
            }
        ask = (
            "What do you want to do this week — in one sentence?"
            if not _is_ru(lang)
            else "Что именно хочешь сделать на этой неделе — одним предложением?"
        )
        return {
            "message": ask,
            "ready": False,
            "weekly_goal": "",
        }

    return await asyncio.to_thread(call)


def _is_goal_confirm_yes(raw: str) -> bool:
    low = re.sub(r"[^\w\s]", " ", (raw or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return False
    if low in _GOAL_CONFIRM_YES:
        return True
    first, _, rest = low.partition(" ")
    # "да" / "да, верно" — but not "давай подумаем"
    if first in ("да", "ага", "угу", "yes", "ок", "окей", "yeah", "yep"):
        if not rest:
            return True
        words = rest.split()
        if any(
            w in rest for w in ("верно", "подходит", "соглас", "точно", "именно")
        ) or "ок" in words:
            return True
        # "да и смайлик ракеты": a short add-on without a correction is still a yes.
        corrections = {
            "но", "не", "нет", "только", "лучше", "убери", "давай", "другое", "другую",
            "иначе", "подожди", "стоп", "but", "not", "no", "only", "other", "wait",
        }
        return len(words) <= 5 and not (set(words) & corrections) and not any(
            w.startswith(("измен", "помен", "исправ", "переп", "change", "fix")) for w in words
        )
    return any(w in low for w in ("верно", "подходит", "согласна", "записывай", "запиши"))


_EMOJI_WORDS = (
    ("ракет", "🚀"), ("rocket", "🚀"),
    ("сердеч", "💚"), ("heart", "💚"),
    ("звезд", "⭐"), ("звёзд", "⭐"), ("star", "⭐"),
    ("огон", "🔥"), ("огн", "🔥"), ("fire", "🔥"),
    ("искр", "✨"), ("sparkle", "✨"),
    ("цвет", "🌸"), ("flower", "🌸"),
    ("денег", "💰"), ("деньг", "💰"), ("money", "💰"),
)


def _requested_emoji(raw: str) -> str:
    """Emoji she asked to add ("да и смайлик ракеты"), or ''."""
    low = (raw or "").lower()
    if not any(w in low for w in ("смайл", "эмодз", "эмоджи", "значок", "emoji", "smiley")):
        return ""
    for word, emoji in _EMOJI_WORDS:
        if word in low:
            return emoji
    return ""


def wants_weekly_only_change(raw: str) -> bool:
    """'Keep the 12-week goal, change only this week's goal.'"""
    low = (raw or "").lower()
    keep = any(
        w in low
        for w in (
            "оставим", "оставь", "оставляем", "оставить", "не меняем", "не меняй",
            "та же цель", "уже есть", "keep", "same goal", "already have",
        )
    )
    return keep and any(w in low for w in ("недел", "week"))


_POLISH_META_MARKERS = (
    "формулировк", "не содержит", "придумыва", "шлифовать", "напиши", "цели нет",
    "нет цели", "не указан", "doesn't contain", "does not contain", "no goal",
    "please write", "i won't", "i will not", "nothing to polish",
)


def same_goal_text(a: str, b: str) -> bool:
    """Same goal apart from case, punctuation, emoji and spacing."""
    def norm(t: str) -> str:
        t = re.sub(r"[^\w\s]", " ", (t or "").casefold().replace("ё", "е"))
        return re.sub(r"\s+", " ", t).strip()
    na, nb = norm(a), norm(b)
    return bool(na) and na == nb


def _polish_looks_like_meta(text: str) -> bool:
    """The model talked about the request instead of returning a goal."""
    low = (text or "").lower()
    return any(m in low for m in _POLISH_META_MARKERS)


def _is_goal_confirm_no(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if not low:
        return False
    return any(low.startswith(w) or w in low for w in _GOAL_CONFIRM_NO)


async def _polish_goal(
    raw_goal: str,
    goal_type: str,
    model_names: list[str],
    *,
    lang: str = "en",
) -> str:
    raw = (raw_goal or "").strip()
    if not raw:
        return ""
    prompt = goal_polish_prompt_template(lang).format(
        raw_goal=raw.replace('"', "'")[:1500],
        goal_type=_goal_type_label(goal_type, lang),
    )

    polish_system = (
        "Return only the polished goal text, no quotes or explanations."
        if not _is_ru(lang)
        else "Верни только отшлифованную цель, без кавычек и пояснений."
    )

    def call() -> str:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": _user_content_with_lang(prompt, lang)}],
                    system=_system_with_lang(polish_system, lang),
                    max_tokens=220,
                    cache_core=True,
                    feature="onb_polish_goal",
                ).strip()
                if text:
                    if _polish_looks_like_meta(text):
                        log.warning("polish_goal meta reply model=%s: %s", mid, text[:200])
                        return ""
                    return text.strip().strip('"').strip()[:2000]
            except Exception as e:
                log.warning("polish_goal %s: %s", mid, e)
        return raw[:2000]

    return await asyncio.to_thread(call)


async def _propose_goal_confirm(
    msg,
    st: dict,
    *,
    field: str,
    raw: str,
    goal_type: str,
    model_names: list[str],
    after: str,
    fallback: str = "",
) -> None:
    bot = msg.get_bot()
    async with typing_while(bot, msg.chat_id):
        polished = await _polish_goal(
            raw, goal_type, model_names, lang=_ob_lang(st)
        )
    if not polished.strip():
        polished = (fallback or raw or "").strip()[:2000]
    st["goal_confirm"] = {
        "field": field,
        "polished": polished,
        "raw": (raw or "").strip()[:2000],
        "after": after,
        "goal_type": goal_type,
    }
    lang = _ob_lang(st)
    polished_s = polished.strip()
    if goal_type == GOAL_TYPE_WEEKLY:
        confirm_msg = _weekly_confirmation_text(polished_s, lang)
    else:
        confirm_msg = _confirmation_text(polished_s, lang)
    await msg.reply_text(confirm_msg, reply_markup=card_keyboard(confirm_msg, lang))


async def _complete_change_weekly_from_dialog(
    msg,
    context: ContextTypes.DEFAULT_TYPE,
    cid: int,
    st: dict,
    onboarding: dict[int, dict],
    user_profiles: dict[str, dict],
    weekly_goal: str,
    model_names: list[str],
) -> None:
    lang = _ob_lang(st)
    weekly = (weekly_goal or "").strip()
    from_week_start = bool(st.get("from_week_start"))
    await _finish_change_weekly(cid, weekly, user_profiles, onboarding)
    prof = user_profiles.get(str(cid)) or db.get_profile(cid) or {}
    after_cb = context.bot_data.get("after_weekly_goal_saved")
    if after_cb:
        done_msg = await after_cb(
            context.bot,
            cid,
            prof,
            model_names,
            weekly,
            from_week_start,
        )
    else:
        done_msg = ob_text("weekly_saved", lang, weekly=weekly)
    if done_msg:
        await msg.reply_text(done_msg)


async def _finish_change_weekly(
    cid: int,
    new_weekly: str,
    user_profiles: dict[str, dict],
    onboarding: dict[int, dict],
) -> str:
    weekly = new_weekly.strip()
    profile = db.update_profile(
        cid,
        {
            "weekly_goal": weekly[:2000],
            "weekly_score": 0,
        },
    )
    user_profiles[str(cid)] = profile
    onboarding.pop(cid, None)
    lang = _ob_lang(profile=profile)
    return ob_text("weekly_saved", lang, weekly=weekly)


async def _dispatch_goal_confirm_after(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    cid: int,
    st: dict,
    onboarding: dict[int, dict],
    histories: dict[int, list],
    user_profiles: dict[str, dict],
    subscribers: set[int],
    model_names: list[str],
    after: str,
) -> None:
    msg = update.message
    if not msg:
        return

    if after == "main_to_weekly" and st.get("fe"):
        async with typing_while(context.bot, cid):
            await fe.start(context.bot, cid, st, model_names, _ob_lang(st))
        return

    if after == "main_to_weekly":
        st["step"] = OB_WEEKLY_TACTICS
        if st.get("weekly_turns"):
            return
        main = str(st.get("main_goal") or "").strip()
        lang = _ob_lang(st)
        await msg.reply_text(ob_text("main_to_weekly", lang))
        await _start_weekly_tactics_dialog(msg, st, model_names)
        return

    if after == "weekly_to_morning":
        st["step"] = OB_MORNING_TIME
        lang = _ob_lang(st)
        await msg.reply_text(time_pick_question(lang), reply_markup=time_pick_keyboard(lang))
        return

    if after == "finish_weekly":
        weekly = str(st.get("weekly_goal") or "").strip()
        from_week_start = bool(st.get("from_week_start"))
        await _finish_change_weekly(cid, weekly, user_profiles, onboarding)
        prof = user_profiles.get(str(cid)) or db.get_profile(cid) or {}
        after_cb = context.bot_data.get("after_weekly_goal_saved")
        if after_cb:
            done_msg = await after_cb(
                context.bot,
                cid,
                prof,
                model_names,
                weekly,
                from_week_start,
            )
        else:
            done_msg = ob_text("weekly_saved", _ob_lang(st), weekly=weekly)
        if done_msg:
            await msg.reply_text(done_msg)
        return

    if after == "finish_12w":
        done_msg = await _finish_change_12w(cid, st, user_profiles, onboarding)
        await msg.reply_text(done_msg)
        return

    if after == "finish_reengagement":
        done_msg = await _finish_reengagement(
            cid, st, user_profiles, onboarding, subscribers
        )
        await msg.reply_text(done_msg)
        return

    log.warning("unknown goal_confirm after=%s cid=%s", after, cid)


async def _finish_change_12w(
    cid: int,
    st: dict,
    user_profiles: dict[str, dict],
    onboarding: dict[int, dict],
) -> str:
    fields = profile_patch_for_new_cycle(st)
    main_goal = str(fields.get("main_goal") or "")
    weekly_goal = str(fields.get("weekly_goal") or "")
    # current_week alone is recomputed from cycle_start_date by the scheduler, so the
    # new program also needs a new start date (week 1 from today).
    current = user_profiles.get(str(cid)) or db.get_profile(cid) or {}
    old_goal = str(current.get("main_goal") or current.get("final_goal") or "")
    if old_goal and same_goal_text(old_goal, main_goal):
        # Same 12-week goal (maybe a new emoji or punctuation): keep the program's week.
        for key in ("current_week", "weekly_score"):
            fields.pop(key, None)
        log.info("12w goal unchanged, cycle kept cid=%s", cid)
    else:
        fields.update(new_cycle_fields(current, db._profile_local_today(current)))
    profile = db.update_profile(cid, fields)
    user_profiles[str(cid)] = profile
    onboarding.pop(cid, None)
    lang = _ob_lang(st, profile)
    return ob_text(
        "finish_12w",
        lang,
        main=main_goal,
        weekly=weekly_goal,
    )


def start_reengagement_goal(
    onboarding: dict[int, dict],
    cid: int,
    profile: dict,
) -> None:
    lang = _ob_lang(profile=profile)
    onboarding[cid] = {
        "step": OB_REENGAGE_GOAL,
        "reengagement": True,
        "lang": lang,
        "language_code": lang,
        "goal_turns": [],
        "weekly_turns": [],
        "main_goal": str(profile.get("main_goal") or profile.get("final_goal") or "").strip(),
    }


async def _finish_reengagement(
    cid: int,
    st: dict,
    user_profiles: dict[str, dict],
    onboarding: dict[int, dict],
    subscribers: set[int],
) -> str:
    main_goal = str(st.get("main_goal") or "").strip()
    weekly_goal = str(st.get("weekly_goal") or "").strip()
    profile = user_profiles.get(str(cid)) or db.get_profile(cid) or {}
    tz_name = str(profile.get("timezone") or "Asia/Ho_Chi_Minh")
    try:
        today_iso = datetime.now(ZoneInfo(tz_name)).date().isoformat()
    except Exception:
        today_iso = date.today().isoformat()
    fields: dict = {
        "main_goal": main_goal[:2000],
        "weekly_goal": weekly_goal[:2000],
        "raw_goal": main_goal[:2000],
        "final_goal": main_goal[:2000],
        "daily_enabled": True,
        "last_user_message_date": today_iso,
        "reengagement_sent_date": "",
    }
    db.save_subscriber(cid, True)
    subscribers.add(cid)
    profile = db.update_profile(cid, fields)
    user_profiles[str(cid)] = profile
    onboarding.pop(cid, None)
    lang = _ob_lang(st, profile)
    return ob_text(
        "reengagement_goal_saved",
        lang,
        main=main_goal,
        weekly=weekly_goal,
    )


async def _claude_goal_dialog(
    goal_turns: list[dict],
    model_names: list[str],
    *,
    vision: str = "",
    extra_user_hint: str = "",
    lang: str = "en",
    prior_dialog: str = "",
) -> dict:
    messages = [
        {"role": t["role"], "content": t["content"]}
        for t in goal_turns
        if t.get("role") in ("user", "assistant") and t.get("content")
    ]
    if extra_user_hint:
        messages.append({"role": "user", "content": extra_user_hint})

    dialog_history = _format_dialog_history(goal_turns, exclude_last=True, lang=lang)
    vision_label = (vision or s("not_specified", lang)).strip()[:2000]
    prior = (prior_dialog or "").strip() or ("нет" if _is_ru(lang) else "none")
    system = _system_with_lang(
        GOAL_DIALOG_SYSTEM.format(
            vision=vision_label,
            dialog_history=dialog_history,
            prior_dialog=prior[:2000],
            final_question=s("goal_final_question", lang),
        ),
        lang,
    )

    def call() -> dict:
        for mid in model_names:
            try:
                text, model_text = generate_json_reply(
                    mid,
                    _messages_with_lang(messages, lang),
                    system=system,
                    feature="onb_goal_dialog",
                )
                parsed = _parse_goal_dialog_json(text)
                if parsed:
                    parsed["message"] = keep_one_question(
                        parsed["message"], s("goal_final_question", lang)
                    )
                    return parsed
                log.warning("goal_dialog bad JSON model=%s raw=%s", mid, text[:400])
                plain = plain_text_reply(model_text, '"ready"', '"goal"')
                if plain:
                    return {
                        "message": keep_one_question(plain, s("goal_final_question", lang)),
                        "ready": False,
                        "goal": "",
                    }
            except Exception as e:
                log.warning("goal_dialog %s: %s", mid, e, exc_info=True)
        return _fallback_goal_reply(goal_turns, lang)

    return await asyncio.to_thread(call)


def _fallback_weekly_tactics_reply(
    turns: list[dict],
    *,
    main_goal: str,
    user_message: str,
    lang: str = "en",
) -> dict:
    last_user = (user_message or "").strip()
    default_g = ob_text("default_goal", lang)
    if not last_user:
        g = (main_goal or default_g)[:80]
        if _is_ru(lang):
            msg = (
                f"Что хочешь сделать на этой неделе чтобы приблизиться к «{g}»? "
                f"Можно: собрать первых тестировщиков / настроить оплату / "
                f"запустить первый контент. Или предложи своё."
            )
        else:
            msg = (
                f"What do you want to do this week to move toward «{g}»? "
                f"Examples: recruit first testers / set up payments / ship first content — "
                f"or suggest your own."
            )
        return {"message": msg, "ready": False, "weekly_goal": ""}
    if len(last_user) >= 12:
        if _is_ru(lang):
            msg = (
                f"Окей, как поймёшь что «{last_user[:80]}» на этой неделе выполнено?"
            )
        else:
            msg = (
                f"How will you know «{last_user[:80]}» is done by the end of this week?"
            )
        return {"message": msg, "ready": False, "weekly_goal": ""}
    return {
        "message": ob_text("weekly_dialog_fallback", lang),
        "ready": False,
        "weekly_goal": "",
    }


async def _claude_weekly_tactics_dialog(
    weekly_turns: list[dict],
    model_names: list[str],
    *,
    main_goal: str,
    user_message: str,
    extra_user_hint: str = "",
    lang: str = "en",
) -> dict:
    messages = [
        {"role": t["role"], "content": t["content"]}
        for t in weekly_turns
        if t.get("role") in ("user", "assistant") and t.get("content")
    ]
    # Claude needs at least one message — add system instruction as user message if empty
    if not messages:
        if _is_ru(lang):
            seed = (
                f"Спроси, что она сама хочет сделать на этой неделе для цели: {main_goal}"
            )
        else:
            seed = (
                f"Ask what she herself wants to get done this week for this goal: {main_goal}"
            )
        messages = [{"role": "user", "content": seed}]
    if extra_user_hint:
        messages.append({"role": "user", "content": extra_user_hint})

    dialog_history = _format_dialog_history(weekly_turns, exclude_last=True, lang=lang)
    if dialog_history == s("dialog_start", lang):
        dialog_history = ""
    mg = (main_goal or s("not_specified", lang)).strip()[:2000]
    system = _system_with_lang(
        WEEKLY_TACTICS_DIALOG_SYSTEM.format(
            main_goal=mg,
            user_message=(user_message or "").strip()[:2000] or "",
            dialog_history=dialog_history,
            confirm_question=s("weekly_confirm_question", lang),
        ),
        lang,
    )

    def call() -> dict:
        for mid in model_names:
            try:
                text, model_text = generate_json_reply(
                    mid,
                    _messages_with_lang(messages, lang),
                    system=system,
                    feature="onb_weekly_tactics",
                )
                parsed = _parse_weekly_change_json(text)
                if parsed:
                    parsed["message"] = keep_one_question(
                        parsed["message"], s("weekly_confirm_question", lang)
                    )
                    return parsed
                log.warning("weekly_tactics_dialog bad JSON model=%s raw=%s", mid, text[:400])
                plain = plain_text_reply(model_text, '"ready"', '"weekly_goal"')
                if plain:
                    return {
                        "message": keep_one_question(plain, s("weekly_confirm_question", lang)),
                        "ready": False,
                        "weekly_goal": "",
                    }
            except Exception as e:
                log.warning("weekly_tactics_dialog %s: %s", mid, e, exc_info=True)
        log.error(
            "weekly_tactics_dialog: all models failed, using fallback. main_goal=%s",
            (main_goal or "")[:100],
        )
        return _fallback_weekly_tactics_reply(
            weekly_turns,
            main_goal=main_goal,
            user_message=user_message,
            lang=lang,
        )

    return await asyncio.to_thread(call)


async def _start_weekly_tactics_dialog(
    msg,
    st: dict,
    model_names: list[str],
) -> None:
    lang = _ob_lang(st)
    # Fixed question mid-conversation: no greeting, no Claude call.
    reply = ob_text("weekly_dialog_opening", lang)
    st["weekly_turns"] = [{"role": "assistant", "content": reply}]
    await msg.reply_text(reply)


def parse_time_nl(raw: str, context: str = "morning") -> str | None:
    """Parse natural-language time. context: 'morning' or 'evening'."""
    text = (raw or "").strip().lower()
    if not text:
        return None

    ctx = context if context in ("morning", "evening") else "morning"

    def fmt(h: int, mi: int = 0) -> str | None:
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return f"{h:02d}:{mi:02d}"
        return None

    def resolve_ambiguous(h: int, mi: int = 0) -> str | None:
        if ctx == "evening":
            if 1 <= h <= 11:
                return fmt(h + 12, mi)
            return fmt(h, mi)
        if 1 <= h <= 12:
            return fmt(h, mi)
        return fmt(h, mi)

    def resolve_marked(h: int, mi: int, marker: str | None) -> str | None:
        mk = (marker or "").strip()
        if mk in ("утра", "утром"):
            return fmt(h, mi)
        if mk in ("вечера", "вечером", "ночи", "ночью"):
            if 1 <= h <= 11:
                return fmt(h + 12, mi)
            return fmt(h, mi)
        return resolve_ambiguous(h, mi)

    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        return fmt(h, mi)

    m = re.search(r"(\d{1,2})\s*:\s*(\d{2})", text)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        return fmt(h, mi)

    # «21 40», «21-40», «21ч40», «в 9 30»: people often skip the colon (21.11: «В 21 40»
    # was not understood and dropped her out of onboarding at the last question)
    m = re.fullmatch(r"(?:в\s+)?(\d{1,2})(?:\s*[:.\-ч]\s*(\d{2})|\s+(\d{2}))?", text)
    if m:
        h = int(m.group(1))
        mi = int(m.group(2) or m.group(3) or 0)
        return resolve_ambiguous(h, mi)

    m = re.search(
        r"(?:в\s+)?(\d{1,2})(?:\s*[:.\-ч]\s*(\d{2})|\s+(\d{2})(?!\d))?\s*(утра|утром|вечера|вечером|ночи|ночью|час|часов)?",
        text,
    )
    if m:
        h = int(m.group(1))
        mi = int(m.group(2) or m.group(3) or 0)
        marker = m.group(4)
        if marker in ("утра", "утром", "вечера", "вечером", "ночи", "ночью"):
            return resolve_marked(h, mi, marker)
        return resolve_ambiguous(h, mi)

    for word, hour in _WORD_HOURS.items():
        if re.search(rf"\b{word}\b", text):
            mi = 30 if "половин" in text else 0
            marker = None
            if re.search(r"(утра|утром)", text):
                marker = "утра"
            elif re.search(r"(вечера|вечером|ночи|ночью)", text):
                marker = "вечера"
            if "половин" in text and "девят" in text:
                return "09:30"
            if marker:
                return resolve_marked(hour, mi, marker)
            return resolve_ambiguous(hour, mi)

    evening_word = bool(re.search(r"(вечера|вечером|ночи|ночью)", text)) or (
        ctx == "evening" and not re.search(r"(утра|утром)", text)
    )
    if "полдевят" in text or "пол 9" in text:
        return "20:30" if evening_word else "08:30"
    if "полдесят" in text or "пол 10" in text:
        return "21:30" if evening_word else "09:30"

    return None


def _strange_morning(hm: str) -> bool:
    """«2» or «22» for the morning: asked once more before it is saved (23.11.2026)."""
    return hm < "04:00" or hm >= "15:00"


def _is_weekly_goal_agreement(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if not low:
        return False
    if low in _WEEKLY_GOAL_AGREE or low.startswith("да"):
        return True
    return any(w in low for w in ("подходит", "давай", "соглас", "окей", "беру", "возьму"))


def _is_weekly_goal_disagreement(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if not low:
        return False
    return any(low.startswith(w) or w in low for w in _WEEKLY_GOAL_DISAGREE)


def _pick_weekly_tactic_from_reply(raw: str, options: str) -> str:
    text = (raw or "").strip()
    low = text.lower()
    parts = [p.strip() for p in re.split(r"\s*/\s*", options or "") if p.strip()]
    if not parts:
        return text[:2000]
    if re.search(r"\b1\b|перв|вариант\s*1", low) and len(parts) >= 1:
        return parts[0][:2000]
    if re.search(r"\b2\b|втор|вариант\s*2", low) and len(parts) >= 2:
        return parts[1][:2000]
    if re.search(r"\b3\b|трет|вариант\s*3", low) and len(parts) >= 3:
        return parts[2][:2000]
    for part in parts:
        if part.lower() in low or low in part.lower():
            return part[:2000]
    if _is_weekly_goal_agreement(raw) and parts:
        return parts[0][:2000]
    return text[:2000]


def looks_like_time_update_request(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if not low:
        return False
    if any(
        p in low
        for p in (
            "обновить время",
            "изменить время",
            "поменять время",
            "сменить время",
            "утреннее время",
            "вечернее время",
            "время утр",
            "время вечер",
            "поменять утро",
            "поменять вечер",
        )
    ):
        return True
    if "время" in low and any(
        v in low for v in ("обнов", "измен", "помен", "смен", "настро", "постав")
    ):
        return True
    if ("утр" in low or "вечер" in low) and any(
        v in low for v in ("обнов", "измен", "помен", "смен", "время")
    ):
        return True
    return False


def _mini_app_reply_markup(
    context: ContextTypes.DEFAULT_TYPE,
    lang: str = "en",
    cid: int | None = None,
) -> InlineKeyboardMarkup:
    base = str(context.bot_data.get("mini_app_url") or os.getenv("MINI_APP_URL") or "").strip()
    if not base:
        base = "https://spicespace-production.up.railway.app/webapp"
    if cid is not None:
        url = mini_app_webapp_url(base, cid, lang)
    else:
        root = base.rstrip("/")
        if not root.endswith("/webapp"):
            root = f"{root}/webapp"
        lang_q = "ru" if _is_ru(lang) else "en"
        url = f"{root}/?lang={lang_q}"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                open_spicespace_button_label(lang),
                web_app=WebAppInfo(url=url),
            )
        ],
    ])


async def _reply_time_update_via_miniapp(
    msg,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str = "en",
) -> None:
    cid = msg.chat_id if msg else None
    await msg.reply_text(
        ob_text("time_update_miniapp", lang),
        reply_markup=_mini_app_reply_markup(
            context, lang, cid=cid if cid is not None else None
        ),
    )


def looks_like_restart_onboarding(raw: str) -> bool:
    if looks_like_time_update_request(raw):
        return False
    low = (raw or "").strip().lower()
    return any(
        w in low
        for w in (
            "обнов",
            "обновить",
            "заново",
            "сначала",
            "профиль",
            "перезап",
            "изменить профиль",
            "новый профиль",
            "цели",
            "цель",
            "настроить",
            "онбординг",
            "restart",
            "setup",
            "goals",
        )
    )


def looks_like_just_chat(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if looks_like_restart_onboarding(raw):
        return False
    return any(
        w in low
        for w in (
            "поговор",
            "просто",
            "давай",
            "не надо",
            "не хочу обнов",
            "продолж",
            "поболта",
        )
    )


def profile_has_main_goal(prof: dict | None) -> bool:
    if not isinstance(prof, dict):
        return False
    goal = str(
        prof.get("main_goal")
        or prof.get("final_goal")
        or prof.get("raw_goal")
        or ""
    ).strip()
    return bool(goal)


def profile_onboarding_complete(prof: dict | None) -> bool:
    """True only after full flow: name, 12w goal, week 1 goal, cycle start (times saved)."""
    if not isinstance(prof, dict):
        return False
    if not str(prof.get("name") or "").strip():
        return False
    if not profile_has_main_goal(prof):
        return False
    if not str(prof.get("weekly_goal") or "").strip():
        return False
    if not str(prof.get("cycle_start_date") or "").strip():
        return False
    return True


def start_resume_incomplete_onboarding(
    onboarding: dict[int, dict],
    cid: int,
    prof: dict,
    lang: str = "en",
) -> str:
    """
    Resume setup for a partial profile. Returns resume kind:
    vision | weekly | morning | complete
    """
    lc = str(lang or prof.get("language_code") or "en")
    name = str(prof.get("name") or "").strip()

    if not profile_has_main_goal(prof):
        start_reonboarding(onboarding, cid, name, lc)
        return "vision"

    if not str(prof.get("weekly_goal") or "").strip():
        onboarding[cid] = {
            "step": OB_WEEKLY_TACTICS,
            "name": name,
            "main_goal": str(
                prof.get("main_goal")
                or prof.get("final_goal")
                or prof.get("raw_goal")
                or ""
            ).strip()[:2000],
            "vision": str(prof.get("vision") or "").strip()[:4000],
            "weekly_turns": [],
            "lang": lc,
            "language_code": lc,
            "last_activity_at": datetime.now(),
            "reminder_sent": False,
        }
        return "weekly"

    if not str(prof.get("cycle_start_date") or "").strip():
        onboarding[cid] = {
            "step": OB_MORNING_TIME,
            "name": name,
            "main_goal": str(prof.get("main_goal") or "").strip()[:2000],
            "weekly_goal": str(prof.get("weekly_goal") or "").strip()[:2000],
            "vision": str(prof.get("vision") or "").strip()[:4000],
            "lang": lc,
            "language_code": lc,
            "last_activity_at": datetime.now(),
            "reminder_sent": False,
        }
        return "morning"

    return "complete"


_PERSIST_KEEP_KEYS = (
    "streak",
    "weekly_score",
    "completed_tasks",
    "missed_tasks",
    "current_week",
    "trial_start_date",
    "cycle_start_date",
    "cycle_flags",
    "is_premium",
    "subscription_end",
    "plan",
    "milestones_shown",
    "last_morning_sent_date",
    "last_evening_sent_date",
    "last_daily_sent_date",
    "last_user_message_date",
    "last_weekly_recap_date",
    "reengagement_sent_date",
)


def persist_profile(cid: int, st: dict, model_names: list[str]) -> dict:
    morning = str(st.get("morning_time", "09:30"))
    evening = str(st.get("evening_time", "21:00"))
    profile = {
        "name": str(st.get("name", "")).strip()
        or _friend_word(str(st.get("language_code") or "en")),
        "vision": str(st.get("vision", "")).strip()[:4000],
        "main_goal": str(st.get("main_goal", "")).strip()[:2000],
        "morning_time": morning,
        "evening_time": evening,
        "daily_time": morning,
        "timezone": str(st.get("timezone") or _default_timezone(st.get("language_code") or st.get("lang"))),
        "daily_enabled": True,
        "has_kids": st.get("has_kids"),
        "raw_goal": str(st.get("main_goal", "")).strip()[:2000],
        "final_goal": str(st.get("main_goal", "")).strip()[:2000],
        "goal_type": "qualitative",
        "goal_signals": [],
        "streak": int(st.get("streak") or 0),
        "weekly_score": 0,
        "completed_tasks": [],
        "missed_tasks": [],
        "current_week": 1,
        "weekly_goal": str(st.get("weekly_goal", "")).strip()[:2000],
        "time_per_day": str(st.get("time_per_day") or "30 минут").strip()[:200],
        "language_code": str(st.get("language_code") or "en")[:16],
    }
    try:
        tz = ZoneInfo(str(profile.get("timezone") or _default_timezone(profile.get("language_code"))))
    except Exception:
        tz = ZoneInfo(os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh"))
    today_iso = datetime.now(tz).date().isoformat()
    # Saved together with the finished profile: marking them a step later let the
    # scheduler send «доброе утро» in between, before the summary (Anya, 21.11.2026).
    profile.update(quiet_slots_after_onboarding(profile, datetime.now(tz)))
    try:
        existing = db.get_profile(cid) or {}
    except db.ProfileReadError:
        log.error("persist_profile skipped write, profile read failed cid=%s", cid)
        if not str(profile.get("cycle_start_date") or "").strip():
            profile["cycle_start_date"] = today_iso
        if not str(profile.get("trial_start_date") or "").strip():
            profile["trial_start_date"] = profile["cycle_start_date"]
        return profile
    for key in _PERSIST_KEEP_KEYS:
        if key not in existing:
            continue
        value = existing.get(key)
        if value is None or value == "":
            continue
        profile[key] = value
    old_flags = existing.get("cycle_flags") if isinstance(existing.get("cycle_flags"), dict) else {}
    if (
        not str(st.get("timezone") or "").strip()
        and str(existing.get("timezone") or "").strip()
        and (old_flags.get("tz_set") or old_flags.get("tz_en_label"))
    ):
        profile["timezone"] = str(existing["timezone"])
    if st.get("tz_set"):
        flags = dict(profile.get("cycle_flags") or {}) if isinstance(profile.get("cycle_flags"), dict) else {}
        flags["tz_set"] = True
        profile["cycle_flags"] = flags
    if not str(profile.get("cycle_start_date") or "").strip():
        profile["cycle_start_date"] = today_iso
    if not str(profile.get("trial_start_date") or "").strip():
        profile["trial_start_date"] = profile["cycle_start_date"]
    db.upsert_profile(cid, profile)
    db.save_subscriber(cid, True)
    save_onboarding_summary(cid, profile, model_names)
    try:
        fresh = db.get_profile(cid)
    except db.ProfileReadError:
        fresh = None
    return fresh if isinstance(fresh, dict) else profile


def touch_onboarding_activity(st: dict) -> None:
    st["last_activity_at"] = datetime.now()


_resume_hold: set[int] = set()
_DIG_USER_TURN_CAP = 8


def mark_onboarding_resume_hold(cid: int) -> None:
    """After three 'I don't know' exits, don't auto-start onboarding on the next message."""
    _resume_hold.add(int(cid))


def clear_onboarding_resume_hold(cid: int) -> None:
    _resume_hold.discard(int(cid))


def onboarding_resume_held(cid: int) -> bool:
    return int(cid) in _resume_hold


def _user_turn_count(turns: list[dict]) -> int:
    return sum(1 for t in turns if t.get("role") == "user")


def start_new_onboarding(
    onboarding: dict[int, dict], cid: int, lang: str = "en"
) -> None:
    clear_onboarding_resume_hold(cid)
    lc = str(lang or "en")
    onboarding[cid] = {
        "step": OB_NAME,
        "lang": lc,
        "language_code": lc,
        "last_activity_at": datetime.now(),
        "reminder_sent": False,
        # no 18+ buttons since 21.11.2026: the age note comes after onboarding
        "age_ok": True,
        "age_note": True,
    }
    if fe.ON:
        # Anya, 29.11.2026: the note comes right after the name, the source question before the goal
        onboarding[cid].update({"fe": True, "age_note": False})


def resume_onboarding_message(st: dict | None, lang: str = "en") -> str | None:
    """/start in the middle of onboarding: repeat the last question instead of starting over."""
    if not isinstance(st, dict) or not str(st.get("name") or "").strip():
        return None
    if int(st.get("step") or -1) in (OB_NAME, OB_RETURNING):
        return None
    last = str(st.get("fe_last") or "") if int(st.get("step") or -1) == OB_FE else ""
    for key in () if last else ("weekly_turns", "goal_turns", "vision_turns"):  # latest step first
        turns = st.get(key)
        if not isinstance(turns, list):
            continue
        said = [str(t.get("content")) for t in turns
                if isinstance(t, dict) and t.get("role") == "assistant" and t.get("content")]
        if said:
            last = said[-1]
            break
    if not last:
        return None
    lead = "Продолжим с того же места 🙂" if _is_ru(lang) else "Let's pick up where we left off 🙂"
    return f"{lead}\n\n{last}"


def just_greeted(st: dict | None, within_seconds: int = 120) -> bool:
    """New-user greeting was sent moments ago and she hasn't answered yet (e.g. /reset full, then /start)."""
    if not isinstance(st, dict) or int(st.get("step") or -1) != OB_NAME:
        return False
    at = st.get("last_activity_at")
    if not isinstance(at, datetime):
        return False
    return (datetime.now() - at).total_seconds() < within_seconds


def start_returning_choice(
    onboarding: dict[int, dict], cid: int, lang: str = "en"
) -> None:
    lc = str(lang or "en")
    onboarding[cid] = {"step": OB_RETURNING, "lang": lc, "language_code": lc}


def start_reonboarding(
    onboarding: dict[int, dict], cid: int, name: str, lang: str = "en"
) -> None:
    clear_onboarding_resume_hold(cid)
    lc = str(lang or "en")
    onboarding[cid] = {
        "step": OB_VISION_DIALOG,
        "name": name,
        "vision_turns": [],
        "lang": lc,
        "language_code": lc,
    }


def quiet_slots_after_onboarding(
    profile: dict, now_local: datetime, quiet_minutes: int = 180
) -> dict:
    """Mark today's morning/evening as already sent when they fall before now+quiet.

    She has just finished onboarding and got a question to answer; a morning message
    minutes later (or a catch-up one hours after 09:00) talks over that conversation.
    """
    out: dict = {}
    today_iso = now_local.date().isoformat()
    limit = now_local.hour * 60 + now_local.minute + quiet_minutes
    for field, key, default in (
        ("morning_time", "last_morning_sent_date", "09:30"),
        ("evening_time", "last_evening_sent_date", "21:00"),
    ):
        raw = str(profile.get(field) or default).strip()
        m = re.match(r"^(\d{1,2})[:.](\d{2})", raw)
        if not m:
            continue
        slot = int(m.group(1)) * 60 + int(m.group(2))
        if slot < limit:
            out[key] = today_iso
    return out


SUMMARY_TO_NOTE_S = 10  # Anya, 22.11.2026: pauses so the end of onboarding isn't a burst
NOTE_TO_QUESTION_S = 5

NEXT_STEP_SYSTEM = """You are Space, a friend in Telegram. She has just finished setting her goals with you. Write ONE short message that carries the conversation on.
- 1-3 short sentences, plain text, no markdown, no lists.
- No greeting, no «good morning», no name, no summary of her goals, no praise.
- Use her local time: before 18:00 the step is for today, from 18:00 it is for tomorrow; if it is evening, say so lightly (e.g. «it's already evening, so let's just plan tomorrow's breakfast»). From 18:00 every option is for tomorrow: never suggest doing anything today or tonight, not even a small preparation.
- Tie it to this week's goal: offer ONE concrete small step or two options to choose from.
- Exactly one question mark in the whole message: end with one easy question she can answer with a word or a short phrase. Never ask a second question.
- You know nothing about her life except the goals below. Never mention or assume a job or work («after work»), study, children, family, a partner, a commute, her schedule or her free time unless the goals say so.
- Space is a woman: in Russian use feminine verb forms. Use « - » (a short hyphen with spaces), never a long dash."""


async def next_step_message(profile: dict, lang: str, now_local: datetime, model_names: list[str]) -> str:
    """The live last message of onboarding; the fixed small-step question if the model fails."""
    evening = now_local.hour >= 18
    fallback = ob_text("first_step_question_evening" if evening else "first_step_question", lang)
    user = (
        f"Local time: {now_local.strftime('%H:%M')} ({'evening: step for tomorrow' if evening else 'step for today'})\n"
        f"12-week goal: {profile.get('main_goal') or ''}\n"
        f"This week's goal: {profile.get('weekly_goal') or ''}"
    )
    text = await _claude_plain_text(
        NEXT_STEP_SYSTEM, user, model_names, lang=lang, fallback=fallback,
        max_tokens=160, feature="onb_next_step",
    )
    return (text or fallback).strip()


TZ_NOTE_RU = " по Москве.\nЕсли у тебя другое время, напиши свой город, и я подстроюсь."


def completion_tz_note(profile: dict, lang: str) -> str:
    """«по Москве» + how to fix it, while Moscow is only our guess (21.11.2026)."""
    from tz_guess import MOSCOW

    flags = profile.get("cycle_flags") if isinstance(profile, dict) else None
    tz_set = isinstance(flags, dict) and flags.get("tz_set")
    if _is_ru(lang) and str((profile or {}).get("timezone") or "") == MOSCOW and not tz_set:
        return TZ_NOTE_RU
    if not _is_ru(lang) and not tz_set:
        return TZ_NOTE_EN
    return "."


async def _complete_onboarding(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    cid: int,
    st: dict,
    onboarding: dict[int, dict],
    histories: dict[int, list],
    user_profiles: dict[str, dict],
    subscribers: set[int],
    model_names: list[str],
) -> None:
    msg = update.message
    if not msg:
        return

    if needs_tz_question(st):
        try:
            existing = await asyncio.to_thread(db.get_profile, cid)
        except Exception:
            existing = None
        if needs_tz_question(st, existing):
            st["tz_asked"] = True
            st["step"] = OB_TIMEZONE
            await msg.reply_text(TZ_ASK_EN, reply_markup=tz_keyboard())
            return

    profile = await asyncio.to_thread(persist_profile, cid, st, model_names)
    onboarding.pop(cid, None)
    user_profiles[str(cid)] = profile
    subscribers.add(cid)

    # Finishing onboarding (first time or a goal change) starts a new 12-week program:
    # week 1 from today. Before, a repeated onboarding kept the old start date, so the
    # new goal landed on e.g. week 12 of the previous cycle.
    try:
        tz = ZoneInfo(str(profile.get("timezone") or _default_timezone(profile.get("language_code"))))
    except Exception:
        tz = ZoneInfo(os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh"))
    today_iso = datetime.now(tz).date().isoformat()
    cycle = new_cycle_fields(profile, today_iso)
    # persist_profile already filled trial_start_date for a brand-new user, so a
    # trial that starts today means this is her first setup.
    own_trial = str(profile.get("trial_start_date") or "").strip()[:10]
    new_trial = not own_trial or own_trial == today_iso
    if not own_trial:
        cycle["trial_start_date"] = today_iso
    cycle.update(quiet_slots_after_onboarding(profile, datetime.now(tz)))
    profile.update(cycle)
    db.update_profile(cid, cycle)
    # trial funnel (23.11.2026): when onboarding ended, so day 1 counts only later replies
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if new_trial and not flags.get("ob_done_at"):
        try:
            at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.mark_cycle_flag(cid, "ob_done_at", at)
            profile["cycle_flags"] = {**flags, "ob_done_at": at}
        except Exception as e:
            log.warning("ob_done_at not saved cid=%s: %s", cid, e)

    name = profile.get("name", "")
    mt = profile.get("morning_time", "09:30")
    et = profile.get("evening_time", "21:00")
    main_goal = str(profile.get("main_goal", ""))
    weekly_goal = str(profile.get("weekly_goal", ""))
    lang = _ob_lang(st, profile)

    if st.get("fe"):
        await _complete_first_evening(context, msg, cid, st, profile, histories, lang, tz, new_trial)
        return

    hist = histories.setdefault(cid, [])
    hist.append(
        {
            "role": "user",
            "parts": [
                s(
                    "history_onboarding",
                    lang,
                    name=name,
                    main=main_goal,
                    weekly=weekly_goal,
                    mt=mt,
                    et=et,
                )
            ],
        }
    )
    if len(hist) > 40:
        histories[cid] = hist[-40:]

    webapp_base = os.getenv(
        "WEBAPP_URL", "https://spicespace-production.up.railway.app/webapp"
    )
    webapp_url = mini_app_webapp_url(webapp_base, cid, lang)
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    open_spicespace_button_label(lang, prefix="✦ "),
                    web_app=WebAppInfo(url=webapp_url),
                )
            ],
            [planner_button(webapp_base, cid, lang)],
        ]
    )
    # The live message is written while the first two are on their way.
    live_task = asyncio.create_task(next_step_message(profile, lang, datetime.now(tz), model_names))

    # Anya, 22.11.2026: not all at once. Summary with the Mini App button under it
    # («Погнали»), 10 s later the honest note, 5 s later the question about her goal.
    await msg.reply_text(
        ob_text(
            "onboarding_complete",
            lang,
            main_goal=main_goal,
            weekly_goal=weekly_goal,
            mt=mt,
            et=et,
            tz_note=completion_tz_note(profile, lang),
        ),
        reply_markup=keyboard,
    )

    if st.get("age_note"):
        await asyncio.sleep(SUMMARY_TO_NOTE_S)
        await msg.reply_text(age_reply_text("note", lang))
    if st.get("src_ask_end"):
        # came without a ?start= label: where did she hear about us (was before the name)
        await asyncio.sleep(1)
        await msg.reply_text(source_question(lang), reply_markup=source_keyboard(lang))

    done_fn = context.bot_data.get("notify_onboarding_done")
    if callable(done_fn) and new_trial:
        try:
            await done_fn(context.bot, cid, profile)
        except Exception as e:
            log.warning("onboarding notify failed cid=%s: %s", cid, e)

    intro_fn = context.bot_data.get("trial_intro_text")
    if callable(intro_fn):
        try:
            intro = intro_fn(profile, lang, new_trial)
        except Exception as e:
            log.warning("trial intro text failed cid=%s: %s", cid, e)
            intro = ""
        if intro:
            await msg.reply_text(intro)

    # Anya, 21.11.2026: the end of onboarding goes on as a conversation, not a burst -
    # summary, the honest note, then one live message about her week's goal that fits
    # the hour (today before 18:00, tomorrow after) and ends with an easy question.
    await asyncio.sleep(NOTE_TO_QUESTION_S)
    try:
        first_step = await live_task
    except Exception as e:
        log.warning("next step message failed cid=%s: %s", cid, e)
        first_step = ob_text("first_step_question", lang)
    await msg.reply_text(first_step)
    # Keep the question in the chat history: without it the next reply looks like
    # the first contact and the model greets her again.
    histories.setdefault(cid, []).append({"role": "model", "parts": [first_step]})
    try:
        db.save_history_turn(cid, "model", first_step)
    except Exception as e:
        log.warning("save first_step turn failed cid=%s: %s", cid, e)


async def handle_returning_choice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw: str,
    onboarding: dict[int, dict],
    user_profiles: dict[str, dict],
) -> bool:
    cid = update.effective_chat.id
    msg = update.message
    if not msg:
        return True

    st = onboarding.get(cid) or {}
    if int(st.get("step") or 0) != OB_RETURNING:
        return False

    prof = user_profiles.get(str(cid)) or {}
    lang = _ob_lang(st, prof)
    name = str(prof.get("name", "")).strip() or _friend_word(lang)

    if looks_like_time_update_request(raw):
        onboarding.pop(cid, None)
        await _reply_time_update_via_miniapp(msg, context, lang)
        return True

    if looks_like_restart_onboarding(raw):
        start_reonboarding(onboarding, cid, name, lang)
        model_names = context.bot_data.get("claude_model_names") or []
        opening, first_q = await message_vision_async(
            name, lang, model_names, profile=prof
        )
        onboarding[cid]["vision_turns"] = [
            {"role": "assistant", "content": first_q[:2000]}
        ]
        await msg.reply_text(opening)
        return True

    if looks_like_just_chat(raw):
        if not profile_onboarding_complete(prof):
            hint = await say_as_friend(
                ob_text("returning_hint", lang),
                context.bot_data.get("claude_model_names") or [],
                lang,
                intent="returning hint",
                profile=prof,
            )
            await flow_reply_text(msg, hint)
            return True
        onboarding.pop(cid, None)
        chat_msg = await say_as_friend(
            ob_text("returning_just_chat", lang),
            context.bot_data.get("claude_model_names") or [],
            lang,
            intent="just chat",
            profile=prof,
        )
        await msg.reply_text(chat_msg)
        return True

    hint = await say_as_friend(
        ob_text("returning_hint", lang),
        context.bot_data.get("claude_model_names") or [],
        lang,
        intent="returning hint",
        profile=prof,
    )
    await flow_reply_text(msg, hint)
    return True


async def handle_onboarding_turn(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw: str,
    onboarding: dict[int, dict],
    histories: dict[int, list],
    user_profiles: dict[str, dict],
    subscribers: set[int],
) -> None:
    cid = update.effective_chat.id
    msg = update.message
    if not msg:
        return

    if await handle_returning_choice(update, context, raw, onboarding, user_profiles):
        return

    st = onboarding.setdefault(cid, {"step": OB_NAME})
    if update.effective_user and not st.get("lang") and not st.get("language_code"):
        lc = update.effective_user.language_code or "en"
        st["lang"] = lc
        st["language_code"] = lc
    lang = _ob_lang(st, user_profiles.get(str(cid)))
    if not _is_ru(lang) and _CYRILLIC_RE.search(raw or ""):
        # she writes in Russian: speak Russian from now on (21.11.2026: the owner got
        # an English greeting and the bot kept English while she wrote in Russian)
        lang = "ru"
        prof_lang = user_profiles.get(str(cid))
        if isinstance(prof_lang, dict) and prof_lang:
            prof_lang["language_code"] = "ru"
            try:
                db.update_profile(cid, {"language_code": "ru"})
            except Exception as e:
                log.warning("language switch not saved cid=%s: %s", cid, e)
    st["lang"] = lang
    st["language_code"] = lang
    touch_onboarding_activity(st)
    step = int(st.get("step") or OB_NAME)
    if step == OB_NAME and age_pending(st):
        if st.get("age_blocked"):
            await msg.reply_text(age_reply_text("under", lang))
        else:
            await msg.reply_text(age_reply_text("press", lang), reply_markup=age_keyboard(lang))
        return
    if step == OB_NAME and source_pending(st):
        # typed instead of a button: take it as the answer and go on to the name
        st["src_ask"] = False
        save_source_answer(cid, source_code_from_text(raw))
        await msg.reply_text(age_reply_text("ask_name", lang))
        return
    _note_kids_from_answer(st, raw)
    model_names = context.bot_data.get("claude_model_names") or []

    if user_wants_onboarding_pause(raw) and step in (
        OB_NAME,
        OB_VISION_DIALOG,
        OB_GOAL_DIALOG,
        OB_GOAL_12W,
        OB_WEEKLY_TACTICS,
        OB_MORNING_TIME,
        OB_EVENING_TIME,
        OB_TIMEZONE,
        OB_CHANGE_12W,
        OB_REENGAGE_GOAL,
        OB_FE,
    ):
        onboarding.pop(cid, None)
        pause_msg = onboarding_pause_message(lang)
        await msg.reply_text(pause_msg)
        return

    if (
        str(st.get("change_mode") or "") in ("new_12w", "adjust_12w")
        and str(st.get("main_goal") or "").strip()
        and wants_weekly_only_change(raw)
    ):
        prior_user = [
            dict(t)
            for t in (st.get("goal_turns") or [])
            if isinstance(t, dict) and t.get("role") == "user"
        ]
        base = dict(user_profiles.get(str(cid)) or {})
        base["main_goal"] = str(st.get("main_goal") or "")
        base.setdefault("language_code", lang)
        start_change_weekly(onboarding, cid, base)
        st = onboarding[cid]
        st["weekly_turns"] = prior_user[-4:]
        step = OB_CHANGE_WEEKLY
        log.info("goal change switched to weekly-only cid=%s", cid)

    if st.get("goal_confirm"):
        confirm = st["goal_confirm"]
        if _is_goal_confirm_yes(raw):
            field = str(confirm.get("field") or "weekly_goal")
            chosen = str(confirm.get("polished") or "").strip()
            emoji = _requested_emoji(raw)
            if emoji and emoji not in chosen:
                chosen = f"{chosen} {emoji}"
            st[field] = chosen[:2000]
            after = str(confirm.get("after") or "")
            st.pop("goal_confirm", None)
            await _dispatch_goal_confirm_after(
                update,
                context,
                cid,
                st,
                onboarding,
                histories,
                user_profiles,
                subscribers,
                model_names,
                after,
            )
            return
        if _is_goal_confirm_no(raw):
            st.pop("goal_confirm", None)
            key = (
                "goal_rewrite_12w"
                if confirm.get("goal_type") == GOAL_TYPE_12W
                else "goal_rewrite_weekly"
            )
            rewrite = await say_as_friend(
                ob_text(key, lang),
                model_names,
                lang,
                intent="ask to rewrite goal",
                profile=user_profiles.get(str(cid)),
            )
            await msg.reply_text(rewrite)
            return
        if len(raw.strip()) >= 8 and not _is_dont_know_streak_phrase(raw):
            st.pop("goal_confirm", None)
            proposed = str(confirm.get("polished") or "").strip()
            edit = raw.strip()
            # A short remark ("добавь срок") edits the proposed goal; a long one is a new goal.
            if proposed and len(edit.split()) <= 6:
                edit = (
                    f"{proposed} (правка от неё: {edit})"
                    if _is_ru(lang)
                    else f"{proposed} (her edit: {edit})"
                )
            await _propose_goal_confirm(
                msg,
                st,
                field=str(confirm.get("field") or "weekly_goal"),
                raw=edit,
                goal_type=str(confirm.get("goal_type") or GOAL_TYPE_WEEKLY),
                model_names=model_names,
                after=str(confirm.get("after") or ""),
                fallback=proposed,
            )
            return
        confirm_hint = await say_as_friend(
            ob_text("goal_confirm_yes_no", lang),
            model_names,
            lang,
            intent="ask yes or no on goal",
            profile=user_profiles.get(str(cid)),
        )
        await flow_reply_text(msg, confirm_hint)
        return

    if step == OB_WEEKLY_RECAP:
        onboarding.pop(cid, None)
        hint = (
            "Итоги недели теперь приходят одним сообщением от меня. "
            "Если пропустила — напиши /weektest recap"
            if _is_ru(lang)
            else "Week recap is now one message from me. If you missed it — /weektest recap"
        )
        await msg.reply_text(hint)
        return

    if step == OB_CHANGE_WEEKLY:
        turns = st.setdefault("weekly_turns", [])
        turns.append({"role": "user", "content": raw.strip()[:2000]})

        prev_reply = _last_assistant_reply(turns)
        wt_hint = (
            "Do not repeat your last reply. Use what the user wrote. "
            "ready=true ONLY if she clearly agreed to your concrete proposal. "
            f"Otherwise propose one weekly goal and ask «{s('weekly_confirm_question', lang)}» with ready=false."
            if not _is_ru(lang)
            else (
                "Не повторяй прошлый ответ. Учти что написала пользователь. "
                "ready=true ТОЛЬКО если она явно согласилась с твоим конкретным предложением. "
                f"Иначе предложи одну цель недели и спроси «{s('weekly_confirm_question', lang)}» с ready=false."
            )
        )
        async with typing_while(context.bot, cid):
            result = await _claude_weekly_tactics_dialog(
                turns,
                model_names,
                main_goal=str(st.get("main_goal") or ""),
                user_message=raw,
                lang=lang,
            )
            reply = (
                result.get("message") or ob_text("weekly_dialog_fallback", lang)
            ).strip()

            if prev_reply and _normalize_text(reply) == _normalize_text(prev_reply):
                result = await _claude_weekly_tactics_dialog(
                    turns,
                    model_names,
                    main_goal=str(st.get("main_goal") or ""),
                    user_message=raw,
                    extra_user_hint=wt_hint,
                    lang=lang,
                )
                reply = (result.get("message") or "").strip() or reply

        turns.append({"role": "assistant", "content": reply[:2000]})

        if result.get("ready") and result.get("weekly_goal"):
            await _complete_change_weekly_from_dialog(
                msg,
                context,
                cid,
                st,
                onboarding,
                user_profiles,
                str(result["weekly_goal"]),
                model_names,
            )
        else:
            await msg.reply_text(reply)
        return

    if step == OB_CHANGE_12W:
        opening = start_change_12w(
            onboarding,
            cid,
            user_profiles.get(str(cid)) or st,
            histories.get(cid),
        )
        await msg.reply_text(opening)
        return

    if step == OB_NAME:
        async with typing_while(context.bot, cid):
            name = (await _extract_name(raw, model_names, lang=lang)).strip()[:120]
        if not name and int(st.get("name_asks") or 0) < 1:
            # "Что?" or a question instead of a name: ask once more, simply
            st["name_asks"] = int(st.get("name_asks") or 0) + 1
            await msg.reply_text(NAME_AGAIN_RU if _is_ru(lang) else NAME_AGAIN_EN)
            return
        name = name or _friend_word(lang)
        if st.get("fe"):
            st["name"] = name
            st["step"] = OB_VISION_DIALOG
            st["dont_know_streak"] = 0
            await msg.reply_text(fe.t(lang, "note", name=name))
            # Anya, 29.11.2026: a pause to read the note before the next question
            async with typing_while(context.bot, cid):
                await asyncio.sleep(NOTE_TO_QUESTION_S)
            if st.pop("src_ask_end", False):
                st["src_ask"] = True
                await msg.reply_text(source_question(lang), reply_markup=source_keyboard(lang))
                return
            await send_fe_spheres(msg.reply_text, st, lang)
            return
        async with typing_while(context.bot, cid):
            opening, first_q = await message_vision_async(
                name,
                lang,
                model_names,
                profile=user_profiles.get(str(cid)),
                skip_greeting=False,
            )
            privacy = await say_as_friend(
                ob_text("vision_privacy", lang),
                model_names,
                lang,
                intent="privacy note",
                profile=user_profiles.get(str(cid)),
            )
        st["name"] = name
        st["step"] = OB_VISION_DIALOG
        st["vision_turns"] = [{"role": "assistant", "content": first_q[:2000]}]
        st["dont_know_streak"] = 0
        # greeting and privacy note first, the goal question last with buttons under it,
        # so the question is what she sees at the bottom
        greet = opening[: -len(first_q)].strip() if opening.endswith(first_q) else ""
        if greet:
            await msg.reply_text(greet)
            await asyncio.sleep(1)
            await msg.reply_text(privacy)
            await asyncio.sleep(1)
            await msg.reply_text(first_q, reply_markup=vision_keyboard(lang))
        else:
            await msg.reply_text(privacy)
            await asyncio.sleep(1)
            await msg.reply_text(opening, reply_markup=vision_keyboard(lang))
        return

    if step == OB_VISION_DIALOG and st.get("fe") and source_pending(st):
        # typed instead of a source button: that is the answer, then the spheres
        st["src_ask"] = False
        save_source_answer(cid, source_code_from_text(raw))
        await send_fe_spheres(msg.reply_text, st, lang)
        return

    if step == OB_FE:
        taken = await fe.on_text(context.bot, cid, st, raw, model_names, lang)
        if not taken:
            await msg.reply_text(fe.t(lang, "fix_ask"))
        elif st.pop("fe_finish", False):
            await _complete_onboarding(update, context, cid, st, onboarding, histories, user_profiles,
                                       subscribers, model_names)
        return

    if step == OB_VISION_DIALOG:
        turns = st.setdefault("vision_turns", [])
        turns.append({"role": "user", "content": raw.strip()[:2000]})

        streak = _update_dont_know_streak(st, raw)
        if streak >= 3:
            async with typing_while(context.bot, cid):
                bye = await generate_dont_know_exit(model_names, lang)
            mark_onboarding_resume_hold(cid)
            onboarding.pop(cid, None)
            await msg.reply_text(bye)
            return

        if _user_looks_unsure_about_goal(raw) and streak < 3 and not st.get("fe"):
            async with typing_while(context.bot, cid):
                reply = await generate_dont_know_clarifying_question(
                    turns, model_names, lang
                )
            prev_reply = _last_assistant_reply(turns)
            if prev_reply and _questions_roughly_same(reply, prev_reply):
                reply = (
                    "Давай проще: над чем ты хочешь поработать ближайшие 12 недель? Скажи одной фразой."
                    if _is_ru(lang)
                    else "Let's keep it simple: what do you want to work on for the next 12 weeks? One sentence is enough."
                )
            turns.append({"role": "assistant", "content": reply[:2000]})
            await msg.reply_text(reply)
            return

        prev_reply = _last_assistant_reply(turns)
        same_streak = _assistant_same_question_streak(turns)
        if st.get("fe"):
            await _fe_dig_turn(context, msg, cid, st, turns, prev_reply, model_names, lang)
            return
        dig_hint = ""
        if _looks_like_concrete_goal(raw):
            dig_hint = (
                "She already named a concrete goal. If her words already show why it matters, "
                "do not ask why: send the goal card. Ask one question only if a fact needed for "
                "the card is missing. Set ready_for_goal=true once the intention is clear."
                if not _is_ru(lang)
                else (
                    "Она уже назвала конкретную цель. Если из её слов уже понятно, зачем ей это, "
                    "не спрашивай зачем: присылай карточку цели. Один вопрос — только если для "
                    "карточки не хватает факта. ready_for_goal=true, как только намерение ясно."
                )
            )
        vis_hint = dig_hint or _switch_approach_hint(lang)
        async with typing_while(context.bot, cid):
            if same_streak >= 2 or dig_hint:
                result = await _claude_vision_dialog(
                    turns,
                    model_names,
                    extra_user_hint=vis_hint,
                    lang=lang,
                )
            else:
                result = await _claude_vision_dialog(turns, model_names, lang=lang)
            reply = (result.get("message") or ob_text("vision_fallback", lang)).strip()

            if prev_reply and _questions_roughly_same(reply, prev_reply):
                result = await _claude_vision_dialog(
                    turns,
                    model_names,
                    extra_user_hint=_switch_approach_hint(lang),
                    lang=lang,
                )
                reply = (result.get("message") or "").strip() or reply
            if prev_reply and _questions_roughly_same(reply, prev_reply):
                reply = (
                    "Давай проще: над чем ты хочешь поработать ближайшие 12 недель? Скажи одной фразой."
                    if _is_ru(lang)
                    else "Let's keep it simple: what do you want to work on for the next 12 weeks? One sentence is enough."
                )
                result = {"message": reply, "ready_for_goal": False}
            if _user_turn_count(turns) >= _DIG_USER_TURN_CAP:
                result["ready_for_goal"] = True

        reply = with_options_offer(reply, lang)
        turns.append({"role": "assistant", "content": reply[:2000]})

        if result.get("ready_for_goal"):
            start_goal_dialog_after_dig(st, turns)
        await msg.reply_text(reply, reply_markup=card_keyboard(reply, lang))
        return

    if step == OB_REENGAGE_GOAL:
        st["goal_turns"] = [{"role": "user", "content": raw.strip()[:2000]}]
        st["step"] = OB_GOAL_DIALOG
        st["dont_know_streak"] = 0
        step = OB_GOAL_DIALOG

    if step == OB_GOAL_DIALOG:
        turns = st.setdefault("goal_turns", [])
        if not turns or turns[-1].get("role") != "user":
            turns.append({"role": "user", "content": raw.strip()[:2000]})

        streak = _update_dont_know_streak(st, raw)
        if streak >= 3:
            async with typing_while(context.bot, cid):
                bye = await generate_dont_know_exit(model_names, lang)
            mark_onboarding_resume_hold(cid)
            onboarding.pop(cid, None)
            await msg.reply_text(bye)
            return

        if _user_looks_unsure_about_goal(raw) and streak < 3:
            async with typing_while(context.bot, cid):
                reply = await generate_dont_know_clarifying_question(
                    turns, model_names, lang
                )
            prev_reply = _last_assistant_reply(turns)
            if prev_reply and _questions_roughly_same(reply, prev_reply):
                reply = (
                    "Давай проще: над чем ты хочешь поработать ближайшие 12 недель? Скажи одной фразой."
                    if _is_ru(lang)
                    else "Let's keep it simple: what do you want to work on for the next 12 weeks? One sentence is enough."
                )
            turns.append({"role": "assistant", "content": reply[:2000]})
            await msg.reply_text(reply)
            return

        prev_reply = _last_assistant_reply(turns)
        same_streak = _assistant_same_question_streak(turns)
        goal_hint = _switch_approach_hint(lang)
        if looks_like_confusion(raw):
            why_extra = (
                "She did not understand the previous question. Admit the wording failed "
                "and explain it more simply or change approach. Do not start a new questionnaire. "
                "ready=false and goal empty."
                if not _is_ru(lang)
                else (
                    "Она не поняла предыдущий вопрос. Признай, что формулировка не удалась, "
                    "и объясни проще или смени подход. Новую анкету не начинай. "
                    "ready=false, goal пустой."
                )
            )
        elif str(st.get("change_mode") or "") == "new_12w":
            why_extra = (
                "This is a goal change inside an existing chat, not a first meeting. "
                "Do not greet. Keep limits from the recent chat. "
                "Do not turn a feeling or a refusal into the goal. "
                "ready=true only after she confirms a goal she actually stated."
                if not _is_ru(lang)
                else (
                    "Это смена цели в уже идущем разговоре, не первое знакомство. "
                    "Не здоровайся. Сохраняй ограничения из недавнего разговора. "
                    "Не превращай эмоцию или отказ в цель. "
                    "ready=true только после подтверждения цели, которую она сама назвала."
                )
            )
        else:
            why_extra = (
                "Respond to what she just said. Do not use a stock coaching question. "
                "ready=true only after she confirms a goal she actually stated."
                if not _is_ru(lang)
                else (
                    "Ответь на то, что она только что сказала. Не используй заготовленный коучинговый вопрос. "
                    "ready=true только после подтверждения цели, которую она сама назвала."
                )
            )
        async with typing_while(context.bot, cid):
            extra = why_extra if looks_like_confusion(raw) else (
                goal_hint if same_streak >= 2 else why_extra
            )
            send_hint = looks_like_confusion(raw) or same_streak >= 2 or len(turns) <= 4
            result = await _claude_goal_dialog(
                turns,
                model_names,
                vision=str(st.get("vision") or ""),
                extra_user_hint=extra if send_hint else "",
                lang=lang,
                prior_dialog=str(st.get("prior_dialog") or ""),
            )
            reply = (result.get("message") or ob_text("goal_fallback", lang)).strip()

            if prev_reply and _questions_roughly_same(reply, prev_reply):
                result = await _claude_goal_dialog(
                    turns,
                    model_names,
                    vision=str(st.get("vision") or ""),
                    extra_user_hint=goal_hint,
                    lang=lang,
                    prior_dialog=str(st.get("prior_dialog") or ""),
                )
                reply = (result.get("message") or "").strip() or reply
            if prev_reply and _questions_roughly_same(reply, prev_reply):
                reply = (
                    "Что из этого для тебя самое живое — если сказать одним предложением?"
                    if _is_ru(lang)
                    else "What in this feels most alive if you say it in one sentence?"
                )
                result = {"message": reply, "ready": False, "goal": ""}
            if (
                _user_turn_count(turns) >= _DIG_USER_TURN_CAP
                and not (result.get("ready") and result.get("goal"))
            ):
                concrete = [
                    str(t.get("content") or "").strip()
                    for t in turns
                    if t.get("role") == "user"
                    and not _is_dont_know_streak_phrase(str(t.get("content") or ""))
                ]
                last_user = max(concrete, key=len) if concrete else ""
                if can_lock_as_goal(last_user):
                    result = {
                        "message": reply,
                        "ready": True,
                        "goal": last_user[:500],
                    }

        turns.append({"role": "assistant", "content": reply[:2000]})

        card_shown = bool(prev_reply) and s("goal_final_question", lang).rstrip("?") in prev_reply
        if (
            result.get("ready")
            and result.get("goal")
            and card_shown
            and _is_goal_confirm_yes(raw)
        ):
            # She already said yes to the card — save it, don't ask "Верно?" a second time.
            st["main_goal"] = str(result["goal"]).strip()[:2000]
            await _dispatch_goal_confirm_after(
                update,
                context,
                cid,
                st,
                onboarding,
                histories,
                user_profiles,
                subscribers,
                model_names,
                "main_to_weekly",
            )
            return
        if (
            result.get("ready")
            and result.get("goal")
            and can_lock_as_goal(str(result.get("goal") or ""))
            and not looks_like_confusion(raw)
        ):
            await _propose_goal_confirm(
                msg,
                st,
                field="main_goal",
                raw=result["goal"],
                goal_type=GOAL_TYPE_12W,
                model_names=model_names,
                after="main_to_weekly",
            )
        else:
            if not st.get("fe"):
                reply = with_options_offer(reply, lang)
            _offer_in_last_turn(turns, reply)
            await msg.reply_text(reply, reply_markup=card_keyboard(reply, lang))
        return

    async def _complete_weekly_tactics_pick(weekly_goal: str) -> None:
        after = next_step_after_weekly(st)
        goal = str(weekly_goal or "").strip()[:2000]
        if goal and _is_goal_confirm_yes(raw):
            # She already agreed to this wording in the dialog — save it, no second "Верно?".
            st["weekly_goal"] = goal
            st.pop("goal_confirm", None)
            await msg.reply_text(_weekly_saved_ack(goal, lang))
            await _dispatch_goal_confirm_after(
                update,
                context,
                cid,
                st,
                onboarding,
                histories,
                user_profiles,
                subscribers,
                model_names,
                after,
            )
            return
        await _propose_goal_confirm(
            msg,
            st,
            field="weekly_goal",
            raw=weekly_goal,
            goal_type=GOAL_TYPE_WEEKLY,
            model_names=model_names,
            after=after,
        )

    if step == OB_TIMEZONE:
        from tz_guess import city_timezone

        hit = city_timezone(raw)
        if hit:
            st["timezone"], st["tz_set"] = hit[0], True
        else:
            st["tz_tries"] = int(st.get("tz_tries") or 0) + 1
            if st["tz_tries"] < 2:
                await msg.reply_text(TZ_UNCLEAR_EN)
                return
            # never keep her stuck here: the guess stays, the summary says how to fix it
        await _complete_onboarding(
            update, context, cid, st, onboarding, histories, user_profiles, subscribers, model_names,
        )
        return

    if step == OB_MORNING_TIME:
        parsed = parse_time_nl(raw, "morning")
        if parsed and _strange_morning(parsed) and st.get("odd_morning") != parsed:
            st["odd_morning"] = parsed  # the same answer again is taken as is
            parsed = None
        if not parsed:
            await msg.reply_text(ob_text("time_morning_unclear", lang))
            return
        st["morning_time"] = parsed
        st["step"] = OB_EVENING_TIME
        await msg.reply_text(evening_time_question(lang))
        return

    if step == OB_EVENING_TIME:
        parsed = parse_time_nl(raw, "evening")
        if not parsed:
            await msg.reply_text(ob_text("time_evening_unclear", lang))
            return
        st["evening_time"] = parsed
        await _complete_onboarding(
            update,
            context,
            cid,
            st,
            onboarding,
            histories,
            user_profiles,
            subscribers,
            model_names,
        )
        return

    if step == OB_WEEKLY_TACTICS:
        turns = st.setdefault("weekly_turns", [])
        turns.append({"role": "user", "content": raw.strip()[:2000]})

        prev_reply = _last_assistant_reply(turns)
        wt_hint = (
            "Do not repeat your last reply. Use what the user wrote. "
            "If they rejected your options — work only with their wording."
            if not _is_ru(lang)
            else (
                "Не повторяй прошлый ответ. Учти что написал пользователь. "
                "Если отверг твои варианты — работай только с её формулировкой."
            )
        )
        async with typing_while(context.bot, cid):
            result = await _claude_weekly_tactics_dialog(
                turns,
                model_names,
                main_goal=str(st.get("main_goal") or ""),
                user_message=raw,
                lang=lang,
            )
            reply = (
                result.get("message") or ob_text("weekly_dialog_fallback", lang)
            ).strip()

            if prev_reply and _normalize_text(reply) == _normalize_text(prev_reply):
                result = await _claude_weekly_tactics_dialog(
                    turns,
                    model_names,
                    main_goal=str(st.get("main_goal") or ""),
                    user_message=raw,
                    extra_user_hint=wt_hint,
                    lang=lang,
                )
                reply = (result.get("message") or "").strip() or reply

        turns.append({"role": "assistant", "content": reply[:2000]})

        if result.get("ready") and result.get("weekly_goal"):
            await _complete_weekly_tactics_pick(result["weekly_goal"])
        else:
            reply = with_options_offer(reply, lang)
            _offer_in_last_turn(turns, reply)
            await msg.reply_text(reply, reply_markup=card_keyboard(reply, lang))
        return

    await msg.reply_text(ob_text("something_wrong", lang))


# ---------------------------------------------------------------- the new first evening (29.11.2026)

# Anya, 29.11.2026: the point is the goal she really wants, not a set of questions. Rebuilt on what worked
# with the focus group in May (first the dream with warm reflection, then a separate talk about the goal)
# and the books: "what if" before "how" (12 Week Year), a strong "why" (Hardy), one desire (StoryBrand),
# numbers about actions, never the body (Clear), a specific measurable realistic 12-week goal (SMART).
FE_DIG_SYSTEM = """You are Space, a warm friend in Telegram, a woman (in Russian use feminine verb forms). [[GENDER]] First evening: together with her you find the one 12-week goal she really wants. Reply in her language, plain text, no markdown, no lists, no coach-speak. Short messenger replies: 1-2 sentences, except for the card.

Every question is a complete natural sentence that says what it asks about: not "А сколько раз в неделю тебе реально?" but "Сколько раз в неделю тебе реально заниматься?"; not "Сам или у мастера?" but "Массаж будешь делать сама или у мастера?".
Talk like a girlfriend, not a questionnaire. Never start with "Я слышу", "Я понимаю", "Как здорово, что". Do not retell her answer back to her. A short live reaction of 1-4 words is enough ("Звучит классно!", "Ох, знакомо."), then the question.

1. THE DREAM. She was asked to imagine that 12 weeks have passed and everything worked out. What she says is her wished future, not facts about now. If her answer already has a picture (how she looks, feels, what she does), the dream is done: go to step 2 right away. Only if it is very vague, ask one question that makes it concrete ("А что именно будет по-другому?"). If she does not know or finds it hard: never ask what stops her; give 3-4 short examples from her area of life and let her pick ("Например: нравишься себе в зеркале, легко поднимаешься по лестнице, есть силы вечером. Что ближе?").
A FOOD OR COOKING GOAL (what to cook, breakfasts, snacks, cooking at home, eating right): Space is about her body, not about her kitchen. Ask once why she wants it, with 2-3 body examples ("А зачем тебе это: похудеть к лету, чтобы были силы вечером или нравиться себе в зеркале?"). Then the goal is about the body: food together with what it gives her body ("питаться так, чтобы к весне быть в форме"; kilos only if she names them herself, "минус 3 кг к Новому году"), and, if she agrees, movement too: one goal, as in step 2. Food actions are only preparation: cooking for 3 days on Sunday, a shopping list for the week. Never ask "ты поела?", "что в холодильнике?", what she ate or cooks today. If she insists she simply wants to cook, do not argue: help her with her own goal.

2. FROM THE DREAM TO ACTION. Ask what she is ready to start doing to get there. This question ALWAYS ends with 2-3 short, simple actions taken from her own dream and words, then "что-то ещё?" - never ask it without examples, a bare "what will you start doing?" gets "I don't know". Examples: dream about a body - "А чтобы к этому прийти, что начнёшь делать: тренироваться, меньше сладкого, что-то ещё?"; dream about earning with her bot - "А чтобы к этому прийти, что начнёшь делать: запускать рекламу, вести блог, что-то ещё?". Simple everyday actions, not strategy words. Never ask "what is most important to do" about feelings or results.
One goal holds all the actions that lead to it: sport, food and self-care for the body; work and money together; never split them or make her choose one. Take every action she names (usually 2-4). If she names more than 4, ask which ones she takes for these 12 weeks. If she names one, you may ask once whether anything else would help ("А что-то ещё к этому добавишь, например питание?").

3. DETAILS. Make each action concrete, one question at a time, only what she has not said and what matters for this goal:
- how often and how much: times a week, minutes, money a month;
- where or how: gym or home, online or offline, alone or with someone;
- what she has and what is missing: a program, a plan, skills, a budget ("У тебя есть программа или её нужно составить?").
Two small details may go in one question ("Где и сколько минут?", "А массаж как часто?"). Usually 2-4 detail questions; for a small action (less sugar) one short question or none is enough. Never ask her weight, height, body measurements or kilos: for a body goal the numbers are about actions. A spiritual or inner-resource goal: a regular practice, how often, how long, no pressure.
Do not suggest goals, give no advice, recipes or exercises, never say a goal is unrealistic. If she has no program or plan for an action (workouts, learning, a savings scheme), never send her to look for one: say you will make it for her and send it at the end of tonight's talk ("Программу я тебе составлю, пришлю в конце"), then ask what it needs (her focus areas, home or gym, her level). Never send her to another app, site or course to search. A side question: answer in one line and return. If she did not understand, say your wording was off and ask simpler.

4. THE CARD, once the actions are concrete: one or two sentences in second person that start with "К 12-й неделе" (in English: "By week 12"): all her actions, each specific and measurable with her details ("К 12-й неделе ты занимаешься дома 3 раза в неделю по 40 минут по программе, которую я тебе составлю, через день делаешь массаж от целлюлита и ешь меньше сладкого"), positive, realistic for 12 weeks; then, in a few words, what changes for her, taken from her dream ("и кайфуешь от себя"). Nothing vague like "the body became more toned" as the result. Keep it under 60 words; every action she chose is in it. Never say "card" ("карточка") and do not announce it: the message starts right with "К 12-й неделе" ("By week 12"). Last line: {final_question} Set ready_for_goal=true only with the card. Use only facts and numbers from the dialog.

Return JSON: {"message": "...", "ready_for_goal": true/false}"""

FE_BACKGROUND = True  # the program and the nudges run in the background (tests: False)
FE_MIN_ANSWERS = 3  # the dream, the action and at least one detail come first
FE_MAX_ANSWERS = 10  # after this many answers the card comes with what is there
FE_TOO_EARLY = ("Too early for the card: first the dream, then what she is ready to start doing, then the "
                "details. Ask the next one question. ready_for_goal=false.")
FE_CARD_NOW = "Enough questions. Send the goal card now from what she said. ready_for_goal=true."


# Anya, 30.11.2026: «сам или у мастера?» to a woman; but men come too, so the gender is the one the
# person uses about themself (or the name), feminine only when nothing tells (most users are women).
GENDER_RULES = {
    "female": ("The person is a woman: in Russian address her only in feminine forms (сама, готова, "
               "хотела бы, смогла), never masculine."),
    "male": ("The person is a man, although this prompt says \"she\": in Russian address him only in masculine "
             "forms (сам, готов, хотел бы, смог), never feminine. You yourself stay a woman (о себе: сделала)."),
    None: ("It is not clear yet whether the person is a woman or a man. In Russian prefer wording without "
           "gender (что начнёшь делать, хочется ли тебе, а не готова / готов). If a gendered form cannot be "
           "avoided, use feminine (most people here are women); once they write about themself in masculine "
           "forms (я похудел, я сам), switch to masculine."),
}
_SELF_FEM = re.compile(r"(?<![а-яё])(?:я\s+(?:\w+\s+)?\w+ла|готова|сама|рада|уверена|должна)(?![а-яё])", re.I)
# 30.11.2026: «Бот продаёт сам» is about the bot, not her: a bare masculine word counts only after «я»
_SELF_MASC = re.compile(r"(?<![а-яё])я\s+(?:\w+\s+)?(?:\w+[^л\W]л|готов|сам|рад|уверен|должен)(?![а-яё])", re.I)


def fe_gender(st: dict, turns: list[dict]) -> str | None:
    """"female" / "male" from how the person writes about themself, else from the name; None = unknown."""
    said = " ".join(str(t.get("content") or "") for t in turns if t.get("role") == "user").lower()
    fem, masc = len(_SELF_FEM.findall(said)), len(_SELF_MASC.findall(said))
    if fem != masc:
        return "female" if fem > masc else "male"
    try:
        from prompts import user_gender
        return user_gender({"name": st.get("name") or "", "language_code": "ru"})
    except Exception:
        return None


def fe_dig_system(st: dict, turns: list[dict]) -> str:
    return FE_DIG_SYSTEM.replace("[[GENDER]]", GENDER_RULES[fe_gender(st, turns)])


_MASC_TO_FEM = {
    "сам": "сама", "готов": "готова", "должен": "должна", "уверен": "уверена", "рад": "рада",
    "хотел": "хотела", "смог": "смогла", "сделал": "сделала", "начал": "начала", "понял": "поняла",
    "занимался": "занималась", "пробовал": "пробовала", "делал": "делала", "решил": "решила",
}
_MASC_RE = re.compile(r"(?<![А-Яа-яЁё])(" + "|".join(_MASC_TO_FEM) + r")(?![А-Яа-яЁё])", re.I)


def feminine_ru(text: str) -> str:
    def fix(m: re.Match) -> str:
        w = m.group(1)
        fem = _MASC_TO_FEM[w.lower()]
        return fem.capitalize() if w[0].isupper() else fem
    return _MASC_RE.sub(fix, text or "")


def fe_next_dig_question(prev_reply: str, lang: str) -> str:
    """A sphere typed instead of tapped: the dream question comes next."""
    prev = str(prev_reply or "").strip()
    if prev == fe.t(lang, "spheres"):
        return fe.t(lang, "dream_q")
    return ""


def fe_dream_answer(turns: list[dict]) -> str:
    """Her answer to the dream question (12 weeks later, how her day looks)."""
    dream_q = {fe.t("ru", "dream_q"), fe.t("en", "dream_q")}
    for i, turn in enumerate(turns):
        if turn.get("role") == "assistant" and str(turn.get("content") or "").strip() in dream_q:
            for nxt in turns[i + 1:]:
                if nxt.get("role") == "user":
                    return " ".join(str(nxt.get("content") or "").split())
    return ""


def fe_dig_answers(turns: list[dict]) -> int:
    """Her answers about the goal: from the dream question on."""
    anchors = {fe.t(l, k) for l in ("ru", "en") for k in ("first_q", "dream_q")}
    start = 0
    for i, turn in enumerate(turns):
        if turn.get("role") == "assistant" and str(turn.get("content") or "").strip() in anchors:
            start = i + 1
    return sum(1 for turn in turns[start:] if turn.get("role") == "user")


async def _fe_dig_turn(context, msg, cid: int, st: dict, turns: list[dict], prev_reply: str,
                       model_names, lang: str) -> None:
    nxt = fe_next_dig_question(prev_reply, lang)
    if nxt:
        turns.append({"role": "assistant", "content": nxt})
        await msg.reply_text(nxt)
        return
    answers = fe_dig_answers(turns)
    hint = FE_CARD_NOW if answers >= FE_MAX_ANSWERS else ""
    async with typing_while(context.bot, cid):
        result = await _claude_vision_dialog(turns, model_names, extra_user_hint=hint, lang=lang,
                                             system_prompt=fe_dig_system(st, turns))
        if result.get("ready_for_goal") and answers < FE_MIN_ANSWERS:
            result = await _claude_vision_dialog(turns, model_names, extra_user_hint=FE_TOO_EARLY, lang=lang,
                                                 system_prompt=fe_dig_system(st, turns))
            if result.get("ready_for_goal"):
                result = {"message": fe.t(lang, "action_q"), "ready_for_goal": False}
        reply = (result.get("message") or "").strip() or fe.t(lang, "dream_q")
        if _is_ru(lang):  # 29.11.2026: a Russian card once started with the English words
            reply = re.sub(r"\bBy week 12\b", "К 12-й неделе", reply)
            if fe_gender(st, turns) != "male":  # 30.11.2026: «сам или у мастера?» to a woman
                reply = feminine_ru(reply)
        if prev_reply and _questions_roughly_same(reply, prev_reply):
            result = await _claude_vision_dialog(turns, model_names, extra_user_hint=_switch_approach_hint(lang),
                                                 lang=lang, system_prompt=fe_dig_system(st, turns))
            reply = (result.get("message") or "").strip() or reply
    turns.append({"role": "assistant", "content": reply[:2000]})
    if result.get("ready_for_goal"):
        start_goal_dialog_after_dig(st, turns)
    await msg.reply_text(reply, reply_markup=card_keyboard(reply, lang))


async def send_fe_spheres(reply, st: dict, lang: str) -> None:
    """Message 4: the spheres as buttons; the question is the first assistant turn of the dig."""
    text = fe.t(lang, "spheres")
    st["vision_turns"] = [{"role": "assistant", "content": text}]
    await reply(text, reply_markup=fe.spheres_keyboard(lang))


async def _complete_first_evening(context, msg, cid: int, st: dict, profile: dict, histories, lang: str,
                                  tz, new_trial: bool) -> None:
    """The planner as a gift, then «how it goes from here» with «Взлетаем 🚀» (the offer follows the tap)."""
    data = st.get("fe_data") if isinstance(st.get("fe_data"), dict) else {}
    data = {**data, "goal": data.get("goal") or profile.get("main_goal") or ""}
    mt = str(profile.get("morning_time") or "09:30")
    et = str(profile.get("evening_time") or "21:00")
    today = datetime.now(tz).date()
    fields = fe.planner_fields(data, lang)
    dream = fe_dream_answer(st.get("vision_turns") or [])
    if dream:
        fields["dream"] = dream[:400]
    for key, value in (
        ("planner", json.dumps(fields, ensure_ascii=False)),
        (fe.FLAG, today.isoformat()),
        (fe.FLAG_HM, fe.step_hm(data, mt, et)),
        ("fe_when", fe.when_phrase(data, lang)),
        ("fe_freq", str(data.get("freq_code") or "")),
        ("fe_sphere", str(st.get("fe_sphere") or "")),  # the Mini App picture
    ):
        try:
            updated = db.mark_cycle_flag(cid, key, value)
            if isinstance(updated, dict):
                profile.update(updated)
        except Exception as e:
            log.warning("first evening flag %s not saved cid=%s: %s", key, cid, e)
    # Anya, 30.11.2026: the first evening itself is a done day in the planner
    day_task = str(data.get("step_min") or "") if data.get("min_done") else ""
    day_task = day_task or ("Первый вечер: план на 12 недель" if lang.startswith("ru") else "First evening: the 12-week plan")
    try:
        db.patch_daily_summary(cid, today, task=day_task, task_completed="true", completed=True)
    except Exception as e:
        log.warning("first evening mark not saved cid=%s: %s", cid, e)

    plan = fe.plan_text(data, lang)
    histories.setdefault(cid, []).append({"role": "model", "parts": [plan or str(data.get("goal") or "")]})
    done_fn = context.bot_data.get("notify_onboarding_done")
    if callable(done_fn) and new_trial:
        try:
            await done_fn(context.bot, cid, profile)
        except Exception as e:
            log.warning("onboarding notify failed cid=%s: %s", cid, e)

    webapp_base = os.getenv("WEBAPP_URL", "https://spicespace-production.up.railway.app/webapp")
    # Anya, 30.11.2026 (2): the end in steps (main.py: _fe_step2 / _fe_step3). Step 1: only the PDF gift
    # with «Идём дальше»; it goes on by itself after 1.5 minutes. Then the program to accept, then the
    # planner in the app, and a minute after she opens it, the offer.
    model_names = context.bot_data.get("claude_model_names") or []
    new_fn = context.bot_data.get("fe_new")
    if callable(new_fn):  # 30.11.2026: a second run today kept the marks of the first one in memory
        new_fn(cid)
    for key, value in (("fe_end", datetime.now(timezone.utc).isoformat(timespec="seconds")),
                       ("fe_prog_need", "1" if data.get("program_need") else "")):
        if not value:
            continue
        try:
            db.mark_cycle_flag(cid, key, value)
        except Exception as e:
            log.warning("first evening flag %s not saved cid=%s: %s", key, cid, e)

    async def _make_program() -> None:
        """The program Space promised (29.11.2026), made now and kept in the planner; shown in step 2."""
        try:
            prog = await fe.program(data, model_names, lang)
            if prog:
                db.mark_cycle_flag(cid, "planner", json.dumps({**fields, "program": prog}, ensure_ascii=False))
        except Exception as e:
            log.warning("first evening program not made cid=%s: %s", cid, e)

    pdf_fn = context.bot_data.get("fe_pdf")
    sent = False
    if callable(pdf_fn):
        try:
            sent = await pdf_fn(context.bot, cid, profile, lang, caption=str(fe.t(lang, "gift_pdf")),
                                reply_markup=fe.next_keyboard(lang))
        except Exception as e:
            log.warning("first evening pdf gift failed cid=%s: %s", cid, e)
    jobs = []
    if data.get("program_need"):
        jobs.append(_make_program())
    nxt = context.bot_data.get("fe_gift_timer" if sent else "fe_step2")
    if callable(nxt):  # no PDF (English): the program or the planner come right away
        jobs.append(nxt(context.bot, cid))
    for job in jobs:
        if FE_BACKGROUND:
            asyncio.create_task(job)  # her messages meanwhile are answered as usual
        else:
            await job
