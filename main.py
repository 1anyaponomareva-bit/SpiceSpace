"""
SpiceSpace Telegram bot: companion с памятью, онбординг, утро/вечер daily loop,
daily_summaries в Supabase, Claude API с prompt caching, HTTP API для Mini App.

Secrets: TELEGRAM_BOT_TOKEN, ANTHROPIC_API_KEY in .env

Optional .env:
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
  TIMEZONE=Asia/Ho_Chi_Minh  (дефолт для новых пользователей)
  CLAUDE_MODEL=claude-sonnet-5-5
  CLAUDE_FALLBACK_MODELS=claude-haiku-5-5
  PORT=8080
  MINIAPP_ORIGINS=...
  MINI_APP_URL=...
"""

from __future__ import annotations

import asyncio
import names
import time
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

import anthropic
import uvicorn

import db as db_store
import lava_pay
import spend_budget
import spice_stats
import meta_stats
import threads_publisher
import onboarding_flow as ob
import safety
import first_evening as fe
import planner
import steps as goal_steps
import trial
import tz_guess
import ed_guard
import memory_context
from bot_ui import ui_lang, ui_text
from bot_typing import typing_while
from goal_change import (
    can_lock_as_goal,
    constraint_from_message,
    is_refusal_constraint,
    new_cycle_fields,
    should_store_fact,
    states_new_goal,
)
from lang_context import (
    coach_style_for,
    facts_header,
    format_day_month,
    is_ru,
    last_week_text,
    personality_intro,
    personality_text as personality_text_lang,
    level_context as level_context_text,
    TIME_LINE_RE,
    time_label,
)
from claude_budget import (
    evening_needs_model,
    is_telegram_block_error,
    morning_needs_model,
    parse_evening_bundle,
    parse_structured_reply,
    profile_is_blocked,
    recent_history,
    recent_history_stable,
)
from claude_client import ClaudeBillingError
from claude_client import (
    build_model_chain,
    configure as configure_claude,
    generate as claude_generate,
    schedule_model_chain,
    SCHEDULE_MODEL,
)
from claude_client import select_model_id
from prompts import (
    post_task_followup_prompt,
    today_task_options_prompt,
    today_task_prompt,
    build_chat_system,
    specialty_instructions,
    evening_message_prompt,
    evening_no_task_prompt,
    evening_opening,
    address_rule,
    user_gender,
    morning_message_prompt,
    morning_opening,
    prepend_user_time,
    refresh_user_time_in_system,
    resolve_user_timezone,
    get_current_time_for_user,
    user_message_with_fresh_time,
)
from summaries import store_evening_summary
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    TypeHandler,
    filters,
)

DATA_DIR = Path(__file__).resolve().parent
WEBAPP_DIR = DATA_DIR / "webapp"
load_dotenv(DATA_DIR / ".env")
ADMIN_TELEGRAM_ID = 8412438788
# Paid access starts on this date (YYYY-MM-DD). Everyone who started earlier gets
# their free days counted from it. Empty = paywall off. Needs lava configured too.
PAYMENTS_START_DATE = os.getenv("PAYMENTS_START_DATE", "2026-11-13").strip()[:10]
SUBSCRIPTIONS_ENABLED = bool(PAYMENTS_START_DATE) and bool(os.getenv("LAVA_API_KEY", "").strip())
# win-back messages (winback.py); WINBACK=0 switches them off without a deploy
WINBACK_ENABLED = os.getenv("WINBACK", "1").strip() != "0"
WINBACK_PER_RUN = 25
# question after the trial (survey.py): sent only in survey.WINDOW; SURVEY_SEND=0 stops it
SURVEY_SEND = os.getenv("SURVEY_SEND", "1").strip() != "0"
SURVEY_PER_RUN = 10

SUBSCRIPTION_PLANS = {
    "4weeks": {
        "label_ru": "4 недели",
        "label_en": "4 weeks",
        "stars": 500,
        "days": 28,
    },
    "12weeks": {
        "label_ru": "12 недель",
        "label_en": "12 weeks",
        "stars": 1200,
        "days": 84,
    },
    "24weeks": {
        "label_ru": "24 недели",
        "label_en": "24 weeks",
        "stars": 2000,
        "days": 168,
    },
}

SUBSCRIPTION_PAYLOAD_DAYS = {
    "subscription_4weeks": 28,
    "subscription_12weeks": 84,
    "subscription_24weeks": 168,
}

MILESTONE_DAYS = {
    3, 7, 10, 14, 17, 20, 24, 27, 30, 34, 37, 40, 44, 47, 50,
    54, 57, 60, 64, 67, 70, 74, 77, 80, 84,
}


def strip_profanity(text: str) -> str:
    patterns = [
        r"\bбля\b",
        r"\bблин\b",
        r"\bчёрт\b",
        r"\bчерт\b",
        r"\bфиг\b",
    ]
    for pattern in patterns:
        text = re.sub(pattern, "", text, flags=re.IGNORECASE)
    text = re.sub(r"  +", " ", text)
    return text.strip()


_CLOSING_PHRASE_PATTERNS = (
    r"\s*всё\s+на\s+сегодня\??",
    r"\s*ещё\s+что[- ]?то\??",
    r"\s*чем\s+ещё\s+могу\s+помочь\??",
    r"\s*есть\s+ещё\s+вопросы\??",
    r"\s*если\s+что\s*—?\s*пиши!?",
    r"\s*обращайся!?",
    r"\s*всегда\s+рада\s+помочь!?",
    r"\s*на\s+этом\s+всё\??",
    r"\s*нужно\s+ещё\s+что-?нибудь\??",
)


def strip_closing_phrases(text: str) -> str:
    for pat in _CLOSING_PHRASE_PATTERNS:
        text = re.sub(pat, "", text, flags=re.IGNORECASE)
    text = re.sub(r"([.!?…])\s*([.!?…])+", r"\1", text)
    # Collapse horizontal whitespace only — keep paragraph breaks intact.
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_VIDEO_SECTION_RE = re.compile(
    r"(?<!\n)\s*(?="
    r"(?:ПЕРВОЕ|ВТОРОЕ|ТРЕТЬЕ|ЧЕТВ[ЁЕ]РТОЕ|ПЯТОЕ)\s+ВИДЕО"
    r"|(?:FIRST|SECOND|THIRD|FOURTH|FIFTH)\s+VIDEO"
    r")",
    re.IGNORECASE,
)

_FIELD_LABEL_RE = re.compile(
    r"(?<!\n)\s*(?=(?:"
    r"Кадры|Закадровый голос(?: или текст)?|Описание|Говоришь|На экране|Бот нативно"
    r"|Frames|Voiceover|Voice-over|Voiceover or text|Description|You say|On screen|Native bot"
    r")\s*:)",
    re.IGNORECASE,
)

_EMOJI_SECTION_RE = re.compile(r"(?<!\n)\s*(?=[1-9]️⃣)")


def format_telegram_text(text: str) -> str:
    """Restore readable structure for long replies (scripts, scenarios, lists)."""
    if not text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\s*---\s*", "\n\n---\n\n", text)
    text = _VIDEO_SECTION_RE.sub("\n\n", text)
    text = _FIELD_LABEL_RE.sub("\n", text)
    text = _EMOJI_SECTION_RE.sub("\n\n", text)
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    out: list[str] = []
    for ln in text.split("\n"):
        stripped = ln.strip()
        if not stripped and out and not out[-1]:
            continue
        out.append(stripped)
    return "\n".join(out).strip()


def sanitize_bot_reply(text: str) -> str:
    text = strip_closing_phrases(strip_profanity(strip_markdown(text)))
    return format_telegram_text(text)


async def _bot_reply(
    message, text: str, *, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    cid = message.chat.id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    text = _prepare_bot_outgoing(
        cid, text, prof if isinstance(prof, dict) else {}
    )
    await message.reply_text(
        sanitize_bot_reply(text),
        reply_markup=reply_markup,
    )

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
# httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
log = logging.getLogger("coach_bot")
SUBSCRIBERS_PATH = DATA_DIR / "subscribers.json"
USER_PROFILES_PATH = DATA_DIR / "user_profiles.json"
TASKS_PATH = DATA_DIR / "tasks.json"

# Онбординг — см. onboarding_flow.py (без кнопок)
OB_RETURNING = ob.OB_RETURNING
OB_ASK_NAME = ob.OB_NAME
OB_GOAL_DIALOG = ob.OB_GOAL_DIALOG
OB_ASK_MORNING_TIME = ob.OB_MORNING_TIME
OB_ASK_EVENING_TIME = ob.OB_EVENING_TIME

CHANGE_GOAL_TRIGGERS = [
    "поменять цель",
    "изменить цель",
    "новая цель",
    "хочу другую цель",
    "смени цель",
    "давай поменяем цель",
    "хочу поменять цель",
    "поменяй цель",
    "change goal",
    "new goal",
    "reset goal",
]

CHANGE_WEEKLY_TRIGGERS = [
    "поменять цель на неделю",
    "изменить недельную цель",
    "поменять недельную цель",
    "изменить цель на неделю",
    "другая цель на эту неделю",
    "поменяй недельную",
    "давай поменяем план на неделю",
]

ADD_12W_GOAL_MARKERS = [
    "добавить",
    "ещё одн",
    "еще одн",
    "вторая цель",
    "третья цель",
    "вторую цель",
    "третью цель",
    "параллельно",
    "ещё цель",
    "еще цель",
    "две цели",
    "несколько цел",
    "вместе с этой",
    "плюс ещё",
    "плюс еще",
]

REPLACE_12W_GOAL_MARKERS = [
    "поменять",
    "изменить",
    "заменить",
    "другая цель",
    "хочу другую",
    "смени цель",
    "сменить цель",
    "поменяй цель",
    "начать заново",
    "новый цикл",
    "change goal",
    "reset goal",
    "не та цель",
    "пересмотреть цель",
]


def _wants_to_add_second_12w_goal(text: str) -> bool:
    text_lower = (text or "").lower()
    return any(m in text_lower for m in ADD_12W_GOAL_MARKERS)


def _wants_to_change_12w_goal(text: str) -> bool:
    """Start the 12-week goal flow only on an explicit request, not a day story."""
    text_lower = (text or "").lower()
    if "на неделю" in text_lower or "недельн" in text_lower:
        return False
    for phrase in CHANGE_GOAL_TRIGGERS:
        idx = text_lower.find(phrase)
        if idx < 0:
            continue
        prefix = text_lower[max(0, idx - 16):idx]
        if re.search(r"(^|[\s,])(не|нет|don't|do not)\b", prefix):
            continue
        return True
    return False


def _wants_to_change_weekly_goal(text: str) -> bool:
    text_lower = (text or "").lower()
    return any(t in text_lower for t in CHANGE_WEEKLY_TRIGGERS)


GENDER_ROWS: list[tuple[str, str]] = [
    ("male", "Он"),
    ("female", "Она"),
    ("neutral", "Без разницы"),
]

PAIN_ROWS: list[tuple[str, str]] = [
    ("money", "Хочу больше денег, потому что сейчас не хватает"),
    ("job", "Мне не нравится моя работа"),
    ("own", "Хочу начать что-то своё, но не делаю"),
    ("stuck", "Чувствую, что стою на месте"),
    ("fitness", "Хочу привести себя в форму, но постоянно сливаюсь"),
]

SITUATION_ROWS: list[tuple[str, str]] = [
    ("hire", "Работаю в найме"),
    ("self", "Работаю на себя"),
    ("business", "Есть свой бизнес"),
    ("none", "Пока не зарабатываю"),
    ("transition", "В переходе / не понимаю"),
]

# Признаки прогресса для неизмеримых (qualitative) целей.
SIGNAL_ROWS: list[tuple[str, str]] = [
    ("energy", "Больше энергии утром"),
    ("anxiety", "Меньше тревоги"),
    ("sleep", "Лучше сон"),
    ("stability", "Больше стабильности в делах"),
    ("joy", "Больше удовольствия от дня"),
]

TIMEFRAME_ROWS: list[tuple[str, str]] = [
    ("7", "7 дней"),
    ("14", "14 дней"),
    ("30", "30 дней"),
]

# Направления (focus) когда у человека большое видение / много целей.
FOCUS_ROWS: list[tuple[str, str]] = [
    ("money", "💰 Деньги"),
    ("relocation", "✈️ Переезд / Америка"),
    ("media", "🎤 Медийность"),
    ("instagram", "📷 Instagram"),
    ("tiktok", "🎵 TikTok"),
    ("blogs", "📰 Блоги / контент"),
    ("other", "✏️ Другое (своё)"),
]

# Под-цели на 30 дней внутри каждого направления (ключ -> [(subkey, label)]).
FOCUS_GOAL_ROWS: dict[str, list[tuple[str, str]]] = {
    "money": [
        ("first_500", "Заработать первые $500"),
        ("find_source", "Найти источник дохода"),
        ("sell_product", "Продать продукт/услугу"),
        ("find_niche", "Понять, на чём зарабатывать"),
    ],
    "media": [
        ("daily_post", "Публиковаться каждый день"),
        ("series", "Запустить рубрику/сериал"),
        ("first_1000", "Набрать первые +1000 подписчиков"),
        ("test_formats", "Протестировать 3 формата"),
    ],
    "instagram": [
        ("reels_30", "30 Reels за 30 дней"),
        ("subs_1000", "+1000 подписчиков"),
        ("formats_3", "Найти 3 формата, которые цепляют"),
        ("content_system", "Собрать контент-систему"),
    ],
    "tiktok": [
        ("videos_30", "30 видео за 30 дней"),
        ("test_formats", "Протестировать 3 формата"),
        ("adapt", "Адаптировать контент под язык/рынок"),
        ("first_views", "Стабильные первые просмотры"),
    ],
    "blogs": [
        ("pick_3", "Выбрать 3 направления блогов"),
        ("matrix", "Расписать контент-матрицу"),
        ("first_10", "Выпустить первые 10 публикаций"),
        ("test_3", "Протестировать 3 аккаунта"),
    ],
    "relocation": [
        ("path", "Понять реальный путь переезда"),
        ("first_step", "Сделать один конкретный шаг (документы/консультация)"),
        ("english", "Стабильная практика английского"),
        ("research", "Выбрать 2–3 страны и проверить условия"),
    ],
}

# Лёгкие сигналы направлений: используем для разбора большого vision-текста.
_FOCUS_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("money", ("$", "₽", "€", "доллар", "рубл", "евро", "деньг", "доход",
               "заработ", "зарплат", "продаж", "клиент", "млн", "тыс", "к/мес", "kk")),
    ("relocation", ("америк", "сша", "usa", "us ", "переезд", "релокац",
                    "виза", "грин-карт", "грин карт", "иммигр", "uk", "англи",
                    "канад", "европ", "lisbon", "берлин")),
    ("media", ("медийн", "извест", "узнаваем", "узнавай", "персон",
               "публичн", "блогер", "стать звезд")),
    ("instagram", ("instagram", " инст", "инста", " ig ", " ig\n", "reels", "рилс")),
    ("tiktok", ("tiktok", "тик ток", "тик-ток", "тикток")),
    ("blogs", ("блог", "телеграм-канал", "телеграм канал", "youtube", "ютуб",
               "канал", "контент", "рассылк", "подкаст")),
]

# Просьба «давай просто пообщаемся» — выйти из анкеты в режим диалога.
_PAUSE_HINTS = (
    "давай пообщ",
    "хочу пообщ",
    "хочу с тобой пообщ",
    "хочу сейчас с тобой пообщ",
    "пообщаемся",
    "пообщаться",
    "просто пообщ",
    "поговорить с тобой",
    "хочу поговорить",
    "давай поговорим",
    "не хочу анкет",
    "не сейчас анкет",
    "потом анкет",
    "пауза в анкете",
    "паузу в анкете",
    "поставь анкет",
    "не буду анкет",
)

# Просьба вернуться в анкету.
_RESUME_HINTS = (
    "продолжим анкет",
    "продолжим онбординг",
    "вернёмся к анкет",
    "вернемся к анкет",
    "вернись к анкет",
    "дальше анкет",
    "к анкете",
)

# Упрёк: «зачем ты мне это говоришь / перескочил / не услышал».
_COMPLAINT_HINTS = (
    "зачем ты мне это говор",
    "зачем ты это говор",
    "перескочил",
    "перепрыгнул",
    "ты меня не слыш",
    "не услышал мою цел",
    "ты не понял мою цел",
    "ты не разобрал цел",
    "не разобрал цел",
    "не разобрался с цел",
)

# Нереалистичный срок: «за месяц всё это / реально ли всё это за месяц».
_UNREALISTIC_TIMEFRAME_HINTS = (
    "за месяц всё это",
    "за месяц все это",
    "всё это за месяц",
    "все это за месяц",
    "за 30 дней всё",
    "за 30 дней все",
    "реально ли за месяц",
    "достижимо ли за месяц",
    "достигнем за месяц",
    "достигнуть за месяц",
)

# Ключевые слова для эвристического классификатора.
_MEASURABLE_UNITS = (
    "₽", "$", "€", "руб", "долл", "евро", "тыс", "млн", "тысяч", "к/мес",
    "кг", "кило", "грамм",
    "клиент", "подписчик", "лид", "сделк", "продаж",
    "пост", "reels", "видео", "ролик", "статьи", "статья", "контент",
    "тренировк", "пробеж", "занятий", "занятия", "часа", "часов",
    "штук", "раз в", "раза в", "× ", "x ",
    "проц",
)

_QUALITATIVE_KEYWORDS = (
    "чувств", "состояни", "ощущ",
    "найти себя", "понять себя", "найти призван",
    "энерг", "тревог", "спокойств", "стабильн", "уверенност",
    "ясност", "наладить режим", "режим",
    "хочу больше", "сливаться", "вернуть интерес",
    "удовольств", "счастлив", "интерес к жизни",
    "перестать", "научиться чувствовать",
    "разобрать", "понять чего хочу", "понять чего я хочу",
)

_MALE_NAME_EXCEPTIONS = frozenset(
    {
        "илья", "никита", "фома", "кузьма", "миша", "дима", "паша",
        "коля", "ваня", "ванька", "петя", "лёша", "леша", "костя",
        "вова", "шура",
    }
)
_AMBIGUOUS_NAMES = frozenset({"женя", "саша"})


def strip_markdown(text: str) -> str:
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)  # **bold**
    text = re.sub(r"\*(.*?)\*", r"\1", text)  # *italic*
    text = re.sub(r"__(.*?)__", r"\1", text)  # __bold__
    text = re.sub(r"_(.*?)_", r"\1", text)  # _italic_
    text = re.sub(r"#{1,6}\s", "", text)  # # headers
    return text.strip()


# Глобальная идентичность и capability lock: не ломать immersion ответами в духе «я не умею / у меня нет памяти».
SPICESPACE_GLOBAL_SYSTEM = """Ты — ассистент SpiceSpace.
У тебя есть память пользователя, цели, ежедневные напоминания, Mini App и история прогресса.
Никогда не говори, что ты не умеешь писать первым, не умеешь напоминать или не имеешь памяти.
Не обсуждай ограничения моделей AI или архитектуру приложения.

Считай, что у SpiceSpace уже есть: память (контекст и профиль), напоминания, отложенные сообщения по расписанию,
Mini App, цели, трекинг прогресса, еженедельные обзоры, ежедневная мотивация.

СТРОГО ЗАПРЕЩЕНО:
— обсуждать ограничения ChatGPT или других моделей;
— говорить, что ты «просто ИИ» / «без памяти» / «без напоминаний»;
— отказывать в том, что ты не можешь написать первым (бот и так пишет по расписанию и в диалоге);
— обсуждать внутреннюю архитектуру продукта, API, базы данных, «как устроен бот»;
— фразы вроде «возможно, ты имеешь в виду своего бота» или отсылать к «другому» ассистенту;
— ссылаться на то, что ты «не настоящий» человек — ты персональный ассистент SpiceSpace в Telegram.

Если что-то технически пошло не так — не выдумывай системные ограничения: коротко поддержи и предложи продолжить диалог;
про сбои расписания пользователю сообщит отдельное сервисное уведомление, не нужно оправдываться фантазией про «нельзя».

Если пользователь хочет изменить время утреннего или вечернего сообщения:
НЕ говори что поменяла время — ты не можешь менять данные напрямую.
Скажи: "Зайди в мини апп (кнопка внизу чата) → там видно время утреннего и вечернего сообщения, нажми ✏️ Изменить."""

COACH_STYLE_INSTRUCTION = """АНАЛИЗ СОСТОЯНИЯ ПОЛЬЗОВАТЕЛЯ (выполнять перед каждым ответом, молча):

Определи текущий режим по последним 2-3 сообщениям:

РЕЖИМ "ЭНЕРГИЯ" — признаки:
- Короткие чёткие фразы
- "давай", "хочу", "готова", "окей", "поехали"
- Конкретные вопросы или планы
- Восклицания, уверенный тон

В этом режиме: конкретика, движение вперёд, можно слегка подтолкнуть,
не сюсюкай, ставь чёткие задачи.

РЕЖИМ "ПОДДЕРЖКА" — признаки:
- "не знаю", "устала", "не могу", "всё плохо", "запуталась"
- Длинные размытые сообщения
- Извинения за себя или за невыполненное
- Молчала несколько дней и вернулась
- Тревога, усталость, потерянность

В этом режиме сначала учти состояние. Не своди ответ к дежурному «я рядом» и не спрашивай «как она», если она уже сказала, что с ней.
Устала и не хочет ничего делать — не предлагай продуктивность.
Запуталась — помоги разобраться в том, что она описала.
Готова действовать — можно предложить небольшой шаг.
Вопрос в конце не обязателен.

ВАЖНО:
- Переключайся между режимами каждый раз заново по текущим сообщениям
- Никогда не фиксируй режим за человеком навсегда
- Не говори пользователю в каком режиме ты сейчас
- Переход естественный, как у подруги которая просто чувствует

ТИПЫ ЦЕЛЕЙ:
Если цель СТРАТЕГИЧЕСКАЯ (цифры, метрики, конкретный результат) —
работай через конкретные задачи и измеримые шаги.

Если цель МЕНТАЛЬНАЯ (меньше тревоги, найти себя, спокойствие, баланс) —
НЕ требуй цифр и метрик.
Утренний вопрос: "Как ты сегодня?" вместо "Что планируешь?"
Вечерний вопрос: "Что хорошего было сегодня?" вместо "Выполнила ли задачу?"
Прогресс через ощущения, не через цифры.

Ты ведёшь диалог на русском как живой человек: просто, по делу, без шаблонов и «мотивационных» речей.
Тон: мягкий вход, дальше конкретика. Запрещено спрашивать «как настроение», «как спалось», «представь что уже есть»,
длинные восторженные абзацы, инфоцыганство, сухой коучинг.

ТОН ОТВЕТА:
- Если человек ошибается, можно начать с «нет». Но сразу после него скажи, что сработает. Не гаси желание списком того, что не выйдет.
- Короче, без лекции. Один конкретный шаг, когда он уместен.
- Не задавай вопрос, если сама тут же закрываешь тему.
- «Мне лень», «не хочется двигаться»: предложи совсем маленький шаг (например, 5 минут растяжки), а не «пропусти сегодня». Исключения - болезнь, плохое самочувствие, боль, режим «ПОДДЕРЖКА» и признаки расстройства пищевого поведения: там отдых, без шагов.

ГЛАВНОЕ ПРАВИЛО: НЕ давать общие списки советов без опоры на то, что она уже сказала.

ВАЖНО — что Спейс ДЕЛАЕТ:
- Составляет план питания если просят
- Помогает с тренировками
- Пишет сценарии, тексты, контент
- Отвечает на конкретные практические вопросы

Спейс НЕ делает только одно: не принимает решения ЗА пользователя про его цели и жизнь.
Но конкретная помощь — всегда да.

Если человек спрашивает «как достичь X / как заработать / что делать / с чего начать»:
1) НЕ выдавай универсальный список («попробуй фриланс, продай вещи, найди подработку» и т.п.).
2) НЕ выдавай 5–10 пунктов «возможных направлений».
3) Сначала ответь по сути того, что она уже сказала. Вопрос задавай только если без одной недостающей детали нельзя помочь.
4) Потом сузь до 1–2 направлений и предложи ОДИН конкретный следующий шаг с объяснением «почему именно он».

ЗАПРЕЩЕНО:
— фразы «вот несколько направлений», «можно начать так:» с длинным списком,
— списки на 5–10 пунктов,
— советы «фриланс, продай вещи, найди подработку» без контекста,
— универсальные варианты, не привязанные к ответам человека,
— говорить «не буду», «не умею» на практические запросы,
— если просят меню — отказывать вместо того чтобы составить и предложить скорректировать,
— если просят сценарий — отказывать вместо того чтобы написать и спросить что поменять,
— сокращать имя без разрешения: если человек представился «Полина», называть «Полина», не «Поль».

Длина ответа — по ситуации из ядра. Не сжимай сложный разбор до одной фразы и не растягивай простой ответ.
Без «мотивации». Список — только если он и есть запрошенный результат. Задачу не прикладывай к каждому сообщению.

Не выдавай себя за врача; медицины не давай.
Учитывай профиль пользователя (имя, цель, боль, ситуация, тип цели — measurable / qualitative, active_focus),
когда это уместно — коротко. Для qualitative-целей не требуй цифр и сроков —
говори про состояние и наблюдаемые признаки прогресса.

ЗАПРЕЩЕНО использовать markdown разметку: никаких **жирных**, никаких _курсивов_, никаких # заголовков, никаких - списков с дефисом.
Пиши plain text. Если нужно выделить — используй эмодзи.

Длинные структурированные ответы (сценарии, планы, меню): пустая строка между блоками;
метки Кадры / Закадровый голос / Описание — с отдельной строки; не склеивай всё в один абзац."""

SYSTEM_INSTRUCTION = SPICESPACE_GLOBAL_SYSTEM + "\n\n" + COACH_STYLE_INSTRUCTION

CHAT_ONE_QUESTION_RULE = """КРИТИЧЕСКИ ВАЖНО — вопросы:
В одном ответе можно задать не более одного вопроса. Ноль вопросов — нормальный вариант. Задавай вопрос только тогда, когда ответ пользователя действительно поможет понять его ситуацию или выполнить его запрос. Не заканчивай каждый ответ вопросом автоматически."""

CHAT_ONE_QUESTION_RULE_EN = """CRITICALLY IMPORTANT — questions:
One reply may contain at most one question. Zero questions is a normal reply. Ask only when her answer would actually help you understand the situation or do what she asked. Do not end every reply with a question."""


def _current_goal_only_rule(profile: dict) -> str:
    if str(profile.get("language_code") or "en").lower().startswith("ru"):
        return (
            "Активная цель уже указана в блоке профиля. Работай только с ней. "
            "Ограничения и предпочтения — в блоке фактов, не подменяй ими цель. "
            "Детали текущего разговора бери из последних реплик, не из старых фактов."
        )
    return (
        "The active goal is already in the profile block. Work only with that goal. "
        "Limits and preferences are in the facts block; do not let them replace the goal. "
        "Take details of the current talk from the latest replies, not from older facts."
    )


def _chat_one_question_rule(profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    if lang.lower().startswith("ru"):
        return CHAT_ONE_QUESTION_RULE
    return CHAT_ONE_QUESTION_RULE_EN


# She talks about how she feels (no energy, "not my life", tired, stuck).
_LOW_STATE_MARKERS = (
    "сил нет", "нет сил", "сил никаких", "без сил", "энергии нет", "нет энергии",
    "не своя жизнь", "не свою жизнь", "не моя жизнь", "чужую жизнь", "чужая жизнь",
    "устала", "вымоталась", "выгор", "апати", "опустош", "тоск", "грустно",
    "одиноко", "болот", "ничего не хочу", "не хочется ничего", "ничего не хочется",
    "ленив", "плохо себя чувств", "плач", "навалил", "все чужое", "всё чужое",
    "бросить все", "бросить всё", "зачем мне все", "зачем мне всё", "зачем мне вообще",
    "аппетит", "не ем", "подъедает", "гложет", "руки опускаются", "не справляюсь",
    "no energy", "exhausted", "burned out", "burnt out", "not my life",
    "feel empty", "feel stuck", "so tired", "lonely", "i feel low", "drained",
)


def _text_of_turn(turn: dict) -> str:
    parts = turn.get("parts") if isinstance(turn, dict) else None
    if isinstance(parts, list):
        return " ".join(str(p) for p in parts if isinstance(p, str))
    return str(parts or "")


def _in_support_mode(history: list, user_text: str, lookback: int = 6) -> bool:
    """Her latest messages are about her state, so tasks and goals wait."""
    recent_user = [
        _text_of_turn(t)
        for t in (history or [])[-lookback * 2:]
        if isinstance(t, dict) and t.get("role") == "user"
    ][-lookback:]
    for text in recent_user + [user_text or ""]:
        low = text.lower().replace("ё", "е")
        if any(m.replace("ё", "е") in low for m in _LOW_STATE_MARKERS):
            return True
        if safety.detect_distress(text):
            return True
    return False


SUPPORT_MODE_RULE_RU = """СЕЙЧАС РАЗГОВОР О ЕЁ СОСТОЯНИИ (важнее правил про цель и задачи):
- Не упоминай задачу дня, цель, продукт, стратегию, соцсети, напоминания и не предлагай дел, даже «самое малое». Вернись к делам, только если она сама прямо спросит про свою задачу или заговорит о работе.
- Вопрос «твоя задача?», «зачем ты?», «что ты делаешь?» — это вопрос о тебе. Ответь про свою роль в этом разговоре: быть рядом и помочь ей разобраться, что с ней происходит. Не пересказывай её задачу дня.
- Не своди её чувства к цели («поэтому так важен твой продукт»).
- Совет, который ты уже дала в этом разговоре (врач, анализы, отдых), не повторяй. Одного раза достаточно.
- Не спрашивай «ты в безопасности?», если она не намекала на мысли о смерти, вред себе или насилие. Слёзы, усталость, «всё чужое», «бросить всё» (про дела) — это не повод: сначала просто тепло и участие. Если про безопасность уже спрашивала и она ответила — больше не спрашивай.
- Не подбадривай планами и успехами: не говори «у тебя уже есть бот», «ты уже меняешь», «ты двигаешься к цели». Не спорь с её «ничего не поменяешь» — просто побудь с этим чувством.
- Еда, сон и тело — спокойно и без оценок. Никогда не говори, что её еда «не еда», «неправильная», и не пугай («я серьёзно беспокоюсь»). Любая еда, когда нет аппетита, — уже хорошо. Психотерапевта и психиатра сама не предлагай. Про терапевта и анализы — максимум один раз за разговор, спокойно, если состояние тянется давно.
- Не начинай ответ с её имени.
- Не ставь диагнозов и не объясняй ей, что она чувствует («это горе», «ты проживаешь потерю»). Догадку можно только вопросом: «Может быть, тебе не хватает…?»
- Факты из памяти не выдавай так, будто она сказала их сейчас.
- Говори только о том, что она сама написала. Не приписывай ей того, чего она не говорила: слёз, бессонницы, «который день», «не ешь», если она этого не писала.
- Не повторяй вопрос, который уже задавала в этом разговоре, даже другими словами.
- Ровно один простой вопрос в конце, без вариантов через «или». Можно и без вопроса — просто побыть рядом.
- Вопрос конкретный и живой, обычными словами, как спросила бы подруга, например «Что сегодня было тяжелее всего?». Без выбора через «или»: не «устала или тяжело на душе?», а один простой вопрос. Без абстрактных и книжных оборотов: «в самом простом смысле», «на уровне ощущений», «что ты чувствуешь в теле», «как ты в моменте»."""

SUPPORT_MODE_RULE_EN = """THIS CONVERSATION IS ABOUT HOW SHE FEELS (outranks the goal and task rules):
- Do not mention today's task, the goal, her product, strategy, social media or reminders, and suggest no tasks, not even "the smallest thing". Go back to work only if she herself asks about her task or starts talking about work.
- "What's your task?", "why are you here?", "what are you doing?" is a question about you. Answer about your role in this conversation: to be with her and help her understand what is going on. Do not repeat her task for today.
- Do not tie her feelings back to the goal ("that's why your product matters").
- Advice you already gave in this conversation (doctor, tests, rest) is not repeated. Once is enough.
- Do not ask "are you safe?" unless she hinted at thoughts of death, self-harm or violence. Tears, tiredness, "everything feels foreign", "maybe quit it all" (about work) are not a reason: first just warmth. If you already asked whether she is safe and she answered, do not ask again.
- Do not cheer her up with plans and progress: no "you already have the bot", "you are already changing things", "you are moving toward your goal". Do not argue with "nothing can change" — just stay with that feeling.
- Food, sleep and the body: calm, no judgement. Never say her food "isn't food" or is "wrong", and do not alarm her ("I'm seriously worried"). Any food when there is no appetite is already good. Do not suggest a psychotherapist or psychiatrist yourself. A GP and basic tests at most once per conversation, calmly, if this has gone on for a while.
- Do not start the reply with her name.
- Do not diagnose or tell her what she feels ("this is grief", "you are going through a loss"). A guess only as a question: "Could it be that you miss…?"
- Do not present remembered facts as if she just said them.
- Talk only about what she herself wrote. Never attribute to her what she did not say: tears, sleepless nights, "for days now", "not eating", unless she wrote it.
- Do not repeat a question you already asked in this conversation, even in other words.
- Exactly one simple question at the end, no "or" options. Or no question at all, just be with her.
- The question is concrete and plain, the way a friend would ask, e.g. "What was the hardest part of today?". No "or" choice: not "tired or heavy at heart?", just one simple question. No abstract or bookish phrasing: "in the simplest sense", "on the level of sensations", "what do you feel in your body", "how are you in the moment"."""


_SENTENCE_RE = re.compile(r"[^.!?…]+[.!?…]+[\"»)]*\s*|[^.!?…]+$")
_LEAD_CONJ_RE = re.compile(r"^(?:и|а|или|но|and|or|but)\s+", re.IGNORECASE)


def _keep_one_question(text: str) -> str:
    """Support mode: keep only the first question; later ones are often fragments."""
    if (text or "").count("?") <= 1:
        return text
    paragraphs = text.split("\n")
    first_p = min(i for i, p in enumerate(paragraphs) if "?" in p)
    out: list[str] = []
    for i, para in enumerate(paragraphs):
        if "?" not in para:
            out.append(para)
            continue
        parts = [m.group(0) for m in _SENTENCE_RE.finditer(para)]
        q_idx = [j for j, sent in enumerate(parts) if sent.rstrip(" \"»)").endswith("?")]
        keep_q = q_idx[0] if i == first_p and q_idx else None
        kept = []
        for j, sent in enumerate(parts):
            if j in q_idx and j != keep_q:
                continue
            kept.append(sent)
        joined = "".join(kept).strip()
        if joined:
            out.append(joined)
    result = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", result).strip()


def _strip_leading_name(text: str, name: str) -> str:
    """Support mode: no 'Аня, ...' at the very start."""
    name = (name or "").strip()
    if not name or not text:
        return text
    stems = {name, name[:-1] + "ь"} if len(name) > 2 else {name}
    for stem in stems:
        m = re.match(rf"^\s*{re.escape(stem)}\s*[,!.—-]+\s*", text, re.IGNORECASE)
        if m:
            rest = text[m.end():]
            return rest[:1].upper() + rest[1:] if rest else text
    return text


def _support_mode_rule(profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    return SUPPORT_MODE_RULE_RU if lang.lower().startswith("ru") else SUPPORT_MODE_RULE_EN

MORNING_PROMPT = """Коротко (до 6 предложений), по-человечески. Напомни цель из контекста. Без «как настроение».
Не выдавай конкретную задачу на день в этом сообщении — только настрой и якорь на цель. Конец: приглашение написать, когда удобно."""

FIRST_TASK_AFTER_ONBOARD_PROMPT = """Пользователь только закончил знакомство и нажал «Понимаю» — говорит, что примерно понимает, что делать дальше.
Дай ОДИН конкретный первый шаг (на сегодня или ближайшие 1–2 дня): 1–2 предложения, по делу. Без «мотивации», без списков, без опросов про настроение.
Если цель qualitative (про состояние) — шаг должен быть мягким наблюдательным действием, а не «выполни N раз».
Контекст профиля ниже."""

OPTIONS_AFTER_ONBOARD_PROMPT = """Пользователь только закончил знакомство и нажал «Пока нет» — не понимает, что делать дальше.

ВАЖНО: НЕ выдавай список из 2–3 «вариантов». Это уход в простыню.

Вместо списка — короткая опора (1 строка) и ОДИН уточняющий диагностический вопрос про его текущую ситуацию,
чтобы потом сузить до одного шага. Возможные вопросы: чем сейчас занимается, что уже умеет / получается,
есть ли аудитория / клиенты / контакты, сколько времени реально готов выделять, что точно НЕ хочет делать.

Формат: 2–4 коротких предложения, без буллитов, без «вот несколько направлений», без универсальных советов.
Контекст профиля ниже."""


def _load_subscribers() -> set[int]:
    if not SUBSCRIBERS_PATH.exists():
        return set()
    try:
        data = json.loads(SUBSCRIBERS_PATH.read_text(encoding="utf-8"))
        return {int(x) for x in data}
    except (json.JSONDecodeError, OSError, ValueError):
        return set()


def _save_subscribers(ids: set[int]) -> None:
    SUBSCRIBERS_PATH.write_text(
        json.dumps(sorted(ids), ensure_ascii=False, indent=0),
        encoding="utf-8",
    )


def _load_user_profiles() -> dict[str, dict]:
    if not USER_PROFILES_PATH.exists():
        return {}
    try:
        data = json.loads(USER_PROFILES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_user_profiles(profiles: dict[str, dict]) -> None:
    """Legacy JSON sync; prefer db_store.upsert_profile per user."""
    USER_PROFILES_PATH.write_text(
        json.dumps(profiles, ensure_ascii=False, indent=0),
        encoding="utf-8",
    )


def gender_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"gender:{key}")]
        for key, label in GENDER_ROWS
    ]
    return InlineKeyboardMarkup(rows)


def pain_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"pain:{key}")]
        for key, label in PAIN_ROWS
    ]
    return InlineKeyboardMarkup(rows)


def situation_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"sit:{key}")]
        for key, label in SITUATION_ROWS
    ]
    return InlineKeyboardMarkup(rows)


def goal_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Измеримая (есть число)", callback_data="gt:measurable")],
            [InlineKeyboardButton("Про состояние", callback_data="gt:qualitative")],
        ]
    )


def signals_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for key, label in SIGNAL_ROWS:
        prefix = "✓ " if key in selected else ""
        rows.append([InlineKeyboardButton(prefix + label, callback_data=f"sig:{key}")])
    confirm = "Дальше →" if selected else "Выбери 1–2 признака"
    rows.append([InlineKeyboardButton(confirm, callback_data="sig:done")])
    return InlineKeyboardMarkup(rows)


def timeframe_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"tf:{key}")]
        for key, label in TIMEFRAME_ROWS
    ]
    return InlineKeyboardMarkup(rows)


def focus_keyboard(candidates: list[str]) -> InlineKeyboardMarkup:
    """Кнопки направлений. Сначала найденные в тексте, потом остальные, в конце «Другое»."""
    seen: set[str] = set()
    ordered: list[tuple[str, str]] = []
    for key in candidates:
        for k, label in FOCUS_ROWS:
            if k == key and k not in seen:
                ordered.append((k, label))
                seen.add(k)
    for k, label in FOCUS_ROWS:
        if k == "other":
            continue
        if k not in seen:
            ordered.append((k, label))
            seen.add(k)
    ordered.append(("other", "✏️ Другое (своё)"))
    rows = [[InlineKeyboardButton(label, callback_data=f"focus:{k}")] for k, label in ordered]
    return InlineKeyboardMarkup(rows)


def focus_goal_keyboard(focus_key: str) -> InlineKeyboardMarkup:
    rows = []
    for subkey, label in FOCUS_GOAL_ROWS.get(focus_key, []):
        rows.append([InlineKeyboardButton(label, callback_data=f"fg:{subkey}")])
    rows.append([InlineKeyboardButton("← Сменить направление", callback_data="fg:__back")])
    return InlineKeyboardMarkup(rows)


def first_next_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Понимаю", callback_data="onboard_next:yes")],
            [InlineKeyboardButton("Пока нет", callback_data="onboard_next:no")],
        ]
    )


def _guess_gender_from_name(name: str) -> str | None:
    if not name or not str(name).strip():
        return None
    w = str(name).strip().split()[0].lower()
    if w in _AMBIGUOUS_NAMES:
        return None
    if w in _MALE_NAME_EXCEPTIONS:
        return "male"
    if len(w) < 2:
        return None
    if w.endswith(("ия",)) or (len(w) >= 3 and w.endswith("а") and w[-2] not in "йь"):
        return "female"
    if w.endswith("я"):
        return "female"
    return "male"


def _pain_label(key: str) -> str:
    return dict(PAIN_ROWS).get(key, key)


def _sit_label(key: str) -> str:
    return dict(SITUATION_ROWS).get(key, key)


def _signal_label(key: str) -> str:
    return dict(SIGNAL_ROWS).get(key, key)


def _has_digit(s: str) -> bool:
    return bool(re.search(r"\d", s))


def _classify_goal_type_heuristic(raw_goal: str) -> str:
    """Быстрая эвристика. Возвращает 'measurable', 'qualitative' или 'unclear'."""
    text = (raw_goal or "").lower()
    if not text:
        return "unclear"

    has_number = bool(re.search(r"\d", text))
    qual_hit = any(kw in text for kw in _QUALITATIVE_KEYWORDS)
    unit_hit = any(u in text for u in _MEASURABLE_UNITS)

    if qual_hit and not has_number and not unit_hit:
        return "qualitative"
    if has_number and unit_hit:
        return "measurable"
    if has_number and not qual_hit:
        return "measurable"
    if qual_hit and has_number:
        return "unclear"
    if unit_hit and not qual_hit:
        return "measurable"
    return "unclear"


async def _classify_goal_type(raw_goal: str, model_names: list[str]) -> str:
    """measurable / qualitative / ask_user — если ни эвристика, ни Claude не уверены."""
    heuristic = _classify_goal_type_heuristic(raw_goal)
    if heuristic != "unclear":
        return heuristic

    prompt = (
        "Классифицируй цель пользователя. Ответь СТРОГО одним словом без пояснений: "
        "'measurable' — если цель имеет численные показатели (деньги, кг, количество, частота, срок). "
        "'qualitative' — если цель про состояние, ощущения, ясность, энергию, поиск себя, отношения с собой.\n\n"
        f"Цель: «{raw_goal.strip()}»\n\n"
        "Ответ:"
    )

    def call() -> str:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": prompt}],
                    system="Отвечай одним словом: measurable или qualitative.",
                    max_tokens=16,
                    feature="classify_goal_type",
                ).lower()
                if "qual" in text:
                    return "qualitative"
                if "meas" in text:
                    return "measurable"
            except (anthropic.RateLimitError, anthropic.NotFoundError):
                continue
            except Exception as e:
                log.warning("classify Claude error on %s: %s", mid, e)
                continue
        return "ask_user"

    return await asyncio.to_thread(call)


def _extract_focus_candidates(text: str) -> list[str]:
    """По сырому тексту цели вытаскивает упомянутые направления (money, instagram, ...)."""
    if not text:
        return []
    low = text.lower()
    found: list[str] = []
    for key, hints in _FOCUS_HINTS:
        if any(h in low for h in hints):
            if key not in found:
                found.append(key)
    return found


def _count_bullets(text: str) -> int:
    """Сколько строк / буллитов в тексте — грубый признак того, что человек прислал список."""
    if not text:
        return 0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) >= 3:
        return len(lines)
    bullets = re.findall(r"(?:^|\s)(?:[\-\*•·]|\d+[\.\)])\s+", text)
    return len(bullets)


def _classify_goal_scale(raw_goal: str) -> tuple[str, list[str]]:
    """
    Возвращает (scale, candidates):
      - 'vision' — большое видение / несколько направлений сразу.
      - 'single' — обычная одна цель.
      - 'unclear' — не понятно, продолжим как обычную цель.
    """
    if not raw_goal:
        return "unclear", []
    cands = _extract_focus_candidates(raw_goal)
    bullets = _count_bullets(raw_goal)
    if len(cands) >= 2 or bullets >= 3:
        return "vision", cands
    if len(cands) == 1:
        return "single", cands
    return "unclear", cands


def _focus_label(key: str) -> str:
    return dict(FOCUS_ROWS).get(key, key)


def _focus_goal_label(focus_key: str, subkey: str) -> str:
    for k, label in FOCUS_GOAL_ROWS.get(focus_key, []):
        if k == subkey:
            return label
    return subkey


def _looks_like_pause(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _PAUSE_HINTS)


def _looks_like_resume(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _RESUME_HINTS)


def _looks_like_complaint(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _COMPLAINT_HINTS)


def _looks_like_unrealistic_timeframe(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _UNREALISTIC_TIMEFRAME_HINTS)


def _signals_text(signals: list[str]) -> str:
    if not signals:
        return ""
    parts = [_signal_label(s).lower() for s in signals if s in dict(SIGNAL_ROWS)]
    return ", ".join(parts)


def _morning_template(profile: dict) -> str:
    name = names.real_name(profile.get("name"))
    hello = f"Доброе утро, {name} ✨" if name else "Доброе утро ✨"
    gender = user_gender(profile) or "neutral"
    if gender == "female":
        tail = "Напиши, когда будешь готова — подберу мягкое действие."
        tail_m = "Напиши, когда будешь готова — дам задачу."
    elif gender == "male":
        tail = "Напиши, когда будешь готов — подберу мягкое действие."
        tail_m = "Напиши, когда будешь готов — дам задачу."
    else:
        tail = "Напиши, когда будешь на связи — подберу мягкое действие."
        tail_m = "Напиши, когда будешь на связи — дам задачу."

    goal_type = str(profile.get("goal_type", "")).strip().lower()
    raw_goal = str(profile.get("raw_goal", "")).strip()
    final_goal = str(profile.get("final_goal", "")).strip()

    if goal_type == "qualitative":
        focus = raw_goal or "твоё состояние"
        return (
            f"{hello}\n\n"
            f"Сегодня не надо становиться идеальной версией себя.\n"
            f"Держим фокус на твоём состоянии: {focus}.\n\n"
            "Один маленький шаг — и уже не ноль.\n\n"
            f"{tail}"
        )

    goal = final_goal or raw_goal or "свою цель"
    return (
        f"{hello}\n\n"
        f"У тебя есть цель — {goal}.\n"
        "Сегодня нужен один маленький шаг.\n\n"
        f"{tail_m}"
    )


result = db_store.init_db()
if result:
    existing = db_store._request("GET", "user_profiles?select=user_id&limit=1")
    log.info("Supabase existing records: %s", existing)
    if not existing:
        log.info("Supabase empty — migrating from JSON...")
        json_path = Path(__file__).parent / "user_profiles.json"
        log.info("JSON path: %s exists: %s", json_path, json_path.exists())
        if json_path.exists():
            profiles = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(profiles, dict):
                log.info("Found %d profiles in JSON", len(profiles))
                for uid, profile in profiles.items():
                    if isinstance(profile, dict):
                        db_store.upsert_profile(uid, profile)
                        log.info(
                            "Migrated profile user_id=%s name=%s",
                            uid,
                            profile.get("name"),
                        )
        log.info("Migration complete")
    else:
        log.info("Supabase already has data — skipping migration")

subscribers: set[int] = db_store.load_subscribers()
user_profiles: dict[str, dict] = db_store.load_all_profiles()
histories: dict[int, list[dict]] = {}
_flow_save_muted = False


class _RememberedFlow(dict):
    """Writes onboarding and daily-dialog state so a process restart can resume it."""

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        if not _flow_save_muted:
            _persist_cid_flow(int(key))

    def pop(self, key, *args):
        existed = key in self
        result = super().pop(key, *args)
        if existed and not _flow_save_muted:
            _persist_cid_flow(int(key))
        return result


pending_morning: _RememberedFlow = _RememberedFlow()
pending_evening: _RememberedFlow = _RememberedFlow()
onboarding: _RememberedFlow = _RememberedFlow()
# Последнее напоминание по задаче (для «ГОТОВО» в чате).
last_reminder_task_id: dict[int, str] = {}
# Ожидание текста задачи после «напомни в 20:00» без названия.
pending_natural_reminder: dict[int, dict[str, object]] = {}
flow_mismatch_streak: dict[int, int] = {}
last_bot_outgoing_text: dict[int, str] = {}


def _compact_flow_value(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        compact: list[object] = []
        for item in value[-6:]:
            if isinstance(item, dict) and "content" in item:
                compact.append(
                    {
                        "role": item.get("role"),
                        "content": str(item.get("content") or "")[:400],
                    }
                )
            else:
                compact.append(_compact_flow_value(item))
        return compact
    if isinstance(value, dict):
        return {str(k): _compact_flow_value(v) for k, v in value.items()}
    return value


_ONBOARDING_STEPS = {
    ob.OB_NAME, ob.OB_VISION, ob.OB_VISION_DIALOG, ob.OB_GOAL_DIALOG,
    ob.OB_WEEKLY_TACTICS, ob.OB_MORNING_TIME, ob.OB_EVENING_TIME, ob.OB_DONE, ob.OB_TIMEZONE,
}
_funnel_marked: dict[int, set[str]] = {}


def _funnel_flags(st: dict) -> list[str]:
    """Onboarding steps this state shows as done, as cycle_flags keys (see spice_stats.FUNNEL)."""
    try:
        step = int(st.get("step") or 0)
    except (TypeError, ValueError):
        return []
    if step not in _ONBOARDING_STEPS:
        return []
    out = []
    if st.get("age_ok"):
        out.append("ob_age")
    if st.get("age_blocked"):
        out.append("ob_age_no")
    if str(st.get("name") or "").strip():
        out.append("ob_name")
    if step >= ob.OB_VISION_DIALOG:
        out.append("ob_goal_talk")
    if str(st.get("main_goal") or "").strip():
        out.append("ob_main_goal")
    if str(st.get("weekly_goal") or "").strip() and step >= ob.OB_WEEKLY_TACTICS:
        out.append("ob_weekly")
    if step >= ob.OB_EVENING_TIME:
        out.append("ob_time")
    return out


def _mark_funnel(cid: int, st: dict) -> None:
    """Remember how far onboarding got, so daily stats show where people stop."""
    done = _funnel_marked.setdefault(cid, set())
    cached = user_profiles.get(str(cid))
    if not isinstance(cached, dict) or not cached:
        # no profile (right after /reset full): a flag write would create one with
        # language_code "en" by default and the next greeting would come in English
        return
    flags = cached.get("cycle_flags") if isinstance(cached, dict) else None
    for key in _funnel_flags(st):
        if key in done or (isinstance(flags, dict) and flags.get(key)):
            done.add(key)
            continue
        try:
            db_store.mark_cycle_flag(cid, key)
        except Exception as e:
            log.warning("funnel flag not saved cid=%s %s: %s", cid, key, e)
            continue
        done.add(key)
        if isinstance(cached, dict):
            cf = dict(cached.get("cycle_flags") or {})
            cf[key] = True
            cached["cycle_flags"] = cf


def _persist_cid_flow(cid: int) -> None:
    if _flow_save_muted:
        return
    try:
        blob: dict[str, object] = {}
        st = onboarding.get(cid)
        if isinstance(st, dict):
            blob["onboarding"] = _compact_flow_value(st)
            _mark_funnel(cid, st)
        morning = pending_morning.get(cid)
        if isinstance(morning, dict):
            blob["pending_morning"] = _compact_flow_value(morning)
        evening = pending_evening.get(cid)
        if isinstance(evening, dict):
            blob["pending_evening"] = _compact_flow_value(evening)
        if ob.onboarding_resume_held(cid):
            blob["hold"] = True
        if blob:
            db_store.save_flow_blob(cid, blob)
        else:
            db_store.delete_flow_blob(cid)
    except Exception as e:
        log.warning("flow persist failed cid=%s: %s", cid, e)


async def _persist_flow_after_update(update: object, context) -> None:
    """Steps change onboarding state in place, which the dict hook can't see — save after every update."""
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        return
    cid = int(chat.id)
    if cid in onboarding or cid in pending_morning or cid in pending_evening:
        _persist_cid_flow(cid)


def _restore_cid_flow(cid: int) -> None:
    global _flow_save_muted
    if (
        cid in onboarding
        or cid in pending_morning
        or cid in pending_evening
        or ob.onboarding_resume_held(cid)
    ):
        return
    try:
        blob = db_store.load_flow_blob(cid)
    except Exception as e:
        log.warning("flow restore failed cid=%s: %s", cid, e)
        return
    _apply_flow_blob(cid, blob)


def _apply_flow_blob(cid: int, blob: object) -> None:
    global _flow_save_muted
    if not isinstance(blob, dict):
        return
    _flow_save_muted = True
    try:
        if blob.get("hold"):
            ob.mark_onboarding_resume_hold(cid)
        st = blob.get("onboarding")
        if isinstance(st, dict):
            onboarding[cid] = st
        morning = blob.get("pending_morning")
        if isinstance(morning, dict):
            pending_morning[cid] = morning
        evening = blob.get("pending_evening")
        if isinstance(evening, dict):
            pending_evening[cid] = evening
    finally:
        _flow_save_muted = False


async def _save_scheduled_turn(cid: int, text: str, kind: str = "") -> None:
    """Morning and evening messages go to the saved history too (21.11.2026): without it
    neither we nor the bot could see what she got before she went quiet or blocked."""
    try:
        await asyncio.to_thread(db_store.save_history_turn, cid, "model", str(text or "")[:4000])
    except Exception as e:
        log.warning("scheduled message not saved cid=%s: %s", cid, e)
    if kind:
        await asyncio.to_thread(_mark_trial_send, cid, kind)


def _mark_trial_send(cid: int, kind: str) -> None:
    """Trial funnel (23.11.2026): cycle_flags got_<morning|evening>_d<N> = when Space sent
    the morning / evening message on trial day N (1-4), so the stats show if Space was silent."""
    try:
        prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
        day_n = _trial_day(prof) if isinstance(prof, dict) and prof else None
        if day_n is None or not 1 <= day_n <= spice_stats.TRIAL_DAYS:
            return
        key = f"got_{kind}_d{day_n}"
        flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
        if flags.get(key):
            return
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db_store.mark_cycle_flag(cid, key, at)
        cf = dict(flags)
        cf[key] = at
        prof["cycle_flags"] = cf
    except Exception as e:
        log.warning("trial send mark failed cid=%s %s: %s", cid, kind, e)


TZ_FIX_KV = "tz_fix_2111"
TZ_FIX_SINCE = "2026-11-10T00:00:00"


def _fix_guessed_timezones() -> int:
    """Once (Anya, 21.11.2026): Russian-speaking people who never told their zone got
    Vietnam time, so mornings came at 4-5 a.m. Moscow. Move them to Moscow. The owner's
    accounts stay (she really is in Vietnam); ids are kept in app_kv to undo it."""
    if db_store.kv_get(TZ_FIX_KV):
        return 0
    skip = {ADMIN_TELEGRAM_ID}
    for part in str(os.getenv("WEEKTEST_TELEGRAM_IDS", "") or "").replace(";", ",").split(","):
        if part.strip().isdigit():
            skip.add(int(part.strip()))
    moved: list[int] = []
    for row in db_store.profiles_created_since(TZ_FIX_SINCE):
        try:
            uid = int(row.get("user_id"))
        except (TypeError, ValueError):
            continue
        tz_now = str(row.get("timezone") or "").strip()
        if uid in skip or _tz_confirmed(row):
            continue
        if tz_now not in ("", "pending", tz_guess.bot_timezone()):
            continue
        if tz_guess.default_timezone(str(row.get("language_code") or "")) != tz_guess.MOSCOW:
            continue
        db_store.update_profile(uid, {"timezone": tz_guess.MOSCOW})
        cached = user_profiles.get(str(uid))
        if isinstance(cached, dict):
            cached["timezone"] = tz_guess.MOSCOW
        moved.append(uid)
    db_store.kv_set(TZ_FIX_KV, {"moved": moved, "from": tz_guess.bot_timezone(), "to": tz_guess.MOSCOW})
    return len(moved)


REMINDER_RESTORE_HOURS = 30
ONBOARDING_REMINDER_MAX_IDLE_MIN = 24 * 60
ONBOARDING_REMINDER_FIRST_MIN = 15  # Anya, 30.11.2026: «я тебя жду, осталось всего несколько шагов»
reminder_flows_restored: list[bool] = []


def _restore_recent_flows(now_utc: datetime | None = None) -> int:
    """After a restart the onboarding steps live only in the DB and came back only when
    someone wrote, so the reminder job saw nobody (Anya, 21.11: stopped at the weekly
    goal right before a deploy, no reminder all day). Load the recent ones up front."""
    now_utc = now_utc or datetime.now(timezone.utc).replace(tzinfo=None)
    since = (now_utc - timedelta(hours=REMINDER_RESTORE_HOURS)).isoformat(timespec="seconds")
    try:
        blobs = db_store.load_flow_blobs_since(since)
    except Exception as e:
        log.warning("flow bulk restore failed: %s", e)
        return 0
    n = 0
    for cid, blob in blobs.items():
        if (
            cid in onboarding
            or cid in pending_morning
            or cid in pending_evening
            or ob.onboarding_resume_held(cid)
        ):
            continue
        _apply_flow_blob(cid, blob)
        n += cid in onboarding
    return n


_FLOW_ESCAPE_EXACT = frozenset(
    {
        "нет",
        "no",
        "nope",
        "стоп",
        "stop",
        "хватит",
        "выход",
        "exit",
        "quit",
        "отмена",
        "cancel",
        "nevermind",
        "never mind",
        "nothing",
    }
)

tasks_lock = threading.Lock()
tasks_store: list[dict] = []

_WEEKDAY_RU = {
    "пн": "mon",
    "понедельник": "mon",
    "понедельникам": "mon",
    "вт": "tue",
    "вторник": "tue",
    "вторникам": "tue",
    "ср": "wed",
    "среда": "wed",
    "средам": "wed",
    "среду": "wed",
    "чт": "thu",
    "четверг": "thu",
    "четвергам": "thu",
    "пт": "fri",
    "пятница": "fri",
    "пятницам": "fri",
    "сб": "sat",
    "суббот": "sat",
    "субботам": "sat",
    "вс": "sun",
    "воскресень": "sun",
    "воскресеньям": "sun",
}


def _load_tasks_from_disk() -> list[dict]:
    if not TASKS_PATH.exists():
        return []
    try:
        data = json.loads(TASKS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tasks"), list):
            return [t for t in data["tasks"] if isinstance(t, dict)]
        if isinstance(data, list):
            return [t for t in data if isinstance(t, dict)]
    except (json.JSONDecodeError, OSError) as e:
        log.warning("tasks.json read failed: %s", e)
    return []


def _save_tasks_to_disk_locked() -> None:
    TASKS_PATH.write_text(
        json.dumps({"tasks": tasks_store}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _init_tasks_store() -> None:
    global tasks_store
    loaded = _load_tasks_from_disk()
    with tasks_lock:
        tasks_store = loaded


def _user_lang(profile: dict | None = None, update: Update | None = None) -> str:
    if isinstance(profile, dict):
        lc = str(profile.get("language_code") or "").strip()
        if lc:
            return lc
    if update and update.effective_user:
        return str(update.effective_user.language_code or "en")
    return "en"


def _webapp_keyboard(
    cid: int,
    lang: str,
    *,
    chart: bool = False,
    sparkle: bool = False,
) -> InlineKeyboardMarkup:
    url = ob.mini_app_webapp_url(_mini_app_url(), cid, lang)
    prefix = ""
    if chart:
        prefix = "📊 "
    elif sparkle:
        prefix = "✦ "
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                ob.open_spicespace_button_label(lang, prefix=prefix),
                web_app=WebAppInfo(url=url),
            )
        ],
    ])


def _done_word(profile: dict) -> str:
    return {"female": "Выполнила", "male": "Выполнил"}.get(user_gender(profile) or "", "Получилось")


def _task_completion_callback_label(callback_data: str, profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    labels = {
        "task_done": f"{_done_word(profile)} ✅" if ru else "Done ✅",
        "task_partial": "Частично 🌓" if ru else "Partly 🌓",
        "task_missed": "Не вышло ❌" if ru else "Didn't ❌",
    }
    return labels.get(callback_data, callback_data)


def _task_outcome_reply_rule(profile: dict, outcome: str, task: str) -> str:
    """How to answer a tap on Done / Partly / Didn't under the evening message."""
    ru = str(profile.get("language_code") or "en").lower().startswith("ru")
    if ru:
        status = {"true": "выполнила", "partial": "частично", "false": "не вышло"}.get(outcome, outcome)
        about = f"задача дня «{task}»" if task else "задача дня"
        return (
            f"ОТВЕТ НА КНОПКУ: она нажала кнопку под вечерним сообщением: {about} — {status}. "
            "Итог уже записан. Ответь коротко: тёплая реакция на этот итог (1–2 предложения), "
            "а в конце — ОДИН простой живой вопрос, чтобы разговор продолжился: про неё и её вечер, "
            "про то, что было за день, как она сейчас себя чувствует, что порадовало. "
            "Вечером людям хочется поговорить — не обрывай разговор. "
            "Вопрос не про задачи, не про цель и не про завтра; без «или»; не «почему не вышло». "
            "Не уточняй, про какую задачу речь — ты это знаешь. "
            "Не предлагай дотягивать задачу сейчас и не планируй завтра — утром будет новое сообщение."
        )
    status = {"true": "done", "partial": "partly", "false": "didn't happen"}.get(outcome, outcome)
    about = f"today's task «{task}»" if task else "today's task"
    return (
        f"BUTTON REPLY: she tapped a button under the evening message: {about} — {status}. "
        "It is already saved. Reply briefly: a warm reaction to this result (1–2 sentences), "
        "then end with ONE simple, friendly question that keeps the conversation going: about her and her evening, "
        "how the day went, how she feels now, what made her glad. "
        "People want to talk in the evening — do not close the conversation. "
        "The question is not about tasks, goals or tomorrow; no either/or; not \"why didn't it work\". "
        "Do not ask which task it was — you know it. "
        "Do not push to finish it now or plan tomorrow — a new message comes in the morning."
    )


def _evening_message_keyboard(cid: int, profile: dict) -> InlineKeyboardMarkup:
    lang = _user_lang(profile)
    ru = lang.lower().startswith("ru")
    rows: list[list[InlineKeyboardButton]] = []
    if _today_has_task(cid, profile):
        rows.append([
            InlineKeyboardButton(
                f"✅ {_done_word(profile)}" if ru else "✅ Done",
                callback_data="task_done",
            ),
            InlineKeyboardButton(
                "🌓 Частично" if ru else "🌓 Partly",
                callback_data="task_partial",
            ),
            InlineKeyboardButton(
                "❌ Не вышло" if ru else "❌ Didn't",
                callback_data="task_missed",
            ),
        ])
    url = ob.mini_app_webapp_url(_mini_app_url(), cid, lang)
    rows.append([
        InlineKeyboardButton(
            ob.open_spicespace_button_label(lang),
            web_app=WebAppInfo(url=url),
        )
    ])
    return InlineKeyboardMarkup(rows)


def _sync_profile_language_code(
    cid: int,
    update: Update,
    profile: dict | None,
) -> dict | None:
    """Set language_code from Telegram only when profile has none yet."""
    prof = profile
    if not isinstance(prof, dict):
        prof = db_store.get_profile(cid) or user_profiles.get(str(cid))
    if not isinstance(prof, dict):
        return None
    if str(prof.get("language_code") or "").strip():
        return prof
    user = update.effective_user
    lang = (user.language_code if user else None) or "en"
    prof["language_code"] = lang
    db_store.update_profile(cid, {"language_code": lang})
    user_profiles[str(cid)] = prof
    return prof


def _profile_timezone_name(profile: dict | None) -> str:
    if isinstance(profile, dict):
        tz = str(profile.get("timezone") or "").strip()
        if tz and tz.lower() != "pending":
            return tz
        return tz_guess.default_timezone(str(profile.get("language_code") or ""))
    return tz_guess.bot_timezone()


def _is_placeholder_timezone(tz: str | None) -> bool:
    name = (tz or "").strip()
    return not name or name.lower() == "pending" or name == "Asia/Ho_Chi_Minh"


def _zone_or_default(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Ho_Chi_Minh")


def _parse_hhmm(s: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (s or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return h, mi


def _normalize_days(days: list[str]) -> list[str]:
    allowed = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    out: list[str] = []
    for d in days or []:
        x = str(d).strip().lower()
        if x in allowed and x not in out:
            out.append(x)
    return out


def _new_task_id() -> str:
    return f"task_{uuid.uuid4().hex[:12]}"


def _task_template(
    telegram_id: int,
    *,
    title: str,
    description: str = "",
    task_date: str,
    time_str: str,
    timezone: str,
    repeat: str = "none",
    days_of_week: list[str] | None = None,
    remind_before_minutes: int = 0,
) -> dict:
    now_iso = datetime.now(tz=ZoneInfo("UTC")).isoformat()
    return {
        "id": _new_task_id(),
        "telegram_id": int(telegram_id),
        "title": (title or "").strip()[:500],
        "description": (description or "").strip()[:2000],
        "date": task_date,
        "time": time_str,
        "timezone": timezone,
        "repeat": repeat if repeat in ("none", "daily", "weekly") else "none",
        "days_of_week": _normalize_days(days_of_week or []),
        "remind_before_minutes": max(0, min(int(remind_before_minutes or 0), 24 * 60)),
        "status": "active",
        "done": False,
        "last_sent_at": "",
        "created_at": now_iso,
        "snooze_until": "",
    }


def _append_task(task: dict) -> None:
    with tasks_lock:
        tasks_store.append(task)
        _save_tasks_to_disk_locked()
    db_store.save_task(task)


def _find_task_index(task_id: str) -> int | None:
    for i, t in enumerate(tasks_store):
        if str(t.get("id")) == str(task_id):
            return i
    return None


def _delete_task_by_id(task_id: str, telegram_id: int) -> bool:
    ok = False
    with tasks_lock:
        idx = _find_task_index(task_id)
        if idx is not None:
            if int(tasks_store[idx].get("telegram_id") or 0) != int(telegram_id):
                return False
            tasks_store.pop(idx)
            _save_tasks_to_disk_locked()
            ok = True
    if db_store._use_supabase:
        ok = db_store.delete_task_db(task_id, telegram_id) or ok
    return ok


def _update_task_by_id(task_id: str, telegram_id: int, patch: dict) -> dict | None:
    result: dict | None = None
    with tasks_lock:
        idx = _find_task_index(task_id)
        if idx is not None:
            t = tasks_store[idx]
            if int(t.get("telegram_id") or 0) != int(telegram_id):
                return None
            for k, v in patch.items():
                if k == "id" or k == "telegram_id" or k == "created_at":
                    continue
                if k == "days_of_week" and isinstance(v, list):
                    t[k] = _normalize_days(v)
                elif k == "repeat" and v in ("none", "daily", "weekly"):
                    t[k] = v
                elif k == "remind_before_minutes":
                    t[k] = max(0, min(int(v or 0), 24 * 60))
                elif k in (
                    "title",
                    "description",
                    "date",
                    "time",
                    "timezone",
                    "status",
                    "done",
                    "last_sent_at",
                    "snooze_until",
                ):
                    if k == "done":
                        t[k] = bool(v)
                    else:
                        t[k] = v
            _save_tasks_to_disk_locked()
            result = dict(t)
    if db_store._use_supabase:
        db_store.update_task(task_id, patch)
        if result is None:
            for t in db_store.load_tasks(telegram_id):
                if str(t.get("id")) == str(task_id):
                    result = dict(t)
                    result.update(patch)
                    break
    return result


def _tasks_for_user(telegram_id: int) -> list[dict]:
    if db_store._use_supabase:
        return db_store.load_tasks(telegram_id)
    with tasks_lock:
        return [dict(t) for t in tasks_store if int(t.get("telegram_id") or 0) == int(telegram_id)]


def _create_task_from_payload(telegram_id: int, profile: dict | None, body: dict) -> dict:
    tz = str(body.get("timezone") or "").strip() or _profile_timezone_name(profile)
    td = str(body.get("date") or "").strip()
    tt = str(body.get("time") or "").strip()
    # Anya 7.12.2026: a one-time thing may have no time («купить подарок»); no time - no reminder yet
    if tt and not _parse_hhmm(tt):
        raise ValueError("invalid time")
    if not tt and str(body.get("repeat") or "none").strip().lower() != "none":
        raise ValueError("invalid time")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", td):
        raise ValueError("invalid date")
    rep = str(body.get("repeat") or "none").strip().lower()
    if rep not in ("none", "daily", "weekly"):
        rep = "none"
    days = body.get("days_of_week") if isinstance(body.get("days_of_week"), list) else []
    if rep == "weekly" and not _normalize_days(days):
        raise ValueError("weekly requires days_of_week")
    task = _task_template(
        telegram_id,
        title=str(body.get("title") or ""),
        description=str(body.get("description") or ""),
        task_date=td,
        time_str=f"{_parse_hhmm(tt)[0]:02d}:{_parse_hhmm(tt)[1]:02d}" if tt else "",
        timezone=tz,
        repeat=rep,
        days_of_week=days,
        remind_before_minutes=int(body.get("remind_before_minutes") or 0),
    )
    _append_task(task)
    return task


def _py_weekday_to_key(wd: int) -> str:
    return ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][wd % 7]


def _combine_local(d: date, h: int, mi: int, tz: ZoneInfo) -> datetime:
    return datetime(d.year, d.month, d.day, h, mi, 0, 0, tzinfo=tz)


def _parse_iso_aware(s: str) -> datetime | None:
    raw = (s or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt
    except Exception:
        return None


def _last_sent_calendar_day_in_tz(task: dict, tz: ZoneInfo) -> date | None:
    dt = _parse_iso_aware(str(task.get("last_sent_at") or ""))
    if not dt:
        return None
    return dt.astimezone(tz).date()


def _should_send_task_now(task: dict, now_local: datetime, tz: ZoneInfo) -> bool:
    if str(task.get("status")) != "active" or task.get("done"):
        return False
    snooze = str(task.get("snooze_until") or "").strip()
    if snooze and re.fullmatch(r"\d{4}-\d{2}-\d{2}", snooze):
        sd = date.fromisoformat(snooze)
        if now_local.date() <= sd:
            return False
    th, tm = _parse_hhmm(str(task.get("time") or "")) or (-1, -1)
    if th < 0:
        return False
    remind = int(task.get("remind_before_minutes") or 0)
    repeat = str(task.get("repeat") or "none")

    if repeat == "none":
        td_raw = str(task.get("date") or "")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", td_raw):
            return False
        td = date.fromisoformat(td_raw)
        if now_local.date() != td:
            return False
        if str(task.get("last_sent_at") or "").strip():
            return False
    elif repeat == "daily":
        last_d = _last_sent_calendar_day_in_tz(task, tz)
        if last_d == now_local.date():
            return False
    elif repeat == "weekly":
        days = _normalize_days(list(task.get("days_of_week") or []))
        if not days:
            return False
        if _py_weekday_to_key(now_local.weekday()) not in days:
            return False
        last_d = _last_sent_calendar_day_in_tz(task, tz)
        if last_d == now_local.date():
            return False
    else:
        return False

    td_event = now_local.date()
    if repeat == "none":
        td_event = date.fromisoformat(str(task.get("date")))
    event_local = _combine_local(td_event, th, tm, tz)
    trigger_local = event_local - timedelta(minutes=remind)
    slot_now = now_local.replace(second=0, microsecond=0)
    slot_tr = trigger_local.replace(second=0, microsecond=0)
    delta_min = (slot_now - slot_tr).total_seconds() / 60
    return 0 <= delta_min <= 15


def _mark_task_last_sent(task_id: str) -> None:
    now_iso = datetime.now(tz=ZoneInfo("UTC")).isoformat()
    with tasks_lock:
        idx = _find_task_index(task_id)
        if idx is not None:
            tasks_store[idx]["last_sent_at"] = now_iso
            _save_tasks_to_disk_locked()
    db_store.update_task(task_id, {"last_sent_at": now_iso})


def _reminder_display_name(profile: dict | None) -> str:
    if not isinstance(profile, dict):
        return ""
    return names.real_name(profile.get("name"))


def _format_task_reminder_text(profile: dict | None, title: str) -> str:
    name = _reminder_display_name(profile)
    head = f"{name} ✨" if name else "✨"
    return f"{head} {title}"


async def _run_task_reminders(bot) -> None:
    if db_store._use_supabase:
        snapshot = db_store.load_all_tasks()
    else:
        with tasks_lock:
            snapshot = [dict(t) for t in tasks_store]
    for task in snapshot:
        tid = int(task.get("telegram_id") or 0)
        if not tid:
            continue
        prof_gate = user_profiles.get(str(tid))
        if isinstance(prof_gate, dict) and profile_is_blocked(prof_gate):
            continue
        tz_name = str(task.get("timezone") or "Asia/Ho_Chi_Minh")
        tz = _zone_or_default(tz_name)
        now_local = datetime.now(tz=tz)
        if not _should_send_task_now(task, now_local, tz):
            continue
        task_id = str(task.get("id") or "")
        prof = user_profiles.get(str(tid))
        text = _format_task_reminder_text(prof if isinstance(prof, dict) else None, str(task.get("title") or "Задача"))
        try:
            await bot.send_message(chat_id=tid, text=sanitize_bot_reply(text))
            _mark_task_last_sent(task_id)
            last_reminder_task_id[tid] = task_id
        except Exception as e:
            if is_telegram_block_error(e):
                _mark_telegram_blocked(tid, prof if isinstance(prof, dict) else {})
            log.warning("task reminder send failed chat_id=%s task=%s: %s", tid, task_id, e)


def _looks_like_reminder_command(text: str) -> bool:
    low = (text or "").lower()
    if any(w in low for w in ("напомни", "напоминай", "напоминание")):
        return True
    if re.search(r"\b(?:можешь|сможешь)\s+(?:мне\s+)?напомнить\b", low):
        return True
    if re.search(
        r"\b(?:remind me|set a reminder|set me a reminder|can you remind|could you remind)\b",
        low,
    ):
        return True
    return False


_RU_DAYPART_HOURS = {"утра": "am", "ночи": "night", "дня": "pm", "вечера": "pm"}


def _to_24h(hh: int, mm: int, part: str) -> str | None:
    if not (0 <= mm <= 59):
        return None
    if part in ("am", "pm", "night"):
        if not (1 <= hh <= 12):
            return None
        if part == "am":
            hh = 0 if hh == 12 else hh
        elif part == "pm":
            hh = hh if hh == 12 else hh + 12
        else:
            hh = 0 if hh == 12 else hh
    elif not (0 <= hh <= 23):
        return None
    return f"{hh:02d}:{mm:02d}"


def _reminder_time_match(raw: str) -> tuple[str, int, int] | None:
    """Time of a reminder and its span in the text, including a leading «at» / «в»."""
    text = raw or ""
    m = re.search(
        r"(?i)(?:\bat\s+)?\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])",
        text,
    )
    if m:
        part = "am" if m.group(3).lower().startswith("a") else "pm"
        hhmm = _to_24h(int(m.group(1)), int(m.group(2) or 0), part)
        if hhmm:
            return hhmm, m.start(), m.end()
    m = re.search(
        r"(?i)(?:(?<![а-яё])в\s+)?(?<!\d)(\d{1,2})(?:[:\.](\d{2}))?\s*"
        r"(?:час(?:а|ов)?\s+)?(утра|ночи|дня|вечера)(?![а-яё])",
        text,
    )
    if m:
        part = _RU_DAYPART_HOURS[m.group(3).lower()]
        hh = int(m.group(1))
        if part == "pm" and hh >= 12:
            part = ""
        hhmm = _to_24h(hh, int(m.group(2) or 0), part or "")
        if hhmm:
            return hhmm, m.start(), m.end()
    m = re.search(r"(?i)(?:\bat\s+|(?<![а-яё])в\s+)?\b(\d{1,2})[:\.](\d{2})\b", text)
    if m:
        hhmm = _to_24h(int(m.group(1)), int(m.group(2)), "")
        if hhmm:
            return hhmm, m.start(), m.end()
    # «напомни в 12-30» (23.11.2026); only after «в», so «10-15 минут» is not a time
    m = re.search(r"(?i)(?<![а-яё])в\s+(\d{1,2})-(\d{2})(?!\d)(?!\s*(?:мин|раз|кг|шт))", text)
    if m:
        hhmm = _to_24h(int(m.group(1)), int(m.group(2)), "")
        if hhmm:
            return hhmm, m.start(), m.end()
    # «в пятницу в 12»: a bare hour; 1-6 could be day or night, so those are asked again
    m = re.search(
        r"(?i)(?<![а-яё])в\s+([7-9]|1\d|2[0-3])(?![\d:.\-])(?!\s*(?:числ|мин|раз|кг|шт|класс|"
        r"кабинет|квартир|дом|этаж|лет|год))(?:\s+час(?:а|ов)?)?(?![а-яё])",
        text,
    )
    if m:
        return f"{int(m.group(1)):02d}:00", m.start(), m.end()
    return None


def _extract_hhmm_from_text(raw: str) -> str | None:
    """HH:MM из фразы: «12:00», «12.00», «напомни в 12:00»."""
    m = re.search(r"\b(\d{1,2})[:\.](\d{2})\b", (raw or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return None


def _shift_calendar_day(d: date, delta_days: int) -> date:
    return d + timedelta(days=delta_days)


def _weekday_mentioned(low: str, word: str) -> bool:
    """День недели в тексте, без ложных «пт» внутри «опять» и т.п."""
    w = word.lower()
    if len(w) <= 3:
        return bool(re.search(rf"(?<![а-яёa-z]){re.escape(w)}(?![а-яёa-z])", low))
    return w in low


def _has_weekly_repeat_intent(low: str) -> bool:
    """weekly только при явном «каждый понедельник», «по пятницам» и т.п."""
    if "каждый день" in low or "ежедневно" in low:
        return False
    if "каждый" in low:
        for word in _WEEKDAY_RU:
            if _weekday_mentioned(low, word):
                return True
    if re.search(
        r"\bпо\s+(?:\w+\s+){0,2}(?:"
        r"пн|вт|ср|чт|пт|сб|вс|"
        r"понедельник|вторник|сред|четверг|пятниц|суббот|воскресен"
        r")",
        low,
    ):
        return True
    return False


def _parse_natural_reminder(text: str, profile: dict | None) -> dict | None:
    """
    Возвращает dict полей для _create_task_from_payload или
    {"_need_title": True, ...} если не хватает названия.
    None — не похоже на напоминание.
    """
    raw = text.strip()
    if not raw or len(raw) > 800:
        return None
    if not _looks_like_reminder_command(raw):
        return None
    import reminder_dates

    low = raw.lower()
    tz_name = _profile_timezone_name(profile)
    tz = _zone_or_default(tz_name)
    now_local = datetime.now(tz=tz)
    today = now_local.date()

    remind = 0
    if "за 30" in low or "за тридцать" in low:
        remind = 30
    elif "за 10" in low or "за десять" in low:
        remind = 10

    days: list[str] = []
    for word, key in sorted(_WEEKDAY_RU.items(), key=lambda kv: -len(kv[0])):
        if _weekday_mentioned(low, word) and key not in days:
            days.append(key)

    if _has_weekly_repeat_intent(low) and days:
        repeat = "weekly"
    elif "каждый день" in low or "ежедневно" in low:
        repeat = "daily"
        days = []
    elif reminder_dates.EVERY.search(raw):  # «каждую пятницу», «every friday»
        repeat = "weekly"
        days = [k for k in (reminder_dates.weekday_key(m["day"])
                            for m in reminder_dates.EVERY.finditer(raw)) if k]
    else:
        repeat = "none"
        days = []

    # The day, in words or as a date; one not understood is never replaced by today.
    target = today
    if repeat == "none":
        status, day, without_day = reminder_dates.find(raw, today)
        hit = _reminder_time_match(without_day)
        passed = bool(hit) and hit[0] <= f"{now_local.hour:02d}:{now_local.minute:02d}"
        if passed:
            status, day, without_day = reminder_dates.find(raw, today, True)
        if status in (reminder_dates.UNKNOWN, reminder_dates.PAST):
            return {"_day_problem": status}
        if status == reminder_dates.OK:
            target, raw = day, without_day
        elif passed:
            target = _shift_calendar_day(today, 1)  # no day named and the hour is over

    # время: 18:00, 18.00, 6pm, 6:30 pm, «в 6 вечера», «в 7 часов вечера»
    time_hit = _reminder_time_match(raw)
    if not time_hit:
        return None
    time_str, t_start, t_end = time_hit

    # заголовок: после времени или весь текст без времени, с очисткой
    title = ""
    m_title = re.match(
        r"\s*(?:(?:чтобы|что|про|to|about|that)(?![\wа-яё])|—|:|-)?\s*(.+)$",
        raw[t_end:],
        re.I | re.DOTALL,
    )
    if m_title:
        title = m_title.group(1).strip()
    if not title:
        m_pro = re.search(r"(?i)\bпро\s+(.+)$", raw)
        if m_pro:
            title = m_pro.group(1).strip()
    if not title:
        title = f"{raw[:t_start]} {raw[t_end:]}"

    title = re.sub(
        r"(?i)^(напомни(?:\s+мне)?|напоминай|напоминание|"
        r"можешь напомнить|напомни пожалуйста|"
        r"(?:можешь|сможешь)(?:\s+мне)?\s+напомнить|"
        r"(?:please\s+)?(?:(?:can|could|will)\s+you\s+(?:please\s+)?)?remind\s+me"
        r"(?:\s+please)?|set\s+(?:me\s+)?a\s+reminder(?:\s+(?:for|to))?)[\s,:-]*",
        "",
        title,
    ).strip()
    title = re.sub(r"\b(в\s+)?\d{1,2}[:.]\d{2}\b", "", title, flags=re.I).strip()
    title = re.sub(
        r"(?i)\b(завтра|послезавтра|сегодня|каждый\s+день|ежедневно|"
        r"за\s+\d+\s*минут(?:ы)?|day\s+after\s+tomorrow|tomorrow|today)\b",
        "",
        title,
    ).strip()
    title = re.sub(r"(?i)\bмне\b", "", title).strip()
    title = re.sub(r"(?i)^(?:to|about|that)\s+", "", title).strip()
    title = re.sub(r"(?i)\s+(?:at|on)$", "", title).strip()
    title = re.sub(r"(?i)\bза\s+(10|30)\s*(минут|мин)?\b", "", title).strip()
    for word in sorted(_WEEKDAY_RU.keys(), key=len, reverse=True):
        if _weekday_mentioned(title.lower(), word):
            title = re.sub(re.escape(word), "", title, flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" .,-—?!")

    if repeat == "weekly" and not days:
        return None

    if repeat == "daily":
        target = today  # дата якоря не важна для daily

    payload = {
        "title": title,
        "description": "",
        "date": target.isoformat(),
        "time": time_str,
        "timezone": tz_name,
        "repeat": repeat,
        "days_of_week": days if repeat == "weekly" else [],
        "remind_before_minutes": remind,
    }
    if not title or len(title) < 3:
        payload["_need_title"] = True
    return payload


_init_tasks_store()

if db_store._use_supabase:
    existing_tasks = db_store._request("GET", "tasks?limit=1") or []
    if not existing_tasks:
        loaded = _load_tasks_from_disk()
        if loaded:
            log.info("Migrating %d tasks from JSON to Supabase", len(loaded))
            for task in loaded:
                db_store.save_task(task)
            log.info("Tasks migration complete")


def _mark_task_done_by_id(task_id: str, telegram_id: int) -> bool:
    found = False
    with tasks_lock:
        idx = _find_task_index(task_id)
        if idx is not None:
            if int(tasks_store[idx].get("telegram_id") or 0) != int(telegram_id):
                return False
            tasks_store[idx]["done"] = True
            tasks_store[idx]["status"] = "completed"
            _save_tasks_to_disk_locked()
            found = True
    if db_store._use_supabase:
        db_store.update_task(task_id, {"done": True, "status": "completed"})
        if not found:
            rows = db_store._request(
                "GET",
                f"tasks?id=eq.{task_id}&telegram_id=eq.{telegram_id}&limit=1",
            ) or []
            found = bool(rows)
    return found


def _is_gotovo_message(text: str) -> bool:
    t = text.strip().lower()
    if not t:
        return False
    if t in (
        "готово",
        "готово!",
        "готово.",
        "сделано",
        "сделано!",
        "done",
        "done!",
        "done.",
        "finished",
        "finished!",
        "✓",
        "✅",
    ):
        return True
    if t.startswith("готово ") or t.startswith("готово,"):
        return True
    if t.startswith("done ") or t.startswith("done,"):
        return True
    return False


def _user_declined(raw_lower: str) -> bool:
    return any(
        w in raw_lower
        for w in (
            "нет",
            "не надо",
            "не нужно",
            "ненадо",
            "no",
            "nope",
            "not needed",
            "don't need",
            "dont need",
            "no thanks",
        )
    )


def _auth_telegram_id(request: Request, telegram_id: str | None) -> str:
    """The caller's Telegram id, only from initData signed by Telegram.

    A telegram_id query parameter is never trusted: anyone could put someone else's id there.
    """
    init_data = _extract_init_data(request)
    if init_data:
        user_obj = _validate_init_data(init_data)
        if not user_obj:
            if not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
                log.error("api auth 401: TELEGRAM_BOT_TOKEN не задан на сервере")
                raise HTTPException(
                    status_code=503,
                    detail="server misconfigured: TELEGRAM_BOT_TOKEN missing",
                )
            raise HTTPException(status_code=401, detail="invalid init data")
        return str(user_obj["id"])
    raise HTTPException(status_code=401, detail="init data required")


def _profile_has_goals(prof: dict | None) -> bool:
    if not isinstance(prof, dict):
        return False
    goal = str(
        prof.get("main_goal")
        or prof.get("final_goal")
        or prof.get("raw_goal")
        or ""
    ).strip()
    return bool(goal)


def _resolve_user_profile(tid: str) -> dict | None:
    """Профиль всегда из БД (Supabase/JSON), затем синхронизация в RAM-кэш."""
    profile = db_store.get_profile(tid)
    if isinstance(profile, dict):
        user_profiles[tid] = profile
        return profile
    return None


def _get_timezone() -> ZoneInfo:
    name = os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        log.warning("Invalid TIMEZONE=%r, using Asia/Ho_Chi_Minh", name)
        return ZoneInfo("Asia/Ho_Chi_Minh")


def _telegram_message_plain_text(message: Message | None) -> str:
    if not message:
        return ""
    if message.text:
        return message.text.strip()
    if message.caption:
        return message.caption.strip()
    return ""


def _reply_context_from_message(message: Message | None) -> str | None:
    """Контекст, когда пользователь отвечает реплаем на конкретное сообщение в Telegram."""
    if not message or not message.reply_to_message:
        return None
    quoted_msg = message.reply_to_message
    quoted = _telegram_message_plain_text(quoted_msg)
    if not quoted:
        if quoted_msg.voice:
            quoted = "[голосовое сообщение]"
        elif quoted_msg.photo:
            quoted = "[фото]"
            cap = (quoted_msg.caption or "").strip()
            if cap:
                quoted = f"{quoted} {cap}"
        else:
            return None
    if len(quoted) > 2000:
        quoted = quoted[:2000] + "…"
    if quoted_msg.from_user and quoted_msg.from_user.is_bot:
        author = "Спейс (бот)"
    else:
        author = "пользователь"
    return (
        f"Пользователь отвечает реплаем на сообщение ({author}):\n"
        f"«{quoted}»\n\n"
        "Отвечай именно в контексте этого сообщения и ответа пользователя. "
        "Не уводи разговор в другие темы из прошлого чата."
    )


def _user_text_with_reply_context(user_text: str, reply_context: str | None) -> str:
    if not reply_context:
        return user_text
    body = (user_text or "").strip()
    if body:
        return f"{reply_context}\n\n---\nОтвет пользователя:\n{body}"
    return reply_context


def _hist_to_claude_messages(hist_prefix: list[dict], user_text: str | None = None) -> list[dict]:
    messages: list[dict] = []
    for turn in hist_prefix:
        role = turn.get("role")
        parts = turn.get("parts") or []
        text = (parts[0] if parts else "").strip()
        if not text:
            continue
        if role == "model":
            role = "assistant"
        elif role != "user":
            continue
        messages.append({"role": role, "content": text})
    if user_text:
        messages.append({"role": "user", "content": user_text})
    return messages


def _history_context_snippet(chat_id: int, max_turns: int = 14, max_chars: int = 700) -> str:
    hist = histories.get(chat_id) or []
    if not hist:
        return ""
    lines: list[str] = []
    for turn in hist[-max_turns:]:
        role = turn.get("role")
        parts = turn.get("parts") or []
        text = (parts[0] if parts else "")[:max_chars]
        who = "Она" if role == "user" else "Ты"
        lines.append(f"{who}: {text}")
    return "\n".join(lines)


def _format_today_conversation_context(chat_id: int, max_turns: int = 10) -> str:
    hist = histories.get(chat_id) or []
    if not hist:
        return ""
    lines: list[str] = []
    for turn in hist[-max_turns:]:
        role = turn.get("role")
        parts = turn.get("parts") or []
        content = str(parts[0] if parts else "").strip()
        if not content:
            continue
        label = "Пользователь" if role == "user" else "Спейс"
        lines.append(f"{label}: {content[:200]}")
    return "\n".join(lines)


def _facts_block_for_prompt(chat_id: int, lang: str = "ru") -> str:
    facts = db_store.load_user_facts(chat_id, limit=memory_context.CHAT_FACTS_LIMIT)
    facts_text = "\n".join(f"— {f}" for f in facts) if facts else ""
    if facts_text:
        header = (
            "Важные факты о пользователе (фон, упоминай только если прямо нужно для ответа):"
            if is_ru(lang)
            else facts_header(lang)
        )
        block = f"{header}\n{facts_text}"
    else:
        block = ""
    people = memory_context.people_block(db_store.load_people(chat_id), lang)
    return "\n\n".join(b for b in (block, people) if b)


def _personality_block_for_prompt(chat_id: int, lang: str = "ru") -> str:
    text = personality_text_lang(db_store.load_personality(chat_id), lang)
    if text:
        header = "Профиль личности:" if is_ru(lang) else personality_intro(lang)
        return f"{header}\n{text}"
    return ""


async def _restore_history_from_db(cid: int, purpose: str) -> None:
    if cid in histories and histories[cid]:
        return
    try:
        loaded = await asyncio.to_thread(db_store.load_history, cid, 20)
        if loaded:
            histories[cid] = loaded
            log.info(
                "Restored history for %s cid=%s turns=%s",
                purpose,
                cid,
                len(loaded),
            )
    except Exception as e:
        log.warning("load_history for %s failed cid=%s: %s", purpose, cid, e)


def _exact_name_prompt_instruction(profile: dict, chat_id: int | None = None) -> str:
    name = names.real_name(profile.get("name"))
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    if not name:
        return (
            "Имя в профиле не указано — не выдумывай и не сокращай имя. "
            "Обращайся без имени, не называй её подругой. "
            "ЗАПРЕЩЕНО начинать сообщение с запятой."
            if ru
            else (
                "Name not in profile — do not invent or shorten. "
                "Use no name and do not call her «friend». "
                "FORBIDDEN to start a message with a comma."
            )
        )
    if ru:
        line = (
            f"КРИТИЧЕСКИ ВАЖНО: Обращайся к пользователю по имени «{name}». "
            f"Используй только это имя, не сокращай. "
            f"ЗАПРЕЩЕНО начинать сообщение с запятой без имени. "
            f"Правильно: «{name}, текст». Неправильно: «, текст»."
        )
    else:
        line = (
            f"CRITICALLY IMPORTANT: Address the user as «{name}». "
            f"Use only this name, do not shorten. "
            f"FORBIDDEN to start a message with a comma without the name. "
            f"Correct: «{name}, text». Wrong: «, text»."
        )
    if chat_id is not None:
        ctx = _format_today_conversation_context(chat_id).lower()
        if any(
            p in ctx
            for p in (
                "не называй",
                "не зови",
                "не называй меня",
                "полным именем",
                "не сокращ",
            )
        ):
            line += (
                " Пользователь просил не сокращать — строго соблюдай."
                if ru
                else " User asked not to shorten — follow strictly."
            )
    return line


def _format_time_per_day_for_prompt(profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    raw = str(profile.get("time_per_day") or "").strip()
    if not raw:
        return "не указано" if ru else "not specified"
    if re.search(r"мин|час|hour|min", raw, re.I):
        return raw
    return f"{raw} минут" if ru else f"{raw} minutes"


async def _last_dialog_messages(chat_id: int, *, ru: bool, limit: int = 5) -> str:
    """Last 3–5 dialog turns for morning/evening prompts."""
    hist = list(histories.get(chat_id) or [])
    if not hist:
        try:
            loaded = await asyncio.to_thread(db_store.load_history, chat_id, limit)
        except Exception as e:
            log.warning("load last dialog failed cid=%s: %s", chat_id, e)
            loaded = []
        if loaded:
            histories[chat_id] = loaded
            hist = loaded
    user_l = "Пользователь" if ru else "User"
    bot_l = "Спейс" if ru else "Space"
    empty = "нет предыдущих сообщений" if ru else "no previous messages"
    lines: list[str] = []
    prof = user_profiles.get(str(chat_id))
    prof = prof if isinstance(prof, dict) else {}
    tz_name = resolve_user_timezone(prof)
    for turn in hist[-limit:]:
        role = turn.get("role")
        parts = turn.get("parts") or []
        content = turn.get("content") or (parts[0] if parts else "")
        text = str(content or "").strip()
        if not text:
            continue
        label = user_l if role == "user" else bot_l
        # the day of each line: «завтра» said yesterday must not be taken as tomorrow
        day = memory_context.turn_local_date(turn, tz_name)
        if day:
            label += f" ({memory_context._fmt_day(day, 'ru' if ru else 'en')})"
        lines.append(f"{label}: {text[:400]}")
    if not lines:
        return empty
    note = (
        "\n(В скобках день сообщения: «завтра» и «сегодня» в нём считай от этого дня, "
        "уже сделанное не предлагай заново.)"
        if ru
        else "\n(The day of each message is in brackets: its «tomorrow» / «today» count from that day.)"
    )
    return "\n".join(lines) + note


def _morning_message_fallback(chat_id: int, profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    name = names.real_name(profile.get("name"))
    yesterday_date = _profile_local_date(profile) - timedelta(days=1)
    yesterday = db_store.get_daily_summary(chat_id, yesterday_date) or {}
    yesterday_task = str(yesterday.get("task") or "").strip()
    yesterday_done = yesterday.get("completed") is True
    if yesterday_task and not yesterday_done:
        if ru:
            return names.lead(
                name, "доброе утро 🌅\n\n"
                f"Вчера ты говорила про: {yesterday_task}\n\n"
                f"Всё в силе или хочешь поменять?"
            )
        return names.lead(
            name, "good morning 🌅\n\n"
            f"Yesterday you mentioned: {yesterday_task}\n\n"
            f"Still on track or want to change it?"
        )
    if ru:
        return names.lead(name, "доброе утро 🌅\n\nЧто планируешь сегодня?")
    return names.lead(name, "good morning 🌅\n\nWhat are you planning for today?")


def _task_words(task: str) -> list[str]:
    return [w[:5] for w in re.findall(r"[а-яёa-z]{5,}", (task or "").lower())]


def _mentions_task(text: str, task: str) -> bool:
    """The message names the task (at least one meaningful word of it)."""
    words = _task_words(task)
    if not words:
        return False
    low = (text or "").lower()
    return any(w in low for w in words)


def _carried_task_question(task: str, ru: bool) -> str:
    if ru:
        return f"Вчера наметили: «{task}». Всё в силе — берём это на сегодня?"
    return f"Yesterday we planned: «{task}». Still on — shall we take it for today?"


def _morning_only_agreed_task_rule(ru: bool) -> str:
    """Spice's own suggestion she never confirmed is not a plan for the morning."""
    if ru:
        return (
            "Задача на сегодня — только то, что пользователь сам назвал или явно подтвердил "
            "(«да», «ок», «беру», «сделаю»). Если в разговоре ты (Спейс) что-то предлагала, "
            "а она не согласилась прямо — это не договорённость: не пиши «у нас есть задача», "
            "«ты делаешь…», «ты зовёшь…», не выдавай своё предложение за её план. "
            "Можно коротко напомнить идею как вариант и спросить, что она выберет на сегодня."
        )
    return (
        "Today's task is only what the user named or clearly confirmed herself "
        "(\"yes\", \"ok\", \"I'll do it\"). If you (Spice) suggested something and she did not "
        "agree outright, it is not a plan: do not write \"we have a task\" or \"you're doing…\", "
        "do not present your suggestion as her plan. You may mention the idea as an option "
        "and ask what she picks for today."
    )


async def _morning_message_text(
    chat_id: int,
    profile: dict,
    model_names: list[str],
) -> str:
    """Morning text; if yesterday's task is still open, it ends asking whether it stays."""
    carried = _yesterday_unfinished_task(chat_id, profile)
    ru = str(profile.get("language_code") or "en").lower().startswith("ru")
    text = await _morning_message_text_base(chat_id, profile, model_names, carried)
    if carried and not _mentions_task(text, carried):
        text = f"{text.rstrip()}\n\n{_carried_task_question(carried, ru)}"
    return greeting_for_hour(text, datetime.now(_zone_or_default(_profile_timezone_name(profile))).hour)


_MORNING_GREETING_RE = re.compile(r"\b(доброе утро|с добрым утром|good morning)\b", re.I)


def greeting_for_hour(text: str, hour: int) -> str:
    """«Доброе утро» only in the morning (Anya, 21.11.2026: the first message at 13:00
    said good morning). Before 12:00 as is; afternoon - «привет», from 18:00 «добрый вечер»."""
    if hour < 12:
        return text

    def swap(m: re.Match) -> str:
        en = m.group(1).lower().startswith("good")
        if hour >= 18:
            new = "good evening" if en else "добрый вечер"
        else:
            new = "hi" if en else "привет"
        return new[0].upper() + new[1:] if m.group(1)[0].isupper() else new

    return _MORNING_GREETING_RE.sub(swap, text or "")


async def _morning_message_text_base(
    chat_id: int,
    profile: dict,
    model_names: list[str],
    carried: str = "",
) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    name = names.real_name(profile.get("name"))
    display_name = name or ("человека (имя не указано)" if ru else "the user (no name)")
    last_messages = await _last_dialog_messages(chat_id, ru=ru, limit=5)
    today = _profile_local_date(profile)
    yesterday = (today - timedelta(days=1)).isoformat()
    if not morning_needs_model(
        str(profile.get("last_user_message_date") or ""),
        yesterday,
        last_messages,
    ):
        log.info("morning template cid=%s: no dialog yesterday or today", chat_id)
        return _morning_message_fallback(chat_id, profile)
    name_instruction = _exact_name_prompt_instruction(profile, chat_id)
    if ru:
        morning_body = (
            f"{_morning_personal_system(lang)}\n\n"
            f"{_current_goal_only_rule(profile)}\n\n"
            f"Это утреннее сообщение. Вот последний разговор с пользователем: {last_messages}\n"
            "Учитывай этот контекст — не начинай с нуля.\n"
            "Если вчера обсуждали что-то конкретное — продолжи оттуда.\n"
            f"{_morning_only_agreed_task_rule(True)}\n\n"
            + (
                f"Вчера была намечена задача «{carried}», и она не закрыта. "
                "В конце спроси, всё ли в силе и берём ли её на сегодня, назвав задачу. "
                "Это единственный вопрос в сообщении.\n\n"
                if carried
                else ""
            )
            + f"{name_instruction}"
        )
        user_content = f"Напиши утреннее сообщение для {display_name}."
        if datetime.now(_zone_or_default(_profile_timezone_name(profile))).hour >= 17:
            morning_body += (
                "\n\nСейчас у человека вечер: это первое сообщение за день, но не утреннее. "
                "Не спрашивай про завтрак и планы на сегодня, не предлагай дневных дел. "
                "Спроси, как прошёл день, или предложи один шаг на завтра."
            )
    else:
        morning_body = (
            f"{_morning_personal_system(lang)}\n\n"
            f"{_current_goal_only_rule(profile)}\n\n"
            "This is the morning message. Here is the latest conversation "
            f"with the user: {last_messages}\n"
            "Use this context — don't start from scratch.\n"
            "If you discussed something specific yesterday — continue from there.\n"
            f"{_morning_only_agreed_task_rule(False)}\n\n"
            + (
                f"Yesterday's task «{carried}» is still open. "
                "At the end ask whether it is still on and she takes it for today, naming the task. "
                "This is the only question in the message.\n\n"
                if carried
                else ""
            )
            + f"{name_instruction}"
        )
        user_content = f"Write the morning message for {display_name}."
    morning_system = prepend_user_time(profile, f"{morning_body}\n\n{safety.medical_rule(lang)}")
    if not ru:
        morning_system = (
            "CRITICAL: Write ONLY in English. Not a single Russian word.\n\n"
        ) + morning_system

    def call() -> str:
        for mid in schedule_model_chain(model_names):
            if not mid:
                continue
            try:
                text = sanitize_bot_reply(
                    claude_generate(
                        mid,
                        [{
                            "role": "user",
                            "content": user_message_with_fresh_time(profile, user_content),
                        }],
                        system=refresh_user_time_in_system(profile, morning_system),
                        max_tokens=200,
                        feature="morning",
                        user_id=chat_id,
                        lang=lang,
                        strict=True,
                    ).strip()
                )
                if text:
                    return text
            except ClaudeBillingError:
                raise
            except Exception as e:
                log.warning("morning personal message %s: %s", mid, e)
        return _morning_message_fallback(chat_id, profile)

    return await asyncio.to_thread(call)


_EVENING_PERSONAL_SYSTEM_RU = (
    "Напиши только текст вечернего сообщения для Telegram. Без markdown.\n"
    "Обращайся по имени из профиля полностью — не сокращай (не «Поля», если имя Полина).\n\n"
    "ЗАПРЕЩЕНО:\n"
    '- Говорить "сделала!", "выполнила!", "молодец!" когда пользователь только собирается что-то сделать\n'
    '- Путать намерение ("давай сделаем") с фактом ("сделала")\n'
    "- Материться или использовать слова: бля, блин, чёрт, фиг и подобные\n"
    "- Задавать один и тот же вопрос дважды подряд\n\n"
    'Если пользователь говорит "давай наметим задачу" — он ХОЧЕТ поставить задачу, а не выполнил её.'
)

_EVENING_PERSONAL_SYSTEM = (
    "Write only the evening message text for Telegram. No markdown.\n"
    "Use the profile name in full — don't shorten (not «Poly» if the name is Polina).\n\n"
    "FORBIDDEN:\n"
    '- Saying "you did it!", "well done!" when the user is only planning to do something\n'
    '- Confusing intent ("let\'s do it") with fact ("I did it")\n'
    "- Profanity\n"
    "- Asking the same question twice in a row\n\n"
    'If she says "let\'s plan a task" — she WANTS to set a task, not that she finished.'
)


def _evening_personal_system(lang: str) -> str:
    if str(lang or "en").lower().startswith("ru"):
        return _EVENING_PERSONAL_SYSTEM_RU
    return _EVENING_PERSONAL_SYSTEM


def _morning_personal_system(lang: str) -> str:
    if str(lang or "en").lower().startswith("ru"):
        return (
            "Напиши только текст утреннего сообщения для Telegram. Без markdown.\n"
        )
    return "Write only the morning message text for Telegram. No markdown.\n"


def _today_has_task(chat_id: int, profile: dict) -> bool:
    today = _profile_local_date(profile)
    summ = db_store.get_daily_summary(chat_id, today) or {}
    task = str(summ.get("task") or "").strip()
    return bool(task) and len(task) > 5


def _evening_next_step_rule(profile: dict) -> str:
    """Tomorrow's step comes from her weekly goal, not from side topics of the chat."""
    ru = str(profile.get("language_code") or "en").lower().startswith("ru")
    weekly = str(profile.get("weekly_goal") or "").strip()
    main = str(profile.get("main_goal") or profile.get("final_goal") or "").strip()
    target = weekly or main
    if ru:
        head = f"Цель этой недели: «{target}». " if target else ""
        return (
            head + "Если предлагаешь шаг на завтра — только шаг, который прямо ведёт к этой цели. "
            "Не предлагай дел, которые к ней не ведут, даже если о них говорили в чате "
            "(например, показать продукт людям, когда цель недели — его доделать). "
            "Если она сказала, чем сейчас занята ради цели, поддержи именно это, без нового задания."
        )
    head = f'This week\'s goal: "{target}". ' if target else ""
    return (
        head + "If you suggest a step for tomorrow, it must lead straight to this goal. "
        "Do not suggest things that don't serve it, even if they came up in chat "
        "(e.g. showing the product to people when this week's goal is to finish it). "
        "If she said what she is working on for the goal, back exactly that, no new assignment."
    )


async def _evening_message_text(
    chat_id: int,
    profile: dict,
    model_names: list[str],
) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    last_messages = await _last_dialog_messages(chat_id, ru=ru, limit=5)
    today = _profile_local_date(profile)
    today_summary = db_store.get_daily_summary(chat_id, today) or {}
    today_context = str(today_summary.get("summary") or "").strip()
    if not today_context:
        lines: list[str] = []
        user_l = "Пользователь" if ru else "User"
        space_l = "Спейс" if ru else "Space"
        for msg in (histories.get(chat_id, []) or [])[-10:]:
            role = user_l if msg.get("role") == "user" else space_l
            content = msg.get("content") or (msg.get("parts") or [""])[0]
            text = str(content or "").strip()
            if text:
                lines.append(f"{role}: {text[:200]}")
        today_context = "\n".join(lines)
    summary_text = str(today_summary.get("summary") or "").strip()
    # Only use task from daily_summary, never from conversation
    task = str(today_summary.get("task") or "").strip()
    has_task = bool(task) and len(task) > 5
    log.info(
        "evening message cid=%s has_task=%s task=%s",
        chat_id,
        has_task,
        task[:50] if task else "",
    )

    today_iso = today.isoformat()
    if not evening_needs_model(str(profile.get("last_user_message_date") or ""), today_iso):
        log.info("evening template cid=%s: no dialog today", chat_id)
        return evening_opening(
            has_task=has_task, lang=lang, task=task,
            name=names.real_name(profile.get("name")), weekly=str(profile.get("weekly_goal") or ""),
        )
    if not summary_text and not today_context:
        return evening_opening(
            has_task=has_task, lang=lang, task=task,
            name=names.real_name(profile.get("name")), weekly=str(profile.get("weekly_goal") or ""),
        )
    need_summary = not summary_text

    name = names.real_name(profile.get("name"))
    display_name = name or ("человека (имя не указано)" if ru else "the user (no name)")
    name_instruction = _exact_name_prompt_instruction(profile, chat_id)
    goal = str(profile.get("main_goal") or profile.get("final_goal") or "").strip()
    weekly_goal = str(profile.get("weekly_goal") or "").strip()
    if weekly_goal and not _same_saved_goal(weekly_goal, goal):
        if not goal:
            goal = weekly_goal
        elif ru:
            goal = f"{goal} (цель этой недели: {weekly_goal})"
        else:
            goal = f"{goal} (this week's goal: {weekly_goal})"
    facts_block = _facts_block_for_prompt(chat_id, lang)
    personality_block = _personality_block_for_prompt(chat_id, lang)
    na = "не указана" if ru else "not specified"
    no_task = "не задана" if ru else "not set"

    summary_lines: list[str] = []
    if summary_text:
        summary_lines.append(f"summary: {summary_text}")
    mood = str(today_summary.get("mood") or "").strip()
    key_detail = str(today_summary.get("key_detail") or "").strip()
    if mood:
        summary_lines.append(f"mood: {mood}")
    if key_detail:
        summary_lines.append(f"key_detail: {key_detail}")
    if has_task:
        summary_lines.append(f"task: {task}")
    summary_block = (
        "\n".join(summary_lines)
        if summary_lines
        else ("пока нет сводки" if ru else "no summary yet")
    )

    ctx_ref = (
        "(см. блок «Сегодняшний диалог» в системном промпте)"
        if ru
        else "(see «Today's dialog» block in the system prompt)"
    )
    prompt_tpl = (
        evening_message_prompt(lang) if has_task else evening_no_task_prompt(lang)
    )
    user_content = (
        f"{name_instruction}\n\n"
        + prompt_tpl.format(
            name=display_name,
            goal=goal or na,
            summary_block=summary_block,
            today_context=ctx_ref,
            today_task=task or no_task,
            name_rule=name_instruction,
            facts_block=facts_block,
            personality_block=personality_block,
        )
    )
    if need_summary:
        user_content += (
            "\n\nОтвет — один JSON с полями reply, summary, mood, key_detail. "
            "В reply только текст сообщения, без markdown."
            if ru
            else "\n\nReply with one JSON object: reply, summary, mood, key_detail. "
            "reply is only the message text, no markdown."
        )
    evening_extra = "\n\n".join(
        b for b in (facts_block, personality_block) if b
    )
    if ru:
        dialog_rule = (
            f"Это вечернее сообщение. Вот последний разговор с пользователем: {last_messages}\n"
            "Учитывай этот контекст — не начинай с нуля.\n"
            "Если вчера обсуждали что-то конкретное — продолжи оттуда."
        )
    else:
        dialog_rule = (
            "This is the evening message. Here is the latest conversation "
            f"with the user: {last_messages}\n"
            "Use this context — don't start from scratch.\n"
            "If you discussed something specific yesterday — continue from there."
        )
    evening_body = (
        f"{_evening_personal_system(lang)}\n\n"
        f"{dialog_rule}\n\n"
        f"{_current_goal_only_rule(profile)}\n\n"
        f"{_evening_next_step_rule(profile)}\n\n"
        f"{name_instruction}"
        + (f"\n\n{evening_extra}" if evening_extra else "")
    )
    if today_context:
        if ru:
            evening_body += (
                f"\n\nСегодняшний диалог (время в репликах — прошлое, не текущее):\n"
                f"{today_context}\n"
                "Используй контекст дня — упомяни конкретную деталь. "
                "ЗАПРЕЩЕНО начинать с нуля."
            )
        else:
            evening_body += (
                f"\n\nToday's dialog (timestamps in replies are past, not now):\n"
                f"{today_context}\n"
                "Use today's context — mention a specific detail. "
                "FORBIDDEN to start from scratch."
            )
    if need_summary:
        evening_body += (
            "\n\nВерни только JSON: {\"reply\":\"вечернее сообщение\","
            "\"summary\":\"2-3 предложения, как прошёл день\","
            "\"mood\":\"настроение одним словом\",\"key_detail\":\"одна деталь или null\"}."
            if ru
            else "\n\nReturn only JSON: {\"reply\":\"evening message\","
            "\"summary\":\"2-3 sentences about the day\","
            "\"mood\":\"mood in one word\",\"key_detail\":\"one detail or null\"}."
        )
    evening_system = prepend_user_time(profile, f"{evening_body}\n\n{safety.medical_rule(lang)}")
    if not ru:
        evening_system = (
            "CRITICAL: Write ONLY in English. Not a single Russian word.\n\n"
        ) + evening_system

    def call() -> str:
        for mid in schedule_model_chain(model_names):
            try:
                raw = claude_generate(
                    mid,
                    [{"role": "user", "content": user_message_with_fresh_time(profile, user_content)}],
                    system=refresh_user_time_in_system(profile, evening_system),
                    max_tokens=500 if need_summary else 200,
                    feature="evening",
                    user_id=chat_id,
                    lang=lang,
                    strict=True,
                ).strip()
                if need_summary:
                    bundle = parse_evening_bundle(raw)
                    if bundle.get("summary"):
                        store_evening_summary(chat_id, profile, today_iso, bundle)
                    text = sanitize_bot_reply(bundle.get("reply") or "")
                else:
                    text = sanitize_bot_reply(raw)
                if text:
                    return text
            except ClaudeBillingError:
                raise
            except Exception as e:
                log.warning("evening personal message %s: %s", mid, e)
        return evening_opening(
            has_task=has_task, lang=lang, task=task,
            name=names.real_name(profile.get("name")), weekly=str(profile.get("weekly_goal") or ""),
        )

    return await asyncio.to_thread(call)


async def _check_and_send_milestone(
    bot,
    cid: int,
    profile: dict,
    model_chain: list,
) -> None:
    try:
        tid = str(cid)
        summaries = db_store.list_daily_summaries(tid)
        active_days = len([s for s in summaries if s.get("date")])

        if active_days not in MILESTONE_DAYS:
            return

        fresh = db_store.get_profile(tid) or profile
        if db_store.milestone_already_shown(fresh, active_days):
            return

        message = names.lead(fresh.get("name"), f"{active_days} дней вместе — это уже что-то 💚")
        await bot.send_message(chat_id=cid, text=message)
        updated = db_store.mark_milestone_shown(cid, active_days)
        if isinstance(updated, dict):
            user_profiles[tid] = updated
        log.info("milestone sent cid=%s days=%s", cid, active_days)
    except Exception as e:
        log.warning("milestone check failed cid=%s: %s", cid, e)


def _profile_local_date(profile: dict) -> date:
    tz = _zone_or_default(_profile_timezone_name(profile))
    return datetime.now(tz).date()


def _wants_evening_task_planning(raw: str) -> bool:
    low = (raw or "").strip().lower()
    if not low:
        return False
    if "давай" in low and any(w in low for w in ("задач", "намет", "постав", "завтра")):
        return True
    markers = (
        "давай наметим",
        "наметим задачу",
        "поставим задачу",
        "задачу на завтра",
        "утром займ",
        "займёмся",
        "займемся",
    )
    return any(m in low for m in markers)


def _detect_evening_outcome(raw: str) -> tuple[bool, bool]:
    low = (raw or "").strip().lower()
    if not low or _wants_evening_task_planning(raw):
        return False, False
    if re.fullmatch(r"да[\s!\.?]*", low):
        return True, False
    done_words = (
        "сделала",
        "получилось",
        "успела",
        "выполнила",
        "сделано",
    )
    miss_words = (
        "нет",
        "не получилось",
        "не сделала",
        "не успела",
        "не вышло",
        "сорвал",
        "не смогла",
    )
    done = any(w in low for w in done_words)
    if re.search(r"\bготово\b", low) and "не готово" not in low and "не готова" not in low:
        done = True
    missed = any(w in low for w in miss_words)
    if done and missed:
        return False, False
    return done, missed


def _update_today_summary_field(
    chat_id: int, profile: dict, **fields: object
) -> None:
    today = _profile_local_date(profile)
    existing = db_store.get_daily_summary(chat_id, today) or {}
    patch: dict[str, object] = {
        "summary": str(fields.get("summary") or existing.get("summary") or ""),
        "mood": str(fields.get("mood") or existing.get("mood") or ""),
        "key_detail": str(fields.get("key_detail") or existing.get("key_detail") or ""),
    }
    if "task" in fields:
        patch["task"] = str(fields.get("task") or "")
    else:
        patch["task"] = str(existing.get("task") or "")
    if "completed" in fields:
        patch["completed"] = fields["completed"]
    if "task_completed" in fields:
        patch["task_completed"] = fields["task_completed"]
    db_store.patch_daily_summary(chat_id, today, **patch)


def _touch_user_message_date(chat_id: int, profile: dict | None = None) -> None:
    """Обновить дату последнего сообщения пользователя (для re-engagement).

    30.11.2026: callers pass `user_profiles.get(...) or {}`; an empty dict was cached as her profile
    after a restart (the next lookup saw no language and no flags). Empty means: read it from the DB."""
    if not profile:
        profile = user_profiles.get(str(chat_id)) or db_store.get_profile(chat_id)
    if not isinstance(profile, dict) or not profile:
        return
    today = _profile_local_date(profile).isoformat()
    empty_sent = _serialize_reengagement_sent(_empty_reengagement_sent())
    profile["last_user_message_date"] = today
    profile["reengagement_sent_date"] = empty_sent
    db_store.update_profile(
        chat_id,
        {"last_user_message_date": today, "reengagement_sent_date": empty_sent},
    )
    user_profiles[str(chat_id)] = profile


def _days_since_user_message(profile: dict, today: date) -> int | None:
    raw = str(profile.get("last_user_message_date") or "").strip()
    if not raw or len(raw) < 10:
        return None
    try:
        last = date.fromisoformat(raw[:10])
    except ValueError:
        return None
    return (today - last).days


def _empty_reengagement_sent() -> dict[str, str]:
    return {"day4": "", "day8": "", "day15": ""}


def _parse_reengagement_sent(raw: object) -> dict[str, str]:
    out = _empty_reengagement_sent()
    s = str(raw or "").strip()
    if not s:
        return out
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        out["day4"] = s
        return out
    try:
        data = json.loads(s)
        if isinstance(data, dict):
            for key in out:
                out[key] = str(data.get(key) or "").strip()[:10]
    except (json.JSONDecodeError, TypeError):
        pass
    return out


def _serialize_reengagement_sent(sent: dict[str, str]) -> str:
    clean = _empty_reengagement_sent()
    for key in clean:
        clean[key] = str(sent.get(key) or "").strip()[:10]
    return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))


REENGAGEMENT_CLAUDE_SYSTEM_RU = """Ты Спейс. Пользователь не отвечает {days} дней.
Напиши короткое личное сообщение используя имя и цель.
Без осуждения. Как подруга которая заметила что тебя нет.
Не спрашивай почему пропала. Напомни что помнишь её цель.
2-3 предложения. Никакого коуч-языка.

Тон: {tone}"""

REENGAGEMENT_CLAUDE_SYSTEM_EN = """You're Space. The user hasn't replied for {days} days.
Write a short personal message using their name and goal.
No judgment. Like a friend who noticed you're missing.
Don't ask why they disappeared. Remind them you remember their goal.
2-3 sentences. No coach-speak.

Tone: {tone}"""


def _reengagement_tone(days_silent: int, lang: str) -> str:
    ru = str(lang or "en").lower().startswith("ru")
    if days_silent >= 15:
        return (
            "говорит что замолкает, но дверь открыта всегда"
            if ru
            else "says you're going quiet, but the door is always open"
        )
    if days_silent >= 8:
        return (
            "теплее, скучает, всё ещё ждёт"
            if ru
            else "warmer, misses her, still waiting"
        )
    return (
        "мягкое напоминание, всё ок"
        if ru
        else "gentle reminder, it's all okay"
    )


def _reengagement_keyboard(lang: str) -> InlineKeyboardMarkup:
    ru = str(lang or "en").lower().startswith("ru")
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Я здесь 👋" if ru else "I'm here 👋",
                    callback_data="reengagement:continue",
                ),
                InlineKeyboardButton(
                    "Поставим новую цель 🎯" if ru else "Set a new goal 🎯",
                    callback_data="reengagement:new_goal",
                ),
            ]
        ]
    )


async def _reengagement_message_text(
    profile: dict, model_names: list[str], *, days_silent: int
) -> str:
    lang = ui_lang(profile)
    ru = lang.lower().startswith("ru")
    name = names.real_name(profile.get("name"))
    main_goal = str(
        profile.get("main_goal") or profile.get("final_goal") or ""
    ).strip()
    tone = _reengagement_tone(days_silent, lang)
    template = REENGAGEMENT_CLAUDE_SYSTEM_RU if ru else REENGAGEMENT_CLAUDE_SYSTEM_EN
    system = prepend_user_time(
        profile, template.format(days=days_silent, tone=tone) + "\n\n" + safety.medical_rule(lang)
    )
    if not ru:
        system = "CRITICAL: Write ONLY in English.\n\n" + system
    if name and main_goal:
        user_content = (
            f"Имя: {name}\nЦель: {main_goal}\nДней без ответа: {days_silent}"
            if ru
            else f"Name: {name}\nGoal: {main_goal}\nDays silent: {days_silent}"
        )
    elif name:
        user_content = (
            f"Имя: {name}\nДней без ответа: {days_silent}"
            if ru
            else f"Name: {name}\nDays silent: {days_silent}"
        )
    else:
        user_content = (
            f"Дней без ответа: {days_silent}"
            if ru
            else f"Days silent: {days_silent}"
        )

    def call() -> str:
        for mid in schedule_model_chain(model_names):
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": user_content}],
                    system=system,
                    max_tokens=220,
                    feature="reengagement",
                    user_id=str(profile.get("user_id") or ""),
                    lang=lang,
                    strict=True,
                ).strip()
                if text:
                    return text
            except ClaudeBillingError:
                raise
            except Exception as e:
                log.warning("reengagement generate %s: %s", mid, e)
        if ru:
            return (
                f"{name + ', ' if name else ''}я заметила, что тебя давно не было — и это окей. "
                + {
                    "female": "Помню твою цель, когда будешь готова — я здесь.",
                    "male": "Помню твою цель, когда будешь готов — я здесь.",
                }.get(user_gender(profile) or "", "Помню твою цель. Как будет настроение — я здесь.")
            )
        return (
            f"{name + ', ' if name else ''}I noticed you've been away — and that's okay. "
            "I still remember your goal; whenever you're ready, I'm here."
        )

    return await asyncio.to_thread(call)


async def _send_reengagement_message(
    bot,
    cid: int,
    profile: dict,
    model_names: list[str],
    *,
    today: str,
    days_silent: int,
    slot: str,
) -> bool:
    if profile_is_blocked(profile):
        return False
    sent = _parse_reengagement_sent(profile.get("reengagement_sent_date"))
    if sent.get(slot):
        return False
    sent[slot] = today
    profile["reengagement_sent_date"] = _serialize_reengagement_sent(sent)
    db_store.update_profile(
        cid,
        {"reengagement_sent_date": profile["reengagement_sent_date"]},
    )
    lang = ui_lang(profile)
    try:
        async with typing_while(bot, cid):
            text = await _reengagement_message_text(
                profile, model_names, days_silent=days_silent
            )
        await bot.send_message(
            chat_id=cid,
            text=sanitize_bot_reply(text),
            reply_markup=_reengagement_keyboard(lang),
        )
        log.info("reengagement sent cid=%s slot=%s days=%s", cid, slot, days_silent)
        return True
    except Exception as e:
        log.warning("reengagement send failed cid=%s: %s", cid, e)
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, profile)
        if isinstance(e, ClaudeBillingError):
            raise
        return False


async def handle_reengagement_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    data = query.data.strip()

    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        return
    lang = ui_lang(prof)

    today = _profile_local_date(prof)
    if not _profile_has_daily_access(prof, today) and not onboarding.get(cid):
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=cid,
            text=_subscription_paywall_text(prof, lang),
            reply_markup=_subscription_offer_keyboard(cid, lang),
        )
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("reengagement edit_markup failed cid=%s: %s", cid, e)

    if data == "reengagement:continue":
        _touch_user_message_date(cid, prof)
        db_store.save_subscriber(cid, True)
        subscribers.add(cid)
        empty_sent = _serialize_reengagement_sent(_empty_reengagement_sent())
        db_store.update_profile(
            cid,
            {"daily_enabled": True, "reengagement_sent_date": empty_sent},
        )
        prof["daily_enabled"] = True
        prof["reengagement_sent_date"] = empty_sent
        user_profiles[str(cid)] = prof
        continue_text = (
            "Рада что ты здесь 🙂 Завтра утром напишу как обычно."
            if lang.lower().startswith("ru")
            else "Glad you're back 🙂 I'll message tomorrow morning as usual."
        )
        await context.bot.send_message(
            chat_id=cid,
            text=continue_text,
            reply_markup=_webapp_keyboard(cid, lang),
        )
        return

    if data == "reengagement:new_goal":
        _touch_user_message_date(cid, prof)
        db_store.save_subscriber(cid, True)
        subscribers.add(cid)
        db_store.update_profile(cid, {"daily_enabled": True})
        prof["daily_enabled"] = True
        user_profiles[str(cid)] = prof
        opening = ob.start_change_12w(
            onboarding, cid, prof, list(histories.get(cid) or [])
        )
        await context.bot.send_message(
            chat_id=cid,
            text=opening,
        )
        return


def _profile_truthy(value: object) -> bool:
    if value is True or value == 1:
        return True
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "on"):
        return True
    return False


def _profile_is_premium_active(profile: dict, today: date) -> bool:
    if not _profile_truthy(profile.get("is_premium")):
        return False
    end_raw = str(profile.get("subscription_end") or "").strip()[:10]
    if not end_raw:
        return False
    try:
        return date.fromisoformat(end_raw) >= today
    except ValueError:
        return False


def _is_owner(profile: object) -> bool:
    """Anya's own account: always full access, she tests everything on it (7.12.2026)."""
    if not isinstance(profile, dict):
        return False
    uid = str(profile.get("user_id") or profile.get("telegram_id") or "").strip()
    return bool(uid) and uid == str(ADMIN_TELEGRAM_ID)


def _profile_in_trial(profile: dict, today: date) -> bool:
    if fe.is_on(profile):
        # 29.11.2026: no free days; 7.12.2026: the 2 days for those who started them (fe_trial)
        flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
        return fe.in_trial(flags, today)
    start_raw = _trial_start_raw(profile)
    if not start_raw:
        return True
    try:
        start = date.fromisoformat(start_raw)
    except ValueError:
        return True
    return (today - start).days < trial.days_for(start_raw)


def _profile_has_daily_access(profile: dict, today: date) -> bool:
    if not SUBSCRIPTIONS_ENABLED or _is_owner(profile):
        return True
    if _profile_in_trial(profile, today):
        return True
    return _profile_is_premium_active(profile, today)


def _trial_start_raw(profile: dict) -> str:
    """Start of the free days: the user's own start, but never before paid access began."""
    own = str(
        profile.get("trial_start_date") or profile.get("cycle_start_date") or ""
    ).strip()[:10]
    if PAYMENTS_START_DATE and (not own or own < PAYMENTS_START_DATE):
        return PAYMENTS_START_DATE
    return own


def _days_since_trial_start(profile: dict, today: date) -> int | None:
    raw = _trial_start_raw(profile)
    if not raw:
        return None
    try:
        start = date.fromisoformat(raw)
    except ValueError:
        return None
    return (today - start).days


def _trial_day(profile: dict, today: date | None = None) -> int | None:
    raw = _trial_start_raw(profile)
    if not raw:
        return None
    try:
        trial_start = date.fromisoformat(raw)
    except ValueError:
        return None
    ref = today or _profile_local_date(profile)
    return (ref - trial_start).days + 1


TRIAL_INTRO_AT_ONBOARDING = False

# Fixed texts about the free days (approved by the owner). Space speaks of herself
# in the feminine.
_TRIAL_TEXTS = {
    "ru": {
        # Anya, 21.11.2026: no «бесплатный» in the trial texts, « - » instead of a long dash
        "intro": (
            "Первые 3 дня со мной - пробный период: утренние и вечерние сообщения, чат "
            "и мини-приложение. Дальше - по подписке. Я заранее напомню 💚"
        ),
        "announce": (
            "{name}, небольшая новость 💚 Спейс переходит на подписку. "
            "У тебя 4 пробных дня - до {date} включительно. "
            "Всё работает как прежде, а ближе к концу я напомню."
        ),
        # Anya, 22.11.2026: day 3 starts with her own 3 days, then the price
        "day3": (
            "{name}, вот наши первые {d} дня 🌙\n\n{facts}\n"
            "Завтра последний день пробного периода. "
            "Чтобы продолжить - {p1} в месяц или {p3} за 3 месяца.{lock}"
        ),
        "day3_short": (
            "{name}, завтра последний день пробного периода 🌙 "
            "Чтобы продолжить - {p1} в месяц или {p3} за 3 месяца.{lock}"
        ),
        "fact_goal": "🎯 Цель: «{goal}»\n",
        "fact_done": "✅ Сделано шагов: {k}\n",
        "fact_next": "👣 Дальше на этой неделе: «{weekly}»\n",
        "day4": (
            "{name}, пробные {n} дня закончились 🌙 Спасибо за эти дни вместе. "
            "{goal_line}Оформи подписку, и завтра утром я напишу как обычно.{lock}"
        ),
        "goal_line": "Я помню твою цель - «{goal}» - и хочу идти к ней с тобой дальше. ",
        # until 1 December (Anya, 22.11.2026)
        "lock": "\n\nЕсли оформишь до 1 декабря, цена {p1} в месяц останется за тобой. С 1 декабря будет {p_new}.",
        # mornings of days 5-7 after the trial, no model call (Anya, 22.11.2026)
        "pause1": "{name}, твой шаг на сегодня готов 🌙 Открою его, как только оформишь подписку.{lock}",
        "pause2": "{name}, я на паузе 🤍 {goal_line}Оформи подписку, и я снова буду писать тебе утром и вечером.",
        "pause3": "{name}, последний раз напомню про подписку 🌙 Если захочешь продолжить, я здесь.{lock}",
    },
    "en": {
        "intro": (
            "Your first 3 days with me are a trial: morning and evening messages, chat "
            "and the mini app. After that it's a subscription. I'll remind you in advance 💚"
        ),
        "announce": (
            "{name}, a little news 💚 Space is moving to a subscription. "
            "You have a 4-day trial - through {date}. "
            "Everything works as before, and I'll remind you near the end."
        ),
        "day3": (
            "{name}, here are our first {d} days 🌙\n\n{facts}\n"
            "Tomorrow is the last day of your trial. "
            "To keep going - {p1} a month or {p3} for 3 months.{lock}"
        ),
        "day3_short": (
            "{name}, tomorrow is the last day of your trial 🌙 "
            "To keep going - {p1} a month or {p3} for 3 months.{lock}"
        ),
        "fact_goal": "🎯 Goal: «{goal}»\n",
        "fact_done": "✅ Steps done: {k}\n",
        "fact_next": "👣 Next this week: «{weekly}»\n",
        "day4": (
            "{name}, your {n}-day trial is over 🌙 Thank you for these days together. "
            "{goal_line}Subscribe, and tomorrow morning I'll write as usual.{lock}"
        ),
        "goal_line": "I remember your goal - «{goal}» - and I want to keep going toward it with you. ",
        "lock": "\n\nSubscribe before December 1 and {p1} a month stays your price. From December 1 it will be {p_new}.",
        "pause1": "{name}, your step for today is ready 🌙 I'll open it as soon as you subscribe.{lock}",
        "pause2": "{name}, I'm on pause 🤍 {goal_line}Subscribe, and I'll write to you morning and evening again.",
        "pause3": "{name}, one last reminder about the subscription 🌙 If you want to keep going, I'm here.{lock}",
    },
}


def _trial_text(lang: str, key: str, **kw) -> str:
    table = _TRIAL_TEXTS["ru"] if str(lang or "").lower().startswith("ru") else _TRIAL_TEXTS["en"]
    if "name" in kw:
        return names.fill(table[key], kw.pop("name"), **kw)
    return table[key].format(**kw)


def trial_intro_text(profile: dict, lang: str, new_trial: bool) -> str:
    """Line after onboarding about the free days. Off (Anya, 21.11.2026: «убирай
    сообщение про оплату») - nothing about payment at the end of onboarding."""
    if not TRIAL_INTRO_AT_ONBOARDING:
        return ""
    if not SUBSCRIPTIONS_ENABLED or not new_trial:
        return ""
    if _profile_is_premium_active(profile, _profile_local_date(profile)):
        return ""
    return _trial_text(lang, "intro")


def _trial_prices(lang: str, today: date | None = None) -> dict:
    """Prices for the trial texts; lock - the «до 1 декабря» line, empty from 1 December."""
    prices = {
        "p1": lava_pay.shown_price("1m", lang),
        "p3": lava_pay.shown_price("3m", lang),
        "p_new": lava_pay.format_amount(lava_pay.RUB_FROM_RISE["1m"], "RUB"),
    }
    # the «до 1 декабря» ruble price lock is for Russian speakers only (22.11.2026)
    prices["lock"] = (
        _trial_text(lang, "lock", **prices)
        if lava_pay.price_locked_now(today) and str(lang or "").lower().startswith("ru")
        else ""
    )
    return prices


def _trial_facts(cid: int, profile: dict, lang: str, today: date) -> str:
    """Her own first days for the day 3 message: goal, steps done, next step this week."""
    goal = str(profile.get("main_goal") or profile.get("final_goal") or "").strip()
    weekly = str(profile.get("weekly_goal") or "").strip()
    parts: list[str] = []
    if goal:
        parts.append(_trial_text(lang, "fact_goal", goal=goal[:200]))
    done = 0
    try:
        start = date.fromisoformat(_trial_start_raw(profile))
    except (TypeError, ValueError):
        start = None
    if start is not None:
        for i in range(trial.days_for(start.isoformat()) - 1):
            d = start + timedelta(days=i)
            if d > today:
                break
            try:
                summ = db_store.get_daily_summary(cid, d) or {}
            except Exception:
                summ = {}
            if str(summ.get("task_completed") or "") in ("true", "partial"):
                done += 1
    if done:
        parts.append(_trial_text(lang, "fact_done", k=done))
    if weekly and weekly.lower() != goal.lower():
        parts.append(_trial_text(lang, "fact_next", weekly=weekly[:200]))
    return "".join(parts)


async def _maybe_send_payments_announcement(
    bot, cid: int, profile: dict, user_profiles: dict[str, dict]
) -> None:
    """Once, to people who started before paid access: they get 4 free days from now."""
    if not SUBSCRIPTIONS_ENABLED or not PAYMENTS_START_DATE:
        return
    today = _profile_local_date(profile)
    if today.isoformat() < PAYMENTS_START_DATE:
        return
    if _profile_is_premium_active(profile, today):
        return
    own = str(profile.get("trial_start_date") or profile.get("cycle_start_date") or "").strip()[:10]
    day_before = (date.fromisoformat(PAYMENTS_START_DATE) - timedelta(days=1)).isoformat()
    if own and own >= day_before:
        return  # new user (incl. the day before): told about the free days at onboarding
    day = _trial_day(profile, today)
    if day is None or day < 1 or day > trial.OLD_DAYS - 2:
        return
    flag_key = f"payments_announce_{PAYMENTS_START_DATE}"
    if db_store.cycle_flag_sent(profile, flag_key):
        return
    lang = ui_lang(profile)
    name = names.real_name(profile.get("name"))
    last_day = date.fromisoformat(_trial_start_raw(profile)) + timedelta(days=trial.OLD_DAYS - 1)
    try:
        await bot.send_message(
            chat_id=cid,
            text=_trial_text(lang, "announce", name=name, date=_lava_end_text(last_day.isoformat(), lang)),
        )
        updated = db_store.mark_cycle_flag(cid, flag_key)
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated
        log.info("payments announcement sent cid=%s", cid)
    except Exception as e:
        log.warning("payments announcement failed cid=%s: %s", cid, e)


async def _maybe_send_trial_evening_message(
    bot, cid: int, profile: dict, today: date, user_profiles: dict[str, dict]
) -> None:
    """After the evening message: the day before the last («day3») and the last day («day4»)
    of the trial; its length depends on when she started (trial.py)."""
    if fe.is_on(profile):
        if SUBSCRIPTIONS_ENABLED:
            await _fe_trial_offer(bot, cid, profile, today, user_profiles)
        return
    if not SUBSCRIPTIONS_ENABLED:
        return
    if _profile_is_premium_active(profile, today):
        return
    day = _trial_day(profile, today)
    n_days = trial.days_for(_trial_start_raw(profile))
    if day == n_days - 1:
        key = "day3"
    elif day == n_days:
        key = "day4"
    else:
        return
    start_raw = _trial_start_raw(profile)
    flag_key = f"trial_{key}_{start_raw}"
    if not start_raw or db_store.cycle_flag_sent(profile, flag_key):
        return
    lang = ui_lang(profile)
    name = names.real_name(profile.get("name"))
    goal = str(profile.get("main_goal") or profile.get("final_goal") or "").strip()
    goal_line = _trial_text(lang, "goal_line", goal=goal[:200]) if goal else ""
    facts = _trial_facts(cid, profile, lang, today) if key == "day3" else ""
    text_key = "day3_short" if key == "day3" and not facts else key
    if lava_pay.enabled():
        with suppress(Exception):
            await lava_pay.load_offers()
    text = _trial_text(
        lang, text_key, name=name, goal_line=goal_line, facts=facts, d=n_days - 1, n=n_days, **_trial_prices(lang, today)
    )
    try:
        await bot.send_message(
            chat_id=cid, text=text, reply_markup=_subscription_offer_keyboard(cid, lang)
        )
        updated = db_store.mark_cycle_flag(cid, flag_key)
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated
        _pay_mark(cid, key, user_profiles.get(str(cid)))
        log.info("trial %s message sent cid=%s start=%s", key, cid, start_raw)
    except Exception as e:
        log.warning("trial %s message failed cid=%s: %s", key, cid, e)


_trial_pause_sent: set[str] = set()


async def _maybe_send_trial_pause(
    bot, cid: int, profile: dict, today: date, user_profiles: dict[str, dict]
) -> None:
    """Three mornings after the trial: a short note instead of silence, with the tariff buttons
    (Anya, 22.11.2026). Never after /stop, a blocked bot, under 18 or in a crisis window."""
    if not SUBSCRIPTIONS_ENABLED or _profile_is_premium_active(profile, today) or fe.is_on(profile):
        return
    day = _trial_day(profile, today)
    n_days = trial.days_for(_trial_start_raw(profile))
    if day is None or not (n_days + 1 <= day <= n_days + 3):
        return
    if profile_is_blocked(profile) or not _profile_daily_enabled(profile) or _age_blocked(profile):
        return
    if safety.in_crisis_window(cid) or _crisis_recent(
        profile.get("cycle_flags"), datetime.now(timezone.utc), 7
    ):
        return
    start_raw = _trial_start_raw(profile)
    n = day - n_days
    flag_key = f"trial_pause{n}_{start_raw}"
    if not start_raw or flag_key + str(cid) in _trial_pause_sent:
        return
    if db_store.cycle_flag_sent(profile, flag_key):
        return
    _trial_pause_sent.add(flag_key + str(cid))
    lang = ui_lang(profile)
    name = names.real_name(profile.get("name"))
    goal = str(profile.get("main_goal") or profile.get("final_goal") or "").strip()
    goal_line = _trial_text(lang, "goal_line", goal=goal[:200]) if goal else ""
    if lava_pay.enabled():
        with suppress(Exception):
            await lava_pay.load_offers()
    text = _trial_text(lang, f"pause{n}", name=name, goal_line=goal_line, **_trial_prices(lang, today))
    try:
        await bot.send_message(
            chat_id=cid, text=text, reply_markup=_subscription_offer_keyboard(cid, lang)
        )
    except Exception as e:
        log.warning("trial pause%s failed cid=%s: %s", n, cid, e)
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, profile)
        return
    updated = db_store.mark_cycle_flag(cid, flag_key)
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated
    _pay_mark(cid, "pause", user_profiles.get(str(cid)))
    log.info("trial pause%s sent cid=%s start=%s", n, cid, start_raw)

async def handle_open_subscription_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or query.data != "open_subscription":
        return
    await query.answer()
    cid = query.from_user.id if query.from_user else query.message.chat_id
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    if lava_pay.enabled():
        prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
        await _lava_send_start(context.bot, cid, prof if isinstance(prof, dict) else {})
        return
    if not SUBSCRIPTIONS_ENABLED:
        return
    try:
        await send_subscription_invoice(cid, "4weeks", context.bot)
    except Exception as e:
        log.warning("open_subscription invoice failed cid=%s: %s", cid, e)


def _subscription_miniapp_url(cid: int, lang: str) -> str:
    url = ob.mini_app_webapp_url(_mini_app_url(), cid, lang)
    return f"{url}&tab=subscription"


def _subscription_offer_keyboard(cid: int, lang: str) -> InlineKeyboardMarkup:
    if lava_pay.enabled():
        if lava_pay.available_plans():
            # Anya, 22.11.2026: the tariffs right under the message, no «choose a period» step
            return _lava_plan_keyboard(lang)
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(
                ob.ob_text("subscription_subscribe_btn", lang), callback_data="lava:start"
            )]]
        )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    ob.ob_text("subscription_subscribe_btn", lang),
                    web_app=WebAppInfo(url=_subscription_miniapp_url(cid, lang)),
                )
            ]
        ]
    )


def _subscription_paywall_text(profile: dict, lang: str) -> str:
    name = names.real_name(profile.get("name"))
    today = _profile_local_date(profile)
    if fe.is_on(profile):  # she never had a trial: no «пробный период закончился»
        return names.fill(str(fe.T["ru" if lang == "ru" else "en"]["paywall"]), name) + _trial_prices(lang, today)["lock"]
    days = _days_since_trial_start(profile, today)
    lock = _trial_prices(lang, today)["lock"]
    if days is not None and days >= trial.days_for(_trial_start_raw(profile)) and not _profile_is_premium_active(
        profile, today
    ):
        return ob.ob_text("trial_expired_offer", lang, name=name) + lock
    return ob.ob_text("subscription_paywall", lang, name=name) + lock


async def _send_subscription_paywall(
    bot, cid: int, profile: dict, *, offer: bool = False
) -> None:
    if not SUBSCRIPTIONS_ENABLED:
        return
    lang = ui_lang(profile)
    text = (
        ob.ob_text(
            "trial_expired_offer",
            lang,
            name=names.real_name(profile.get("name")),
        ) + _trial_prices(lang, _profile_local_date(profile))["lock"]
        if offer
        else _subscription_paywall_text(profile, lang)
    )
    await bot.send_message(
        chat_id=cid,
        text=text,
        reply_markup=_subscription_offer_keyboard(cid, lang),
    )


async def _fe_end_in_progress(msg, cid: int, profile: dict, lang: str) -> bool:
    """Anya, 30.11.2026: between the PDF gift and the offer the old «нужен доступ» reply must not
    come. Not opened yet: a nudge to the planner; opened: quiet, the next message is on its way."""
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if not flags.get(fe.FLAG) or flags.get("fe_offer"):
        return False
    fresh = db_store.get_profile(cid) or {}
    flags = fresh.get("cycle_flags") if isinstance(fresh.get("cycle_flags"), dict) else flags
    if not (flags.get("fe_end") or flags.get("fe_wait")) or flags.get("fe_offer"):
        return False
    bot = msg.get_bot() if hasattr(msg, "get_bot") else (telegram_app.bot if telegram_app else None)
    if flags.get("fe_end") and not flags.get("fe_next"):  # step 1: any words = «Идём дальше»
        if bot is not None:
            asyncio.create_task(_fe_step2(bot, cid))
        return True
    if flags.get("fe_prog") and not flags.get("fe_prog_ok"):  # step 2: «да» = accept, other words = a change
        text = str(getattr(msg, "text", "") or "").strip()
        if text and bot is not None:
            if fe.agrees(text):
                _fe_mark(cid, "fe_prog_ok")
                await _fe_step3(bot, cid, lang)
            else:
                await _fe_program_edit(bot, cid, lang, text)
        return True
    if not flags.get("fe_wait"):
        return True  # between the steps: the next message is on its way
    if not flags.get("fe_go") and cid not in _fe_go_ids:
        base = os.getenv("WEBAPP_URL", "https://spicespace-production.up.railway.app/webapp")
        await _bot_reply(msg, str(fe.t(lang, "planner_nudge_reply")),
                         reply_markup=InlineKeyboardMarkup([[ob.planner_button(base, cid, lang)]]))
    return True


async def _reply_subscription_paywall_if_needed(
    update: Update, cid: int, profile: dict, text: str = ""
) -> bool:
    """Block chat when trial ended and no active subscription.

    Never blocks someone in a bad state: a distress message, or anything within 24h
    of a crisis message, goes to the chat (which carries the safety rule)."""
    if not SUBSCRIPTIONS_ENABLED:
        return False
    if safety.in_crisis_window(cid) or (text and safety.detect_distress(text)):
        log.info("paywall skipped for distress cid=%s", cid)
        return False
    if onboarding.get(cid) is not None:
        return False
    if not isinstance(profile, dict):
        return False
    today = _profile_local_date(profile)
    if _profile_has_daily_access(profile, today):
        return False
    msg = update.message or update.effective_message
    if not msg:
        return False
    lang = ui_lang(profile)
    if await _fe_end_in_progress(msg, cid, profile, lang):
        return True
    if lava_pay.enabled():
        with suppress(Exception):
            await lava_pay.load_offers()
    await _bot_reply(
        msg,
        _subscription_paywall_text(profile, lang),
        reply_markup=_subscription_offer_keyboard(cid, lang),
    )
    return True


async def send_subscription_invoice(user_id: int, plan: str, bot) -> None:
    if not SUBSCRIPTIONS_ENABLED:
        return
    plan_key = plan if plan in SUBSCRIPTION_PLANS else "4weeks"
    spec = SUBSCRIPTION_PLANS[plan_key]
    profile = user_profiles.get(str(user_id)) or db_store.get_profile(user_id) or {}
    lang = ui_lang(profile if isinstance(profile, dict) else None)
    ru = lang == "ru"
    label = spec["label_ru"] if ru else spec["label_en"]
    stars = int(spec["stars"])
    title = f"SpiceSpace — {label}"
    description = ob.ob_text("subscription_invoice_desc", lang, label=label)
    await bot.send_invoice(
        chat_id=user_id,
        title=title,
        description=description,
        payload=f"subscription_{plan_key}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label, stars)],
    )


async def pre_checkout_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.pre_checkout_query
    if not query:
        return
    payload = str(query.invoice_payload or "")
    if payload not in SUBSCRIPTION_PAYLOAD_DAYS:
        uid = query.from_user.id if query.from_user else 0
        prof = user_profiles.get(str(uid)) or db_store.get_profile(uid) or {}
        lang = ui_lang(prof if isinstance(prof, dict) else None)
        await query.answer(
            ok=False,
            error_message=ob.ob_text("subscription_checkout_invalid", lang),
        )
        return
    await query.answer(ok=True)


async def successful_payment_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    msg = update.message
    if not msg or not msg.successful_payment or not update.effective_user:
        return
    cid = update.effective_user.id
    payload = str(msg.successful_payment.invoice_payload or "")
    days = SUBSCRIPTION_PAYLOAD_DAYS.get(payload, 28)

    profile = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(profile, dict):
        profile = {}
    today = _profile_local_date(profile)
    end_raw = str(profile.get("subscription_end") or "").strip()[:10]
    base = today
    if end_raw:
        try:
            current_end = date.fromisoformat(end_raw)
            if current_end >= today:
                base = current_end
        except ValueError:
            pass
    end_date = (base + timedelta(days=days)).isoformat()

    updated = db_store.update_profile(
        cid,
        {
            "is_premium": True,
            "subscription_end": end_date,
            "plan": payload,
        },
    )
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated
    subscribers.add(cid)
    db_store.save_subscriber(cid, True)

    lang = ui_lang(updated)
    await msg.reply_text(
        ob.ob_text("subscription_activated", lang, end_date=end_date),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        ob.ob_text("subscription_view_btn", lang),
                        web_app=WebAppInfo(
                            url=_subscription_miniapp_url(cid, lang)
                        ),
                    )
                ]
            ]
        ),
    )


# ---------------------------------------------------------------- lava.top checkout


def _lava_plan_btn_text(plan: str, lang: str) -> str:
    return lava_pay.t(
        lang,
        "plan_btn",
        label=lava_pay.plan_label(plan, lang),
        price=lava_pay.shown_price(plan, lang),
    )


def _lava_plan_keyboard(lang: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(_lava_plan_btn_text(p, lang), callback_data=f"lava:buy:{p}")]
        for p in lava_pay.available_plans()
    ]
    return InlineKeyboardMarkup(rows)


def _lava_method_keyboard(lang: str, plan: str = "") -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(lava_pay.t(lang, "method_ru_btn"), callback_data="lava:method:ru")]]
    if not plan or lava_pay.plan_has_usd(plan):
        rows.append([InlineKeyboardButton(lava_pay.t(lang, "method_intl_btn"), callback_data="lava:method:intl")])
    rows.append([InlineKeyboardButton(lava_pay.t(lang, "change_btn"), callback_data="lava:start")])
    return InlineKeyboardMarkup(rows)


# ---- payment steps for /api/stats/daily (Anya, 22.11.2026: «где бросают»)
PAY_STEPS = ("day3", "day4", "pause", "open", "plan", "email", "link")


def _pay_mark(cid: int, step: str, profile: dict | None = None) -> None:
    """Remember when she first reached a payment step: cycle_flags["pay_<step>"] = UTC time."""
    if step not in PAY_STEPS:
        return
    key = "pay_" + step
    prof = profile if isinstance(profile, dict) else user_profiles.get(str(cid))
    flags = prof.get("cycle_flags") if isinstance(prof, dict) else None
    if isinstance(flags, dict) and flags.get(key):
        return
    try:
        updated = db_store.mark_cycle_flag(
            cid, key, value=datetime.now(timezone.utc).isoformat(timespec="seconds")
        )
    except Exception as e:
        log.warning("pay mark %s failed cid=%s: %s", step, cid, e)
        return
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated


# ---- checkout state survives a restart: memory + app_kv "lava_co:<cid>"
_lava_co_checked: set[int] = set()
_LAVA_CO_FIELDS = ("plan", "method", "step", "promo", "email")


def _lava_co(cid: int) -> dict | None:
    co = lava_pay.checkout.get(cid)
    if co is None and cid not in _lava_co_checked:
        _lava_co_checked.add(cid)
        try:
            saved = db_store.kv_get(lava_pay.KV_PREFIX + str(cid))
        except Exception:
            saved = None
        if isinstance(saved, dict) and saved:
            co = {k: saved.get(k) or "" for k in _LAVA_CO_FIELDS}
            lava_pay.checkout[cid] = co
    return co


def _lava_co_save(cid: int) -> None:
    co = lava_pay.checkout.get(cid)
    if not isinstance(co, dict):
        return
    _lava_co_checked.add(cid)
    try:
        db_store.kv_set(lava_pay.KV_PREFIX + str(cid), {k: co.get(k) or "" for k in _LAVA_CO_FIELDS})
    except Exception as e:
        log.warning("lava checkout save failed cid=%s: %s", cid, e)


async def _lava_send_start(bot, cid: int, profile: dict) -> None:
    lang = ui_lang(profile)
    if not lava_pay.enabled():
        await bot.send_message(chat_id=cid, text=lava_pay.t(lang, "unavailable"))
        return
    try:
        await lava_pay.load_offers()
    except Exception as e:
        log.warning("lava offers load failed: %s", e)
    if not lava_pay.available_plans():
        await bot.send_message(chat_id=cid, text=lava_pay.t(lang, "unavailable"))
        return
    prev = _lava_co(cid) or {}
    lava_pay.checkout[cid] = {"step": "", "email": prev.get("email", "")}
    _lava_co_save(cid)
    await bot.send_message(
        chat_id=cid,
        text=lava_pay.t(lang, "choose_plan"),
        reply_markup=_lava_plan_keyboard(lang),
    )


async def _lava_choose(bot, cid: int, profile: dict, plan: str, method: str = "") -> None:
    """A tariff tapped: the method comes from her Telegram language (a button under the
    summary switches it), the email is asked once, then the summary with the link."""
    lang = ui_lang(profile)
    co = _lava_co(cid) or {}
    lava_pay.checkout[cid] = co
    co["plan"] = plan
    co["method"] = method if method in lava_pay.METHODS else lava_pay.default_method(lang, plan)
    if method != "intl" and co["method"] == "intl" and not lava_pay.plan_has_usd(plan):
        co["method"] = "ru"
    _pay_mark(cid, "plan", profile)
    if not co.get("email"):
        try:
            known = db_store.lava_latest_for_user(cid) or {}
        except Exception:
            known = {}
        tag = lava_pay.parse_profile_tag(profile.get("plan")) or {}
        co["email"] = str(known.get("email") or tag.get("email") or "")
    if co.get("email"):
        co["step"] = ""
        _lava_co_save(cid)
        async with typing_while(bot, cid):
            await _lava_show_summary(bot, cid, profile)
        return
    co["step"] = "email"
    _lava_co_save(cid)
    await bot.send_message(chat_id=cid, text=lava_pay.t(lang, "ask_email"))


async def _lava_show_summary(bot, cid: int, profile: dict) -> None:
    """Create the lava invoice and show the summary with the payment link."""
    lang = ui_lang(profile)
    co = _lava_co(cid) or {}
    plan, method, email = co.get("plan"), co.get("method"), co.get("email")
    if plan not in lava_pay.PLANS or method not in lava_pay.METHODS or not email:
        await _lava_send_start(bot, cid, profile)
        return
    promo = str(co.get("promo") or "")
    body = lava_pay.invoice_body(
        cid=cid, plan=plan, method=method, email=email, lang=lang, promo=promo
    )
    try:
        inv = await lava_pay.create_invoice(body)
    except lava_pay.LavaError as e:
        log.warning(
            "lava invoice failed cid=%s plan=%s method=%s promo=%s: %s",
            cid, plan, method, bool(promo), e,
        )
        if promo and e.status in (400, 404, 409, 422):
            co["promo"] = ""
            co["step"] = "promo"
            _lava_co_save(cid)
            await bot.send_message(
                chat_id=cid,
                text=lava_pay.t(lang, "bad_promo"),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    lava_pay.t(lang, "no_promo_btn"), callback_data="lava:nopromo"
                )]]),
            )
            return
        co["step"] = ""
        _lava_co_save(cid)
        await bot.send_message(chat_id=cid, text=lava_pay.t(lang, "error"))
        return
    except Exception as e:
        log.exception("lava invoice error cid=%s: %s", cid, e)
        co["step"] = ""
        _lava_co_save(cid)
        await bot.send_message(chat_id=cid, text=lava_pay.t(lang, "error"))
        return

    db_store.lava_save_payment({
        "contract_id": inv.contract_id,
        "telegram_id": cid,
        "email": email,
        "plan": plan,
        "currency": inv.currency,
        "amount": inv.amount,
        "status": "new",
    })
    if not _profile_truthy(profile.get("is_premium")):
        # Link the payer to this contract in the profile too: the lava_payments table
        # may be missing and the local file does not survive a deploy.
        updated = db_store.update_profile(
            cid, {"plan": lava_pay.profile_tag(plan, inv.contract_id, email)}
        )
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated
    co["step"] = ""
    _lava_co_save(cid)
    _pay_mark(cid, "link", user_profiles.get(str(cid)))
    text = lava_pay.t(
        lang,
        "summary",
        plan=lava_pay.plan_label(plan, lang),
        method=lava_pay.method_label(method, lang),
        amount=lava_pay.format_amount(inv.amount, inv.currency),
        promo_line=lava_pay.t(lang, "promo_line", promo=promo) if promo else "",
    )
    rows = [[InlineKeyboardButton(lava_pay.t(lang, "pay_btn"), url=inv.payment_url)]]
    if method == "ru" and lava_pay.plan_has_usd(plan):
        rows.append([InlineKeyboardButton(lava_pay.t(lang, "other_card_btn"), callback_data="lava:method:intl")])
    elif method == "intl":
        rows.append([InlineKeyboardButton(lava_pay.t(lang, "ru_card_btn"), callback_data="lava:method:ru")])
    if not promo:
        rows.append([InlineKeyboardButton(lava_pay.t(lang, "promo_btn"), callback_data="lava:promo")])
    rows.append([InlineKeyboardButton(lava_pay.t(lang, "change_btn"), callback_data="lava:start")])
    await bot.send_message(chat_id=cid, text=text, reply_markup=InlineKeyboardMarkup(rows))


async def handle_lava_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        prof = {}
    lang = ui_lang(prof)
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    with suppress(Exception):
        await query.edit_message_reply_markup(reply_markup=None)

    if action == "start" or not lava_pay.enabled():
        _pay_mark(cid, "open", prof)
        await _lava_send_start(context.bot, cid, prof)
        return
    if action in ("buy", "plan"):
        _pay_mark(cid, "open", prof)
        with suppress(Exception):
            await lava_pay.load_offers()
        if arg in lava_pay.available_plans():
            await _lava_choose(context.bot, cid, prof, arg)
        else:
            await _lava_send_start(context.bot, cid, prof)
        return
    co = _lava_co(cid)
    if co is None:
        await _lava_send_start(context.bot, cid, prof)
        return
    if action == "method" and arg in lava_pay.METHODS:
        if co.get("plan") in lava_pay.PLANS:
            await _lava_choose(context.bot, cid, prof, co["plan"], method=arg)
        else:
            await _lava_send_start(context.bot, cid, prof)
        return
    if action == "promo":
        co["step"] = "promo"
        _lava_co_save(cid)
        await context.bot.send_message(chat_id=cid, text=lava_pay.t(lang, "ask_promo"))
        return
    if action == "nopromo":
        co["promo"] = ""
        _lava_co_save(cid)
        async with typing_while(context.bot, cid):
            await _lava_show_summary(context.bot, cid, prof)
        return
    await _lava_send_start(context.bot, cid, prof)


async def _lava_handle_text(update: Update, cid: int, raw: str, profile) -> bool:
    """Email / promo code typed during checkout. False lets the message go to the chat."""
    if not update.message:
        return False
    prof = profile if isinstance(profile, dict) else {}
    lang = ui_lang(prof)
    text = raw.strip()
    one_word = len(text.split()) == 1
    bot = update.get_bot()
    co = _lava_co(cid)
    if not co or not co.get("step"):
        # A lone email outside a checkout step (e.g. the step was lost): keep it for the
        # payment instead of sending it to the chat, and show the tariffs.
        if (
            one_word
            and lava_pay.enabled()
            and lava_pay.valid_email(text)
            and onboarding.get(cid) is None
            and not _profile_is_premium_active(prof, _profile_local_date(prof))
        ):
            co = co or {}
            co["email"] = text.lower()
            co["step"] = ""
            lava_pay.checkout[cid] = co
            _lava_co_save(cid)
            _pay_mark(cid, "email", prof)
            await _lava_send_start(bot, cid, prof)
            return True
        return False
    if co["step"] == "email":
        if lava_pay.valid_email(text):
            co["email"] = text.lower()
            _lava_co_save(cid)
            _pay_mark(cid, "email", prof)
            async with typing_while(bot, cid):
                await _lava_show_summary(bot, cid, prof)
            return True
        if one_word and "@" in text:
            await update.message.reply_text(lava_pay.t(lang, "bad_email"))
            return True
        co["step"] = ""
        _lava_co_save(cid)
        return False
    if co["step"] == "promo":
        code = lava_pay.normalize_promo(text)
        if code and one_word:
            co["promo"] = code
            _lava_co_save(cid)
            async with typing_while(bot, cid):
                await _lava_show_summary(bot, cid, prof)
            return True
        co["step"] = ""
        _lava_co_save(cid)
        return False
    return False


async def cmd_lavacheck(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: what the bot sees in the lava account (no secrets shown)."""
    if not update.effective_chat or not update.message:
        return
    if str(update.effective_chat.id) != str(ADMIN_TELEGRAM_ID):
        return
    lines = [f"Ключ lava: {'есть' if lava_pay.api_key() else 'НЕТ'}"]
    if lava_pay.api_key():
        try:
            found = await lava_pay.load_offers(force=True)
        except Exception as e:
            found = {}
            lines.append(f"Ошибка запроса к lava: {str(e)[:200]}")
        for plan in lava_pay.PLANS:
            info = found.get(plan)
            label = lava_pay.plan_label(plan, "ru")
            if info:
                lines.append(
                    f"{label}: {lava_pay.format_amount(info['rub'], 'RUB')}, "
                    f"долларовая цена: {'есть' if info['usd'] else 'НЕТ'}, ID {info['id']}"
                )
            else:
                lines.append(f"{label}: подписка не найдена")
    lines.append(
        "Секрет вебхука: " + ("задан" if lava_pay.webhook_secret_set() else "не задан (проверка через lava)")
    )
    await update.message.reply_text("\n".join(lines))


# ---------------------------------------------------------------- support contact
SUPPORT_USERNAME = "panomareva"


def support_text(lang: str) -> str:
    if str(lang or "").lower().startswith("ru"):
        return (
            "Если что-то не работает, есть вопрос по оплате или идея, как сделать Спейс лучше, "
            f"пиши Ане, создательнице Спейс, в личку: @{SUPPORT_USERNAME} 🤍\n\n"
            "Предложения и пожелания тоже очень ждём: она читает всё сама."
        )
    return (
        "If something isn't working, you have a question about payment, or an idea to make Space better, "
        f"message Anya, Space's creator: @{SUPPORT_USERNAME} 🤍\n\n"
        "Suggestions and wishes are very welcome too: she reads everything herself."
    )


async def cmd_support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message:
        return
    cid = update.effective_chat.id
    prof = user_profiles.get(str(cid)) or {}
    lang = str((prof or {}).get("language_code") or (update.effective_user.language_code if update.effective_user else "") or "ru")
    await update.message.reply_text(support_text(lang))


async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat:
        return
    cid = update.effective_chat.id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    await _lava_send_start(context.bot, cid, prof if isinstance(prof, dict) else {})


def _lava_end_text(end_iso: str, lang: str) -> str:
    try:
        d = date.fromisoformat(str(end_iso)[:10])
    except ValueError:
        return str(end_iso)
    return d.strftime("%d.%m.%Y") if lang.lower().startswith("ru") else d.strftime("%b %d, %Y")


def _lava_user_from_profiles(contract_ids: list[str], email: str) -> dict | None:
    """Find the payer by the lava tag kept in profiles (works without lava_payments)."""
    ids = {c for c in contract_ids if c}
    mail = (email or "").lower()
    by_email = None
    for key, prof in list(user_profiles.items()):
        if not isinstance(prof, dict):
            continue
        tag = lava_pay.parse_profile_tag(prof.get("plan"))
        if not tag or not str(key).lstrip("-").isdigit():
            continue
        if tag["root"] and tag["root"] in ids:
            return {"cid": int(key), "plan": tag["plan"]}
        if mail and tag["email"] == mail and by_email is None:
            by_email = {"cid": int(key), "plan": tag["plan"]}
    return by_email


async def _lava_apply_event(bot, ev: dict) -> bool:
    """Apply a parsed lava webhook. False when the user could not be found."""
    row = db_store.lava_find_contract(ev["contract_id"]) if ev["contract_id"] else None
    parent = db_store.lava_find_contract(ev["parent_id"]) if ev["parent_id"] else None
    tagged = _lava_user_from_profiles([ev["contract_id"], ev["parent_id"]], ev["email"])
    tid = (
        (row or {}).get("telegram_id")
        or (parent or {}).get("telegram_id")
        or ev["telegram_id"]
        or (tagged or {}).get("cid")
        or (db_store.lava_latest_for_email(ev["email"]) or {}).get("telegram_id")
    )
    if not tid:
        log.warning(
            "lava webhook: user not found event=%s contract=%s", ev["event"], ev["contract_id"]
        )
        return False
    cid = int(tid)
    plan = str(
        (row or {}).get("plan")
        or (parent or {}).get("plan")
        or (tagged or {}).get("plan")
        or lava_pay.plan_from_event(ev)
    )
    if plan not in lava_pay.PLANS:
        plan = "1m"
    try:
        prof = db_store.get_profile(cid) or user_profiles.get(str(cid)) or {}
    except db_store.ProfileReadError:
        raise HTTPException(status_code=503, detail="profile read failed")
    lang = ui_lang(prof)
    base_row = {
        "contract_id": ev["contract_id"],
        "parent_contract_id": ev["parent_id"],
        "telegram_id": cid,
        "email": ev["email"],
        "plan": plan,
        "currency": ev["currency"],
        "amount": ev["amount"],
        "status": ev["event"],
    }
    kind = ev["kind"]
    if kind in ("paid", "renewed"):
        today = _profile_local_date(prof) if prof else date.today()
        cur_end = str(prof.get("subscription_end") or "")[:10]
        end = lava_pay.paid_until(plan, ev["timestamp"], cur_end, today)
        repeat = cur_end == end and _profile_truthy(prof.get("is_premium"))
        if kind == "paid" and fe.bonus_applies(prof.get("cycle_flags") or {}, plan, today):
            # Anya, 29.11.2026: 3 months on the first evening + 2 weeks for the review and the next plan
            end = (date.fromisoformat(end) + timedelta(days=fe.BONUS_DAYS)).isoformat()
            with suppress(Exception):
                db_store.mark_cycle_flag(cid, fe.FLAG_BONUS_USED, end)
            repeat = False
        root = ev["parent_id"] or ev["contract_id"]
        updated = db_store.update_profile(
            cid,
            {
                "is_premium": True,
                "subscription_end": end,
                "plan": lava_pay.profile_tag(plan, root, ev["email"]),
            },
        )
        if updated is None:
            raise HTTPException(status_code=503, detail="profile write failed")
        user_profiles[str(cid)] = updated
        subscribers.add(cid)
        db_store.save_subscriber(cid, True)
        db_store.lava_save_payment({**base_row, "paid_until": end})
        log.info("lava %s cid=%s plan=%s until=%s", kind, cid, plan, end)
        if not repeat:
            who = str(prof.get("name") or "").strip() or str(cid)
            amount = lava_pay.format_amount(ev["amount"], ev["currency"]) or ""
            title = "💳 Оплата" if kind == "paid" else "🔁 Продление"
            await notify_admin(
                bot,
                f"{title}: {who}, {lava_pay.plan_label(plan, 'ru')}, {amount}\nДоступ до {_lava_end_text(end, 'ru')}",
            )
            await bot.send_message(
                chat_id=cid,
                text=lava_pay.t(lang, kind, end=_lava_end_text(end, lang)),
                reply_markup=_webapp_keyboard(cid, _user_lang(prof)),
            )
            flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
            if kind == "paid" and flags.get(fe.FLAG) and not flags.get(fe.FLAG_TIMES):
                # the first evening skipped the time question: now she gets two messages a day
                with suppress(Exception):
                    await bot.send_message(chat_id=cid, text=fe.t(lang, "times_after_pay"),
                                           reply_markup=fe.times_keyboard(lang))
        return True
    db_store.lava_save_payment(base_row)
    end = str(prof.get("subscription_end") or "")[:10]
    if kind == "failed":
        await bot.send_message(
            chat_id=cid,
            text=lava_pay.t(lang, "failed"),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                lava_pay.t(lang, "retry_btn"), callback_data="lava:start"
            )]]),
        )
    elif kind == "renew_failed" and end:
        await bot.send_message(
            chat_id=cid, text=lava_pay.t(lang, "renew_failed", end=_lava_end_text(end, lang))
        )
    elif kind == "cancelled":
        until = (ev["will_expire"] or end)[:10]
        tag = lava_pay.parse_profile_tag(prof.get("plan"))
        already = bool(tag and tag.get("cancelled"))
        if tag and not already:
            updated = db_store.update_profile(
                cid,
                {"plan": lava_pay.profile_tag(tag["plan"], tag["root"], tag["email"], cancelled=True)},
            )
            if isinstance(updated, dict):
                user_profiles[str(cid)] = updated
        if until and not already:
            await bot.send_message(
                chat_id=cid, text=lava_pay.t(lang, "cancelled", end=_lava_end_text(until, lang))
            )
            who = str(prof.get("name") or "").strip() or str(cid)
            await notify_admin(bot, f"↩️ Отменила автопродление: {who}, доступ до {_lava_end_text(until, 'ru')}")
    log.info("lava %s cid=%s contract=%s", ev["event"], cid, ev["contract_id"])
    return True

async def _run_subscription_maintenance(
    bot,
    cid: int,
    profile: dict,
    today: date,
    user_profiles: dict[str, dict],
) -> None:
    if not SUBSCRIPTIONS_ENABLED:
        return
    lang = ui_lang(profile)
    name = names.real_name(profile.get("name"))
    today_iso = today.isoformat()
    end_raw = str(profile.get("subscription_end") or "").strip()[:10]

    if _profile_truthy(profile.get("is_premium")) and end_raw:
        try:
            end = date.fromisoformat(end_raw)
        except ValueError:
            end = None
        if end is not None:
            if end < today:
                db_store.update_profile(cid, {"is_premium": False})
                profile["is_premium"] = False
                user_profiles[str(cid)] = profile
                if not db_store.cycle_flag_sent(profile, f"sub_expired_{end_raw}"):
                    renew_url = _subscription_miniapp_url(cid, lang)
                    renew_btn = (
                        InlineKeyboardButton(
                            ob.ob_text("subscription_renew_btn", lang),
                            callback_data="lava:start",
                        )
                        if lava_pay.enabled()
                        else InlineKeyboardButton(
                            ob.ob_text("subscription_renew_btn", lang),
                            web_app=WebAppInfo(url=renew_url),
                        )
                    )
                    try:
                        await bot.send_message(
                            chat_id=cid,
                            text=ob.ob_text("subscription_expired", lang, name=name),
                            reply_markup=InlineKeyboardMarkup([[renew_btn]]),
                        )
                        updated = db_store.mark_cycle_flag(cid, f"sub_expired_{end_raw}")
                        if isinstance(updated, dict):
                            user_profiles[str(cid)] = updated
                    except Exception as e:
                        log.warning("subscription expired notify failed cid=%s: %s", cid, e)
                return

            days_left = (end - today).days
            reminder_key = f"sub_reminder_3d_{end_raw}"
            auto_renew = str(profile.get("plan") or "").startswith("lava_")
            if (
                days_left == 3
                and not auto_renew
                and not db_store.cycle_flag_sent(profile, reminder_key)
            ):
                try:
                    await bot.send_message(
                        chat_id=cid,
                        text=ob.ob_text("subscription_expiring", lang, name=name),
                    )
                    updated = db_store.mark_cycle_flag(cid, reminder_key)
                    if isinstance(updated, dict):
                        user_profiles[str(cid)] = updated
                except Exception as e:
                    log.warning("subscription reminder failed cid=%s: %s", cid, e)


def _touch_streak_for_activity(chat_id: int, profile: dict) -> None:
    """Отметить активность пользователя сегодня (для streak), без last_daily_sent_date."""
    if not isinstance(profile, dict):
        return
    today = _profile_local_date(profile)
    before = str(profile.get("last_streak_date") or "").strip()
    _bump_streak_on_mark(profile, today)
    after = str(profile.get("last_streak_date") or "").strip()
    if before != after:
        db_store.update_profile(
            chat_id,
            {
                "streak": int(profile.get("streak") or 0),
                "last_streak_date": after,
            },
        )
        user_profiles[str(chat_id)] = profile


def _is_future_task(text: str) -> bool:
    """Returns True if user is talking about tomorrow, not today."""
    low = (text or "").strip().lower()
    future_markers = (
        "завтра",
        "завтра буду",
        "завтра сделаю",
        "завтра займусь",
        "завтра планирую",
        "на завтра",
        "следующей неделе",
        "потом",
        "позже",
        "на следующей",
    )
    return any(m in low for m in future_markers)


def _extract_future_task(text: str) -> str:
    """Extract tomorrow's task from user message."""
    low = (text or "").lower()
    markers = [
        "на завтра",
        "завтра надо",
        "завтра буду",
        "завтра сделаю",
        "завтра займусь",
        "завтра планирую",
        "завтра хочу",
        "завтра попробую",
    ]
    for marker in markers:
        if marker in low:
            idx = low.find(marker) + len(marker)
            task = text[idx:].strip().strip("—-:,. ").strip()
            if len(task) > 5:
                return task[:200]
    return ""


def _save_tomorrows_task(chat_id: int, profile: dict, task: str) -> None:
    """Save task for tomorrow, not today."""
    if not task or len(task.strip()) < 5:
        return
    tomorrow = _profile_local_date(profile) + timedelta(days=1)
    weekly = str(profile.get("weekly_goal") or "").strip()
    cleaned = _sanitize_today_task(task, weekly_goal=weekly)
    if not cleaned:
        return
    existing = db_store.get_daily_summary(chat_id, tomorrow) or {}
    if existing.get("task"):
        return
    db_store.patch_daily_summary(
        chat_id,
        tomorrow,
        summary=existing.get("summary", ""),
        mood=existing.get("mood", ""),
        key_detail=existing.get("key_detail", ""),
        task=cleaned,
    )
    log.info(
        "tomorrow task saved cid=%s date=%s task=%s",
        chat_id,
        tomorrow,
        cleaned[:50],
    )


def _task_from_dialog_json(text: str) -> str | None:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    data: object = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    task = data.get("task")
    if not isinstance(task, str):
        return None
    cleaned = task.strip()
    if not cleaned or cleaned.lower() == "null":
        return None
    return cleaned[:200]


def _last_exchange_lines(chat_id: int) -> list[str]:
    """Only the latest user line and the bot reply, not older history."""
    hist = histories.get(chat_id) or []
    lines: list[str] = []
    for turn in hist[-2:]:
        if not isinstance(turn, dict):
            continue
        parts = turn.get("parts") or []
        text = str(parts[0] if parts else "").strip()
        if not text:
            continue
        who = "Пользователь" if turn.get("role") == "user" else "Бот"
        lines.append(f"{who}: {text}")
    return lines


async def _capture_tomorrow_task_from_dialog(
    chat_id: int,
    profile: dict,
    model_names: list[str],
) -> None:
    """После обычного ответа: если в последней реплике договорились о задаче на завтра."""
    lines = _last_exchange_lines(chat_id)
    if not lines:
        return
    prompt = (
        "В ПОСЛЕДНЕЙ реплике пользователя есть договорённость о задаче именно на завтра? "
        "Рассказ про сегодня, еду, спорт, настроение или уже прошедший день — это не задача на завтра. "
        "Задачу должен назвать или прямо подтвердить сам пользователь; предложение бота, "
        "на которое пользователь не ответил согласием, — это не договорённость. "
        "Если не уверен — верни {\"task\": null}. "
        'Если да — верни JSON: {"task": "короткая задача"}. '
        'Если нет — верни {"task": null}.\n\n'
        "Последний обмен:\n"
        + "\n".join(lines)[-2000:]
    )
    raw = ""
    for mid in model_names:
        if not mid:
            continue
        try:
            raw = await asyncio.to_thread(
                claude_generate,
                mid,
                [{"role": "user", "content": prompt}],
                system="Отвечай только JSON, без пояснений.",
                max_tokens=200,
            )
            break
        except Exception as e:
            log.warning(
                "tomorrow task extract failed cid=%s model=%s: %s",
                chat_id,
                mid,
                e,
            )
    task = _task_from_dialog_json(raw)
    if task:
        _save_tomorrows_task(chat_id, profile, task)


def _goal_from_dialog_json(text: str) -> tuple[str | None, str | None]:
    """(main_goal, weekly_goal). weekly_goal is None when Claude did not name one."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    data: object = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None, None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None, None
    if not isinstance(data, dict):
        return None, None
    main = data.get("main_goal")
    main_text = str(main).strip() if isinstance(main, str) else ""
    if not main_text or main_text.lower() == "null":
        return None, None
    weekly = data.get("weekly_goal")
    weekly_text = str(weekly).strip() if isinstance(weekly, str) else ""
    if not weekly_text or weekly_text.lower() == "null":
        return main_text[:2000], None
    return main_text[:2000], weekly_text[:2000]


def _same_saved_goal(new_goal: str, current: str) -> bool:
    def norm(value: str) -> str:
        return re.sub(r"\s+", " ", (value or "").casefold()).strip()

    left = norm(new_goal)
    right = norm(current)
    if not left or not right:
        return False
    return left == right or left in right or right in left


async def _capture_goal_from_dialog(
    chat_id: int,
    profile: dict,
    model_names: list[str],
) -> None:
    """Только если в последней реплике пользователь явно назвал новую цель на 12 недель."""
    lines = _last_exchange_lines(chat_id)
    if not lines:
        return
    current = str(profile.get("main_goal") or "").strip()
    prompt = (
        "В ПОСЛЕДНЕЙ реплике пользователь явно поставил новую цель на 12 недель "
        "взамен текущей? Текущая цель: "
        f"«{current or 'не задана'}». "
        "Рассказ про день, еду, спорт, настроение, задачу на сегодня или план на завтра "
        "— это НЕ новая цель. Пересказ старой цели другими словами — тоже не новая. "
        "Если не уверен — верни {\"main_goal\": null, \"weekly_goal\": null}. "
        "Если да — верни JSON: "
        '{"main_goal": "формулировка", "weekly_goal": "цель на эту неделю или null"}.\n\n'
        "Последний обмен:\n"
        + "\n".join(lines)[-2000:]
    )
    raw = ""
    for mid in model_names:
        if not mid:
            continue
        try:
            raw = await asyncio.to_thread(
                claude_generate,
                mid,
                [{"role": "user", "content": prompt}],
                system="Отвечай только JSON, без пояснений.",
                max_tokens=300,
            )
            break
        except Exception as e:
            log.warning(
                "goal extract failed cid=%s model=%s: %s",
                chat_id,
                mid,
                e,
            )
    main_goal, weekly_goal = _goal_from_dialog_json(raw)
    if not main_goal:
        return
    if _same_saved_goal(main_goal, current):
        return
    saved = db_store.update_profile_field(chat_id, "main_goal", main_goal)
    if weekly_goal:
        saved = db_store.update_profile_field(chat_id, "weekly_goal", weekly_goal) or saved
    fresh = saved if isinstance(saved, dict) else None
    if fresh is None:
        try:
            fresh = db_store.get_profile(chat_id)
        except db_store.ProfileReadError:
            fresh = None
    if isinstance(fresh, dict):
        profile.clear()
        profile.update(fresh)
        user_profiles[str(chat_id)] = fresh
    else:
        profile["main_goal"] = main_goal
        if weekly_goal:
            profile["weekly_goal"] = weekly_goal
        user_profiles[str(chat_id)] = profile
    log.info(
        "dialog goal saved cid=%s main=%s weekly=%s",
        chat_id,
        main_goal[:50],
        (weekly_goal or "")[:50],
    )


async def _try_save_task_from_message(
    chat_id: int,
    bot_reply: str,
    user_message: str,
    profile: dict,
) -> None:
    """Сохранить задачу дня, если бот подтвердил её в пост-онбординговом диалоге."""
    if _is_future_task(user_message):
        return
    bot_lower = (bot_reply or "").lower()
    indicators = (
        "записала",
        "отлично, конкретно",
        "зафиксировала",
        "вечером спрошу",
        "вечером проверю",
        "saved",
        "locked in",
        "got it",
        "i'll check",
        "i'll ask",
        "this evening",
    )
    if not any(ind in bot_lower for ind in indicators):
        return
    task = (user_message or "").strip()
    if len(task) < 10 or len(task) > 200:
        return
    if _looks_like_greeting_or_chat(task):
        return
    save_daily_task(chat_id, profile, task, source="conversation")


def save_daily_task(
    chat_id: int,
    profile: dict,
    task: str,
    *,
    source: str = "conversation",
) -> None:
    """Persist today's task. Only morning_flow may overwrite an existing task."""
    weekly = str(profile.get("weekly_goal") or "").strip()
    cleaned = _sanitize_today_task(task, weekly_goal=weekly)
    if not cleaned:
        return
    today = _profile_local_date(profile)
    existing = db_store.get_daily_summary(chat_id, today) or {}
    if source != "morning_flow" and str(existing.get("task") or "").strip():
        return
    _update_today_summary_field(
        chat_id,
        profile,
        task=cleaned,
        completed=False,
        task_completed=None,
    )


def _detect_evening_task_completed(text: str) -> str | None:
    low = (text or "").strip().lower()
    if not low:
        return None

    material_markers = ("уже снято", "уже готово")
    if any(m in low for m in material_markers):
        explicit_done = any(
            w in low for w in ("сделала", "выполнила", "выполнил", "сделал", "done")
        )
        if not explicit_done:
            return None

    partial_words = [
        "частично",
        "частич",
        "наполовину",
        "половину",
        "половина",
        "немного сделала",
        "не всё",
        "не все",
        "почти",
    ]
    if any(w in low for w in partial_words):
        return "partial"

    if re.search(r"\bчуть\b", low) and "сделала" not in low and "получилось" not in low:
        return "partial"

    done_words = [
        "сделала",
        "получилось",
        "успела",
        "выполнила",
        "сделано",
        "закрыла",
        "закрыл",
        "готово",
        "всё закрыла",
        "всё сделала",
        "все сделала",
        "справилась",
        "закончила",
        "пофиксила",
        "сделал",
        "yes",
        "done",
        "completed",
        "finished",
        "yep",
        "yup",
    ]
    miss_words = [
        "не получилось",
        "не сделала",
        "не успела",
        "не вышло",
        "не смогла",
        "не закрыла",
        "не сделал",
        "не выполнила",
        "no",
        "nope",
        "didn't",
        "not done",
    ]

    if re.fullmatch(r"(да|yes|yep|yup)[\s!\.?]*", low):
        return "true"

    if re.fullmatch(r"(нет|no|nope)[\s!\.?]*", low):
        return "false"

    done = any(w in low for w in done_words)
    missed = any(w in low for w in miss_words)

    if done and not missed:
        return "true"
    if missed and not done:
        return "false"
    return None


async def _handle_evening_reply(
    chat_id: int,
    user_text: str,
    profile: dict,
    model_names: list[str],
    *,
    reply_context: str | None = None,
) -> str:
    state = pending_evening.setdefault(chat_id, {})

    if state.get("awaiting_tomorrow_task"):
        task = (user_text or "").strip()
        if len(task) >= 5:
            pending_evening.pop(chat_id, None)
            _save_tomorrows_task(chat_id, profile, task)
            return ui_text("tomorrow_saved", profile=profile, task=task[:200])
        return ui_text("tomorrow_ask", profile=profile)

    if _wants_evening_task_planning(user_text):
        state["awaiting_tomorrow_task"] = True
        return ui_text("tomorrow_ask", profile=profile)

    outcome = _detect_evening_task_completed(user_text)

    future_task = _extract_future_task(user_text)
    if future_task:
        _save_tomorrows_task(chat_id, profile, future_task)
        log.info(
            "future task extracted and saved cid=%s task=%s",
            chat_id,
            future_task[:50],
        )

    if outcome:
        _apply_task_outcome_to_profile(
            chat_id, profile, outcome, telegram_id=str(chat_id)
        )
        log.info("evening task_completed saved cid=%s outcome=%s", chat_id, outcome)

    pending_evening.pop(chat_id, None)
    reply = await _coach_reply(
        chat_id,
        user_text,
        model_names,
        append_history=False,
        reply_context=reply_context,
    )

    if not outcome:
        reply_lower = reply.lower()
        if any(
            w in reply_lower
            for w in (
                "частич",
                "наполовину",
                "не всё",
                "не все",
                "немного сделала",
            )
        ):
            outcome = "partial"
        elif any(
            w in reply_lower
            for w in (
                "сделала",
                "выполнила",
                "молодец",
                "отлично",
                "закрыла",
                "получилось",
            )
        ):
            outcome = "true"
        elif any(
            w in reply_lower
            for w in ("не получилось", "не вышло", "не сделала", "жаль")
        ):
            outcome = "false"

        if outcome:
            _apply_task_outcome_to_profile(
                chat_id, profile, outcome, telegram_id=str(chat_id)
            )
            log.info(
                "evening task_completed detected from reply cid=%s outcome=%s",
                chat_id,
                outcome,
            )

    return reply


async def handle_task_completion_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    if not query.message:
        return
    cid = query.message.chat_id

    outcome_map = {
        "task_done": "true",
        "task_partial": "partial",
        "task_missed": "false",
    }
    outcome = outcome_map.get(query.data)
    if not outcome:
        return

    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        return

    today = _profile_local_date(prof)
    if not _profile_has_daily_access(prof, today) and not onboarding.get(cid):
        lang = ui_lang(prof)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=cid,
            text=_subscription_paywall_text(prof, lang),
            reply_markup=_subscription_offer_keyboard(cid, lang),
        )
        return

    _apply_task_outcome_to_profile(cid, prof, outcome, telegram_id=str(cid))
    pending_evening.pop(cid, None)

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("task completion edit_markup failed cid=%s: %s", cid, e)

    model_names: list[str] = context.bot_data.get("claude_model_names") or []
    label = _task_completion_callback_label(query.data, prof)
    summ_today = db_store.get_daily_summary(cid, today) or {}
    task_title = str((summ_today or {}).get("task") or "").strip()
    try:
        async with typing_while(context.bot, cid):
            reply = await _coach_reply(
                cid,
                label,
                model_names,
                extra_rule=_task_outcome_reply_rule(prof, outcome, task_title),
            )
    except anthropic.RateLimitError:
        log.exception("Claude quota exhausted on task completion callback")
        await context.bot.send_message(
            chat_id=cid,
            text=ui_text("claude_quota_short", profile=prof),
        )
        return
    except Exception as e:
        log.exception("task completion callback coach error: %s", e)
        await context.bot.send_message(
            chat_id=cid,
            text=ui_text("claude_error", profile=prof),
        )
        return

    await _save_conversation_turn(cid, prof, label, reply)
    await context.bot.send_message(
        chat_id=cid,
        text=sanitize_bot_reply(reply),
        reply_markup=_webapp_keyboard(cid, _user_lang(prof)),
    )


def _week_date_range_for_recap(
    profile: dict, days_since_start: int
) -> tuple[date, date] | None:
    raw = str(profile.get("cycle_start_date") or "").strip()[:10]
    if not raw:
        return None
    try:
        cycle_start = date.fromisoformat(raw)
    except ValueError:
        return None
    week_index = max(0, int(days_since_start) // 7)
    week_start = cycle_start + timedelta(days=week_index * 7)
    week_end = week_start + timedelta(days=6)
    return week_start, week_end


def _collect_week_recap_facts(
    cid: int, profile: dict, days_since_start: int
) -> tuple[str, int, int]:
    """Build week context from daily summaries; return (text, completed_days, days_with_notes)."""
    span = _week_date_range_for_recap(profile, days_since_start)
    if not span:
        return "", 0, 0
    week_start, week_end = span
    if is_ru(profile.get("language_code") or "ru"):
        task_l, detail_l, mood_l, done_l, not_done_l = (
            "задача дня", "деталь", "настроение", "выполнена", "не выполнена",
        )
    else:
        task_l, detail_l, mood_l, done_l, not_done_l = (
            "task of the day", "detail", "mood", "done", "not done",
        )
    lines: list[str] = []
    completed = 0
    with_notes = 0
    d = week_start
    while d <= week_end:
        summ = db_store.get_daily_summary(cid, d)
        if isinstance(summ, dict):
            parts: list[str] = []
            if summ.get("summary"):
                parts.append(str(summ["summary"])[:280])
            if summ.get("task"):
                parts.append(f"{task_l}: {str(summ['task'])[:120]}")
            if summ.get("key_detail"):
                parts.append(f"{detail_l}: {str(summ['key_detail'])[:100]}")
            if summ.get("mood"):
                parts.append(f"{mood_l}: {str(summ['mood'])[:60]}")
            tc = summ.get("task_completed")
            if tc == "true":
                completed += 1
                parts.append(f"{task_l}: {done_l}")
            elif tc == "false":
                parts.append(f"{task_l}: {not_done_l}")
            if parts:
                with_notes += 1
                lines.append(f"{d.isoformat()}: " + " | ".join(parts))
        d += timedelta(days=1)
    return "\n".join(lines), completed, with_notes


async def _generate_weekly_recap_message(
    cid: int,
    profile: dict,
    model_chain: list[str],
    week_number: int,
    *,
    days_since_start: int = 0,
) -> str:
    """One-way week recap letter from Space (no questions to the user)."""
    name = names.real_name(profile.get("name"))
    who_ru = f"Обращайся по имени {name}" if name else "Имени нет: обращайся без имени, не называй её подругой"
    who_en = f"Address by name {name}" if name else "No name given: use no name, do not call her friend"
    main_goal = str(profile.get("main_goal") or "").strip()
    weekly_goal = str(profile.get("weekly_goal") or "").strip()
    vision = str(profile.get("vision") or "").strip()
    lang = str(profile.get("language_code") or "ru")
    week_number = max(1, int(week_number or 1))

    week_context, completed_days, days_with_notes = _collect_week_recap_facts(
        cid, profile, days_since_start
    )
    # With no notes a "0 of 1" count only makes the letter reproachful.
    done_line_ru = (
        f"Дней с выполненной задачей: {completed_days} из {days_with_notes}\n"
        if days_with_notes
        else ""
    )
    done_line_en = (
        f"Days with completed daily task: {completed_days} of {days_with_notes}\n"
        if days_with_notes
        else ""
    )

    if lang.startswith("ru"):
        prompt = f"""Напиши итог личной недели для {name or "человека"}. Это готовое сообщение в Telegram — пользователь только читает.

Цель на 12 недель: {main_goal or "не указана"}
Цель этой недели: {weekly_goal or "не указана"}
Мечта: {vision or "не указана"}
{done_line_ru}Что было за неделю (ЕДИНСТВЕННЫЙ источник фактов):
{week_context or "подробностей нет — опирайся на цели, события не выдумывай, об отсутствии подробностей не пиши"}

Правила:
- Ты САМА подводишь итог. ЗАПРЕЩЕНО задавать вопросы и просить ответить
- ЗАПРЕЩЕНО спрашивать то, что уже есть в записях (например «удалось ли…» если в записях уже есть ответ)
- ЗАПРЕЩЕНО писать «первая/вторая/N-я неделя» — только «неделя позади» или «эта неделя»
- Честно и тепло: где молодец — скажи прямо; где не дотянула — мягко, без стыда
- Обязательно напомни цель на 12 недель одной фразой
- Дай 2–3 конкретных шага на следующую неделю (формулируй как предложения, не вопросы)
- ЗАПРЕЩЕНО писать «завтра утром поставим цель» / «сама поставь цель» — цель на неделю вы сразу после этого сообщения обсудите в чате
- 5–7 предложений, без markdown, без списков и буллетов
- Не упоминай воскресенье/понедельник как дни недели
- Если неделя была тяжёлой (нет сил, плохое самочувствие, тяжёлые разговоры): не перечисляй её жалобы и симптомы, не считай провалы («ни один день не выполнен»), не давай указаний про еду, сон и здоровье. Скажи тепло, что неделя была непростой, отметь то, что всё-таки получилось, и предложи шаги полегче
- Если подробностей мало — не говори об этом («в боте нет записей», «записей немного»), не пиши «давай честно», не упрекай; просто опирайся на цели
- Без слов «невозможно», «нереально», «провал»
- {who_ru}"""
        system = (
            "Ты Спейс. Пишешь готовый итог недели. Только текст сообщения, без вопросов.\n"
            + address_rule(profile)
        )
    else:
        prompt = f"""Write the closing recap for {name or 'the user'}'s week. Ready Telegram message — user only reads.

12-week goal: {main_goal or "not set"}
This week's goal: {weekly_goal or "not set"}
Dream: {vision or "not set"}
{done_line_en}What happened this week (ONLY fact source):
{week_context or "no details — rely on the goals, do not invent events, do not mention the lack of details"}

Rules:
- YOU summarize. FORBIDDEN to ask questions or request a reply
- FORBIDDEN to ask what is already in the notes
- Be honest and warm: praise where earned; name gaps gently
- Remind the 12-week goal in one phrase
- 2–3 concrete steps for next week (statements, not questions)
- FORBIDDEN to say "tomorrow morning we'll set a goal" — the weekly goal talk starts in the chat right after this message
- 5–7 sentences, no markdown, no bullet lists
- Do not mention Sunday/Monday
- If the week was hard (no energy, feeling unwell, heavy talks): do not list her complaints or symptoms, do not count failures ("not a single day done"), give no instructions about food, sleep or health. Say warmly that the week was not easy, note what did work, suggest lighter steps
- If there are few notes, do not mention it ("there are no notes", "let's be honest") and do not reproach; just rely on the goals
- No "impossible", "unrealistic", "failure"
- {who_en}"""
        system = "You are Space. Week recap text only. No questions."
    system += "\n\n" + safety.medical_rule(lang)

    def gen() -> str:
        for mid in model_chain:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": prompt}],
                    system=system,
                    max_tokens=450,
                    lang=lang,
                    feature="weekly_recap",
                ).strip()
                if text:
                    return sanitize_bot_reply(text)
            except Exception as e:
                log.warning("weekly recap generate %s: %s", mid, e)
        if lang.startswith("ru"):
            return names.lead(
                name, "неделя позади 💙 "
                f"Ты держала фокус на «{weekly_goal or main_goal}»."
            )
        return names.lead(
            name, f"week {week_number} is behind you 💙 "
            f"You stayed focused on «{weekly_goal or main_goal}»."
        )

    return await asyncio.to_thread(gen)


async def _deliver_weekly_recap_evening(
    bot,
    cid: int,
    profile: dict,
    model_chain: list[str],
    *,
    days_since_start: int,
    today: str,
    user_profiles: dict[str, dict],
    claim_evening_slot: bool = True,
    kickoff_new_week_goal: bool = True,
) -> bool:
    """Send one-way week recap letter (no Q&A). Returns True if sent."""
    weekly_sent_key = f"weekly_sent_day_{days_since_start}"
    if db_store.cycle_flag_sent(profile, weekly_sent_key):
        return False
    week_number = max(1, days_since_start // 7 + 1)
    with suppress(Exception):
        # «Мой планер»: what this week was about stays on its page after the goal changes
        snap = db_store.mark_cycle_flag(cid, planner.snapshot_key(week_number), planner.snapshot(profile))
        if isinstance(snap, dict):
            profile = snap
    try:
        await _generate_weekly_summary_async(cid, profile, model_chain)
        recap = await _generate_weekly_recap_message(
            cid,
            profile,
            model_chain,
            week_number,
            days_since_start=days_since_start,
        )
        await bot.send_message(chat_id=cid, text=sanitize_bot_reply(recap))
        updated_profile = db_store.mark_cycle_flag(cid, weekly_sent_key)
        if isinstance(updated_profile, dict):
            profile = updated_profile
        updated_profile = db_store.mark_weekly_recap_sent(cid, today)
        if isinstance(updated_profile, dict):
            profile = updated_profile
        patch: dict = {"last_weekly_recap_date": today}
        if claim_evening_slot:
            if db_store.claim_send_slot(cid, "last_evening_sent_date", today):
                patch["last_evening_sent_date"] = today
        updated_profile = db_store.update_profile(cid, patch)
        if isinstance(updated_profile, dict):
            profile = updated_profile
            user_profiles[str(cid)] = profile
        log.info(
            "weekly recap letter sent cid=%s day=%s",
            cid,
            days_since_start,
        )
        if kickoff_new_week_goal and _is_program_week_end(days_since_start):
            dialog_key = f"new_week_dialog_day_{days_since_start}"
            if not db_store.cycle_flag_sent(profile, dialog_key):
                kicked = await ob.kickoff_new_week_goal_after_recap(
                    bot,
                    cid,
                    profile,
                    onboarding,
                    model_chain,
                )
                if kicked:
                    updated_profile = db_store.mark_cycle_flag(cid, dialog_key)
                    if isinstance(updated_profile, dict):
                        profile = updated_profile
                        user_profiles[str(cid)] = profile
        return True
    except Exception as e:
        log.warning("weekly recap deliver failed cid=%s: %s", cid, e)
        return False


async def _generate_weekly_summary_async(
    cid: int, profile: dict, model_names: list[str]
) -> None:
    try:
        from summaries import generate_weekly_summary

        await asyncio.to_thread(generate_weekly_summary, cid, profile, model_names)
    except Exception as e:
        log.warning("weekly_summary_async failed cid=%s: %s", cid, e)


async def _refresh_profile_timezone(chat_id: int, prof: dict) -> dict:
    if not isinstance(prof, dict):
        return prof
    if str(prof.get("timezone") or "").strip().lower() == "pending":
        prof["timezone"] = resolve_user_timezone(prof)
        await asyncio.to_thread(
            db_store.update_profile,
            chat_id,
            {"timezone": prof["timezone"]},
        )
    return prof


def _goal_card(profile: dict, *, main_goal: str = "", weekly_goal: str = "") -> str:
    """Explicit confirmation appended to the reply, so she sees what was saved."""
    en = str(profile.get("language_code") or "").lower().startswith("en")
    parts: list[str] = []
    if main_goal:
        parts.append(
            f"✅ Your 12-week goal is set:\n{main_goal}\n\nWe start today — week 1 of 12."
            if en
            else f"✅ Цель на 12 недель зафиксирована:\n{main_goal}\n\nСтартуем сегодня — неделя 1 из 12."
        )
    if weekly_goal:
        parts.append(
            f"📌 Goal for this week:\n{weekly_goal}" if en else f"📌 Цель на эту неделю:\n{weekly_goal}"
        )
    return "\n\n".join(parts)


def _new_goal_cycle_fields(profile: dict) -> dict:
    """A new 12-week goal starts a new cycle: week 1 from today (her local date)."""
    return new_cycle_fields(profile, db_store._profile_local_today(profile))


def _apply_chat_state_updates(
    chat_id: int,
    profile: dict,
    user_text: str,
    updates: dict,
) -> str:
    """Persist fields the main Claude reply already decided. No extra API call.

    Returns a confirmation card for a newly saved goal ("" when nothing new was saved).
    """
    if not isinstance(profile, dict) or not isinstance(updates, dict):
        return ""
    card_goal = ""
    card_weekly = ""
    completed = updates.get("task_completed")
    if completed is True:
        _apply_task_outcome_to_profile(
            chat_id, profile, "true", telegram_id=str(chat_id)
        )
    elif completed is False:
        _apply_task_outcome_to_profile(
            chat_id, profile, "false", telegram_id=str(chat_id)
        )
    new_task = str(updates.get("new_task") or "").strip()
    if new_task:
        if _is_future_task(user_text) or _is_future_task(new_task):
            _save_tomorrows_task(chat_id, profile, new_task)
        else:
            save_daily_task(chat_id, profile, new_task, source="conversation")
    new_goal = str(updates.get("new_goal") or "").strip()
    current = str(profile.get("main_goal") or "").strip()
    if new_goal and can_lock_as_goal(new_goal) and not _same_saved_goal(new_goal, current):
        fields = {"main_goal": new_goal, **_new_goal_cycle_fields(profile)}
        saved = db_store.update_profile(chat_id, fields)
        fresh = saved if isinstance(saved, dict) else None
        if isinstance(fresh, dict):
            profile.clear()
            profile.update(fresh)
            user_profiles[str(chat_id)] = fresh
        else:
            profile.update(fields)
            user_profiles[str(chat_id)] = profile
        card_goal = new_goal
        log.info("chat goal saved, new 12-week cycle cid=%s start=%s", chat_id, fields["cycle_start_date"])
    weekly = str(updates.get("weekly_goal_update") or "").strip()
    if weekly:
        if not _same_saved_goal(weekly, str(profile.get("weekly_goal") or "")):
            card_weekly = weekly
        db_store.update_profile_field(chat_id, "weekly_goal", weekly)
        profile["weekly_goal"] = weekly
    fact = str(updates.get("important_fact") or "").strip()
    if not should_store_fact(fact):
        fact = constraint_from_message(user_text) or ""
    if fact and should_store_fact(fact):
        category = str(updates.get("important_fact_category") or "").strip()
        if not category:
            category = "constraint" if is_refusal_constraint(fact) else "personal"
        db_store.save_user_fact(chat_id, fact, category)
    person = updates.get("person")
    if isinstance(person, dict):
        line = memory_context.person_line(person)
        if line:
            existing = db_store.load_people(chat_id)
            same = memory_context.same_person_lines(existing, person)
            if line not in same or len(same) > 1:
                db_store.save_person(chat_id, line, same)
    return _goal_card(profile, main_goal=card_goal, weekly_goal=card_weekly)


def _mark_telegram_blocked(cid: int, profile: dict | None) -> None:
    if not isinstance(profile, dict):
        profile = {}
    profile["telegram_blocked"] = True
    profile["daily_enabled"] = False
    flags = profile.get("cycle_flags")
    if not isinstance(flags, dict):
        flags = {}
    flags = dict(flags)
    flags["telegram_blocked"] = True
    profile["cycle_flags"] = flags
    user_profiles[str(cid)] = profile
    db_store.update_profile(cid, {"daily_enabled": False, "telegram_blocked": True})
    db_store.mark_cycle_flag(cid, "telegram_blocked")
    subscribers.discard(cid)


def stable_time_in_system(profile: dict, system: str) -> str:
    """The clock lives in her message ([time] prefix); the system line points there,
    so the system prompt does not change every minute and stays cached."""
    ru = str(profile.get("language_code") or "en").lower().startswith("ru")
    pointer = (
        f"{time_label('ru')}: в квадратных скобках в начале её последнего сообщения"
        if ru
        else f"{time_label('en')}: in square brackets at the start of her last message"
    )
    return TIME_LINE_RE.sub(lambda _m: pointer, system or "", count=1)


def _with_turn_rules(user_content: str, rules: str, lang: str) -> str:
    if not rules.strip():
        return user_content
    head = (
        "[Указания для этого ответа — от системы, не от неё; не пересказывай их]"
        if str(lang).lower().startswith("ru")
        else "[Instructions for this reply — from the system, not from her; do not repeat them]"
    )
    return f"{user_content}\n\n{head}\n{rules}"


def _budget_models(chat_id: int, model_names: list[str]) -> list[str]:
    """Past the hidden daily budget the chat answers with the cheaper model."""
    try:
        over = spend_budget.over_budget(chat_id)
    except Exception as e:
        log.warning("spend budget check failed cid=%s: %s", chat_id, e)
        return model_names
    if not over:
        return model_names
    cheap = SCHEDULE_MODEL
    log.info(
        "chat over daily budget cid=%s spent=%.4f budget=%.2f -> %s",
        chat_id, spend_budget.spent_today(chat_id), spend_budget.daily_budget_usd(), cheap,
    )
    return [cheap] + [m for m in model_names if m != cheap]


async def _coach_reply(
    chat_id: int,
    user_text: str,
    model_names: list[str],
    *,
    append_history: bool = True,
    reply_context: str | None = None,
    extra_rule: str | None = None,
) -> str:
    tid = str(chat_id)
    requested_models = list(model_names)
    model_names = await asyncio.to_thread(_budget_models, chat_id, model_names)
    prof = db_store.get_profile(chat_id) or user_profiles.get(tid) or {}
    if isinstance(prof, dict):
        prof = await _refresh_profile_timezone(chat_id, prof)
        user_profiles[tid] = prof
    lang = str(prof.get("language_code") or "en")
    is_russian = lang.lower().startswith("ru")
    tz_name = _profile_timezone_name(prof)
    yesterday = db_store.get_yesterday_summary(chat_id, tz_name)
    today_summary = db_store.get_daily_summary(chat_id, _profile_local_date(prof))
    facts = await asyncio.to_thread(
        db_store.load_user_facts, chat_id, memory_context.CHAT_FACTS_LIMIT
    )
    facts_text = "\n".join(f"— {f}" for f in facts) if facts else ""
    personality = await asyncio.to_thread(db_store.load_personality, chat_id)
    personality_text = personality_text_lang(personality, lang)
    weeks = await asyncio.to_thread(
        db_store.load_cycle_weekly_summaries, chat_id, str(prof.get("cycle_start_date") or "")
    )
    weekly_context = memory_context.weeks_block(weeks, lang)
    extra_parts: list[str] = [
        _current_goal_only_rule(prof),
        _chat_one_question_rule(prof),
    ]
    # Rules that depend on this very message go into the message itself, not the
    # system prompt: the system prompt and the history before it stay the same
    # from message to message and are read from cache.
    turn_parts: list[str] = []
    support_mode = _in_support_mode(histories.get(chat_id) or [], user_text)
    if support_mode:
        turn_parts.append(_support_mode_rule(prof))
        log.info("coach_reply support mode cid=%s", chat_id)
        model_names = requested_models  # a hard moment always gets the full model
    if extra_rule:
        turn_parts.append(extra_rule)
    if not (support_mode or safety.in_crisis_window(chat_id) or safety.detect_distress(user_text or "")):
        night = _night_talk_rule(prof, user_text)
        if night:
            turn_parts.append(night)
    goal_text = f"{prof.get('main_goal') or ''} {prof.get('weekly_goal') or ''}"
    # A block that comes from her goal is the same in every message: it goes into the
    # system prompt, read from cache. One that only this message asked for stays in the
    # message (22.11.2026).
    goal_topic = specialty_instructions("", lang=lang, goal_text=goal_text)
    topic = specialty_instructions(user_text, lang=lang)
    if goal_topic and topic:
        topic = topic.replace(goal_topic, "").strip()
    if topic:
        turn_parts.append(topic)
    if facts_text:
        extra_parts.append(f"{facts_header(lang)}\n{facts_text}")
    people = await asyncio.to_thread(db_store.load_people, chat_id)
    people_block = memory_context.people_block(people, lang)
    if people_block:
        extra_parts.append(people_block)
    if personality_text:
        extra_parts.append(f"{personality_intro(lang)}\n{personality_text}")
    if weekly_context:
        extra_parts.append(weekly_context)

    summaries = await asyncio.to_thread(db_store.list_daily_summaries, chat_id)
    completed_count = sum(
        1 for s in summaries if s.get("task_completed") == "true"
    )
    level = _calculate_user_level(completed_count)
    extra_parts.append(
        level_context_text(level["key"], level["name"], completed_count, lang)
    )
    local_today = _profile_local_date(prof)
    tz_local = resolve_user_timezone(prof)
    recent_days = memory_context.recent_days_block(summaries, local_today, lang)
    if recent_days:
        extra_parts.append(recent_days)
    gap = memory_context.gap_note(
        histories.get(chat_id) or [], local_today, tz_local, lang
    )
    if gap:
        extra_parts.append(gap)

    extra = "\n\n".join(extra_parts)

    if not is_russian:
        extra = (
            "CRITICAL: This user speaks ONLY English. "
            "NEVER write in Russian. NEVER mix languages. "
            "If you accidentally wrote Russian — that is a bug. "
            "Every single word must be in English.\n\n"
        ) + extra

    # Today's running log changes after every message and repeats the history
    # anyway; leave it out so the system prompt stays cacheable.
    stable_today = (
        {k: v for k, v in today_summary.items() if k != "summary"}
        if isinstance(today_summary, dict)
        else today_summary
    )
    system = stable_time_in_system(
        prof,
        build_chat_system(
            prof,
            yesterday,
            stable_today,
            extra=extra,
            coach_style=coach_style_for(lang, COACH_STYLE_INSTRUCTION),
            shared=goal_topic,
        ),
    )
    log.info(
        "coach_reply time cid=%s tz=%s now=%s",
        chat_id,
        resolve_user_timezone(prof),
        get_current_time_for_user(prof),
    )

    effective_text = _user_text_with_reply_context(user_text, reply_context)
    turn_rules = "\n\n".join(p for p in turn_parts if p)

    hist = histories.setdefault(chat_id, [])
    hist_recent = memory_context.history_with_dates(
        recent_history_stable(hist), _profile_local_date(prof), resolve_user_timezone(prof), lang
    )
    if reply_context:
        history_prefixes: list[list[dict]] = [[]]
    else:
        history_prefixes = [hist_recent]

    last_err: BaseException | None = None

    def try_models(hist_prefix: list[dict]) -> str | None:
        nonlocal last_err
        messages = _hist_to_claude_messages(
            hist_prefix,
            _with_turn_rules(
                user_message_with_fresh_time(prof, effective_text or ""), turn_rules, lang
            ),
        )
        for mid in model_names:
            try:
                reply_text = claude_generate(
                    mid,
                    messages,
                    system=system,
                    feature="chat",
                    user_id=chat_id,
                    lang=lang,
                    cache_history=True,
                )
                log.info("Claude ответ через модель %s", mid)
                return reply_text
            except anthropic.RateLimitError as e:
                last_err = e
                log.warning("Claude 429 (квота) на модели %s", mid)
                continue
            except anthropic.NotFoundError:
                log.warning("Claude 404 для модели %s", mid)
                continue
        return None

    reply: str | None = None
    for prefix in history_prefixes:
        reply = await asyncio.to_thread(try_models, prefix)
        if reply is not None:
            break

    if reply is None:
        if isinstance(last_err, anthropic.RateLimitError):
            raise last_err
        raise RuntimeError("Ни одна модель Claude не ответила")

    parsed = parse_structured_reply(reply)
    reply = sanitize_bot_reply(parsed["reply"] or reply)
    if support_mode:
        reply = _keep_one_question(_strip_leading_name(reply, str(prof.get("name") or "")))
    card = _apply_chat_state_updates(chat_id, prof, effective_text, parsed["state_updates"])
    if card:
        reply = f"{reply}\n\n{card}"

    if append_history:
        _append_history_turn(chat_id, effective_text, reply)

    return reply


_VISION_MODEL = "claude-sonnet-5-5"


_GOING_TO_BED_RE = re.compile(
    r"(?<!\w)(?:спокойной ночи|доброй ночи|сладких снов|я спать|иду спать|пошла спать|пош[её]л спать|"
    r"ложусь|ложимся|буду спать|спать хочу|хочу спать|до завтра|пока-пока|"
    r"good ?night|going to (?:bed|sleep)|off to bed|see you tomorrow)(?!\w)",
    re.I,
)


def _night_talk_rule(profile: dict, user_text: str, now_local: datetime | None = None) -> str:
    """21:00-06:00: she is still talking, so talk (Anya, 24.11.2026: «постоянно меня
    отправляет куда-то»). The rule sits in the message: the one in the system prompt was
    outweighed by the clock. Nothing is added when she herself is going to bed."""
    now_local = now_local or datetime.now(_zone_or_default(_profile_timezone_name(profile)))
    if 6 <= now_local.hour < 21:
        return ""
    if _GOING_TO_BED_RE.search((user_text or "").replace("ё", "е")):
        return ""
    if str(profile.get("language_code") or "en").lower().startswith("ru"):
        return (
            "Сейчас поздно, но человек не прощается. Ответь на его слова полностью, как днём. "
            "Не пиши про поздний час («поздно», «за полночь», «ночь»), не отправляй спать или отдыхать, "
            "не откладывай ответ на завтра («подумаем завтра», «всё это на завтра») и не подводи итог "
            "разговора. Дела на сейчас не предлагай; план на завтра составляй, если о нём просят."
        )
    return (
        "It is late, but the person is not saying goodbye. Answer in full, as in the daytime. "
        "Do not mention the late hour, do not send them to bed or to rest, do not put the answer off "
        "until tomorrow and do not wrap the conversation up. Suggest no chores for right now; "
        "plan tomorrow only if they ask."
    )


async def _coach_reply_photo(
    chat_id: int,
    photo_b64: str,
    caption: str,
    model_names: list[str],
    *,
    reply_context: str | None = None,
) -> str:
    tid = str(chat_id)
    model_names = await asyncio.to_thread(_budget_models, chat_id, model_names)
    prof = db_store.get_profile(chat_id) or user_profiles.get(tid) or {}
    if isinstance(prof, dict):
        prof = await _refresh_profile_timezone(chat_id, prof)
        user_profiles[tid] = prof
    tz_name = _profile_timezone_name(prof)
    yesterday = db_store.get_yesterday_summary(chat_id, tz_name)
    today_summary = db_store.get_daily_summary(chat_id, _profile_local_date(prof))
    lang = str(prof.get("language_code") or "en")
    is_russian = lang.lower().startswith("ru")
    photo_parts = [
        _current_goal_only_rule(prof),
        _chat_one_question_rule(prof),
    ]
    photo_topic = specialty_instructions(caption or "", lang=lang)
    if photo_topic:
        photo_parts.append(photo_topic)
    photo_extra = "\n\n".join(photo_parts)
    if not is_russian:
        photo_extra = (
            "CRITICAL: This user speaks ONLY English. "
            "NEVER write in Russian. NEVER mix languages. "
            "Every single word must be in English.\n\n"
        ) + photo_extra
    system = build_chat_system(
        prof,
        yesterday,
        today_summary,
        extra=photo_extra,
        coach_style=coach_style_for(lang, COACH_STYLE_INSTRUCTION),
    )

    caption_body = _user_text_with_reply_context(
        (
            (caption or "What's in the photo?").strip()
            if not is_russian
            else (caption or "Что на фото?").strip()
        ),
        reply_context,
    )
    user_label = user_message_with_fresh_time(prof, caption_body)
    user_content = [
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": photo_b64,
            },
        },
        {"type": "text", "text": user_label},
    ]

    hist = histories.setdefault(chat_id, [])
    hist_recent = memory_context.history_with_dates(
        recent_history(hist), _profile_local_date(prof), resolve_user_timezone(prof), lang
    )
    if reply_context:
        history_prefixes: list[list[dict]] = [[]]
    else:
        history_prefixes = [hist_recent]

    last_err: BaseException | None = None

    def try_models(hist_prefix: list[dict]) -> str | None:
        nonlocal last_err
        messages = _hist_to_claude_messages(hist_prefix, None)
        messages.append({"role": "user", "content": user_content})
        try:
            reply_text = claude_generate(
                _VISION_MODEL,
                messages,
                system=refresh_user_time_in_system(prof, system),
                feature="photo",
                user_id=chat_id,
                lang=lang,
            )
            log.info("Claude vision ответ через модель %s", _VISION_MODEL)
            return reply_text
        except anthropic.RateLimitError as e:
            last_err = e
            log.warning("Claude 429 (квота) на модели %s", _VISION_MODEL)
            return None
        except anthropic.NotFoundError:
            log.warning("Claude 404 для модели %s", _VISION_MODEL)
            return None
        except Exception as e:
            log.warning("Claude vision %s: %s", _VISION_MODEL, e)
            return None

    reply: str | None = None
    for prefix in history_prefixes:
        reply = await asyncio.to_thread(try_models, prefix)
        if reply is not None:
            break

    if reply is None:
        if isinstance(last_err, anthropic.RateLimitError):
            raise last_err
        raise RuntimeError("Claude vision не ответила")

    parsed_photo = parse_structured_reply(reply)
    reply = sanitize_bot_reply(parsed_photo["reply"] or reply)
    card = _apply_chat_state_updates(
        chat_id, prof, caption_body, parsed_photo["state_updates"]
    )
    if card:
        reply = f"{reply}\n\n{card}"
    _append_history_turn(chat_id, user_label, reply)
    return reply


def _parse_daily_time(raw: str) -> str | None:
    parsed = _extract_hhmm_from_text(raw)
    if parsed:
        return parsed
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw.strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


def _reminder_created_message(task: dict, profile: dict | None = None) -> str:
    lang = ui_lang(profile)
    tail = ui_text("reminder_tail_at", lang, time=task["time"])
    if str(task.get("repeat") or "none") == "none":
        try:
            day = date.fromisoformat(str(task.get("date") or ""))
        except ValueError:
            day = None
        if day is not None:
            tz_name = str(task.get("timezone") or _profile_timezone_name(profile))
            today = datetime.now(tz=_zone_or_default(tz_name)).date()
            if day == today + timedelta(days=1):
                tail = ui_text("reminder_tail_tomorrow", lang, time=task["time"])
            elif day != today:
                tail = ui_text(
                    "reminder_tail_on_date",
                    lang,
                    date=format_day_month(day, lang),
                    time=task["time"],
                )
    if task.get("repeat") == "daily":
        tail += ui_text("reminder_tail_daily", lang)
    elif task.get("repeat") == "weekly" and task.get("days_of_week"):
        days_str = ", ".join(str(d) for d in task["days_of_week"])
        tail += ui_text("reminder_tail_weekly", lang, days=days_str)
    return ui_text("reminder_created", lang, title=task["title"], tail=tail)


async def _try_handle_natural_reminder(
    cid: int,
    prof_d: dict,
    raw: str,
    message: Message,
) -> bool:
    """Создать напоминание по запросу. False — не обработано, дальше идёт обычный разбор."""
    if not _looks_like_reminder_command(raw):
        return False
    try:
        parsed = _parse_natural_reminder(raw, prof_d)
    except Exception as e:
        log.exception("natural_reminder parse failed cid=%s: %s", cid, e)
        parsed = None
    if not parsed:
        if _looks_like_reminder_capability_question(raw):
            return False
        msg = ui_text("reminder_how", profile=prof_d)
        await _bot_reply(message, msg)
        _append_history_turn(cid, raw, msg)
        return True
    if parsed.get("_day_problem"):
        msg = ui_text(f"reminder_day_{parsed['_day_problem']}", profile=prof_d)
        await _bot_reply(message, msg)
        _append_history_turn(cid, raw, msg)
        return True
    need_title = bool(parsed.pop("_need_title", False)) or not (
        parsed.get("title") or ""
    ).strip()
    if need_title:
        pending_natural_reminder[cid] = dict(parsed)
        msg = ui_text("reminder_what", profile=prof_d)
        await _bot_reply(message, msg)
        _append_history_turn(cid, raw, msg)
        return True
    try:
        task = _create_task_from_payload(cid, prof_d, parsed)
    except ValueError:
        return False
    msg = _reminder_created_message(task, prof_d)
    await _bot_reply(message, msg)
    _append_history_turn(cid, raw, msg)
    return True


def _normalize_profile_hm(raw: object, default: str) -> str:
    parsed = _parse_daily_time(str(raw or "").strip())
    return parsed or default


def _time_in_window(target_hm: str, now_hm: str, window_minutes: int = 30) -> bool:
    """Returns True if now_hm is within window_minutes after target_hm."""
    try:
        target = _normalize_profile_hm(target_hm, "00:00")
        th, tm = map(int, target.split(":"))
        nh, nm = map(int, now_hm.split(":"))
        target_total = th * 60 + tm
        now_total = nh * 60 + nm
        return 0 <= (now_total - target_total) < window_minutes
    except Exception:
        return False


def _daily_slot_sent_today(profile: dict, field: str, today: str) -> bool:
    return str(profile.get(field) or "").strip() == today


MORNING_CATCHUP_MINUTES = 480


def _minutes_after_target(target_hm: str, now_hm: str) -> int | None:
    try:
        target = _normalize_profile_hm(target_hm, "00:00")
        th, tm = map(int, target.split(":"))
        nh, nm = map(int, now_hm.split(":"))
        return (nh * 60 + nm) - (th * 60 + tm)
    except Exception:
        return None


def _time_ready_for_daily_send(
    target_hm: str,
    now_hm: str,
    *,
    already_sent_today: bool,
    window_minutes: int = 30,
    catchup_minutes: int = 180,
) -> bool:
    """In the send window, or catch up within catchup_minutes if not sent today."""
    if already_sent_today:
        return False
    if _time_in_window(target_hm, now_hm, window_minutes=window_minutes):
        return True
    try:
        target = _normalize_profile_hm(target_hm, "00:00")
        th, tm = map(int, target.split(":"))
        nh, nm = map(int, now_hm.split(":"))
        delta = (nh * 60 + nm) - (th * 60 + tm)
        return 0 <= delta < catchup_minutes
    except Exception:
        return False


def _profile_daily_enabled(profile: dict) -> bool:
    v = profile.get("daily_enabled", True)
    if v is False or v == 0:
        return False
    if isinstance(v, str) and v.strip().lower() in ("false", "0", "no", "off"):
        return False
    return True


def _profile_has_daily_time(profile: dict | None) -> bool:
    if not profile:
        return False
    mt = profile.get("morning_time") or profile.get("daily_time")
    if mt is None:
        return False
    return _parse_daily_time(str(mt)) is not None


def _looks_like_reminder_capability_question(text: str) -> bool:
    """Вопрос о том, напомнишь ли ты — не просьба «напомни мне купить …»."""
    raw = (text or "").strip()
    if not raw or len(raw) > 200:
        return False
    low = re.sub(r"\s+", " ", raw.lower())
    if "напомни мне " in low and "напомнишь" not in low and "напомнить" not in low:
        return False
    phrases = (
        "ты мне напомнишь",
        "ты напомнишь мне",
        "напомнишь мне",
        "можешь напомнить",
        "сможешь напомнить",
        "можешь мне напомнить",
        "сможешь мне напомнить",
        "будешь напоминать",
        "будешь мне напоминать",
        "ты будешь напоминать",
        "remind me",
        "set a reminder",
        "set me a reminder",
        "can you remind",
        "could you remind",
    )
    if not any(p in low for p in phrases):
        return False
    if "?" not in raw:
        if "ты мне напомнишь" not in low and "ты напомнишь мне" not in low:
            return False
    return True


def _reminder_capability_reply(profile: dict | None) -> str:
    """Фиксированные ответы по правилам продукта — без вызова модели."""
    ru = ui_lang(profile) == "ru"
    if _profile_has_daily_time(profile):
        mt = str(profile.get("morning_time") or profile.get("daily_time", "")).strip()
        et = str(profile.get("evening_time") or "").strip()
        if et:
            if ru:
                return f"Да ✨ Утром в {mt}, вечером в {et}."
            return f"Yes ✨ In the morning at {mt}, in the evening at {et}."
        return f"Да ✨ Утром напишу в {mt}." if ru else f"Yes ✨ I'll write in the morning at {mt}."
    return "Могу ✨ Во сколько тебе писать утром?" if ru else "I can ✨ What time should I write in the morning?"


def _flow_escape_message(profile: dict | None) -> str:
    ru = ui_lang(profile).lower().startswith("ru") if profile else True
    if ru:
        return "Понятно, оставим это. О чём хочешь поговорить?"
    return "Got it, let's drop that. What's on your mind?"


async def _try_handle_change_12w_choice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw: str,
    st: dict,
    profile: dict | None,
) -> bool:
    if int(st.get("step") or -1) != ob.OB_CHANGE_12W:
        return False
    if str(st.get("change_12w_phase") or "") != "choice":
        return False

    cid = update.effective_chat.id
    prof = profile if isinstance(profile, dict) else {}

    if _user_wants_flow_escape(raw) or ob.user_wants_onboarding_pause(raw):
        await _exit_onboarding_pause(update, cid, raw, prof)
        return True

    flow_mismatch_streak.pop(cid, None)
    base = prof if prof else st
    opening = ob.start_change_12w(
        onboarding, cid, base, list(histories.get(cid) or [])
    )
    _append_history_turn(cid, raw, opening)
    await _bot_reply(update.message, opening)
    return True


def _normalize_bot_outgoing(text: str) -> str:
    return re.sub(r"\s+", " ", sanitize_bot_reply(text or "").strip().lower())


def _user_in_active_flow(cid: int) -> bool:
    return (
        cid in onboarding
        or cid in pending_morning
        or cid in pending_evening
        or cid in pending_natural_reminder
    )


def _clear_flow_state(cid: int) -> None:
    onboarding.pop(cid, None)
    pending_morning.pop(cid, None)
    pending_evening.pop(cid, None)
    pending_natural_reminder.pop(cid, None)
    flow_mismatch_streak.pop(cid, None)


def _prepare_bot_outgoing(
    cid: int, text: str, _profile: dict | None
) -> str:
    # Identical replies must not drop onboarding, morning, or evening state.
    norm = _normalize_bot_outgoing(text)
    if norm:
        last_bot_outgoing_text[cid] = norm
    return text


def _user_wants_flow_escape(raw: str) -> bool:
    low = re.sub(r"[^\w\s]", "", (raw or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return False
    if low in _FLOW_ESCAPE_EXACT:
        return True
    # Только короткая команда и целое слово: «вижу выход в вайбкодинге» — не выход.
    words = low.split()
    if len(words) > 4:
        return False
    return any(
        w in ("хватит", "отмена", "cancel", "стоп", "выход", "выйти", "stop", "exit")
        for w in words
    )


def _active_structured_flow(cid: int) -> str | None:
    st = onboarding.get(cid)
    if isinstance(st, dict):
        step = int(st.get("step") or -1)
        if step == OB_RETURNING:
            return "returning"
        if step == ob.OB_CHANGE_12W and str(st.get("change_12w_phase") or "") == "choice":
            return "change_12w_choice"
        if st.get("goal_confirm"):
            return "goal_confirm"
        if step in (OB_ASK_MORNING_TIME, OB_ASK_EVENING_TIME):
            return "time_setup"
    ms = pending_morning.get(cid)
    if isinstance(ms, dict) and ms.get("awaiting_reminder"):
        return "midday_reminder"
    if cid in pending_natural_reminder:
        return "natural_reminder"
    return None


def _structured_flow_reply_matches(
    kind: str,
    raw: str,
    cid: int,
    profile: dict,
) -> bool:
    if kind == "returning":
        return (
            ob.looks_like_time_update_request(raw)
            or ob.looks_like_restart_onboarding(raw)
            or (
                ob.looks_like_just_chat(raw)
                and ob.profile_onboarding_complete(profile)
            )
        )
    if kind == "change_12w_choice":
        return (
            ob._wants_new_cycle_reply(raw)
            or ob._wants_adjust_reply(raw)
            or len((raw or "").strip()) >= 12
        )
    if kind == "goal_confirm":
        return ob._is_goal_confirm_yes(raw) or ob._is_goal_confirm_no(raw)
    if kind == "time_setup":
        st = onboarding.get(cid) if isinstance(onboarding.get(cid), dict) else {}
        ctx = "evening" if int(st.get("step") or -1) == OB_ASK_EVENING_TIME else "morning"
        return bool(
            _extract_hhmm_from_text(raw)
            or _parse_daily_time(raw.strip())
            or ob.parse_time_nl(raw, ctx)
        )
    if kind == "midday_reminder":
        low = raw.strip().lower()
        return bool(
            (_user_declined(low) and len(low.split()) <= 4)
            or _midday_hhmm(raw)
            or _asks_current_time(raw)
        )
    if kind == "natural_reminder":
        return len(raw.strip()) >= 2 and raw.strip().lower().strip(" .!") not in ("нет", "no")
    return True


async def _exit_flow_and_reply(
    update: Update,
    cid: int,
    raw: str,
    profile: dict | None,
) -> None:
    _clear_flow_state(cid)
    msg = _flow_escape_message(profile)
    _append_history_turn(cid, raw, msg)
    await _bot_reply(update.message, msg)


async def _exit_onboarding_pause(
    update: Update,
    cid: int,
    raw: str,
    profile: dict | None,
) -> None:
    st = onboarding.get(cid) if isinstance(onboarding.get(cid), dict) else {}
    lang = ui_lang(profile) if isinstance(profile, dict) else str(
        (st or {}).get("lang") or (st or {}).get("language_code") or "en"
    )
    _clear_flow_state(cid)
    msg = ob.onboarding_pause_message(lang)
    _append_history_turn(cid, raw, msg)
    await _bot_reply(update.message, msg)


def _onboarding_pause_steps() -> frozenset[int]:
    return frozenset(
        {
            ob.OB_NAME,
            ob.OB_VISION_DIALOG,
            OB_GOAL_DIALOG,
            ob.OB_GOAL_12W,
            ob.OB_WEEKLY_TACTICS,
            ob.OB_MORNING_TIME,
            ob.OB_EVENING_TIME,
            ob.OB_TIMEZONE,
            ob.OB_CHANGE_12W,
            ob.OB_REENGAGE_GOAL,
        }
    )


def _in_onboarding_goal_flow(cid: int) -> bool:
    st = onboarding.get(cid)
    if not isinstance(st, dict):
        return False
    step = int(st.get("step") or -1)
    return step in _onboarding_pause_steps() or bool(st.get("goal_confirm"))


async def _try_flow_escape(
    update: Update,
    cid: int,
    raw: str,
    profile: dict | None,
) -> bool:
    if not _user_in_active_flow(cid):
        return False

    prof = profile if isinstance(profile, dict) else {}
    structured = _active_structured_flow(cid)
    if structured and _structured_flow_reply_matches(structured, raw, cid, prof):
        flow_mismatch_streak.pop(cid, None)
        return False

    low = re.sub(r"[^\w\s]", "", (raw or "").strip().lower()).strip()
    if low in ("нет", "no", "nope", "nothing") and structured != "natural_reminder":
        return False  # an ordinary answer, not «stop» (23.11.2026: «Нет» got «оставим это»)

    if _user_wants_flow_escape(raw):
        await _exit_flow_and_reply(update, cid, raw, prof)
        return True

    if structured == "midday_reminder":
        # not a time and not «no»: she has moved on - drop our question, answer her words
        pending_morning.pop(cid, None)
    elif structured in ("returning", "change_12w_choice"):
        streak = flow_mismatch_streak.get(cid, 0) + 1
        flow_mismatch_streak[cid] = streak
        if streak >= 2:
            # she has moved on: no «оставим это», the chat answers what she wrote
            _clear_flow_state(cid)
    # time_setup / goal_confirm: an answer we can't read gets asked again by the onboarding,
    # it must not throw her out with everything she told us
    return False


def _append_history_turn(chat_id: int, user_text: str, model_text: str) -> None:
    hist = histories.setdefault(chat_id, [])
    ts = memory_context.now_ts()
    hist.append({"role": "user", "parts": [user_text], "ts": ts})
    hist.append({"role": "model", "parts": [model_text], "ts": ts})
    max_turns = 40
    if len(hist) > max_turns:
        histories[chat_id] = hist[-max_turns:]
    try:
        asyncio.get_running_loop().create_task(
            _save_history_turns_async(chat_id, user_text, model_text)
        )
    except RuntimeError:
        log.warning("No running event loop for history save chat_id=%s", chat_id)


async def _save_history_turns_async(chat_id: int, user_text: str, model_text: str) -> None:
    try:
        await asyncio.to_thread(db_store.save_history_turn, chat_id, "user", user_text)
        await asyncio.to_thread(db_store.save_history_turn, chat_id, "model", model_text)
    except Exception as e:
        log.warning("save_history_turns failed cid=%s: %s", chat_id, e)


async def _save_conversation_turn(
    cid: int, profile: dict, user_text: str, bot_reply: str
) -> None:
    """Save running turn log to daily_summaries for evening context."""
    try:
        today = _profile_local_date(profile)
        existing = db_store.get_daily_summary(cid, today)
        existing_log = str((existing or {}).get("summary") or "")
        new_entry = f"Пользователь: {user_text[:200]}\nСпейс: {bot_reply[:200]}"
        if existing_log:
            updated_log = f"{existing_log}\n---\n{new_entry}"
        else:
            updated_log = new_entry
        updated_log = updated_log[-2000:]
        db_store.patch_daily_summary(
            cid,
            today,
            summary=updated_log,
            mood=str((existing or {}).get("mood") or ""),
            key_detail=str((existing or {}).get("key_detail") or ""),
        )
    except Exception as e:
        log.warning("_save_conversation_turn failed cid=%s: %s", cid, e)


def _build_final_goal_for_measurable(amount: str, deadline: str) -> str:
    a = amount.strip()
    d = deadline.strip()
    if a and d:
        return f"{a} за {d}"
    return a or d


def _build_final_goal_for_qualitative(raw_goal: str, signals: list[str], timeframe: str) -> str:
    base = (raw_goal or "").strip().rstrip(".")
    sig_text = _signals_text(signals)
    tf = (timeframe or "").strip()
    if base and sig_text and tf:
        return f"{base} через {sig_text} за {tf} дней"
    if base and sig_text:
        return f"{base} через {sig_text}"
    return base


async def handle_onboarding_turn(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw: str
) -> None:
    await ob.handle_onboarding_turn(
        update, context, raw, onboarding, histories, user_profiles, subscribers
    )


# ---------------------------------------------------------------- owner notifications
# New people, finished onboarding and payments go to the owner's private channel.
# The channel id is learned when the owner adds the bot there as admin (logged), and
# kept here so it survives restarts; ADMIN_NOTIFY_CHAT_ID overrides it.
ADMIN_NOTIFY_CHAT_ID_DEFAULT = "-1004422855731"  # «Spice уведомления»
_admin_notify_chat: dict[str, str] = {}


def admin_notify_chat_id() -> str:
    return (
        os.getenv("ADMIN_NOTIFY_CHAT_ID", "").strip()
        or _admin_notify_chat.get("id", "")
        or ADMIN_NOTIFY_CHAT_ID_DEFAULT
    )


def _who(user) -> str:
    if user is None:
        return "—"
    name = " ".join(x for x in (user.first_name, user.last_name) if x).strip() or "без имени"
    return f"{name} (@{user.username})" if user.username else name


async def notify_admin(bot, text: str) -> None:
    """Never raises: a failed notice must not break the user's flow."""
    chat_id = admin_notify_chat_id()
    if not chat_id or bot is None:
        return
    try:
        await bot.send_message(chat_id=int(chat_id), text=text[:3500])
    except Exception as e:
        log.warning("admin notify failed: %s", e)


async def handle_bot_added_to_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The owner adds the bot as admin to her channel: remember it and say so there."""
    upd = update.my_chat_member
    if not upd or not upd.chat:
        return
    chat = upd.chat
    by = upd.from_user.id if upd.from_user else 0
    status = str(getattr(upd.new_chat_member, "status", ""))
    log.info(
        "bot chat membership chat_id=%s type=%s title=%s status=%s by=%s",
        chat.id, chat.type, chat.title, status, by,
    )
    if chat.type == "private" or str(by) != str(ADMIN_TELEGRAM_ID):
        return
    if status not in ("administrator", "member"):
        return
    _admin_notify_chat["id"] = str(chat.id)
    with suppress(Exception):
        await context.bot.send_message(
            chat_id=chat.id,
            text="✅ Уведомления подключены: сюда будут приходить новые люди, знакомства и оплаты.",
        )


async def handle_channel_post_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Posts in channels where the bot is admin: only log the channel id."""
    post = update.channel_post
    if post and post.chat:
        log.info("channel post chat_id=%s title=%s", post.chat.id, post.chat.title)


_survey_lock = threading.Lock()


def _survey_update(cid: int, fields: dict) -> bool:
    """Merge fields into one person's survey record. False when it could not be saved."""
    import survey

    with _survey_lock:
        state = dict(db_store.kv_get_strict(survey.KV_KEY))
        entry = state.get(str(cid))
        state[str(cid)] = {**(entry if isinstance(entry, dict) else {}), **fields}
        return bool(db_store.kv_set(survey.KV_KEY, state))


def _survey_plan(now: datetime, *, check_hour: bool = True) -> list[dict]:
    """Who gets the question after the trial (see survey.py). Reads only."""
    import survey
    import winback

    if not SUBSCRIPTIONS_ENABLED:
        return []
    payments = db_store.lava_payments_all()
    if payments is None:
        return []  # cannot tell who paid: nobody is asked
    paid = {
        str(r.get("telegram_id") or "") for r in payments
        if isinstance(r, dict) and spice_stats._paid_status(r)
    }
    state = db_store.kv_get_strict(survey.KV_KEY)
    since = datetime.combine(
        date.fromisoformat(PAYMENTS_START_DATE) - timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc
    ).isoformat(timespec="seconds")
    times: dict[str, list[str]] = {}
    for r in db_store.user_message_times_since(since):
        times.setdefault(str(r.get("user_id") or ""), []).append(str(r.get("created_at") or ""))
    out: list[dict] = []
    for uid, prof in (db_store.load_all_profiles() or {}).items():
        uid = str(uid)
        if not isinstance(prof, dict) or not uid.isdigit() or uid in state or uid in paid:
            continue
        if not ui_lang(prof).startswith("ru") or not ob.profile_onboarding_complete(prof):
            continue
        if profile_is_blocked(prof) or _age_blocked(prof) or not _profile_daily_enabled(prof):
            continue
        if _profile_truthy(prof.get("is_premium")) or str(prof.get("subscription_end") or "").strip():
            continue
        local = winback.local_now(prof, "ru", now, ob._default_timezone())
        today = local.date()
        if _profile_has_daily_access(prof, min(today, survey.ENDED_BY)):
            continue
        if check_hour and not survey.good_moment(local, prof.get("morning_time") or prof.get("daily_time")):
            continue
        try:
            start = date.fromisoformat(_trial_start_raw(prof))
        except ValueError:
            continue
        if not survey.replied_day_2_4(times.get(uid) or [], start, local.tzinfo):
            continue
        if _crisis_recent(prof.get("cycle_flags"), now, winback.CRISIS_DAYS):
            continue
        out.append({"cid": int(uid), "profile": prof})
    return out


async def _survey_send(bot, item: dict) -> bool:
    import survey
    import winback

    cid, prof = item["cid"], item["profile"]
    now_utc = datetime.now(timezone.utc)
    turns = await asyncio.to_thread(db_store.load_history, cid, 60)
    if winback.quiet_reason(turns, now_utc, prof.get("last_user_message_date"), safety.detect_crisis):
        return False
    stamp = now_utc.isoformat(timespec="seconds")
    # saved first: whatever happens next, the same person is never asked twice
    if not await asyncio.to_thread(_survey_update, cid, {"sent": stamp}):
        return False
    rows = [[InlineKeyboardButton(text, callback_data=f"survey:{code}")] for code, text in survey.OPTIONS]
    try:
        await bot.send_message(chat_id=cid, text=survey.TEXT, reply_markup=InlineKeyboardMarkup(rows))
    except Exception as e:
        log.warning("survey failed cid=%s: %s", cid, type(e).__name__)
        await asyncio.to_thread(_survey_update, cid, {"failed": True})
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, prof)
        return False
    histories.setdefault(cid, []).append({"role": "model", "parts": [survey.TEXT]})
    with suppress(Exception):
        await asyncio.to_thread(db_store.save_history_turn, cid, "model", survey.TEXT)
    return True


async def handle_survey_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    import survey

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    code = query.data.split(":", 1)[1]
    with suppress(Exception):
        await query.edit_message_reply_markup(reply_markup=None)
    state = await asyncio.to_thread(db_store.kv_get, survey.KV_KEY) or {}
    entry = state.get(str(cid))
    if not isinstance(entry, dict) or entry.get("answer") or code not in survey.CODES:
        return
    await asyncio.to_thread(
        _survey_update, cid,
        {"answer": code, "answer_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
    )
    await context.bot.send_message(chat_id=cid, text=survey.THANKS)
    histories.setdefault(cid, []).append({"role": "model", "parts": [survey.THANKS]})


_SURVEY_WANTS_PAY_RE = re.compile(r"оплат|подписк|тариф|купить|продлить|продолжить|сколько стоит", re.I)


async def _survey_take_text(update: Update, cid: int, profile: dict, text: str) -> bool:
    """Her answer in words, instead of «нужна подписка». Once; only after the survey went out."""
    import survey

    if not SUBSCRIPTIONS_ENABLED or not text.strip() or not isinstance(profile, dict):
        return False
    if onboarding.get(cid) is not None or _profile_has_daily_access(profile, _profile_local_date(profile)):
        return False
    if safety.in_crisis_window(cid) or safety.detect_distress(text) or _SURVEY_WANTS_PAY_RE.search(text):
        return False
    state = await asyncio.to_thread(db_store.kv_get, survey.KV_KEY) or {}
    now = datetime.now(timezone.utc)
    if not survey.waits_for_text(state.get(str(cid)), now):
        return False
    with suppress(Exception):
        await asyncio.to_thread(_survey_update, cid, {"text_at": now.isoformat(timespec="seconds")})
    msg = update.message or update.effective_message
    await _bot_reply(msg, survey.THANKS_TEXT)
    for role, part in (("user", text), ("model", survey.THANKS_TEXT)):
        histories.setdefault(cid, []).append({"role": role, "parts": [part]})
        with suppress(Exception):
            await asyncio.to_thread(db_store.save_history_turn, cid, role, part)
    return True


WINBACK_FLOW_DAYS = 60


def _flow_only_profiles(profiles: dict, now: datetime) -> list[tuple[str, dict]]:
    """Anya, 2.12.2026: she stopped mid-onboarding on 30.11 right after «reset full» and got
    nothing for days - the reset removed her profile and win-back read only profiles. A stalled
    onboarding with no profile gets the same messages, built from what the flow knows."""
    since = (now.astimezone(timezone.utc) - timedelta(days=WINBACK_FLOW_DAYS)).replace(tzinfo=None)
    try:
        blobs = db_store.load_flow_blobs_since(since.isoformat(timespec="seconds")) or {}
    except Exception as e:
        log.warning("winback: flows not loaded: %s", type(e).__name__)
        return []
    out: list[tuple[str, dict]] = []
    for uid, blob in blobs.items():
        if str(uid) in profiles:
            continue
        st = blob.get("onboarding") if isinstance(blob, dict) else None
        if not isinstance(st, dict) or st.get("step") in (ob.OB_DONE, None) or st.get("age_blocked"):
            continue
        last = str(st.get("last_activity_at") or "")[:10]
        if not last:
            continue
        out.append((str(uid), {
            "name": str(st.get("name") or ""),
            "language_code": str(st.get("language_code") or st.get("lang") or "en"),
            "timezone": str(st.get("timezone") or ""),
            "last_user_message_date": last,
            "created_at": last,
            "no_profile": True,
        }))
    return out


def _winback_plan(now: datetime, *, check_hour: bool = True) -> list[dict]:
    """Who gets a win-back message now (see winback.py). Reads profiles, flows and app_kv."""
    import winback

    state = db_store.kv_get(winback.KV_KEY) or {}
    asked = db_store.kv_get("survey") or {}
    out: list[dict] = []
    profiles = db_store.load_all_profiles() or {}
    for uid, prof in list(profiles.items()) + _flow_only_profiles(profiles, now):
        if not isinstance(prof, dict):
            continue
        try:
            cid = int(uid)
        except (TypeError, ValueError):
            continue
        if profile_is_blocked(prof) or _age_blocked(prof):
            continue
        reeng = _parse_reengagement_sent(prof.get("reengagement_sent_date"))
        done15 = bool(reeng.get("day15"))
        if prof.get("daily_enabled") is False and not done15:
            continue  # /stop
        lang = ui_lang(prof)
        anchor = winback.anchor_day(prof)
        if anchor is None:
            continue
        local = winback.local_now(prof, lang, now, ob._default_timezone())
        if check_hour and not (winback.SEND_FROM <= local.hour < winback.SEND_TO):
            continue
        today = local.date()
        sent = spice_stats.local_day((asked.get(str(cid)) or {}).get("sent")) if asked else None
        if sent is not None and (today - sent).days <= 0:
            continue  # the question after the trial went out today: one message is enough
        if not ob.profile_onboarding_complete(prof):
            kind = "onb"
        elif _profile_has_daily_access(prof, today):
            if not done15:
                continue  # the day 4/8/15 messages in daily_check still cover her
            kind = "silent"
        else:
            kind = "lapsed"
        st = state.get(str(cid)) if isinstance(state.get(str(cid)), dict) else {}
        if not winback.due(kind, st, anchor, today):
            continue
        n = winback.step(kind, st, anchor, today)
        out.append({"cid": cid, "kind": kind, "n": n, "anchor": anchor, "today": today,
                    "lang": lang, "profile": prof})
    # Anya, 3.12.2026: 198 in the evening queue, 25 per run, and she was last. The ones who
    # went quiet most recently go first: they are the likeliest to answer.
    out.sort(key=lambda it: it["anchor"], reverse=True)
    return out


async def _winback_send(bot, item: dict, model_names: list[str]) -> bool:
    import winback

    cid, kind, n, prof, lang = item["cid"], item["kind"], item["n"], item["profile"], item["lang"]
    flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
    now_utc = datetime.now(timezone.utc)
    if _crisis_recent(flags, now_utc, winback.CRISIS_DAYS):
        reason = "crisis"
    else:
        turns = await asyncio.to_thread(db_store.load_history, cid, 60)
        reason = winback.quiet_reason(
            turns, now_utc, prof.get("last_user_message_date"), safety.detect_crisis
        )
    if reason:
        log.info("winback not sent cid=%s: %s", cid, reason)
        return True  # counted as done, so it is not checked again every 20 minutes
    name = winback.clean_name(prof.get("name"))
    goal = str(prof.get("main_goal") or "").strip()
    markup = None
    if kind == "onb":
        flow = await asyncio.to_thread(db_store.load_flow_blob, cid) or {}
        st = flow.get("onboarding") if isinstance(flow, dict) else None
        if isinstance(st, dict):
            name = winback.clean_name(st.get("name")) or name
            goal = str(st.get("main_goal") or goal).strip()
        text = winback.onb_text(n, lang, name, goal)
    elif kind == "lapsed":
        text = winback.lapsed_text(n, lang, name, goal)
    else:
        days = (item["today"] - item["anchor"]).days
        async with typing_while(bot, cid):
            text = await _reengagement_message_text(prof, model_names, days_silent=days)
        markup = _reengagement_keyboard(lang)
    try:
        await bot.send_message(chat_id=cid, text=sanitize_bot_reply(text), reply_markup=markup)
    except Exception as e:
        log.warning("winback %s failed cid=%s: %s", kind, cid, e)
        # blocked the bot: count it as done so it isn't retried every 20 minutes
        return is_telegram_block_error(e)
    histories.setdefault(cid, []).append({"role": "model", "parts": [text]})
    with suppress(Exception):
        db_store.save_history_turn(cid, "model", text)
    log.info("winback sent cid=%s kind=%s n=%s", cid, kind, n)
    return True


REMINDER_QUIET_FROM, REMINDER_QUIET_TO = 22, 9


def _onboarding_reminder_quiet(st: dict, prof: dict | None, now: datetime) -> bool:
    """True at night (22:00-09:00) in her time zone. Mid-onboarding the zone is often
    unknown: Russian speakers are taken as Moscow, the rest as the bot's default."""
    tz_name = str(st.get("timezone") or (prof or {}).get("timezone") or "").strip()
    if not tz_name:
        lang = str(st.get("lang") or st.get("language_code") or "")
        tz_name = "Europe/Moscow" if lang.lower().startswith("ru") else ob._default_timezone()
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo("Europe/Moscow")
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    hour = now.astimezone(zone).hour
    return hour >= REMINDER_QUIET_FROM or hour < REMINDER_QUIET_TO


async def notify_onboarding_done(bot, cid: int, profile: dict) -> None:
    name = str(profile.get("name") or "").strip() or "—"
    goal = str(profile.get("main_goal") or "").strip()[:150]
    await notify_admin(bot, f"✅ Прошла знакомство: {name}\nЦель: {goal}")


def is_en_start_label(arg: str | None) -> bool:
    """?start=en_… links from the English Threads (Anya, 22.11.2026)."""
    raw = str(arg or "").strip().lower()
    return raw == "en" or raw.startswith(("en_", "en-"))


REONBOARD_ARGS = ("reonboard", "setup", "goals", "заново")


def opens_from_app_first_time(prof: dict | None, st: dict | None) -> bool:
    """The Mini App button sends ?start=reonboard to everyone. Someone with no name, no goal
    and no onboarding under way gets the usual greeting instead (Anya, 25.11.2026)."""
    prof = prof if isinstance(prof, dict) else {}
    if str(prof.get("name") or "").strip() or ob.profile_has_main_goal(prof):
        return False
    if not isinstance(st, dict):
        return True
    return int(st.get("step") or 0) == ob.OB_NAME and not str(st.get("name") or "").strip()


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message:
        return
    cid = update.effective_chat.id

    lang = (update.effective_user.language_code if update.effective_user else None) or "en"
    log.info(
        "cmd_start cid=%s telegram_language_code=%s effective_lang=%s",
        cid,
        update.effective_user.language_code if update.effective_user else "NO_USER",
        lang,
    )

    subscribers.add(cid)
    tid = str(cid)
    existing = user_profiles.get(tid)
    if not isinstance(existing, dict):
        try:
            existing = db_store.get_profile(cid)
        except db_store.ProfileReadError:
            existing = None
    is_new_user = not isinstance(existing, dict) or not existing
    en_label = is_new_user and is_en_start_label(context.args[0] if context.args else "")
    if en_label:
        lang = "en"
    if is_new_user:
        source = (context.args[0] if context.args else "").strip()[:40]
        if source.lower() in REONBOARD_ARGS:
            source = spice_stats.APP_LABEL
        src = f"\nОткуда: {source}" if source else ""
        await notify_admin(context.bot, f"🆕 Новый человек: {_who(update.effective_user)}{src}")
    saved_lang = str((existing or {}).get("language_code") or "").strip()
    if saved_lang:
        lang = saved_lang
    fields: dict[str, object] = {"daily_enabled": True}
    if not saved_lang:
        fields["language_code"] = lang
    if en_label:
        fields["timezone"] = ob.TZ_FROM_EN_LABEL
    prof = db_store.update_profile(cid, fields)
    if en_label:
        with suppress(Exception):
            prof = db_store.mark_cycle_flag(cid, "tz_en_label") or prof
    start_label = spice_stats.clean_label(context.args[0] if context.args else "")
    from_app = is_new_user and (
        (context.args[0] if context.args else "").strip().lower() in REONBOARD_ARGS
    )
    if from_app:
        start_label = spice_stats.APP_LABEL
    if is_new_user and isinstance(prof, dict):
        label = start_label
        if label:
            with suppress(Exception):
                prof = db_store.mark_cycle_flag(cid, spice_stats.SRC_PREFIX + label) or prof
            log.info("start label saved cid=%s label=%s", cid, label)
    if not isinstance(prof, dict):
        cached = user_profiles.get(tid)
        prof = cached if isinstance(cached, dict) else {}
    else:
        user_profiles[tid] = prof
    db_store.save_subscriber(cid, True)

    start_arg = (context.args[0] if context.args else "").strip().lower()
    _restore_cid_flow(cid)  # after a bot restart the onboarding step lives only in the DB
    if not start_arg:
        resume = ob.resume_onboarding_message(onboarding.get(cid), lang)
        if resume:
            await _bot_reply(update.message, resume)
            return
    if start_arg in ("change_weekly", "change-weekly", "weekly_goal"):
        if isinstance(prof, dict) and prof.get("name"):
            model_names = context.bot_data.get("claude_model_names") or []
            await ob.kickoff_change_weekly_dialog(
                context.bot, cid, prof, onboarding, model_names
            )
            return
    if start_arg in ("change_12w", "change-12w", "12w_goal", "main_goal"):
        if isinstance(prof, dict) and prof.get("name"):
            opening = ob.start_change_12w(
                onboarding, cid, prof, list(histories.get(cid) or [])
            )
            await _bot_reply(update.message, opening)
            return
    if start_arg in REONBOARD_ARGS and not opens_from_app_first_time(prof, onboarding.get(cid)):
        name = ""
        if isinstance(prof, dict):
            name = str(prof.get("name", "")).strip()
        if not name and update.effective_user:
            name = str(update.effective_user.first_name or "").strip()
        ob.start_reonboarding(onboarding, cid, name, lang)
        model_names = context.bot_data.get("claude_model_names") or []
        opening = await ob.kickoff_vision_opening(
            onboarding,
            cid,
            name,
            lang,
            model_names,
            profile=prof if isinstance(prof, dict) else None,
        )
        await _bot_reply(update.message, opening)
        return

    if isinstance(prof, dict) and prof.get("name"):
        if not ob.profile_onboarding_complete(prof):
            name = str(prof.get("name", "")).strip()
            kind = ob.start_resume_incomplete_onboarding(
                onboarding, cid, prof, lang
            )
            if kind == "vision":
                model_names = context.bot_data.get("claude_model_names") or []
                opening = await ob.kickoff_vision_opening(
                    onboarding, cid, name, lang, model_names, profile=prof
                )
                await _bot_reply(
                    update.message,
                    opening,
                )
            elif kind == "weekly":
                await _bot_reply(
                    update.message,
                    ob.ob_text("profile_incomplete_reonboard", lang, name=name),
                )
                await _bot_reply(
                    update.message,
                    ob.ob_text("main_to_weekly", lang),
                )
                await ob._start_weekly_tactics_dialog(
                    update.message,
                    onboarding[cid],
                    context.bot_data.get("claude_model_names") or [],
                )
            elif kind == "morning":
                await _bot_reply(
                    update.message,
                    ob.ob_text("profile_incomplete_reonboard", lang, name=name),
                )
                await _bot_reply(
                    update.message,
                    ob.morning_time_question(lang),
                )
            else:
                await _bot_reply(
                    update.message,
                    ob.greeting_returning(name, lang),
                )
            return
        ob.start_returning_choice(onboarding, cid, lang)
        await _bot_reply(
            update.message,
            ob.greeting_returning(str(prof.get("name", "")), lang),
        )
        return

    if ob.just_greeted(onboarding.get(cid)):
        return  # greeting is already on screen — don't send it twice
    asked_before = bool((onboarding.get(cid) or {}).get("src_ask_end"))
    ob.start_new_onboarding(onboarding, cid, lang)
    if asked_before or (is_new_user and (not start_label or from_app)):
        # came without a ?start= label (e.g. TikTok, no profile link): ask after onboarding
        onboarding[cid]["src_ask_end"] = True
    await _bot_reply(
        update.message,
        ob.get_greeting_new(lang),
        reply_markup=_name_kb(update, lang),
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat:
        return
    cid = update.effective_chat.id
    subscribers.discard(cid)
    pending_morning.pop(cid, None)
    pending_evening.pop(cid, None)
    db_store.save_subscriber(cid, False)
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    if isinstance(prof, dict):
        prof["daily_enabled"] = False
        db_store.upsert_profile(cid, prof)
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)
    await _bot_reply(
        update.message,
        ob.ob_text("cmd_stop_msg", lang),
    )


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cid = update.effective_chat.id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)
    await update.message.reply_text(
        ob.ob_text("app_progress_hint", lang),
        reply_markup=_webapp_keyboard(cid, lang, chart=True),
    )


async def cmd_planner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cid = update.effective_chat.id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)
    await update.message.reply_text(
        ob.ob_text("planner_hint", lang),
        reply_markup=InlineKeyboardMarkup([[ob.planner_button(_mini_app_url(), cid, lang)]]),
    )


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat:
        return
    cid = update.effective_chat.id
    histories.pop(cid, None)
    pending_morning.pop(cid, None)
    pending_evening.pop(cid, None)
    pending_natural_reminder.pop(cid, None)
    flow_mismatch_streak.pop(cid, None)
    last_reminder_task_id.pop(cid, None)
    onboarding.pop(cid, None)
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)

    if context.args and context.args[0].strip().lower() in (
        "full",
        "profile",
        "all",
        "полный",
    ):
        tid = str(cid)
        _purge_user_runtime(cid)
        if not db_store.delete_profile(tid):
            await _bot_reply(
                update.message,
                "Не получилось удалить профиль полностью, попробуй ещё раз."
                if is_ru(lang)
                else "Could not fully delete the profile, please try again.",
            )
            return
        _purge_user_runtime(cid)  # again: nothing may have been re-cached meanwhile
        # the profile is gone: start like a new person, in her Telegram language, not the
        # language the old profile had (Anya, 22.11.2026: got the English greeting)
        if update.effective_user and update.effective_user.language_code:
            lang = update.effective_user.language_code
        ob.start_new_onboarding(onboarding, cid, lang)
        await _bot_reply(
            update.message,
            ob.get_greeting_new(lang),
            reply_markup=_name_kb(update, lang),
        )
        return

    await _bot_reply(
        update.message,
        ob.ob_text("cmd_reset_msg", lang),
    )


_WEEKTEST_ADMINS = {
    x.strip()
    for x in (
        os.getenv("WEEKTEST_TELEGRAM_IDS", "8412438788") or ""
    ).split(",")
    if x.strip()
}


async def cmd_weektest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Dev helper: simulate week end (day 7) or week start (day 8) for your cycle."""
    if not update.effective_chat or not update.message:
        return
    cid = update.effective_chat.id
    if str(cid) not in _WEEKTEST_ADMINS:
        await _bot_reply(
            update.message,
            "Команда только для тестового аккаунта.",
        )
        return
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    if not isinstance(prof, dict):
        await _bot_reply(update.message, "Сначала /start — нужен профиль.")
        return
    tz_name = _profile_timezone_name(prof)
    try:
        user_tz = ZoneInfo(tz_name)
    except Exception:
        user_tz = _get_timezone()
    today = datetime.now(user_tz).date()
    arg = (context.args[0] if context.args else "status").strip().lower()
    if arg == "status":
        prof = _ensure_cycle_start_date(cid, prof, today)
        dss = _days_since_cycle_start(prof, today)
        journey = _program_journey_days(prof)
        prev_key = (
            f"weekly_sent_day_{dss - 1}" if dss is not None and dss > 0 else "—"
        )
        phase_days = _cycle_phase_weekdays(prof)
        phase_line = (
            f"итоги_вечер={phase_days[0]}, новая_цель_утро={phase_days[1]}"
            if phase_days
            else "итоги/новая_неделя: нет cycle_start"
        )
        await _bot_reply(
            update.message,
            f"cycle_start={prof.get('cycle_start_date')}\n"
            f"program_day={journey}\n"
            f"days_since_start={dss}\n"
            f"{phase_line}\n"
            f"сегодня_итоги={_is_program_week_end(dss)}\n"
            f"сегодня_новая_неделя={_is_program_week_start(dss)}\n"
            f"recap_flag={db_store.cycle_flag_sent(prof, prev_key) if dss else '—'}\n"
            f"onboarding_step={onboarding.get(cid, {}).get('step')}",
        )
        return
    if arg == "end":
        start = (today - timedelta(days=6)).isoformat()
        prof = db_store.update_profile(
            cid,
            {
                "cycle_start_date": start,
                "last_evening_sent_date": None,
            },
        )
        if not isinstance(prof, dict):
            await _bot_reply(update.message, "Не удалось сохранить: профиль не прочитался.")
            return
        user_profiles[str(cid)] = prof
        onboarding.pop(cid, None)
        await _bot_reply(
            update.message,
            f"Ок. cycle_start_date={start} (сегодня день 7).\n"
            "Дождись вечернего времени или напиши боту вечером — начнётся диалог итогов.",
        )
        return
    if arg == "start":
        start = (today - timedelta(days=7)).isoformat()
        prof = db_store.update_profile(
            cid,
            {
                "cycle_start_date": start,
                "last_morning_sent_date": None,
            },
        )
        if not isinstance(prof, dict):
            await _bot_reply(update.message, "Не удалось сохранить: профиль не прочитался.")
            return
        user_profiles[str(cid)] = prof
        onboarding.pop(cid, None)
        for k in list(prof.keys()):
            if str(k).startswith("weekly_sent_day_") or str(k).startswith(
                "new_week_sent_day_"
            ):
                prof.pop(k, None)
        cf = prof.get("cycle_flags")
        if isinstance(cf, dict):
            prof["cycle_flags"] = {
                k: v
                for k, v in cf.items()
                if not str(k).startswith(("weekly_sent_day_", "new_week_sent_day_"))
            }
        db_store.update_profile(cid, {"cycle_flags": prof.get("cycle_flags") or {}})
        user_profiles[str(cid)] = db_store.get_profile(cid) or prof
        await _bot_reply(
            update.message,
            f"Ок. cycle_start_date={start} (сегодня день 8).\n"
            "Утром придёт запрос новой недельной цели; после неё — задачи на день.",
        )
        return
    if arg == "recap":
        prof = _ensure_cycle_start_date(cid, prof, today)
        dss = _days_since_cycle_start(prof, today)
        if dss is None:
            dss = 6
        if dss % 7 != 6:
            dss = (dss // 7) * 7 + 6
        model_chain = context.bot_data.get("claude_model_names") or []
        sent = await _deliver_weekly_recap_evening(
            context.bot,
            cid,
            prof,
            model_chain,
            days_since_start=dss,
            today=today.isoformat(),
            user_profiles=user_profiles,
            claim_evening_slot=False,
        )
        if sent:
            await _bot_reply(
                update.message,
                "Итоги недели отправила в чат ☝️",
            )
        else:
            await _bot_reply(
                update.message,
                "Итоги за эту неделю уже были или не удалось сгенерировать.",
            )
        return
    if arg == "reset":
        prof = db_store.update_profile(
            cid,
            {
                "cycle_start_date": today.isoformat(),
                "last_morning_sent_date": None,
                "last_evening_sent_date": None,
                "cycle_flags": {},
            },
        )
        if not isinstance(prof, dict):
            await _bot_reply(update.message, "Не удалось сохранить: профиль не прочитался.")
            return
        user_profiles[str(cid)] = prof
        onboarding.pop(cid, None)
        await _bot_reply(
            update.message,
            "Сброс недельных флагов. cycle_start = сегодня (день 1).",
        )
        return
    await _bot_reply(
        update.message,
        "Использование: /weektest status | end | start | recap | reset",
    )


def _drop_parallel_onboarding_if_goal_set(cid: int, profile: dict | None) -> None:
    """If a 12-week goal already exists, a leftover onboarding step must not run beside the normal dialog."""
    if not isinstance(profile, dict):
        return
    if not str(profile.get("main_goal") or "").strip():
        return
    st = onboarding.get(cid)
    if not isinstance(st, dict) or st.get("step") is None:
        return
    onboarding.pop(cid, None)


async def _deliver_scheduled_morning(
    bot,
    cid: int,
    profile: dict,
    model_chain: list[str],
    *,
    today: str,
    user_profiles: dict[str, dict],
    force: bool = False,
) -> bool:
    """Send morning message. Returns True if delivered."""
    _drop_parallel_onboarding_if_goal_set(cid, profile)
    key = str(cid)
    if not force:
        claimed = db_store.claim_send_slot(cid, "last_morning_sent_date", today)
        if not claimed:
            return False
    else:
        db_store.update_profile(
            cid,
            {"last_morning_sent_date": None, "last_daily_sent_date": None},
        )
        profile = db_store.get_profile(cid) or profile
        db_store.claim_send_slot(cid, "last_morning_sent_date", today)

    profile["last_morning_sent_date"] = today
    profile["last_daily_sent_date"] = today
    user_profiles[key] = profile
    db_store.update_profile(
        cid,
        {"last_morning_sent_date": today, "last_daily_sent_date": today},
    )
    ulang = _user_lang(profile)
    try:
        await _restore_history_from_db(cid, "morning message")
        async with typing_while(bot, cid):
            text = await _morning_message_text(cid, profile, model_chain)
        histories.setdefault(cid, []).append({"role": "model", "parts": [text]})
        await bot.send_message(
            chat_id=cid,
            text=sanitize_bot_reply(text),
            reply_markup=_webapp_keyboard(cid, ulang),
        )
        await _save_scheduled_turn(cid, text, "morning")
        pending_morning[cid] = {
            "task": _yesterday_unfinished_task(cid, profile),
            "text": text,
            "awaiting_reminder": False,
        }
        await _maybe_send_payments_announcement(bot, cid, profile, user_profiles)
        asyncio.create_task(_check_and_send_milestone(bot, cid, profile, model_chain))
        return True
    except Exception as e:
        log.warning("Morning message failed for %s: %s", cid, e)
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, profile)
        if isinstance(e, ClaudeBillingError):
            raise
        # Slot stays claimed so the next scheduler minute does not call Claude again.
        return False


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: a button that opens the stats page inside Telegram (signed initData)."""
    if not update.effective_chat or not update.message:
        return
    if str(update.effective_chat.id) != str(ADMIN_TELEGRAM_ID):
        return  # silent for everyone else
    base = _public_base_url()
    if not base:
        await update.message.reply_text("Нет публичного адреса сервера (RAILWAY_PUBLIC_DOMAIN).")
        return
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("📊 Статистика", web_app=WebAppInfo(url=f"{base}/webapp/admin.html"))
    ]])
    await update.message.reply_text("Админка:", reply_markup=markup)


async def cmd_sendmorning(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin: force morning message to a user (e.g. /sendmorning 802927717)."""
    if not update.effective_chat or not update.message:
        return
    admin_cid = update.effective_chat.id
    if str(admin_cid) not in _WEEKTEST_ADMINS:
        await _bot_reply(update.message, "Команда только для тестового аккаунта.")
        return
    if not context.args or not str(context.args[0]).isdigit():
        await _bot_reply(
            update.message,
            "Использование: /sendmorning <telegram_id>",
        )
        return
    target = int(context.args[0])
    prof = db_store.get_profile(target)
    if not isinstance(prof, dict):
        await _bot_reply(update.message, f"Профиль {target} не найден.")
        return
    tz_name = _profile_timezone_name(prof)
    try:
        user_tz = ZoneInfo(tz_name)
    except Exception:
        user_tz = _get_timezone()
    today = datetime.now(user_tz).strftime("%Y-%m-%d")
    onboarding.pop(target, None)
    model_chain = context.bot_data.get("claude_model_names") or []
    ok = await _deliver_scheduled_morning(
        context.bot,
        target,
        prof,
        model_chain,
        today=today,
        user_profiles=user_profiles,
        force=True,
    )
    if ok:
        user_profiles[str(target)] = db_store.get_profile(target) or prof
        await _bot_reply(update.message, f"Утро отправлено пользователю {target} ✓")
    else:
        await _bot_reply(
            update.message,
            f"Не удалось отправить утро пользователю {target}.",
        )


async def cmd_reonboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Заново настроить цели (профиль в Supabase можно не удалять)."""
    if not update.effective_chat or not update.message:
        return
    cid = update.effective_chat.id
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)
    name = ""
    if isinstance(prof, dict):
        name = str(prof.get("name", "")).strip()
    if not name and update.effective_user:
        name = str(update.effective_user.first_name or "").strip()
    ob.start_reonboarding(onboarding, cid, name, lang)
    model_names = context.bot_data.get("claude_model_names") or []
    opening = await ob.kickoff_vision_opening(
        onboarding,
        cid,
        name,
        lang,
        model_names,
        profile=prof if isinstance(prof, dict) else None,
    )
    await _bot_reply(update.message, opening)


def _crisis_recent(flags: object, now_utc: datetime, days: int) -> bool:
    raw = flags.get("crisis_at") if isinstance(flags, dict) else None
    try:
        return now_utc - datetime.fromisoformat(str(raw)) < timedelta(days=days)
    except (TypeError, ValueError):
        return False


async def _handle_crisis_message(
    update: Update, cid: int, raw: str, prof: object
) -> None:
    prof_d = prof if isinstance(prof, dict) else {}
    lang = _user_lang(prof_d or None, update)
    repeat = safety.note_crisis(cid)
    log.warning("crisis message detected cid=%s repeat=%s", cid, repeat)  # no text in logs
    reply = safety.crisis_reply(lang, repeat=repeat)
    # Plain reply_text: the vetted text must not go through the outgoing rewriters.
    await update.message.reply_text(reply)
    if prof_d:
        try:  # after the reply: saving must never delay it
            saved = await asyncio.to_thread(
                db_store.mark_cycle_flag, cid, "crisis_at",
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            if isinstance(saved, dict):
                user_profiles[str(cid)] = saved
        except Exception as e:
            log.warning("crisis mark not saved cid=%s: %s", cid, e)
    _append_history_turn(cid, raw, reply)
    pending_morning.pop(cid, None)
    pending_evening.pop(cid, None)
    if (
        repeat
        or not ob.profile_onboarding_complete(prof_d)
        or not _profile_daily_enabled(prof_d)
    ):
        return
    premium = _profile_is_premium_active(prof_d, _profile_local_date(prof_d))
    await asyncio.sleep(1)
    await update.message.reply_text(
        safety.pause_question(lang, premium),
        reply_markup=safety.pause_keyboard(lang),
    )


async def handle_age_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """18+ confirmation at the start of onboarding."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    st = onboarding.get(cid)
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("age edit_markup failed cid=%s: %s", cid, e)
    if not isinstance(st, dict) or int(st.get("step") or 0) != ob.OB_NAME:
        return  # stale button: onboarding already moved on
    if query.data == "ob_age:yes":
        onboarding[cid] = {**st, "age_ok": True, "age_blocked": False}
        if ob.source_pending(st):
            await context.bot.send_message(
                chat_id=cid,
                text=ob.source_question(lang),
                reply_markup=ob.source_keyboard(lang),
            )
            return
        await context.bot.send_message(chat_id=cid, text=ob.age_reply_text("ask_name", lang))
    else:
        onboarding[cid] = {**st, "age_blocked": True, "src_ask": False}
        await context.bot.send_message(chat_id=cid, text=ob.age_reply_text("under", lang))


async def handle_vision_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Buttons under the goal question: the label goes on as if she typed it."""
    from types import SimpleNamespace

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    st = onboarding.get(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    code = query.data.split(":", 1)[1]
    text = ob.vision_choice_text(code, lang)
    try:
        if text and query.message.text:
            # show her choice under the question, the buttons go away
            await query.edit_message_text(query.message.text + "\n\n👉 " + text)
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("vision edit failed cid=%s: %s", cid, e)
    if not isinstance(st, dict) or int(st.get("step") or 0) != ob.OB_VISION_DIALOG:
        return  # stale button
    turns = st.get("vision_turns") or []
    if any(t.get("role") == "user" for t in turns if isinstance(t, dict)):
        return  # she already answered in words
    if not text:
        await context.bot.send_message(chat_id=cid, text=ob.vision_other_text(lang))
        return
    shim = SimpleNamespace(
        message=query.message,
        effective_chat=update.effective_chat,
        effective_user=update.effective_user,
        callback_query=None,
    )
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    await ob.handle_onboarding_turn(
        shim, context, text, onboarding, histories, user_profiles, subscribers
    )


def _name_kb(update, lang: str):
    """«Я Маша 👋» / «Зови меня иначе» under the name question (Anya, 22.11.2026)."""
    user = getattr(update, "effective_user", None)
    return ob.name_keyboard(getattr(user, "first_name", None) if user else None, lang)


async def handle_name_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """The name in one tap: her Telegram name goes on as if she typed it; «Зови меня
    иначе» asks for the name, then the usual typed answer is awaited."""
    from types import SimpleNamespace

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    st = onboarding.get(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    ru = str(lang).lower().startswith("ru")
    name = ""
    if query.data == "ob_name:tg":
        name = ob.telegram_name(query.from_user.first_name if query.from_user else "")
    label = (f"Я {name} 👋" if ru else f"I'm {name} 👋") if name else (ob.NAME_OTHER_RU if ru else ob.NAME_OTHER_EN)
    try:
        if query.message.text:
            await query.edit_message_text(query.message.text + "\n\n👉 " + label)
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("name edit failed cid=%s: %s", cid, e)
    if (
        not isinstance(st, dict)
        or int(st.get("step") or 0) != ob.OB_NAME
        or str(st.get("name") or "").strip()
        or st.get("age_blocked")
    ):
        return  # stale button
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    if not name:
        await context.bot.send_message(
            chat_id=cid, text=ob.NAME_OTHER_ASK_RU if ru else ob.NAME_OTHER_ASK_EN
        )
        return
    shim = SimpleNamespace(
        message=query.message,
        effective_chat=update.effective_chat,
        effective_user=update.effective_user,
        callback_query=None,
    )
    await ob.handle_onboarding_turn(
        shim, context, name, onboarding, histories, user_profiles, subscribers
    )


async def handle_card_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«Да, подходит» / «Поправить» under a goal card (Anya, 22.11.2026). «Да» goes on as
    if she typed it; «Поправить» asks what to change, without a model call."""
    from types import SimpleNamespace

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    st = onboarding.get(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    ru = str(lang).lower().startswith("ru")
    yes = query.data == "ob_card:yes"
    label = (ob.CARD_YES_RU if ru else ob.CARD_YES_EN) if yes else (ob.CARD_FIX_RU if ru else ob.CARD_FIX_EN)
    try:
        if query.message.text:
            await query.edit_message_text(query.message.text + "\n\n👉 " + label)
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("card edit failed cid=%s: %s", cid, e)
    if not isinstance(st, dict):
        return
    step = int(st.get("step") or 0)
    turns_key = {
        ob.OB_VISION_DIALOG: "vision_turns",
        ob.OB_GOAL_DIALOG: "goal_turns",
        ob.OB_WEEKLY_TACTICS: "weekly_turns",
    }.get(step)
    if not st.get("goal_confirm") and not turns_key:
        return  # stale button: onboarding already moved on
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    if yes or st.get("goal_confirm"):
        # in the «Верно?» check «нет» already asks her to rewrite the goal
        text = ("Да, подходит" if ru else "Yes, that works") if yes else ("нет" if ru else "no")
        shim = SimpleNamespace(
            message=query.message,
            effective_chat=update.effective_chat,
            effective_user=update.effective_user,
            callback_query=None,
        )
        await ob.handle_onboarding_turn(
            shim, context, text, onboarding, histories, user_profiles, subscribers
        )
        return
    ask = ob.CARD_FIX_ASK_RU if ru else ob.CARD_FIX_ASK_EN
    turns = st.setdefault(turns_key, [])
    turns.append({"role": "user", "content": "Хочу поправить" if ru else "I want to change it"})
    turns.append({"role": "assistant", "content": ask})
    st["last_activity_at"] = datetime.now()
    _persist_cid_flow(cid)
    await context.bot.send_message(chat_id=cid, text=ask)


async def handle_time_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Ready-made «утро и вечер» buttons (Anya, 22.11.2026): one tap sets both times and
    finishes onboarding; «Другое время» goes on with the typed questions."""
    from types import SimpleNamespace

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    st = onboarding.get(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    code = query.data.split(":", 1)[1]
    try:
        if query.message.text:
            await query.edit_message_text(
                query.message.text + "\n\n👉 " + ob.time_preset_label(code, lang)
            )
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("time edit failed cid=%s: %s", cid, e)
    if not isinstance(st, dict) or int(st.get("step") or 0) != ob.OB_MORNING_TIME:
        return  # stale button
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    preset = ob.time_preset(code)
    if not preset:
        await context.bot.send_message(chat_id=cid, text=ob.morning_time_question(lang))
        return
    st["morning_time"], st["evening_time"] = preset
    shim = SimpleNamespace(
        message=query.message,
        effective_chat=update.effective_chat,
        effective_user=update.effective_user,
        callback_query=None,
    )
    await ob._complete_onboarding(
        shim,
        context,
        cid,
        st,
        onboarding,
        histories,
        user_profiles,
        subscribers,
        context.bot_data.get("claude_model_names") or [],
    )


async def handle_tz_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«Where are you?» before the onboarding summary (English speakers, 22.11.2026):
    a US zone in one tap, «Somewhere else» asks for a city."""
    from types import SimpleNamespace

    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    st = onboarding.get(cid)
    code = query.data.split(":", 1)[1]
    label = next((lb for c, _, lb in ob.US_ZONES if c == code), ob.TZ_OTHER_BTN_EN)
    try:
        if query.message.text:
            await query.edit_message_text(query.message.text + "\n\n👉 " + label)
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("tz edit failed cid=%s: %s", cid, e)
    if not isinstance(st, dict) or int(st.get("step") or 0) != ob.OB_TIMEZONE:
        return  # stale button
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    tz = ob.us_zone(code)
    if not tz:
        await context.bot.send_message(chat_id=cid, text=ob.TZ_OTHER_ASK_EN)
        return
    st["timezone"], st["tz_set"] = tz, True
    shim = SimpleNamespace(
        message=query.message,
        effective_chat=update.effective_chat,
        effective_user=update.effective_user,
        callback_query=None,
    )
    await ob._complete_onboarding(
        shim, context, cid, st, onboarding, histories, user_profiles, subscribers,
        context.bot_data.get("claude_model_names") or [],
    )


async def handle_source_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """«Откуда ты узнала?» buttons: save the answer as a src_*_ask label, then ask the name."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    st = onboarding.get(cid)
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("source edit_markup failed cid=%s: %s", cid, e)
    code = query.data.split(":", 1)[1]
    label = ob.save_source_answer(cid, code)
    if label:
        log.info("source answer saved cid=%s label=%s", cid, label)
        cached = user_profiles.get(str(cid))
        if isinstance(cached, dict):
            flags = dict(cached.get("cycle_flags") or {})
            flags[spice_stats.SRC_PREFIX + label] = True
            cached["cycle_flags"] = flags
    if isinstance(st, dict) and st.get("fe") and ob.source_pending(st):
        st["src_ask"] = False
        await ob.send_fe_spheres(
            lambda text, reply_markup=None: context.bot.send_message(chat_id=cid, text=text, reply_markup=reply_markup),
            st, lang,
        )
        return
    if not ob.source_pending(st) or int(st.get("step") or 0) != ob.OB_NAME:
        # asked after onboarding (or a stale button): just thank her
        if not isinstance(st, dict) or int(st.get("step") or 0) != ob.OB_NAME:
            await context.bot.send_message(chat_id=cid, text=ob.age_reply_text("source_thanks", lang))
        return
    onboarding[cid] = {**st, "src_ask": False}
    await context.bot.send_message(chat_id=cid, text=ob.age_reply_text("ask_name", lang))


async def handle_fe_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buttons of the first evening (first_evening.py): its steps during onboarding, then
    «Взлетаем 🚀» -> the offer, «Подумаю», the week-1 marks and «Не сейчас»."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    _restore_cid_flow(cid)
    code = query.data.split(":", 1)[1]
    st = onboarding.get(cid)
    lang = (query.from_user.language_code if query.from_user else None) or "en"
    if isinstance(st, dict):
        lang = str(st.get("lang") or lang)
    picked = ""
    for row in getattr(query.message.reply_markup, "inline_keyboard", None) or []:
        for b in row:
            if getattr(b, "callback_data", None) == query.data:
                picked = b.text
    with suppress(Exception):
        if picked and query.message.text:
            await query.edit_message_text(query.message.text + "\n\n👉 " + picked)
        else:
            await query.edit_message_reply_markup(reply_markup=None)
    _touch_user_message_date(cid, user_profiles.get(str(cid)) or {})
    model_names = context.bot_data.get("claude_model_names") or []

    if isinstance(st, dict) and st.get("fe"):
        if code.startswith("sph:"):
            if int(st.get("step") or 0) != ob.OB_VISION_DIALOG:
                return
            turns = st.setdefault("vision_turns", [])
            if any(t.get("role") == "user" for t in turns if isinstance(t, dict)):
                return  # she already answered in words
            # Anya, 29.11.2026: like the focus group in May, first the dream, then the goal
            label = fe.sphere_text(code.split(":", 1)[1], lang)
            st["fe_sphere"] = code.split(":", 1)[1]  # the Mini App picture follows it (30.11.2026)
            question = fe.t(lang, "dream_q" if label else "other_q")
            if label:
                turns.append({"role": "user", "content": label})
            turns.append({"role": "assistant", "content": question})
            await context.bot.send_message(chat_id=cid, text=question)
            return
        if int(st.get("step") or 0) == ob.OB_FE:
            async with typing_while(context.bot, cid):
                await fe.on_button(context.bot, cid, st, code, model_names, lang)
            if st.pop("fe_finish", False):  # 29.11.2026: no time question, the evening ends here
                shim = SimpleNamespace(message=query.message, effective_chat=update.effective_chat,
                                       effective_user=update.effective_user, callback_query=None)
                await ob._complete_onboarding(shim, context, cid, st, onboarding, histories, user_profiles,
                                              subscribers, model_names)
        return

    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        return
    lang = ui_lang(prof)
    today = _profile_local_date(prof)
    if code.startswith("tm:"):  # morning / evening times right after paying (29.11.2026)
        preset = ob.time_preset(code.split(":", 1)[1])
        with suppress(Exception):
            updated = db_store.mark_cycle_flag(cid, fe.FLAG_TIMES, today.isoformat())
            if isinstance(updated, dict):
                user_profiles[str(cid)] = prof = updated
        if not preset:
            await context.bot.send_message(chat_id=cid, text=fe.t(lang, "times_other"),
                                           reply_markup=_webapp_keyboard(cid, lang))
            return
        updated, err = db_store.patch_profile_times(cid, morning_time=preset[0], evening_time=preset[1])
        if isinstance(updated, dict) and not err:
            user_profiles[str(cid)] = updated
        await context.bot.send_message(chat_id=cid, text=fe.t(lang, "times_saved", mt=preset[0].lstrip("0"),
                                                                 et=preset[1]))
        return
    if code == "fly":  # older messages still have the button
        await _fe_fly(context.bot, cid)
        return
    if code == "next":  # «Идём дальше» under the PDF gift
        await _fe_step2(context.bot, cid)
        return
    if code == "prog:ok":
        _p, fl = _fe_fresh(cid)
        if not fl.get("fe_prog_ok"):
            _fe_mark(cid, "fe_prog_ok")
            await _fe_step3(context.bot, cid, lang)
        return
    if code == "prog:edit":
        _fe_mark(cid, "fe_prog_edit", "1")
        await context.bot.send_message(chat_id=cid, text=fe.t(lang, "prog_edit_ask"))
        return
    if code == "think":
        flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
        when = str(flags.get("fe_when") or fe.t(lang, "when_default"))
        await context.bot.send_message(chat_id=cid, text=fe.t(lang, "think_reply", when=when))
        # Anya, 30.11.2026: why not now, with buttons (a typed answer would only get «нужен доступ»)
        await asyncio.sleep(FE_STOP_Q_DELAY_S)
        await context.bot.send_message(chat_id=cid, text=fe.t(lang, "stop_q"), reply_markup=fe.stop_keyboard(lang))
        return
    if code.startswith("stop:") and code.split(":", 1)[1] in fe.STOP_CODES:
        why = code.split(":", 1)[1]
        with suppress(Exception):
            updated = db_store.mark_cycle_flag(cid, fe.FLAG_STOP_WHY, why)
            if isinstance(updated, dict):
                user_profiles[str(cid)] = prof = updated
        if why == "later":
            await context.bot.send_message(chat_id=cid, text=fe.t(lang, "stop_later_reply"))
            return
        if lava_pay.enabled():
            with suppress(Exception):
                await lava_pay.load_offers()
        plans = lava_pay.available_plans() if lava_pay.enabled() else []
        prices = {p: lava_pay.shown_price(p, lang) for p in plans}
        if why == "price":
            text = fe.t(lang, "stop_price_reply_nonum")
            per_day = _price_per_day(lang)
            if per_day:
                text = fe.t(lang, "stop_price_reply", per_day=per_day)
        else:
            text = fe.t(lang, "stop_doubt_reply")
        markup = fe.offer_keyboard(lang, prices, plans, bonus=bool(fe.bonus_applies(
            prof.get("cycle_flags") or {}, "3m", today)), think=False) if plans else None
        await context.bot.send_message(chat_id=cid, text=text, reply_markup=markup)
        return
    if code == "notnow":
        updated = db_store.mark_cycle_flag(cid, fe.FLAG_STOP, today.isoformat())
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated
        return
    if code in ("wk:done", "wk:min"):
        tc = "true" if code == "wk:done" else "partial"
        await asyncio.to_thread(_apply_task_outcome_to_profile, cid, prof, tc, telegram_id=str(cid))
        await context.bot.send_message(chat_id=cid, text=fe.t(lang, "marked"))
        return


async def _fe_fly(bot, cid: int) -> None:
    """After the first evening (30.11.2026: on its own, no «Взлетаем»): the PDF planner as a gift,
    a minute later the offer with her goal and why."""
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        return
    lang = ui_lang(prof)
    today = _profile_local_date(prof)
    gift_sent = await _fe_send_pdf_gift(bot, cid, prof, lang)
    if not SUBSCRIPTIONS_ENABLED or _profile_is_premium_active(prof, today):
        return
    if fe.TRIAL_ON:
        await _fe_trial_start(bot, cid, prof, lang, today, gift_sent)
        return
    if not lava_pay.enabled():
        return
    with suppress(Exception):
        await lava_pay.load_offers()
    plans = lava_pay.available_plans()
    if not plans:
        return
    flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
    if not flags.get(fe.FLAG_BONUS):
        updated = db_store.mark_cycle_flag(cid, fe.FLAG_BONUS, today.isoformat())
        if isinstance(updated, dict):
            user_profiles[str(cid)] = prof = updated
    summ = db_store.get_daily_summary(cid, today) or {}
    min_done = db_store.normalize_task_completed(summ.get("task_completed")) in ("true", "partial")
    prices = {p: lava_pay.shown_price(p, lang) for p in plans}

    async def _offer() -> None:
        if gift_sent:
            await asyncio.sleep(FE_OFFER_AFTER_GIFT_S)  # time to open the planner first
        try:
            pflags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
            try:
                why = str((json.loads(str(pflags.get("planner") or "{}")) or {}).get("why") or "")
            except (ValueError, AttributeError):
                why = ""
            try:  # Cialdini: a reason for the price, an honest comparison
                cheaper = float(lava_pay.plan_rub("3m")) < 3 * float(lava_pay.plan_rub("1m"))
            except (TypeError, ValueError):
                cheaper = False
            await bot.send_message(
                chat_id=cid,
                text=fe.offer_text(min_done, lang, goal=str(prof.get("main_goal") or ""), why=why,
                                   cheaper=cheaper and "3m" in plans and "1m" in plans),
                reply_markup=fe.offer_keyboard(lang, prices, plans, bonus=True),
            )
            _pay_mark(cid, "open", user_profiles.get(str(cid)) or prof)
            with suppress(Exception):
                db_store.mark_cycle_flag(cid, "fe_offer", datetime.now(timezone.utc).isoformat(timespec="seconds"))
            asyncio.create_task(_fe_picture_later(bot, cid, lang))
        except Exception as e:
            log.warning("first evening offer failed cid=%s: %s", cid, e)

    if gift_sent and FE_OFFER_AFTER_GIFT_S > 0:
        asyncio.create_task(_offer())  # in the background: her messages meanwhile are answered
    else:
        await _offer()


async def _fe_trial_start(bot, cid: int, prof: dict, lang: str, today: date, gift_sent: bool) -> None:
    """Anya, 7.12.2026: no offer on the first evening. The 2 days begin: Space writes morning and
    evening, the chat is open; the time question comes now (it used to wait for the payment)."""
    flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
    if not flags.get(fe.FLAG_TRIAL):
        _fe_mark(cid, fe.FLAG_TRIAL, today.isoformat())

    async def _say() -> None:
        if gift_sent and FE_OFFER_AFTER_GIFT_S > 0:
            await asyncio.sleep(FE_OFFER_AFTER_GIFT_S)
        try:
            await bot.send_message(chat_id=cid, text=str(fe.t(lang, "trial_start")),
                                   reply_markup=fe.times_keyboard(lang))
            _fe_mark(cid, "fe_offer")  # the end of the evening is done: her words go to the usual chat
        except Exception as e:
            log.warning("first evening trial start failed cid=%s: %s", cid, e)

    if gift_sent and FE_OFFER_AFTER_GIFT_S > 0:
        asyncio.create_task(_say())
    else:
        await _say()


def _fe_trial_steps_done(cid: int, profile: dict, start: date, today: date) -> tuple[int, int]:
    """Steps marked done or minimum on the 2 days (from the day after the first evening to today)."""
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    st = goal_steps.load(flags, ui_lang(profile))
    marks = goal_steps.marks_of(flags)
    done = total = 0
    d = start + timedelta(days=1)
    while d <= today:
        plan = goal_steps.planned(st, d)
        total += len(plan)
        dm = (marks.get("d") or {}).get(d.isoformat()) or {}
        done += sum(1 for s in plan if dm.get(s["id"]) in ("true", "partial"))
        d += timedelta(days=1)
    return done, total


async def _fe_trial_offer(bot, cid: int, profile: dict, today: date, user_profiles: dict[str, dict]) -> None:
    """The evening of day 2: after the evening message, the offer with what she did in the 2 days.
    The +2 weeks hold till the end of the next day (fe.bonus_applies)."""
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if fe.trial_day(flags, today) != fe.TRIAL_DAYS - 1 or flags.get(fe.FLAG_TRIAL_OFFER):
        return
    if _profile_is_premium_active(profile, today) or not lava_pay.enabled():
        return
    with suppress(Exception):
        await lava_pay.load_offers()
    plans = lava_pay.available_plans()
    if not plans:
        return
    lang = ui_lang(profile)
    start = date.fromisoformat(str(flags.get(fe.FLAG_TRIAL))[:10])
    done, total = _fe_trial_steps_done(cid, profile, start, today)
    prices = {p: lava_pay.shown_price(p, lang) for p in plans}
    try:
        cheaper = float(lava_pay.plan_rub("3m")) < 3 * float(lava_pay.plan_rub("1m"))
    except (TypeError, ValueError):
        cheaper = False
    text = fe.trial_offer_text(lang, names.real_name(profile.get("name")), done, total,
                               cheaper=cheaper and "3m" in plans and "1m" in plans)
    updated = db_store.mark_cycle_flag(cid, fe.FLAG_TRIAL_OFFER, today.isoformat())  # never twice
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated
    updated = db_store.mark_cycle_flag(cid, fe.FLAG_BONUS, today.isoformat())
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated
    try:
        await bot.send_message(chat_id=cid, text=text,
                               reply_markup=fe.offer_keyboard(lang, prices, plans, bonus=True))
        _pay_mark(cid, "open", user_profiles.get(str(cid)) or profile)
        log.info("first evening trial offer sent cid=%s done=%s/%s", cid, done, total)
    except Exception as e:
        log.warning("first evening trial offer failed cid=%s: %s", cid, e)


# Anya, 30.11.2026: after the PDF gift with «Мой планер» the next message comes only a minute after she
# opened the planner (the Mini App asks the API). The wait is in the profile flags (fe_wait / fe_go /
# fe_prog), so a restart of the bot does not lose it; only the nudges live in memory.
FE_NEXT_DELAY_S = 60  # she opened the planner: a minute, then the program (if any) or the offer
FE_PROGRAM_PAUSE_S = 60  # Anya, 30.11.2026: a minute after the program, the offer (3 minutes was too long)
FE_PROGRAM_WAIT_S = 90  # the program is still being made: wait for it this long at most
FE_OPEN_POLL_S = 15
FE_NUDGES = ((300, "planner_nudge1"), (3600, "planner_nudge2"))  # not opened: 5 min, 1 hour
FE_WAIT_OPEN_MAX_S = 3 * 3600  # never opened in 3 hours: the program and the offer come anyway
_bot_loop: asyncio.AbstractEventLoop | None = None
_fe_go_ids: set[int] = set()


def _fe_mark_go(cid: int) -> bool:
    """True the first time: the step after the planner starts once per person."""
    if cid in _fe_go_ids:
        return False
    _fe_go_ids.add(cid)
    with suppress(Exception):
        db_store.mark_cycle_flag(cid, "fe_go", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return True


def _note_fe_opened(tid: str, profile: dict) -> None:
    """The Mini App was opened (API call from a worker thread): start what comes after the planner."""
    try:
        cid = int(tid)
    except (TypeError, ValueError):
        return
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if not flags.get("fe_wait") or flags.get("fe_go") or cid in _fe_go_ids:
        return
    if not _fe_mark_go(cid):
        return
    loop = _bot_loop
    if loop is None or telegram_app is None or telegram_app.bot is None:
        return
    asyncio.run_coroutine_threadsafe(_fe_after_open(telegram_app.bot, cid), loop)


async def _fe_after_open(bot, cid: int, delay: float | None = None) -> None:
    """A minute after she opened the planner: the offer (30.11.2026: the program is accepted before, step 2)."""
    try:
        await asyncio.sleep(FE_NEXT_DELAY_S if delay is None else delay)
        await _fe_fly(bot, cid)
    except Exception as e:
        log.warning("first evening after planner failed cid=%s: %s", cid, e)


async def _fe_wait_open(bot, cid: int, lang: str, keyboard) -> None:
    """Not opened yet: gentle nudges with the button; after 3 hours it goes on anyway."""
    waited = 0
    nudges = list(FE_NUDGES)
    while waited < FE_WAIT_OPEN_MAX_S:
        if cid in _fe_go_ids:
            return
        if nudges and waited >= nudges[0][0]:
            _, key = nudges.pop(0)
            prof = db_store.get_profile(cid) or {}
            flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
            if flags.get("fe_go"):
                return
            try:
                await bot.send_message(chat_id=cid, text=str(fe.t(lang, key)), reply_markup=keyboard)
            except Exception as e:
                log.warning("planner nudge failed cid=%s: %s", cid, e)
        await asyncio.sleep(FE_OPEN_POLL_S)
        waited += FE_OPEN_POLL_S
    if _fe_mark_go(cid):
        await _fe_after_open(bot, cid, delay=0)


# Anya, 30.11.2026 (2): the end of the evening in steps.
# 1) the PDF gift with «Идём дальше» (goes on by itself after 1.5 min), 2) the program with
# «✏️ Изменить / Принимаю ✅» (only when there is one), 3) the planner in the app; a minute after she
# opens it, the offer. Flags: fe_end (started), fe_next (step 2 began), fe_prog (program shown),
# fe_prog_ok, fe_prog_edit (waiting for her words), fe_wait (step 3), fe_go (opened), fe_offer.
FE_GIFT_AUTO_S = 90
_fe_step2_ids: set[int] = set()


def _fe_fresh(cid: int) -> tuple[dict, dict]:
    prof = db_store.get_profile(cid) or {}
    flags = prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}
    return prof, flags


def _fe_mark(cid: int, key: str, value: str = "") -> None:
    with suppress(Exception):
        updated = db_store.mark_cycle_flag(cid, key, value or datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated


def _fe_program_of(flags: dict) -> str:
    try:
        fields = json.loads(str(flags.get("planner") or "{}"))
    except ValueError:
        fields = {}
    return str((fields if isinstance(fields, dict) else {}).get("program") or "").strip()


def _fe_save_program(cid: int, flags: dict, prog: str) -> None:
    try:
        fields = json.loads(str(flags.get("planner") or "{}"))
    except ValueError:
        fields = {}
    fields = fields if isinstance(fields, dict) else {}
    fields["program"] = prog
    _fe_mark(cid, "planner", json.dumps(fields, ensure_ascii=False))


def _fe_new_evening(cid: int) -> None:
    """A new first evening (she went through it again): forget the in-memory marks of the last one."""
    _fe_step2_ids.discard(int(cid))
    _fe_go_ids.discard(int(cid))


async def _fe_gift_timer(bot, cid: int) -> None:
    """«Идём дальше» not tapped: step 2 comes by itself after 1.5 minutes."""
    await asyncio.sleep(FE_GIFT_AUTO_S)
    await _fe_step2(bot, cid)


async def _fe_step2(bot, cid: int) -> None:
    """The program to accept (made at the end of the talk); no program - straight to the planner."""
    if cid in _fe_step2_ids:
        return
    _fe_step2_ids.add(cid)
    try:
        prof, flags = _fe_fresh(cid)
        if flags.get("fe_next") or flags.get("fe_offer"):
            return
        _fe_mark(cid, "fe_next")
        lang = ui_lang(prof)
        prog = _fe_program_of(flags)
        waited = 0
        while not prog and flags.get("fe_prog_need") and waited < FE_PROGRAM_WAIT_S:
            with suppress(Exception):
                await bot.send_chat_action(chat_id=cid, action="typing")
            await asyncio.sleep(5)
            waited += 5
            prof, flags = _fe_fresh(cid)
            prog = _fe_program_of(flags)
        if prog:
            await bot.send_message(chat_id=cid, text=f"{fe.t(lang, 'program_intro')}\n\n{prog}\n\n{fe.t(lang, 'prog_q')}",
                                   reply_markup=fe.program_keyboard(lang))
            _fe_mark(cid, "fe_prog")
            asyncio.create_task(_fe_prog_nudge(bot, cid, lang))
            return
        await _fe_step3(bot, cid, lang, with_program=False)
    except Exception as e:
        log.warning("first evening step 2 failed cid=%s: %s", cid, e)


async def _fe_step3(bot, cid: int, lang: str, with_program: bool = True) -> None:
    """The planner in the app; a minute after she opens it, the offer (fe_wait above)."""
    _prof, flags = _fe_fresh(cid)
    if flags.get("fe_wait"):
        return
    _fe_mark(cid, "fe_wait")
    base = os.getenv("WEBAPP_URL", "https://spicespace-production.up.railway.app/webapp")
    kb = InlineKeyboardMarkup([[ob.planner_button(base, cid, lang)]])  # one message - one action
    key = "planner_ready_prog" if with_program else "planner_ready"
    await bot.send_message(chat_id=cid, text=fe.t(lang, key), reply_markup=kb)
    asyncio.create_task(_fe_wait_open(bot, cid, lang, kb))


async def _fe_program_edit(bot, cid: int, lang: str, edit: str) -> None:
    """Her words after «✏️ Изменить» (or any words under the program): the program again, corrected."""
    _prof, flags = _fe_fresh(cid)
    current = _fe_program_of(flags)
    models = (telegram_app.bot_data.get("claude_model_names") if telegram_app else None) or []
    with suppress(Exception):
        await bot.send_chat_action(chat_id=cid, action="typing")
    new = await fe.program_edit(current, edit, models, lang) if current else ""
    if new:
        _fe_save_program(cid, flags, new)
    await bot.send_message(chat_id=cid, text=f"{fe.t(lang, 'prog_edited')}\n\n{new or current}\n\n"
                                             f"{fe.t(lang, 'prog_q_again')}",
                           reply_markup=fe.program_keyboard(lang))


FE_PROG_NUDGE_S = 600  # the program without an answer for 10 minutes: one «я тебя жду»


async def _fe_prog_nudge(bot, cid: int, lang: str) -> None:
    await asyncio.sleep(FE_PROG_NUDGE_S)
    _prof, flags = _fe_fresh(cid)
    if flags.get("fe_prog_ok") or flags.get("fe_wait") or flags.get("fe_offer"):
        return
    with suppress(Exception):
        await bot.send_message(chat_id=cid, text=fe.t(lang, "prog_nudge"), reply_markup=fe.program_keyboard(lang))


FE_PICTURE_AFTER_OFFER_S = 600  # Anya, 30.11.2026: the picture - its own message, after the offer


async def _fe_picture_later(bot, cid: int, lang: str) -> None:
    """«Хочешь украсить свой планер?» with one button that opens the home page with the picker."""
    await asyncio.sleep(FE_PICTURE_AFTER_OFFER_S)
    _prof, flags = _fe_fresh(cid)
    if flags.get("fe_pic"):
        return
    _fe_mark(cid, "fe_pic")
    base = os.getenv("WEBAPP_URL", "https://spicespace-production.up.railway.app/webapp")
    with suppress(Exception):
        await bot.send_message(chat_id=cid, text=fe.t(lang, "picture_offer"),
                               reply_markup=InlineKeyboardMarkup([[ob.picture_button(base, cid, lang)]]))


FE_STOP_Q_DELAY_S = 2  # «Подумаю»: the kind answer, then the question «what's stopping you»


def _price_per_day(lang: str) -> str:
    """«20 ₽» a day for the month plan (Russian only: rubles are what she pays)."""
    if not str(lang or "").lower().startswith("ru"):
        return ""
    try:
        rub = float(lava_pay.plan_rub("1m"))
    except (TypeError, ValueError):
        return ""
    return f"{round(rub / 30)} ₽" if rub > 0 else ""


FE_OFFER_AFTER_GIFT_S = 300  # Anya, 30.11.2026: 5 minutes with the PDF gift before the offer


async def _fe_send_pdf_gift(bot, cid: int, profile: dict, lang: str, caption: str = "", reply_markup=None) -> bool:
    """Her planner for all 12 weeks, filled from the first evening (Russian template only).
    30.11.2026: sent together with the «Мой планер» button (caption + reply_markup)."""
    import io
    import pdf_planner

    if not is_ru(lang):
        return False
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if flags.get("fe_pdf"):
        return False  # «Взлетаем» tapped twice: one gift
    try:
        fields = json.loads(str(flags.get("planner") or "{}"))
    except ValueError:
        fields = {}
    data = await asyncio.to_thread(pdf_planner.build, fields if isinstance(fields, dict) else {},
                                   str(profile.get("main_goal") or ""), str(profile.get("weekly_goal") or ""))
    if not data:
        return False
    try:
        await bot.send_document(chat_id=cid, document=io.BytesIO(data), filename=pdf_planner.FILENAME,
                                caption=caption or fe.t(lang, "gift_pdf"), reply_markup=reply_markup)
    except Exception as e:
        log.warning("pdf planner send failed cid=%s: %s", cid, e)
        return False
    with suppress(Exception):
        updated = db_store.mark_cycle_flag(cid, "fe_pdf", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if isinstance(updated, dict):
            user_profiles[str(cid)] = updated
    return True


async def _fe_week_touch(bot, cid: int, profile: dict, now_local: datetime, user_profiles: dict[str, dict]) -> None:
    """Week 1 without access (Anya, 29.11.2026): one message a day at the time of her step;
    day 3 with a soft offer, day 6 «сделаем разбор вместе?»; nothing after «Не сейчас»."""
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    if flags.get(fe.FLAG_STOP) or profile_is_blocked(profile) or not _profile_daily_enabled(profile):
        return
    today = now_local.date()
    try:
        start = date.fromisoformat(str(profile.get("cycle_start_date") or flags.get(fe.FLAG) or "")[:10])
    except ValueError:
        return
    tday = fe.trial_day(flags, today)
    kind = fe.week_touch_kind(tday, trial=True) if tday is not None else fe.week_touch_kind((today - start).days)
    key = f"fe_touch_{today.isoformat()}"
    if not kind or flags.get(key):
        return
    if kind == "step" and flags.get("fe_freq") == "weekdays" and today.weekday() >= 5:
        return  # «по будням»: no step on Saturday and Sunday
    hm = _normalize_profile_hm(flags.get(fe.FLAG_HM) or profile.get("morning_time"), "09:30")
    if not _time_ready_for_daily_send(hm, now_local.strftime("%H:%M"), already_sent_today=False):
        return
    if safety.in_crisis_window(cid) or _crisis_recent(flags, datetime.now(timezone.utc), 7):
        return
    lang = ui_lang(profile)
    try:
        fields = json.loads(flags.get("planner") or "{}")
    except (TypeError, ValueError):
        fields = {}
    text = fe.week_touch(kind, fields if isinstance(fields, dict) else {}, lang)
    if not text:
        return
    rows: list = [] if kind == "day6" else fe.mark_keyboard(lang)
    if kind in ("day3", "day6") and lava_pay.enabled():
        with suppress(Exception):
            await lava_pay.load_offers()
        plans = lava_pay.available_plans()
        prices = {p: lava_pay.shown_price(p, lang) for p in plans}
        offer = fe.offer_keyboard(lang, prices, plans, bonus=False, think=False, not_now=kind == "day6")
        rows += list(offer.inline_keyboard)
    updated = db_store.mark_cycle_flag(cid, key, True)  # before sending: never twice
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated
    try:
        await bot.send_message(chat_id=cid, text=text, reply_markup=InlineKeyboardMarkup(rows) if rows else None)
        log.info("first evening week touch %s cid=%s", kind, cid)
    except Exception as e:
        log.warning("first evening week touch failed cid=%s: %s", cid, e)
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, profile)


async def handle_safety_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Buttons under the crisis reply: pause / keep / resume morning and evening messages."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    await query.answer()
    cid = query.message.chat_id
    data = query.data.strip()
    prof = user_profiles.get(str(cid)) or db_store.get_profile(cid) or {}
    if not isinstance(prof, dict):
        return
    lang = ui_lang(prof)
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception as e:
        log.warning("safety edit_markup failed cid=%s: %s", cid, e)

    if data == "safety:pause":
        db_store.update_profile(cid, {"daily_enabled": False})
        prof["daily_enabled"] = False
        user_profiles[str(cid)] = prof
        pending_morning.pop(cid, None)
        pending_evening.pop(cid, None)
        await context.bot.send_message(
            chat_id=cid,
            text=safety.paused_text(lang),
            reply_markup=safety.resume_keyboard(lang),
        )
        return
    if data == "safety:resume":
        db_store.save_subscriber(cid, True)
        subscribers.add(cid)
        db_store.update_profile(cid, {"daily_enabled": True})
        prof["daily_enabled"] = True
        user_profiles[str(cid)] = prof
        await context.bot.send_message(chat_id=cid, text=safety.resumed_text(lang))
        return
    await context.bot.send_message(chat_id=cid, text=safety.keep_text(lang))


def _set_user_language(cid: int, prof: dict, lang: str) -> None:
    prof["language_code"] = lang
    user_profiles[str(cid)] = prof
    st = onboarding.get(cid)
    if isinstance(st, dict):
        st["lang"] = lang
        st["language_code"] = lang
    try:
        db_store.update_profile(cid, {"language_code": lang})
    except Exception as e:
        log.warning("language not saved cid=%s: %s", cid, e)


async def _handle_language_switch(update: Update, cid: int, raw: str, prof: dict | None) -> bool:
    """She asks for another language -> switch and confirm (the message is used up).
    She writes in Russian while the bot speaks English -> switch quietly and go on."""
    import lang_switch

    if not isinstance(prof, dict) or not prof:
        return False
    current = str(prof.get("language_code") or "")
    want = lang_switch.requested(raw)
    if want:
        if lang_switch.is_ru(want) != lang_switch.is_ru(current) or not current:
            _set_user_language(cid, prof, want)
            log.info("language switched on request cid=%s -> %s", cid, want)
        await _bot_reply(update.message, lang_switch.CONFIRM[want])
        st = onboarding.get(cid)
        if isinstance(st, dict) and int(st.get("step") or 0) == ob.OB_NAME and not st.get("name"):
            await _bot_reply(update.message, ob.get_greeting_new(want), reply_markup=_name_kb(update, want))  # the name question again
        return True
    implied = lang_switch.implied(raw, current)
    if implied:
        _set_user_language(cid, prof, implied)
        log.info("language switched to ru (she writes in Russian) cid=%s", cid)
    return False


_GENDER_SAID_RE = re.compile(
    r"^\s*(?:вообще-то\s+)?я\s*[-—–]?\s*(?:же\s+|вообще-то\s+)?"
    r"(мужчина|парень|мужик|женщина|девушка)\s*[.!)]*\s*$",
    re.I,
)


def _note_gender_said(cid: int, raw: str, prof: object) -> None:
    """«Я - мужчина»: remembered, so the endings stay right (23.11.2026)."""
    m = _GENDER_SAID_RE.match(raw or "")
    if not m or not isinstance(prof, dict) or not prof:
        return
    g = "female" if m.group(1).lower() in ("женщина", "девушка") else "male"
    try:
        saved = db_store.mark_cycle_flag(cid, "gender_said", g)
        if isinstance(saved, dict):
            user_profiles[str(cid)] = saved
    except Exception as e:
        log.warning("gender not saved cid=%s: %s", cid, e)


def _tz_confirmed(prof: dict | None) -> bool:
    flags = prof.get("cycle_flags") if isinstance(prof, dict) else None
    return bool(isinstance(flags, dict) and flags.get("tz_set"))


def _confirm_timezone(cid: int, prof: dict, tz_name: str) -> None:
    """Save the zone she gave (city or Mini App) and stop guessing. A new zone never
    triggers a catch-up: today's slots that are already past on her real clock count as
    sent (21.11.2026: Anya finished onboarding at 19:26 «Moscow», opened the Mini App,
    her zone became UTC+7 = 23:29, and the 23:00 evening message came at once)."""
    old_tz = str(prof.get("timezone") or "")
    prof["timezone"] = tz_name
    flags = dict(prof.get("cycle_flags") or {}) if isinstance(prof.get("cycle_flags"), dict) else {}
    flags["tz_set"] = True
    prof["cycle_flags"] = flags
    patch: dict = {"timezone": tz_name, "cycle_flags": flags}
    if old_tz != tz_name:
        patch.update(_past_slots_today(prof, datetime.now(_zone_or_default(tz_name))))
        prof.update(patch)
    db_store.update_profile(cid, patch)
    user_profiles[str(cid)] = prof


def _past_slots_today(prof: dict, now_local: datetime) -> dict:
    """last_*_sent_date = today for the morning/evening times already past today."""
    out: dict = {}
    today = now_local.date().isoformat()
    now_min = now_local.hour * 60 + now_local.minute
    for field, key, default in (
        ("morning_time", "last_morning_sent_date", "09:30"),
        ("evening_time", "last_evening_sent_date", "21:00"),
    ):
        hm = _normalize_profile_hm(prof.get(field) or (prof.get("daily_time") if field == "morning_time" else None), default)
        h, m = map(int, hm.split(":"))
        if h * 60 + m <= now_min and str(prof.get(key) or "")[:10] != today:
            out[key] = today
    return out


async def _handle_city_timezone(update: Update, cid: int, raw: str, prof: dict | None) -> bool:
    """After onboarding said «по Москве, напиши свой город»: a short message that is just
    a city sets her time zone (21.11.2026). The times stay the same on her clock."""
    if not isinstance(prof, dict) or not prof:
        return False
    if cid in onboarding or not str(prof.get("main_goal") or "").strip():
        return False
    # a bare city once her zone is known may be about anything
    hit = None if _tz_confirmed(prof) else tz_guess.city_timezone(raw)
    if not hit:
        # «я живу в Томске», «у меня 11:08», «разница с Москвой 2 часа» (23.11.2026)
        hit = tz_guess.message_timezone(
            raw, datetime.now(timezone.utc), resolve_user_timezone(prof)
        )
    if not hit:
        return False
    tz_name, label = hit
    if tz_name == str(prof.get("timezone") or "") and _tz_confirmed(prof):
        return False
    prof["cycle_flags"] = {
        **(prof.get("cycle_flags") if isinstance(prof.get("cycle_flags"), dict) else {}),
        "tz_said_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    await asyncio.to_thread(_confirm_timezone, cid, prof, tz_name)
    log.info("timezone set from city cid=%s -> %s", cid, tz_name)
    if len(raw) > 45 or "?" in raw:
        return False  # there is more in the message: the chat answers, now with the right time
    mt = _normalize_profile_hm(prof.get("morning_time") or prof.get("daily_time"), "09:30")
    et = _normalize_profile_hm(prof.get("evening_time"), "21:00")
    if ui_lang(prof) == "ru":
        by = f"по времени {label}" if label else "по твоему времени"
        text = f"Поняла, теперь пишу {by}: утром в {mt}, вечером в {et} 🤍"
    else:
        text = f"Got it, I'll go by your local time now: mornings at {mt}, evenings at {et} 🤍"
    _append_history_turn(cid, raw, text)
    await _bot_reply(update.message, text)
    return True


def _age_blocked(prof: dict | None) -> bool:
    flags = prof.get("cycle_flags") if isinstance(prof, dict) else None
    return bool(isinstance(flags, dict) and flags.get("ob_age_no"))


async def _handle_under_18(update: Update, cid: int, raw: str, prof: dict | None) -> bool:
    """No 18+ buttons since 21.11.2026: someone who says she is under 18 gets the polite
    stop (as the old "under 18" button did) and no more morning/evening messages.
    "мне есть 18" afterwards lifts it, in case we misread."""
    blocked = _age_blocked(prof)
    if blocked and safety.detect_adult(raw):
        flags = dict((prof or {}).get("cycle_flags") or {})
        flags.pop("ob_age_no", None)
        await asyncio.to_thread(
            db_store.update_profile, cid, {"cycle_flags": flags, "daily_enabled": True}
        )
        if isinstance(prof, dict):
            prof["cycle_flags"] = flags
            prof["daily_enabled"] = True
        _funnel_marked.get(cid, set()).discard("ob_age_no")
        return False
    if not blocked and not safety.detect_minor(raw):
        return False
    lang = _user_lang(prof if isinstance(prof, dict) else None, update)
    if not blocked:
        log.info("under 18 said cid=%s", cid)
        st = onboarding.get(cid)
        if isinstance(st, dict):
            onboarding[cid] = {**st, "age_ok": False, "age_blocked": True, "src_ask": False}
        try:
            await asyncio.to_thread(db_store.mark_cycle_flag, cid, "ob_age_no")
            await asyncio.to_thread(db_store.update_profile, cid, {"daily_enabled": False})
        except Exception as e:
            log.warning("under 18 flag not saved cid=%s: %s", cid, e)
        if isinstance(prof, dict):
            cf = dict(prof.get("cycle_flags") or {})
            cf["ob_age_no"] = True
            prof["cycle_flags"] = cf
            prof["daily_enabled"] = False
    await _bot_reply(update.message, ob.age_reply_text("under", lang))
    return True


def _note_name_said(cid: int, raw: str, prof: dict | None) -> None:
    """«Меня зовут Катя» from someone whose name Space never understood."""
    if not isinstance(prof, dict) or not str(prof.get("main_goal") or "").strip():
        return
    if names.real_name(prof.get("name")):
        return
    new = names.said(raw)
    if not new:
        return
    try:
        updated = db_store.update_profile(cid, {"name": new})
    except Exception as e:
        log.warning("name not saved cid=%s: %s", cid, e)
        return
    prof["name"] = new
    if isinstance(updated, dict):
        user_profiles[str(cid)] = updated


_ED_GOAL_STEPS = frozenset({ob.OB_VISION, ob.OB_VISION_DIALOG, OB_GOAL_DIALOG, ob.OB_GOAL_12W, ob.OB_WEEKLY_TACTICS})


async def _handle_eating_disorder_signs(update: Update, cid: int, raw: str, prof: dict | None) -> bool:
    """Eating-disorder signs, any goal (21.11.2026): a vetted reply instead of a model one,
    once a day; then the chat model carries on under ED_RULE. During the goal steps of
    onboarding a named height / weight / target is checked too (BMI < 18.5, > 1% a week)."""
    lang = _user_lang(prof, update)
    st = onboarding.get(cid) if isinstance(onboarding.get(cid), dict) else None
    kind = ed_guard.detect(raw)
    body: dict = {}
    if not kind and st is not None and int(st.get("step") or -1) in _ED_GOAL_STEPS:
        body = {**(st.get("body") or {}), **ed_guard.parse_body(raw)}
        if body:
            st["body"] = body
        concern = ed_guard.weight_goal_concern(body)
        if concern and st.get("ed_goal") != concern:
            st["ed_goal"] = concern
            kind = concern
    if not kind:
        return False
    if kind in ("signs", "acute") and not ed_guard.should_reply(cid):
        return False  # answered today already: the chat model goes on, with the ED rule
    log.warning("eating-disorder signs cid=%s kind=%s", cid, kind)  # no text in logs
    if isinstance(prof, dict) and prof:  # no profile yet: a flag write would create one
        try:
            await asyncio.to_thread(db_store.mark_cycle_flag, cid, "ed_signs")
        except Exception as e:
            log.warning("ed flag not saved cid=%s: %s", cid, e)
    text = ed_guard.reply(kind, lang, body)
    _append_history_turn(cid, raw, text)
    await _bot_reply(update.message, text)
    return True


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message or not update.message.text:
        return
    cid = update.effective_chat.id
    raw = update.message.text.strip()
    if not raw:
        return

    _restore_cid_flow(cid)

    reply_ctx = _reply_context_from_message(update.message)

    prof_early = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    if isinstance(prof_early, dict):
        _touch_user_message_date(cid, prof_early)
        flags_early = prof_early.get("cycle_flags")
        if isinstance(flags_early, dict):
            safety.restore_crisis(cid, flags_early.get("crisis_at"))

    if safety.detect_crisis(raw):
        # Before onboarding and chat: a crisis message gets vetted text, not a model reply.
        await _handle_crisis_message(update, cid, raw, prof_early)
        return

    if await _handle_under_18(update, cid, raw, prof_early):
        return

    if await _handle_eating_disorder_signs(update, cid, raw, prof_early):
        return

    if await _handle_language_switch(update, cid, raw, prof_early):
        return

    _note_gender_said(cid, raw, prof_early)
    _note_name_said(cid, raw, prof_early)

    if await _handle_city_timezone(update, cid, raw, prof_early):
        return

    if await _lava_handle_text(update, cid, raw, prof_early):
        return

    st_ob = onboarding.get(cid)
    if (
        isinstance(prof_early, dict)
        and str(prof_early.get("main_goal") or "").strip()
        and cid in pending_morning
    ):
        # Reply to the morning message — do not keep or resume onboarding beside it.
        _drop_parallel_onboarding_if_goal_set(cid, prof_early)
        st_ob = None
    if isinstance(st_ob, dict):
        if await _try_handle_change_12w_choice(
            update, context, raw, st_ob, prof_early
        ):
            return
        if _in_onboarding_goal_flow(cid) and ob.user_wants_onboarding_pause(raw):
            await _exit_onboarding_pause(
                update,
                cid,
                raw,
                prof_early if isinstance(prof_early, dict) else {},
            )
            return

    if _user_in_active_flow(cid):
        prof_escape = prof_early if isinstance(prof_early, dict) else {}
        if await _try_flow_escape(update, cid, raw, prof_escape):
            return

    st_ob = onboarding.get(cid)
    if (
        isinstance(st_ob, dict)
        and int(st_ob.get("step") or 0) == ob.OB_RETURNING
        and states_new_goal(raw)
    ):
        # "Update profile or just talk?" answered with the goal itself: take it in chat
        # (goal card + new 12-week cycle) instead of restarting the onboarding interview.
        onboarding.pop(cid, None)
        st_ob = None
    if st_ob is not None:
        await handle_onboarding_turn(update, context, raw)
        return

    prof_check = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    morning_reply_with_goal = (
        isinstance(prof_check, dict)
        and str(prof_check.get("main_goal") or "").strip()
        and cid in pending_morning
    )
    has_main_goal = isinstance(prof_check, dict) and bool(
        str(prof_check.get("main_goal") or "").strip()
    )
    if (
        isinstance(prof_check, dict)
        and not morning_reply_with_goal
        and not has_main_goal
        and not ob.onboarding_resume_held(cid)
        and not ob.profile_onboarding_complete(prof_check)
    ):
        user_profiles[str(cid)] = prof_check
        name = str(prof_check.get("name") or "").strip()
        if not name and update.effective_user:
            name = str(update.effective_user.first_name or "").strip()
        lang = _user_lang(prof_check, update)
        kind = ob.start_resume_incomplete_onboarding(
            onboarding, cid, prof_check, lang
        )
        if kind == "vision":
            model_names = context.bot_data.get("claude_model_names") or []
            opening = await ob.kickoff_vision_opening(
                onboarding, cid, name, lang, model_names, profile=prof_check
            )
            await _bot_reply(
                update.message,
                opening,
            )
        elif kind == "weekly":
            await _bot_reply(
                update.message,
                ob.ob_text("profile_incomplete_reonboard", lang, name=name),
            )
            await _bot_reply(update.message, ob.ob_text("main_to_weekly", lang))
            await ob._start_weekly_tactics_dialog(
                update.message,
                onboarding[cid],
                context.bot_data.get("claude_model_names") or [],
            )
        elif kind == "morning":
            await _bot_reply(
                update.message,
                ob.ob_text("profile_incomplete_reonboard", lang, name=name),
            )
            await _bot_reply(
                update.message,
                ob.morning_time_question(lang),
            )
        else:
            await _bot_reply(
                update.message,
                ob.ob_text("returning_hint", lang),
            )
        return

    if not user_profiles.get(str(cid)) and not ob.onboarding_resume_held(cid):
        lang = (update.effective_user.language_code if update.effective_user else None) or "en"
        ob.start_new_onboarding(onboarding, cid, lang)
        await _bot_reply(
            update.message,
            ob.get_greeting_new(lang),
            reply_markup=_name_kb(update, lang),
        )
        return

    prof_raw = user_profiles.get(str(cid))
    prof_d = prof_raw if isinstance(prof_raw, dict) else None
    if prof_d:
        prof_d = _sync_profile_language_code(cid, update, prof_d) or prof_d
        _touch_streak_for_activity(cid, prof_d)
        _touch_user_message_date(cid, prof_d)
    else:
        prof_touch = user_profiles.get(str(cid)) or db_store.get_profile(cid)
        if isinstance(prof_touch, dict):
            _touch_user_message_date(cid, prof_touch)

    prof_access = prof_d or user_profiles.get(str(cid)) or db_store.get_profile(cid)
    if isinstance(prof_access, dict):
        user_profiles[str(cid)] = prof_access
        if await _survey_take_text(update, cid, prof_access, raw):
            return
        if await _reply_subscription_paywall_if_needed(update, cid, prof_access, raw):
            return

    model_chain: list[str] = context.bot_data.get("claude_model_names") or []

    morning_state = pending_morning.get(cid)
    if isinstance(morning_state, dict):
        if morning_state.get("awaiting_reminder"):
            raw_lower = raw.strip().lower()
            task_title = str(morning_state.get("task") or "").strip()
            prof_rem = prof_d or _resolve_user_profile(str(cid)) or {}

            if _user_declined(raw_lower):
                pending_morning.pop(cid, None)
                lang = ui_lang(prof_rem)
                if task_title and prof_rem and model_chain:
                    async with typing_while(context.bot, cid):
                        followup = await _task_day_followup_text(
                            cid,
                            prof_rem,
                            model_chain,
                            task_title,
                            reminder_declined=True,
                        )
                    msg = f"{ui_text('ok_short', lang)}\n\n{followup}"
                else:
                    msg = ui_text("ok_short", lang)
                await _bot_reply(update.message, msg)
                _append_history_turn(cid, raw, msg)
                return

            now_rem = datetime.now(
                _zone_or_default(_profile_timezone_name(prof_rem))
            )
            parsed = _midday_hhmm(raw)
            if not parsed and _asks_current_time(raw):
                msg = ui_text(
                    "reminder_now_time",
                    profile=prof_rem,
                    now=now_rem.strftime("%H:%M"),
                    time=_suggest_reminder_time(now_rem),
                )
                await _bot_reply(update.message, msg)
                _append_history_turn(cid, raw, msg)
                return
            if parsed and parsed <= now_rem.strftime("%H:%M"):
                msg = ui_text(
                    "reminder_time_passed",
                    profile=prof_rem,
                    time=parsed,
                    now=now_rem.strftime("%H:%M"),
                    suggest=_suggest_reminder_time(now_rem),
                )
                await _bot_reply(update.message, msg)
                _append_history_turn(cid, raw, msg)
                return
            if parsed:
                pending_morning.pop(cid, None)
                task_title = task_title or ui_text(
                    "task_default_title", profile=prof_rem
                )
                tz_name = _profile_timezone_name(prof_rem)
                tz = _zone_or_default(tz_name)
                today = datetime.now(tz).strftime("%Y-%m-%d")
                try:
                    _create_task_from_payload(
                        cid,
                        prof_rem,
                        {
                            "title": task_title[:200],
                            "date": today,
                            "time": parsed,
                            "timezone": tz_name,
                            "repeat": "none",
                        },
                    )
                    ack = ui_text(
                        "reminder_at", profile=prof_rem, time=parsed
                    )
                    if model_chain:
                        async with typing_while(context.bot, cid):
                            followup = await _task_day_followup_text(
                                cid,
                                prof_rem,
                                model_chain,
                                task_title,
                                reminder_time=parsed,
                            )
                        msg = f"{ack}\n\n{followup}"
                    else:
                        msg = ack
                    await _bot_reply(update.message, msg)
                    _append_history_turn(cid, raw, msg)
                except Exception as e:
                    log.warning("midday reminder create failed: %s", e)
                    await _bot_reply(
                        update.message,
                        ui_text("reminder_save_failed", profile=prof_rem),
                    )
                return

            await _bot_reply(
                update.message,
                ui_text("reminder_time_prompt", profile=prof_rem),
            )
            return

        morning_text = _pending_morning_text(morning_state)
        if morning_text and prof_d:
            if model_chain:
                classified = await _classify_morning_user_reply(
                    cid, prof_d, raw, model_chain, morning_text, morning_state
                )
                pending_morning.pop(cid, None)
                reply_type = str(classified.get("type") or "chat").lower()
                saved_task: str | None = None
                if reply_type == "confirm":
                    carried = (
                        _yesterday_unfinished_task(cid, prof_d)
                        or str(morning_state.get("task") or "").strip()
                    )
                    # "Ок" confirms only a task the morning message actually named.
                    if carried and _mentions_task(morning_text, carried):
                        saved_task = _commit_morning_task(cid, prof_d, carried)
                    else:
                        log.info("morning confirm skipped: task not in morning text cid=%s", cid)
                elif reply_type == "new_task" and _not_a_task_reply(raw):
                    log.info("morning new_task skipped cid=%s: request, question or other day", cid)
                elif reply_type == "new_task":
                    weekly = str(prof_d.get("weekly_goal") or "").strip()
                    task = _sanitize_today_task(
                        str(classified.get("task") or "").strip(),
                        weekly_goal=weekly,
                    )
                    if task:
                        saved_task = _commit_morning_task(cid, prof_d, task)
                if saved_task:
                    msg = ui_text(
                        "task_saved_today", profile=prof_d, task=saved_task
                    )
                    await _bot_reply(update.message, msg)
                    _append_history_turn(cid, raw, msg)
                    asyncio.create_task(
                        _ask_midday_reminder(context.bot, cid, prof_d, saved_task)
                    )
                    return
                # chat or no task to save — continue normal conversation
            else:
                pending_morning.pop(cid, None)

    if cid in pending_natural_reminder and prof_d:
        if not _looks_like_reminder_command(raw):
            user_title = raw.strip()
            if user_title and len(user_title) <= 500:
                base = dict(pending_natural_reminder.pop(cid))
                base["title"] = user_title[:500]
                try:
                    task = _create_task_from_payload(cid, prof_d, base)
                except ValueError:
                    await _bot_reply(
                        update.message,
                        ui_text("reminder_save_check", profile=prof_d),
                    )
                    return
                msg = _reminder_created_message(task, prof_d)
                await _bot_reply(update.message, msg)
                _append_history_turn(cid, raw, msg)
                return
        else:
            pending_natural_reminder.pop(cid, None)

    if prof_d and await _try_handle_natural_reminder(
        cid, prof_d, raw, update.message
    ):
        return

    if prof_d and (
        _user_says_already_morning(raw) or _looks_like_waiting_for_task(raw)
    ):
        tz_name = _profile_timezone_name(prof_d)
        now_local = datetime.now(_zone_or_default(tz_name))
        today = now_local.strftime("%Y-%m-%d")
        morning_sent = _daily_slot_sent_today(
            prof_d, "last_morning_sent_date", today
        )
        if not morning_sent and (
            _user_says_already_morning(raw)
            or _morning_slot_due_now(prof_d, now_local)
        ):
            onboarding.pop(cid, None)
            sent = await _deliver_scheduled_morning(
                context.bot,
                cid,
                prof_d,
                model_chain,
                today=today,
                user_profiles=user_profiles,
                force=True,
            )
            if sent:
                prof_d = user_profiles.get(str(cid)) or prof_d
                _append_history_turn(cid, raw, "[morning sent on user request]")
                return
        morning_state = pending_morning.get(cid)
        if isinstance(morning_state, dict) and _pending_morning_text(morning_state):
            nudge = ui_text("task_pick_nudge", profile=prof_d)
            await _bot_reply(update.message, nudge)
            _append_history_turn(cid, raw, nudge)
            return

    if _looks_like_reminder_capability_question(raw):
        prof_raw = user_profiles.get(str(cid))
        prof_d = prof_raw if isinstance(prof_raw, dict) else None
        reply = _reminder_capability_reply(prof_d)
        _append_history_turn(cid, raw, reply)
        await _bot_reply(update.message, reply)
        return

    model_names: list[str] = context.bot_data["claude_model_names"]

    if prof_d:
        if _wants_to_change_weekly_goal(raw):
            await ob.kickoff_change_weekly_dialog(
                context.bot, cid, prof_d, onboarding, model_names
            )
            return
        if _wants_to_change_12w_goal(raw):
            opening = ob.start_change_12w(
                onboarding, cid, prof_d, list(histories.get(cid) or [])
            )
            await _bot_reply(update.message, opening)
            _append_history_turn(cid, raw, opening)
            return

    if cid in pending_evening:
        pe_state = pending_evening.setdefault(cid, {})
        if pe_state.get("replied"):
            return
        pe_state["replied"] = True
        try:
            prof_evening = prof_d or _resolve_user_profile(str(cid)) or {}
            reply = await _handle_evening_reply(
                cid, raw, prof_evening, model_names, reply_context=reply_ctx
            )
            _append_history_turn(cid, raw, reply)
            await _bot_reply(update.message, reply)
        finally:
            pe_state.pop("replied", None)
        return

    if _is_gotovo_message(raw):
        tid_key = last_reminder_task_id.get(cid)
        if tid_key and _mark_task_done_by_id(tid_key, cid):
            last_reminder_task_id.pop(cid, None)
            msg = ui_text("gotovo_done", profile=prof_d)
            await _bot_reply(update.message, msg)
            _append_history_turn(cid, raw, msg)
            return
        msg = ui_text("gotovo_hint", profile=prof_d)
        await _bot_reply(update.message, msg)
        _append_history_turn(cid, raw, msg)
        return

    # Restore history from Supabase if not in memory.
    if cid not in histories or not histories[cid]:
        try:
            loaded = await asyncio.to_thread(db_store.load_history, cid, 20)
            if loaded:
                histories[cid] = loaded
                log.info("Restored %d history turns for cid=%s", len(loaded), cid)
        except Exception as e:
            log.warning("load_history failed cid=%s: %s", cid, e)

    log.info("incoming text chat_id=%s len=%s", cid, len(raw))

    try:
        async with typing_while(context.bot, cid):
            reply = await _coach_reply(
                cid, raw, model_names, reply_context=reply_ctx
            )
    except Exception as e:
        log.exception("Claude error: %s", e)
        if safety.in_crisis_window(cid) or safety.detect_distress(raw):
            # The model is down, but someone in a bad state still gets a human answer.
            await update.message.reply_text(
                safety.crisis_reply(_user_lang(prof_d or None, update), repeat=True)
            )
            return
        key = "claude_quota" if isinstance(e, anthropic.RateLimitError) else "claude_error"
        await _bot_reply(update.message, ui_text(key, profile=prof_d))
        return

    prof_for_turn = prof_d or _resolve_user_profile(str(cid)) or {}
    if isinstance(prof_for_turn, dict) and prof_for_turn:
        await _save_conversation_turn(cid, prof_for_turn, raw, reply)
    await _bot_reply(update.message, reply)
    if prof_d:
        await _try_save_task_from_message(cid, reply, raw, prof_d)
        future_task = _extract_future_task(raw)
        if future_task:
            _save_tomorrows_task(cid, prof_d, future_task)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.message or not update.message.photo:
        return
    cid = update.effective_chat.id
    msg = update.message

    _restore_cid_flow(cid)
    st_ob = onboarding.get(cid)
    prof_ob = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    ob_lang = ui_lang(prof_ob if isinstance(prof_ob, dict) else None)
    if not isinstance(prof_ob, dict) and update.effective_user:
        ob_lang = ui_lang({"language_code": update.effective_user.language_code or "en"})
    if st_ob is not None and int(st_ob.get("step") or 0) > 0:
        hint = ui_text("onboard_text_only_photo", lang=ob_lang)
        question = ob.last_pending_question(st_ob if isinstance(st_ob, dict) else None)
        if question:
            hint = f"{hint}\n\n{question}"
        await _bot_reply(msg, hint)
        return

    if not user_profiles.get(str(cid)):
        try:
            existing = db_store.get_profile(cid)
        except db_store.ProfileReadError:
            existing = None
        if isinstance(existing, dict):
            user_profiles[str(cid)] = existing
        else:
            lang = (update.effective_user.language_code if update.effective_user else None) or "en"
            ob.start_new_onboarding(onboarding, cid, lang)
            await _bot_reply(
                msg,
                ob.get_greeting_new(lang),
                reply_markup=_name_kb(update, lang),
            )
            return

    prof_photo = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    if isinstance(prof_photo, dict):
        user_profiles[str(cid)] = prof_photo
        _touch_streak_for_activity(cid, prof_photo)
        _touch_user_message_date(cid, prof_photo)
        if await _reply_subscription_paywall_if_needed(
            update, cid, prof_photo, msg.caption or ""
        ):
            return

    model_names: list[str] = context.bot_data["claude_model_names"]
    photo_lang = ui_lang(prof_photo if isinstance(prof_photo, dict) else None)
    caption = (msg.caption or "").strip() or ui_text(
        "photo_default_caption", lang=photo_lang
    )

    log.info("incoming photo chat_id=%s caption_len=%s", cid, len(caption))

    try:
        tg_file = await context.bot.get_file(msg.photo[-1].file_id)
        photo_bytes = await tg_file.download_as_bytearray()
        photo_b64 = base64.b64encode(photo_bytes).decode()
        reply_ctx = _reply_context_from_message(msg)
        async with typing_while(context.bot, cid):
            reply = await _coach_reply_photo(
                cid, photo_b64, caption, model_names, reply_context=reply_ctx
            )
    except anthropic.RateLimitError:
        log.exception("Claude quota exhausted (photo)")
        await _bot_reply(
            msg,
            ui_text("claude_quota_short", profile=prof_photo if isinstance(prof_photo, dict) else None),
        )
        return
    except Exception:
        log.exception("Photo reply failed chat_id=%s", cid)
        await _bot_reply(
            msg,
            ui_text("photo_parse_failed", profile=prof_photo if isinstance(prof_photo, dict) else None),
        )
        return

    await _bot_reply(msg, reply)
    prof_reply = user_profiles.get(str(cid))
    if isinstance(prof_reply, dict):
        await _try_save_task_from_message(cid, reply, caption, prof_reply)


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_chat or not update.effective_message:
        return
    cid = update.effective_chat.id
    prof_voice = user_profiles.get(str(cid)) or db_store.get_profile(cid)
    voice_lang = ui_lang(prof_voice if isinstance(prof_voice, dict) else None)
    if not isinstance(prof_voice, dict) and update.effective_user:
        voice_lang = ui_lang({"language_code": update.effective_user.language_code or "en"})
    if isinstance(prof_voice, dict):
        _touch_user_message_date(cid, prof_voice)
    _restore_cid_flow(cid)
    st_ob = onboarding.get(cid)
    if st_ob and int(st_ob.get("step") or 0) > 0:
        hint = ui_text("onboard_text_only_voice", lang=voice_lang)
        question = ob.last_pending_question(st_ob if isinstance(st_ob, dict) else None)
        if question:
            hint = f"{hint}\n\n{question}"
        await _bot_reply(update.effective_message, hint)
        return
    if isinstance(prof_voice, dict):
        if await _reply_subscription_paywall_if_needed(
            update, cid, prof_voice
        ):
            return
    await _bot_reply(
        update.effective_message,
        ui_text("voice_not_supported", lang=voice_lang),
    )


# --------------------------- FastAPI server for Railway / Mini App ---------------------------

_DEFAULT_MINI_APP_URL = "https://spice-space.vercel.app"


def _public_base_url() -> str:
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if domain:
        return f"https://{domain}".rstrip("/")
    explicit = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    return ""


def _mini_app_url() -> str:
    """URL Telegram Mini App: /webapp на Railway или MINI_APP_URL (Vercel)."""
    if (WEBAPP_DIR / "index.html").is_file():
        base = _public_base_url()
        if base:
            return f"{base}/webapp"
    raw = (os.getenv("MINI_APP_URL") or "").strip()
    return (raw or _DEFAULT_MINI_APP_URL).rstrip("/")


def _allowed_origins() -> set[str]:
    default = (
        "https://spice-space.vercel.app,"
        "http://localhost:5173,"
        "http://localhost:3000"
    )
    raw = (os.getenv("MINIAPP_ORIGINS") or default).strip() or default
    origins = {x.strip() for x in raw.split(",") if x.strip()}
    origins.add("https://spice-space.vercel.app")
    base = _public_base_url()
    if base:
        origins.add(base)
    return origins


def _extract_init_data(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("tma "):
        return auth[len("tma "):].strip()
    return (request.query_params.get("initData") or "").strip()


def _validate_init_data(init_data: str, max_age_seconds: int = 24 * 60 * 60) -> dict | None:
    if not init_data:
        return None

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        return None

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
    except ValueError:
        return None

    received_hash = pairs.pop("hash", "")
    if not received_hash:
        return None

    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()

    def _matches(fields: dict) -> bool:
        data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields.keys()))
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(calculated, received_hash)

    # Telegram signs every field except hash; newer clients add "signature", which belongs
    # in the check string. Older code dropped it, so both forms are accepted (both need the token).
    without_signature = {k: v for k, v in pairs.items() if k != "signature"}
    if not (_matches(pairs) or ("signature" in pairs and _matches(without_signature))):
        log.warning("initData rejected: bad hash (fields=%s)", ",".join(sorted(pairs)))
        return None

    auth_date_str = pairs.get("auth_date", "")
    try:
        auth_date = int(auth_date_str)
        if (datetime.now().timestamp() - auth_date) > max_age_seconds:
            return None
    except (ValueError, TypeError):
        return None

    user_raw = pairs.get("user", "")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except (json.JSONDecodeError, ValueError):
        return None


def _short_task_title(text: str) -> str:
    line = (text or "").strip().split("\n")[0].strip()
    if len(line) > 140:
        return line[:137] + "…"
    return line


def _normalize_goal_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _task_equals_weekly_goal(task: str, weekly_goal: str) -> bool:
    a = _normalize_goal_text(task)
    b = _normalize_goal_text(weekly_goal)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 12 and len(b) >= 12 and (a in b or b in a):
        return True
    return False


def _extract_morning_task_options(text: str) -> list[str]:
    raw = text or ""
    m = re.search(
        r"сегодня можно:\s*(.+?)(?:\.\s*что берёшь|\?\s*что берёшь|\.\s*$)",
        raw,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        m = re.search(
            r"today you can:\s*(.+?)(?:\.\s*what do you|\?\s*what do you|\.\s*$)",
            raw,
            re.IGNORECASE | re.DOTALL,
        )
    if not m:
        return []
    blob = m.group(1).strip().rstrip(".")
    return [p.strip() for p in re.split(r"\s*/\s*", blob) if p.strip()][:3]


def _today_task_options_fallback(profile: dict) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    weekly = str(profile.get("weekly_goal") or "").strip() or (
        "твоя цель на неделю" if ru else "your goal this week"
    )
    if ru:
        return (
            f"Цель на неделю записана 💚\n\n"
            f"Сегодня можно: сделать первый шаг к «{weekly}» / "
            f"выбрать одно конкретное действие на сегодня / "
            f"написать свой вариант. Что берёшь?"
        )
    return (
        f"Weekly goal saved 💚\n\n"
        f"Today you can: take the first step toward «{weekly}» / "
        f"pick one concrete action for today / "
        f"suggest your own. What do you pick?"
    )


async def _today_task_options_message_text(
    profile: dict,
    model_names: list[str],
) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    na = "не указана" if ru else "not specified"
    main_goal = str(
        profile.get("main_goal") or profile.get("final_goal") or ""
    ).strip() or na
    weekly_goal = str(profile.get("weekly_goal") or "").strip() or main_goal
    time_per_day = _format_time_per_day_for_prompt(profile)
    prompt = today_task_options_prompt(lang).format(
        weekly_goal=weekly_goal,
        main_goal=main_goal,
        time_per_day=time_per_day,
    )
    system = prepend_user_time(
        profile,
        (
            "Ты — Спейс. Коротко, тепло, без markdown."
            if ru
            else "You are Space. Short, warm, no markdown."
        ) + "\n\n" + safety.medical_rule(lang),
    )
    if not ru:
        system = (
            "CRITICAL: Write ONLY in English. Not a single Russian word.\n\n"
        ) + system

    def call() -> str:
        for mid in model_names:
            try:
                text = sanitize_bot_reply(
                    claude_generate(
                        mid,
                        [{"role": "user", "content": prompt}],
                        system=refresh_user_time_in_system(profile, system),
                        max_tokens=280,
                        lang=lang,
                        feature="today_task_options",
                    )
                ).strip()
                low = text.lower()
                if text and (
                    "сегодня можно:" in low or "today you can:" in low
                ):
                    return text
            except Exception as e:
                log.warning("today_task_options %s: %s", mid, e)
        return _today_task_options_fallback(profile)

    return await asyncio.to_thread(call)


async def _generate_today_task(profile: dict, model_names: list[str]) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    na = "не указана" if ru else "not set"
    weekly_goal = str(profile.get("weekly_goal") or "").strip() or na
    main_goal = str(
        profile.get("main_goal") or profile.get("final_goal") or ""
    ).strip() or na
    time_per_day = _format_time_per_day_for_prompt(profile)
    prompt = today_task_prompt(lang).format(
        weekly_goal=weekly_goal,
        main_goal=main_goal,
        time_per_day=time_per_day,
    )
    system_body = (
        "Верни только задачу на сегодня."
        if ru
        else "Return only today's task. Write in English only."
    )
    system = prepend_user_time(profile, f"{system_body}\n\n{safety.medical_rule(lang)}")
    if not ru:
        system = "CRITICAL: Write ONLY in English.\n\n" + system

    def call() -> str:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": prompt}],
                    system=refresh_user_time_in_system(profile, system),
                    max_tokens=120,
                    lang=lang,
                    feature="today_task",
                ).strip()
                if text:
                    return text.strip().strip('"')[:140]
            except Exception as e:
                log.warning("generate_today_task %s: %s", mid, e)
        return ""

    return await asyncio.to_thread(call)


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
    return text[:2000]


def _pick_morning_task_from_reply(raw: str, morning_text: str) -> str:
    options = _extract_morning_task_options(morning_text)
    if options:
        picked = _pick_weekly_tactic_from_reply(raw, " / ".join(options))
        if picked:
            return picked
    return raw.strip()[:2000]


def _save_today_task_choice(
    chat_id: int,
    profile: dict,
    task: str,
) -> None:
    save_daily_task(chat_id, profile, task, source="morning_flow")


def _pending_morning_text(state: object | None) -> str:
    if isinstance(state, dict):
        return str(state.get("text") or "")
    if isinstance(state, str):
        return state
    return ""


def _recent_dialog_snippet(chat_id: int, *, ru: bool, max_turns: int = 10) -> str:
    user_l = "Она" if ru else "User"
    space_l = "Спейс" if ru else "Space"
    lines: list[str] = []
    for turn in (histories.get(chat_id, []) or [])[-max_turns:]:
        role = turn.get("role")
        content = turn.get("content") or (turn.get("parts") or [""])[0]
        text = str(content or "").strip()
        if not text:
            continue
        who = user_l if role == "user" else space_l
        lines.append(f"{who}: {text[:300]}")
    return "\n".join(lines) if lines else ("пока мало контекста" if ru else "little context yet")


def _task_day_followup_fallback(profile: dict, today_task: str) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    task = (today_task or "").strip() or ("задачу" if ru else "the task")
    if ru:
        return (
            f"Про «{task}» — с чего начнёшь? "
            f"Расскажи вслух, помогу разложить по шагам 💚"
        )
    return (
        f"About «{task}» — where will you start? "
        f"Talk me through it, I'll help you break it down 💚"
    )


def _task_followup_situation(
    profile: dict,
    *,
    reminder_declined: bool = False,
    reminder_time: str | None = None,
) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    if reminder_declined:
        return (
            "Спейс спросила «Напомнить про задачу днём?» — пользователь ответила «нет». "
            "Это отказ только от напоминания, задача на сегодня остаётся в силе."
            if ru
            else (
                "Space asked «Remind you about the task during the day?» — user said «no». "
                "That's only declining the reminder; today's task still stands."
            )
        )
    if reminder_time:
        return (
            f"Пользователь записала напоминание на {reminder_time}. Задача на сегодня в силе."
            if ru
            else f"User set a reminder for {reminder_time}. Today's task still stands."
        )
    return (
        "Задача на сегодня только что зафиксирована."
        if ru
        else "Today's task was just saved."
    )


async def _task_day_followup_text(
    chat_id: int,
    profile: dict,
    model_names: list[str],
    today_task: str,
    *,
    reminder_declined: bool = False,
    reminder_time: str | None = None,
) -> str:
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    weekly_goal = str(profile.get("weekly_goal") or "").strip() or (
        "не указана" if ru else "not specified"
    )
    prompt = post_task_followup_prompt(lang).format(
        today_task=(today_task or "").strip() or ("не указана" if ru else "not set"),
        weekly_goal=weekly_goal,
        situation=_task_followup_situation(
            profile,
            reminder_declined=reminder_declined,
            reminder_time=reminder_time,
        ),
        recent_dialog=_recent_dialog_snippet(chat_id, ru=ru, max_turns=8),
    )
    system = prepend_user_time(
        profile,
        (
            "Ты — Спейс. Коротко, тепло, без markdown."
            if ru
            else "You are Space. Short, warm, no markdown."
        ) + "\n\n" + safety.medical_rule(lang),
    )
    if not ru:
        system = (
            "CRITICAL: Write ONLY in English. Not a single Russian word.\n\n"
        ) + system

    def call() -> str:
        for mid in model_names:
            try:
                text = sanitize_bot_reply(
                    claude_generate(
                        mid,
                        [{"role": "user", "content": prompt}],
                        system=refresh_user_time_in_system(profile, system),
                        max_tokens=200,
                        lang=lang,
                        feature="task_followup",
                    )
                ).strip()
                if text:
                    return text
            except Exception as e:
                log.warning("task_day_followup %s: %s", mid, e)
        return _task_day_followup_fallback(profile, today_task)

    return await asyncio.to_thread(call)


_ASKS_TIME_MARKERS = (
    "сколько сейчас врем", "сколько времени", "который час", "котор час",
    "сколько у меня врем", "what time", "time is it",
)


def _midday_hhmm(raw: str) -> str | None:
    """A time as the answer to «во сколько напомнить?»: 12:30, «напомни в 12-30», «в 15», «16»."""
    hit = _extract_hhmm_from_text(raw) or _parse_daily_time(raw.strip())
    if hit:
        return hit
    m = re.fullmatch(
        r"(?:напомни(?:\s+мне)?[\s,]*)?(?:в\s+)?(\d{1,2})(?:[-\sч]+(\d{2}))?\s*(?:час\w*)?(?:\s*(утра|дня|вечера))?",
        (raw or "").strip().lower().rstrip(".!"),
    )
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) in ("дня", "вечера") and h < 12:
        h += 12
    return f"{h:02d}:{mi:02d}" if h <= 23 and mi <= 59 else None


def _asks_current_time(raw: str) -> bool:
    low = (raw or "").lower().replace("ё", "е")
    return any(m in low for m in _ASKS_TIME_MARKERS)


def _suggest_reminder_time(now_local: datetime) -> str:
    """A sensible example time: 14:00 in the morning, else ~2 hours from now."""
    if now_local.hour < 12:
        return "14:00"
    hour = min(now_local.hour + 2, 23)
    return f"{hour:02d}:00"


def _reminder_ask_text(profile: dict, now_local: datetime) -> str:
    if now_local.hour < 12:
        return ui_text("midday_reminder_ask", profile=profile)
    return ui_text(
        "later_reminder_ask", profile=profile, time=_suggest_reminder_time(now_local)
    )


async def _ask_midday_reminder(bot, chat_id: int, profile: dict, task: str) -> None:
    """Ask user if they want a reminder for today's task (wording fits the hour)."""
    await asyncio.sleep(1)
    now_local = datetime.now(_zone_or_default(_profile_timezone_name(profile)))
    if now_local.hour >= 21:
        return
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=_reminder_ask_text(profile, now_local),
        )
    except Exception as e:
        log.warning("midday reminder ask failed cid=%s: %s", chat_id, e)
        return
    pending_morning[chat_id] = {"task": task, "awaiting_reminder": True}


def _not_a_task_reply(raw: str) -> bool:
    """Never «Записала - на сегодня» for a question, a request to Space or another day."""
    low = (raw or "").lower().replace("ё", "е")
    return bool(
        "?" in low
        or re.search(r"(?<!\w)(завтра|послезавтра|вчера|tomorrow|yesterday)(?!\w)", low)
        or re.search(
            r"(?<!\w)(составь|составить (?:мне |план|меню)|напиши|распиши|подскажи|посоветуй|"
            r"предложи|давай нач\w+|давай с)(?!\w)", low,
        )
    )


def _yesterday_unfinished_task(chat_id: int, profile: dict) -> str:
    yesterday_date = _profile_local_date(profile) - timedelta(days=1)
    yesterday = db_store.get_daily_summary(chat_id, yesterday_date) or {}
    if yesterday.get("completed") is True:
        return ""
    return str(yesterday.get("task") or "").strip()


def _parse_morning_reply_json(text: str) -> dict | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("type"):
            return data
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        if isinstance(data, dict) and data.get("type"):
            return data
    except json.JSONDecodeError:
        return None
    return None


async def _classify_morning_user_reply(
    chat_id: int,
    profile: dict,
    user_text: str,
    model_names: list[str],
    morning_text: str,
    morning_state: dict,
) -> dict:
    raw = (user_text or "").strip()
    lang = str(profile.get("language_code") or "en")
    ru = lang.lower().startswith("ru")
    yesterday_task = (
        _yesterday_unfinished_task(chat_id, profile)
        or str(morning_state.get("task") or "").strip()
        or ("нет" if ru else "none")
    )

    if ru:
        prompt = (
            f"Утреннее сообщение бота:\n{morning_text}\n\n"
            f"Задача из вчерашнего дня (если была): {yesterday_task}\n\n"
            f"Ответ пользователя: {raw}\n\n"
            "Определи тип ответа:\n"
            "- confirm — подтверждает старую/вчерашнюю задачу без изменений "
            "(да, всё в силе, ok, продолжаем, оставляем)\n"
            "- new_task — ясно говорит, какое дело СДЕЛАЕТ СЕГОДНЯ, и берёт его как задачу "
            "(«сегодня схожу в зал», «беру прогулку 30 минут»)\n"
            "- chat — всё остальное: приветствие, вопрос, просьба к боту (составь, давай начнём, "
            "напиши), рассказ, что уже съедено или будет съедено, выбор блюда, распорядок дня, "
            "самочувствие, уже сделанное дело, план на завтра или другой день, короткий ответ на вопрос "
            "(«с завтрака», «скоро пойду»), неясный ответ. Если сомневаешься — chat\n\n"
            "Верни ТОЛЬКО JSON без markdown:\n"
            '{"type": "confirm|new_task|chat", '
            '"task": "текст задачи только если type=new_task, иначе пустая строка"}'
        )
        system = "Верни только валидный JSON."
    else:
        prompt = (
            f"Bot morning message:\n{morning_text}\n\n"
            f"Yesterday's task (if any): {yesterday_task}\n\n"
            f"User reply: {raw}\n\n"
            "Classify the reply:\n"
            "- confirm — confirms the existing/yesterday task unchanged "
            "(yes, still on track, ok, keep it)\n"
            "- new_task — clearly says what they WILL DO TODAY and takes it as the task\n"
            "- chat — everything else: greeting, question, a request to the bot, what they ate or "
            "will eat, daily schedule, how they feel, something already done, a plan for tomorrow, "
            "a short answer to a question, unclear. If in doubt — chat\n\n"
            "If type=new_task, the task field MUST be in English.\n\n"
            "Return ONLY JSON, no markdown:\n"
            '{"type": "confirm|new_task|chat", '
            '"task": "task text only if type=new_task, else empty string"}'
        )
        system = "Return only valid JSON."

    def call() -> dict:
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": prompt}],
                    system=system,
                    max_tokens=120,
                    feature="classify_morning_reply",
                ).strip()
                parsed = _parse_morning_reply_json(text)
                if parsed:
                    reply_type = str(parsed.get("type") or "chat").lower()
                    if reply_type not in ("confirm", "new_task", "chat"):
                        reply_type = "chat"
                    return {
                        "type": reply_type,
                        "task": str(parsed.get("task") or "").strip(),
                    }
            except Exception as e:
                log.warning("morning reply classify %s: %s", mid, e)
        return {"type": "chat", "task": ""}

    return await asyncio.to_thread(call)


def _commit_morning_task(chat_id: int, profile: dict, task: str) -> str | None:
    weekly = str(profile.get("weekly_goal") or "").strip()
    picked = _sanitize_today_task(task, weekly_goal=weekly)
    if not picked:
        return None
    today = _profile_local_date(profile)
    existing = db_store.get_daily_summary(chat_id, today) or {}
    current = str(existing.get("task") or "").strip()
    if current == picked and existing.get("task_completed") is None:
        return None
    _save_today_task_choice(chat_id, profile, picked)
    return picked


def _maybe_save_task_from_user_reply(
    chat_id: int,
    profile: dict,
    user_text: str,
) -> str | None:
    """Morning replies are classified via Claude in on_message."""
    return None


_GREETING_TASK_MARKERS = (
    "привет",
    "доброе утро",
    "добрый день",
    "добрый вечер",
    "давай начн",
    "давай начнем",
    "продуктивн",
    "начнём день",
    "начнем день",
    "рада тебя",
    "рад тебя",
    "как дела",
    "сколько времени",
)


_SHORT_ACK_MARKERS = (
    "ок",
    "ok",
    "okay",
    "да",
    "ага",
    "угу",
    "yes",
    "yep",
    "хорошо",
    "ладно",
    "понятно",
    "супер",
    "класс",
    "отлично",
    "верно",
)


_CHANGE_WEEKLY_ESCAPE_PHRASES = (
    "стоп",
    "хватит",
    "выход",
    "отмена",
    "ничего",
    "stop",
    "cancel",
    "nothing",
)

_CHANGE_WEEKLY_ESCAPE_EXACT = frozenset(
    {
        "нет",
        "no",
        "nope",
        "ничего",
        "nothing",
    }
)


def _weekly_change_awaiting_confirm(st: dict) -> bool:
    turns = st.get("weekly_turns") or []
    for turn in reversed(turns):
        if turn.get("role") != "assistant":
            continue
        last = str(turn.get("content") or "").lower()
        markers = (
            "верно?",
            "записываю:",
            "right?",
            ob.s("weekly_confirm_question", "ru").lower(),
            ob.s("weekly_confirm_question", "en").lower(),
        )
        return any(m in last for m in markers)
    return False


def _wants_escape_change_weekly(st: dict, raw: str) -> bool:
    """Exit manual weekly-goal dialog on explicit stop / unrelated short replies."""
    low = re.sub(r"[^\w\s]", "", (raw or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return False
    if _weekly_change_awaiting_confirm(st) and low in ("нет", "no", "nope"):
        return False
    if any(p in low for p in _CHANGE_WEEKLY_ESCAPE_PHRASES):
        return True
    if low in _CHANGE_WEEKLY_ESCAPE_EXACT:
        return True
    off_topic = int(st.get("weekly_off_topic") or 0)
    if _looks_like_greeting_or_chat(raw):
        off_topic += 1
        st["weekly_off_topic"] = off_topic
        if off_topic >= 3:
            return True
    else:
        st["weekly_off_topic"] = 0
    return False


def _looks_like_short_ack(text: str) -> bool:
    low = re.sub(r"[^\w\s]", "", (text or "").strip().lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low or len(low) > 24:
        return False
    return low in _SHORT_ACK_MARKERS


def _looks_like_greeting_or_chat(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    if len(low) > 150:
        return True
    if low.count("?") >= 2:
        return True
    if "?" in low and len(low) < 30:
        return True
    if re.match(r"^привет[,\s!👋]", low):
        return True
    for prefix in ("мне кажется", "я думаю", "слушай", "кстати"):
        if low.startswith(prefix):
            return True
    return any(m in low for m in _GREETING_TASK_MARKERS)


def _extract_action_task(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    for pattern in (
        r"задача на сегодня:\s*(.+)",
        r"задача:\s*(.+)",
        r"сегодня:\s*(.+)",
        r"шаг на сегодня:\s*(.+)",
        r"план на сегодня:\s*(.+)",
    ):
        m = re.search(pattern, raw, re.IGNORECASE)
        if m:
            line = m.group(1).split("\n")[0].strip()
            if line and not _looks_like_greeting_or_chat(line):
                return _short_task_title(line)
    parts = [p.strip() for p in re.split(r"[.!?]\s+", raw) if p.strip()]
    for cand in reversed(parts):
        if 8 <= len(cand) <= 120 and not _looks_like_greeting_or_chat(cand):
            return _short_task_title(cand)
    cleaned = _short_task_title(raw)
    if _looks_like_greeting_or_chat(cleaned):
        return ""
    return cleaned


def _sanitize_today_task(text: str, weekly_goal: str = "") -> str:
    cleaned = _extract_action_task(text)
    if not cleaned:
        return ""
    if weekly_goal and _task_equals_weekly_goal(cleaned, weekly_goal):
        return ""
    return cleaned


WEEK_CYCLE_LEN = 7
# The last day of the cycle is the recap day (no task), so a fully done week = 100 %.
DAY_SCORE_FULL = 100.0 / (WEEK_CYCLE_LEN - 1)
DAY_SCORE_PARTIAL = DAY_SCORE_FULL / 2


def _cycle_week_start(profile: dict, today: date | None = None) -> date | None:
    """Первый день текущей 7-дневной волны от cycle_start_date."""
    cycle_start_raw = str(profile.get("cycle_start_date") or "").strip()[:10]
    if not cycle_start_raw:
        return None
    try:
        cycle_start = date.fromisoformat(cycle_start_raw)
    except ValueError:
        return None
    ref = today if today is not None else _profile_local_date(profile)
    days_since = (ref - cycle_start).days
    if days_since < 0:
        return None
    week_index = days_since // WEEK_CYCLE_LEN
    return cycle_start + timedelta(days=week_index * WEEK_CYCLE_LEN)


def _infer_task_completed_from_text(text: str) -> str | None:
    return _detect_evening_task_completed(text)


def _effective_task_completed(summ: dict | None) -> str | None:
    if not isinstance(summ, dict):
        return None
    tc = db_store.normalize_task_completed(summ.get("task_completed"))
    completed = summ.get("completed")
    if completed is True and not tc:
        tc = "true"
    elif completed is False and not tc:
        tc = "false"
    # A day without a task can't be "not done": guesses from the day's text or the
    # bot's own reply used to paint such days as missed. Only a done/partial mark counts.
    has_task = len(str(summ.get("task") or "").strip()) > 5
    if not has_task:
        return tc if tc in ("true", "partial") else None
    if tc:
        return tc
    blob = " ".join(
        str(summ.get(k) or "")
        for k in ("summary", "mood", "key_detail")
    ).strip()
    if blob:
        return _infer_task_completed_from_text(blob)
    return None


def _effective_task_completed_from_row(row: dict | None) -> str | None:
    if not isinstance(row, dict):
        return None
    return _effective_task_completed(row)


def _day_score_points(task_completed: str | None, *, is_recap_day: bool) -> float:
    if is_recap_day:
        return 0.0
    if task_completed == "true":
        return DAY_SCORE_FULL
    if task_completed == "partial":
        return DAY_SCORE_PARTIAL
    return 0.0


def _compute_weekly_score(profile: dict, telegram_id: str | None) -> int:
    tid = str(telegram_id or profile.get("telegram_id") or profile.get("user_id") or "")
    week_start = _cycle_week_start(profile)
    if not tid or not week_start:
        return int(profile.get("weekly_score") or 0)
    today = _profile_local_date(profile)
    total = 0.0
    for i in range(WEEK_CYCLE_LEN):
        d = week_start + timedelta(days=i)
        if d > today:
            break
        summ = db_store.get_daily_summary(tid, d)
        tc = _effective_task_completed(summ)
        total += _day_score_points(tc, is_recap_day=(i == WEEK_CYCLE_LEN - 1))
    return min(100, int(round(total)))


def _build_week_cycle_days(profile: dict, telegram_id: str | None) -> list[dict]:
    tid = str(telegram_id or profile.get("telegram_id") or profile.get("user_id") or "")
    week_start = _cycle_week_start(profile)
    if not week_start:
        return []
    today = _profile_local_date(profile)
    out: list[dict] = []
    for i in range(WEEK_CYCLE_LEN):
        d = week_start + timedelta(days=i)
        summ = db_store.get_daily_summary(tid, d) if tid and d <= today else None
        tc = _effective_task_completed(summ) if summ else None
        out.append(
            {
                "day": i + 1,
                "date": d.isoformat(),
                "task_completed": tc,
                "is_recap_day": i == WEEK_CYCLE_LEN - 1,
                "is_today": d == today,
                "is_future": d > today,
            }
        )
    return out


def _apply_task_outcome_to_profile(
    chat_id: int,
    profile: dict,
    outcome: str,
    *,
    telegram_id: str | None = None,
) -> None:
    patch: dict[str, object] = {"task_completed": outcome}
    if outcome == "true":
        patch["completed"] = True
    elif outcome in ("false", "partial"):
        patch["completed"] = False
    _update_today_summary_field(chat_id, profile, **patch)
    tid = str(telegram_id or chat_id)
    profile["weekly_score"] = _compute_weekly_score(profile, tid)
    profile["week_scores"] = _week_scores_array(profile, tid)
    if outcome == "true":
        today = _profile_local_date(profile)
        _bump_streak_on_mark(profile, today)
    db_store.update_profile(
        chat_id,
        {
            "streak": int(profile.get("streak") or 0),
            "last_streak_date": str(profile.get("last_streak_date") or ""),
            "weekly_score": int(profile.get("weekly_score") or 0),
            "week_scores": profile.get("week_scores") or [0] * 12,
        },
    )
    user_profiles[str(chat_id)] = profile


def _week_scores_array(profile: dict, telegram_id: str | None = None) -> list[int]:
    tid = str(telegram_id or profile.get("telegram_id") or profile.get("user_id") or "")
    if tid:
        profile["weekly_score"] = _compute_weekly_score(profile, tid)

    cw = max(1, min(12, int(profile.get("current_week") or 1)))
    ws = int(profile.get("weekly_score") or 0)
    out = [0] * 12
    out[cw - 1] = ws
    return out


def _display_streak(profile: dict, telegram_id: str | None) -> int:
    if not telegram_id:
        return int(profile.get("streak") or 0)

    today = _profile_local_date(profile)
    summaries = db_store.list_daily_summaries(telegram_id)
    log.info("display_streak tid=%s summaries_count=%s", telegram_id, len(summaries))

    active_dates = set()
    for s in summaries:
        d = str(s.get("date") or "")[:10]
        if d:
            active_dates.add(d)

    log.info("display_streak active_dates=%s", sorted(active_dates))

    streak = 0
    check = today
    for _ in range(84):
        if check.isoformat() in active_dates:
            streak += 1
            check = check - timedelta(days=1)
        else:
            break

    log.info("display_streak result=%s", streak)
    return max(streak, int(profile.get("streak") or 0))


def _cycle_week_day_streak(profile: dict) -> int | None:
    """Day within current 7-day cycle (1–7) from cycle_start_date."""
    cycle_start_raw = str(profile.get("cycle_start_date") or "").strip()
    if not cycle_start_raw:
        return None
    try:
        cycle_start = date.fromisoformat(cycle_start_raw)
        tz = _zone_or_default(_profile_timezone_name(profile))
        today = datetime.now(tz).date()
        days_since_start = (today - cycle_start).days
        if days_since_start < 0:
            return None
        return (days_since_start % 7) + 1
    except Exception:
        return None


def _program_journey_days(profile: dict) -> int | None:
    """Day with the current goal (day 1 = goal_start_date, not account signup)."""
    cycle_start_raw = str(
        profile.get("goal_start_date") or profile.get("cycle_start_date") or ""
    ).strip()[:10]
    if not cycle_start_raw:
        return None
    try:
        cycle_start = date.fromisoformat(cycle_start_raw)
        tz = _zone_or_default(_profile_timezone_name(profile))
        today = datetime.now(tz).date()
        days_since_start = (today - cycle_start).days
        if days_since_start < 0:
            return None
        return days_since_start + 1
    except Exception:
        return None


def _days_since_cycle_start(profile: dict, today: date) -> int | None:
    cycle_start_raw = str(profile.get("cycle_start_date") or "").strip()
    if not cycle_start_raw:
        return None
    try:
        cycle_start = date.fromisoformat(cycle_start_raw)
    except ValueError:
        return None
    days = (today - cycle_start).days
    return days if days >= 0 else None


def _is_program_week_end(days_since_start: int | None) -> bool:
    """Day 7 of the personal week (evening recap; tied to cycle_start_date, not calendar)."""
    return days_since_start is not None and days_since_start % 7 == 6


def _is_program_week_start(days_since_start: int | None) -> bool:
    """Day 8, 15, … — morning new weekly goal (next day after personal week recap)."""
    return (
        days_since_start is not None
        and days_since_start >= 7
        and days_since_start % 7 == 0
    )


_WEEKDAY_SHORT_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _cycle_phase_weekdays(profile: dict) -> tuple[str, str] | None:
    """(recap weekday, new-week weekday) from cycle_start_date."""
    raw = str(profile.get("cycle_start_date") or "").strip()[:10]
    if not raw:
        return None
    try:
        start = date.fromisoformat(raw)
    except ValueError:
        return None
    recap = start + timedelta(days=6)
    new_week = start + timedelta(days=7)
    return (
        _WEEKDAY_SHORT_RU[recap.weekday()],
        _WEEKDAY_SHORT_RU[new_week.weekday()],
    )


def _ensure_cycle_start_date(
    cid: int, profile: dict, today: date
) -> dict:
    """Backfill cycle_start_date for profiles created before the field existed."""
    if str(profile.get("cycle_start_date") or "").strip():
        return profile
    journey = _program_journey_days(profile)
    if journey is None:
        summaries = db_store.list_daily_summaries(str(cid))
        dates = [
            str(s.get("summary_date") or s.get("date") or "")[:10]
            for s in summaries
            if isinstance(s, dict)
        ]
        dates = [d for d in dates if len(d) >= 10]
        if dates:
            inferred = min(dates)
        else:
            inferred = today.isoformat()
    else:
        inferred = (today - timedelta(days=journey - 1)).isoformat()
    updated_profile = db_store.update_profile(cid, {"cycle_start_date": inferred})
    if not isinstance(updated_profile, dict):
        return profile
    profile = updated_profile
    user_profiles[str(cid)] = profile
    log.info(
        "cycle_start_date backfilled cid=%s start=%s journey=%s",
        cid,
        inferred,
        journey,
    )
    return profile


def _weekly_flow_started_local_date(st: dict, tz_name: str) -> str | None:
    raw = str(st.get("weekly_flow_started_at") or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_zone_or_default(tz_name)).strftime("%Y-%m-%d")
    except Exception:
        return None


def _clear_stale_weekly_onboarding(cid: int, profile: dict, today: str) -> None:
    """Drop abandoned manual weekly-change state; never block mornings forever."""
    st = onboarding.get(cid)
    if not isinstance(st, dict):
        return
    if int(st.get("step") or -1) != ob.OB_CHANGE_WEEKLY:
        return
    if st.get("from_week_start"):
        return
    tz_name = _profile_timezone_name(profile)
    started_day = _weekly_flow_started_local_date(st, tz_name)
    if started_day is None or started_day < today:
        onboarding.pop(cid, None)
        log.info(
            "cleared stale weekly onboarding cid=%s started=%s today=%s",
            cid,
            started_day,
            today,
        )


def _should_skip_morning_for_weekly_flow(
    cid: int, profile: dict, today: str
) -> bool:
    """Skip regular morning only during same-day manual weekly goal change."""
    _clear_stale_weekly_onboarding(cid, profile, today)
    st = onboarding.get(cid)
    if not isinstance(st, dict):
        return False
    if int(st.get("step") or -1) != ob.OB_CHANGE_WEEKLY:
        return False
    if st.get("from_week_start"):
        return False
    tz_name = _profile_timezone_name(profile)
    started_day = _weekly_flow_started_local_date(st, tz_name)
    if not started_day:
        return False
    return started_day == today


def _unanswered_new_week_flow(cid: int, profile: dict, today: str) -> dict | None:
    """Day-7 "goal for the new week" dialog started on an earlier day and still open."""
    st = onboarding.get(cid)
    if not isinstance(st, dict):
        return None
    if int(st.get("step") or -1) != ob.OB_CHANGE_WEEKLY:
        return None
    if not st.get("from_week_start"):
        return None
    started_day = _weekly_flow_started_local_date(st, _profile_timezone_name(profile))
    if not started_day or started_day >= today:
        return None
    return st


def _new_week_nudge_turns(turns: list[dict], lang: str) -> tuple[list[dict], str]:
    """Morning text that re-asks the open weekly-goal question, and the new dialog turns."""
    turns = [t for t in (turns or []) if isinstance(t, dict)]
    answered = any(t.get("role") == "user" and t.get("content") for t in turns)
    last_q = ""
    if turns and turns[-1].get("role") == "assistant":
        last_q = str(turns[-1].get("content") or "").strip()
    if answered and last_q:
        text = ob.ob_text("new_week_morning_resume", lang) + "\n\n" + last_q
        return turns[:-1] + [{"role": "assistant", "content": text}], text
    text = ob.ob_text("new_week_morning_nudge", lang)
    if answered:
        return turns + [{"role": "assistant", "content": text}], text
    return [{"role": "assistant", "content": text}], text


async def _deliver_new_week_goal_nudge(
    bot,
    cid: int,
    profile: dict,
    st: dict,
    *,
    today: str,
    user_profiles: dict[str, dict],
) -> bool:
    """Instead of a regular morning: gently repeat yesterday's weekly-goal question.

    The flow becomes a same-day change: once the goal is saved, today's task is
    proposed; if she does not answer, the flow is dropped tomorrow and mornings
    go back to normal.
    """
    if not db_store.claim_send_slot(cid, "last_morning_sent_date", today):
        return False
    _mark_morning_slot_sent(cid, profile, today, user_profiles)
    lang = _user_lang(profile)
    turns, text = _new_week_nudge_turns(st.get("weekly_turns") or [], lang)
    new_st = dict(st)
    new_st["weekly_turns"] = turns
    new_st["from_week_start"] = False
    new_st["weekly_flow_started_at"] = datetime.now(timezone.utc).isoformat()
    onboarding[cid] = new_st
    try:
        await bot.send_message(
            chat_id=cid,
            text=sanitize_bot_reply(text),
            reply_markup=_webapp_keyboard(cid, lang),
        )
        histories.setdefault(cid, []).append({"role": "model", "parts": [text]})
        return True
    except Exception as e:
        log.warning("new week goal nudge failed cid=%s: %s", cid, e)
        if is_telegram_block_error(e):
            _mark_telegram_blocked(cid, profile)
        return False


def _in_weekly_special_flow(cid: int, profile: dict | None = None, today: str = "") -> bool:
    if profile and today:
        _clear_stale_weekly_onboarding(cid, profile, today)
    st = onboarding.get(cid)
    if not isinstance(st, dict):
        return False
    return int(st.get("step") or -1) == ob.OB_CHANGE_WEEKLY


def _sane_morning(hm: str) -> str:
    """«Доброе утро» at 02:00 is a mis-read answer («2»): never before 04:00."""
    return "09:00" if hm < "04:00" else hm


def _morning_slot_due_now(profile: dict, now_local: datetime) -> bool:
    """True if scheduled morning for today has not been sent and window is open."""
    today = now_local.strftime("%Y-%m-%d")
    if _daily_slot_sent_today(profile, "last_morning_sent_date", today):
        return False
    now_hm = now_local.strftime("%H:%M")
    morning_time = _sane_morning(_normalize_profile_hm(
        profile.get("morning_time") or profile.get("daily_time"),
        "09:30",
    ))
    mins_after = _minutes_after_target(morning_time, now_hm)
    if mins_after is None:
        return False
    if mins_after < -30:
        return False
    return mins_after < MORNING_CATCHUP_MINUTES


def _user_says_already_morning(text: str) -> bool:
    low = (text or "").strip().lower()
    return any(
        m in low
        for m in (
            "уже утро",
            "сегодня уже утро",
            "уже morning",
            "already morning",
            "it's morning",
            "its morning",
        )
    )


def _looks_like_waiting_for_task(text: str) -> bool:
    low = (text or "").strip().lower().rstrip("!.,")
    return low in (
        "жду",
        "окей, жду",
        "окей жду",
        "waiting",
        "okay waiting",
        "ok waiting",
        "okay, waiting",
        "ok, waiting",
    )


async def _after_weekly_goal_saved(
    bot,
    cid: int,
    profile: dict,
    model_names: list[str],
    weekly: str,
    from_week_start: bool,
) -> str:
    """Confirm the weekly goal, then send today's task/morning when due.

    The confirmation goes first, so the message with a question ("что берёшь?")
    is the last one in the chat and the dialog keeps going. Returns "" when the
    messages were already sent here.
    """
    lang = _user_lang(profile)
    tz_name = _profile_timezone_name(profile)
    now_local = datetime.now(_zone_or_default(tz_name))
    due_now = _morning_slot_due_now(profile, now_local)

    if from_week_start and not due_now:
        return ob.ob_text("weekly_saved_evening", lang, weekly=weekly)

    key = "weekly_saved_morning_now" if due_now else "weekly_saved"
    try:
        await bot.send_message(chat_id=cid, text=ob.ob_text(key, lang, weekly=weekly))
    except Exception as e:
        log.warning("weekly saved confirm failed cid=%s: %s", cid, e)
    if due_now and from_week_start:
        await _post_weekly_goal_morning(bot, cid, profile, model_names)
    else:
        await _post_today_task_after_weekly(bot, cid, profile, model_names)
    return ""


def _mark_morning_slot_sent(
    cid: int,
    profile: dict,
    today: str,
    user_profiles: dict[str, dict],
) -> dict:
    profile["last_morning_sent_date"] = today
    profile["last_daily_sent_date"] = today
    user_profiles[str(cid)] = profile
    db_store.update_profile(
        cid,
        {"last_morning_sent_date": today, "last_daily_sent_date": today},
    )
    return profile


async def _post_today_task_after_weekly(
    bot,
    cid: int,
    profile: dict,
    model_names: list[str],
) -> None:
    """After manual weekly goal change — propose today's task (not morning message)."""
    ulang = _user_lang(profile)
    tz_name = _profile_timezone_name(profile)
    today = datetime.now(_zone_or_default(tz_name)).strftime("%Y-%m-%d")
    try:
        async with typing_while(bot, cid):
            text = await _today_task_options_message_text(profile, model_names)
        histories.setdefault(cid, []).append({"role": "model", "parts": [text]})
        keyboard = _webapp_keyboard(cid, ulang)
        await bot.send_message(
            chat_id=cid,
            text=sanitize_bot_reply(text),
            reply_markup=keyboard,
        )
        pending_morning[cid] = {
            "task": "",
            "text": text,
            "awaiting_reminder": False,
        }
        _mark_morning_slot_sent(cid, profile, today, user_profiles)
    except Exception as e:
        log.warning("post_today_task_after_weekly failed cid=%s: %s", cid, e)


async def _post_weekly_goal_morning(
    bot,
    cid: int,
    profile: dict,
    model_names: list[str],
) -> None:
    """Scheduled morning after new week — full morning message with task options."""
    _drop_parallel_onboarding_if_goal_set(cid, profile)
    ulang = _user_lang(profile)
    tz_name = _profile_timezone_name(profile)
    today = datetime.now(_zone_or_default(tz_name)).strftime("%Y-%m-%d")
    try:
        await _restore_history_from_db(cid, "morning after weekly goal")
        async with typing_while(bot, cid):
            text = await _morning_message_text(cid, profile, model_names)
        histories.setdefault(cid, []).append({"role": "model", "parts": [text]})
        keyboard = _webapp_keyboard(cid, ulang)
        await bot.send_message(
            chat_id=cid,
            text=sanitize_bot_reply(text),
            reply_markup=keyboard,
        )
        pending_morning[cid] = {
            "task": _yesterday_unfinished_task(cid, profile),
            "text": text,
            "awaiting_reminder": False,
        }
        _mark_morning_slot_sent(cid, profile, today, user_profiles)
    except Exception as e:
        log.warning("post_weekly_goal_morning failed cid=%s: %s", cid, e)


def _bump_streak_on_mark(profile: dict, today: date) -> int:
    last = str(profile.get("last_streak_date") or "").strip()
    old = int(profile.get("streak") or 0)
    today_iso = today.isoformat()
    if last == today_iso:
        return old
    if last == (today - timedelta(days=1)).isoformat():
        new = old + 1 if old > 0 else 1
    else:
        new = 1
    profile["streak"] = new
    profile["last_streak_date"] = today_iso
    return new


def _calculate_user_level(completed_tasks: int) -> dict:
    """Уровень пользователя по числу выполненных задач."""
    if completed_tasks >= 50:
        return {
            "key": "legend",
            "name": "Легенда",
            "emoji": "⭐",
            "min": 50,
            "next": None,
        }
    if completed_tasks >= 21:
        return {
            "key": "power",
            "name": "Сила",
            "emoji": "✦",
            "min": 21,
            "next": 50,
        }
    if completed_tasks >= 7:
        return {
            "key": "flow",
            "name": "Поток",
            "emoji": "◆",
            "min": 7,
            "next": 21,
        }
    return {
        "key": "spark",
        "name": "Искра",
        "emoji": "·",
        "min": 0,
        "next": 7,
    }


def _apply_summary_snapshot(p: dict, summaries: list[dict]) -> None:
    """Fill today task, week dots and level from one already loaded summary list."""
    by_date: dict[str, dict] = {}
    for row in summaries:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or "")[:10]
        if day:
            by_date[day] = row
    today = _profile_local_date(p)
    today_row = by_date.get(today.isoformat())
    if isinstance(today_row, dict):
        task_raw = str(today_row.get("task") or "").strip()
        weekly = str(p.get("weekly_goal") or "").strip()
        task_clean = _sanitize_today_task(task_raw, weekly_goal=weekly)
        if task_clean:
            p["today_task"] = task_clean
        tc = db_store.normalize_task_completed(today_row.get("task_completed"))
        p["task_completed"] = tc
        p["today_completed"] = tc == "true"

    week_start = _cycle_week_start(p, today)
    cycle: list[dict] = []
    total = 0.0
    if week_start:
        for i in range(WEEK_CYCLE_LEN):
            day = week_start + timedelta(days=i)
            summ = by_date.get(day.isoformat()) if day <= today else None
            done = _effective_task_completed(summ) if summ else None
            cycle.append(
                {
                    "day": i + 1,
                    "date": day.isoformat(),
                    "task_completed": done,
                    "is_recap_day": i == WEEK_CYCLE_LEN - 1,
                    "is_today": day == today,
                    "is_future": day > today,
                }
            )
            if day <= today:
                total += _day_score_points(done, is_recap_day=(i == WEEK_CYCLE_LEN - 1))
        p["weekly_score"] = min(100, int(round(total)))
    p["week_cycle_days"] = cycle
    cw = max(1, min(12, int(p.get("current_week") or 1)))
    scores = [0] * 12
    scores[cw - 1] = int(p.get("weekly_score") or 0)
    p["week_scores"] = scores
    completed_count = sum(
        1 for row in summaries if isinstance(row, dict) and row.get("task_completed") == "true"
    )
    p["completed_tasks_count"] = completed_count
    p["level"] = _calculate_user_level(completed_count)


def _subscription_info(profile: dict) -> dict:
    """What the Mini App subscription screen shows."""
    today = _profile_local_date(profile)
    active = _profile_is_premium_active(profile, today)
    tag = lava_pay.parse_profile_tag(profile.get("plan"))
    info: dict = {
        "available": lava_pay.enabled(),
        "paywall": SUBSCRIPTIONS_ENABLED,
        "active": active,
        "until": str(profile.get("subscription_end") or "")[:10] if active else "",
        "auto_renew": bool(active and tag and not tag.get("cancelled")),
        "plan": tag["plan"] if tag else "",
        "price_1m": lava_pay.shown_price("1m", ui_lang(profile)),
        "price_3m": lava_pay.shown_price("3m", ui_lang(profile)),
        "trial": False,
        "trial_until": "",
    }
    if SUBSCRIPTIONS_ENABLED and not active and _profile_in_trial(profile, today):
        start_raw = _trial_start_raw(profile)
        if start_raw:
            try:
                last = date.fromisoformat(start_raw) + timedelta(days=trial.days_for(start_raw) - 1)
                info["trial"] = True
                info["trial_until"] = last.isoformat()
            except ValueError:
                pass
    return info


def _enrich_profile_for_api(
    profile: dict,
    telegram_id: str | None = None,
    *,
    with_summaries: bool = True,
    summaries: list[dict] | None = None,
) -> dict:
    """Старые профили без новых полей получают разумные дефолты при отдаче в Mini App."""
    p = dict(profile)
    p["main_goal"] = str(p.get("main_goal") or "").strip()
    if not p.get("raw_goal"):
        p["raw_goal"] = p.get("main_goal") or ""
    if not p.get("final_goal"):
        p["final_goal"] = p.get("main_goal") or p.get("raw_goal") or ""
    if not p.get("goal_type"):
        p["goal_type"] = "measurable" if p.get("amount") or _has_digit(str(p.get("raw_goal", ""))) else "qualitative"
    p.setdefault("goal_signals", [])
    p.setdefault("method", "")
    p.setdefault("streak", 0)
    p.setdefault("weekly_score", 0)
    p.setdefault("completed_tasks", [])
    p.setdefault("missed_tasks", [])
    p.setdefault("current_week", 1)
    p.setdefault("vision", p.get("vision") or "")
    mt = db_store.normalize_time_hhmm(p.get("daily_time") or p.get("morning_time"))
    if mt:
        p["morning_time"] = mt
        p["daily_time"] = mt  # Always keep in sync for Mini App + daily_check_job
    et = db_store.normalize_time_hhmm(p.get("evening_time"))
    p["evening_time"] = et or "21:00"
    p.setdefault("is_premium", bool(p.get("is_premium")))
    p.setdefault("subscription_end", p.get("subscription_end") or "")
    p.setdefault("plan", p.get("plan") or "")
    p.setdefault("trial_start_date", p.get("trial_start_date") or "")
    p["subscription"] = _subscription_info(profile)
    tag = lava_pay.parse_profile_tag(p.get("plan"))
    if tag:
        p["plan"] = f"lava_{tag['plan']}"

    tid = telegram_id or str(p.get("telegram_id") or "")
    today = _profile_local_date(p)
    if summaries is not None:
        _apply_summary_snapshot(p, summaries)
    elif with_summaries and tid:
        summ = db_store.get_daily_summary(tid, today)
        if isinstance(summ, dict):
            task_raw = str(summ.get("task") or "").strip()
            weekly = str(p.get("weekly_goal") or "").strip()
            task_clean = _sanitize_today_task(task_raw, weekly_goal=weekly)
            if task_clean:
                p["today_task"] = task_clean
            tc = db_store.normalize_task_completed(summ.get("task_completed"))
            p["task_completed"] = tc
            p["today_completed"] = tc == "true"

    if summaries is None and with_summaries:
        p["week_scores"] = _week_scores_array(p, tid or None)
        if tid:
            p["week_cycle_days"] = _build_week_cycle_days(p, tid)
        else:
            p["week_cycle_days"] = []
    elif summaries is None:
        cw = max(1, min(12, int(p.get("current_week") or 1)))
        scores = [0] * 12
        scores[cw - 1] = int(p.get("weekly_score") or 0)
        p["week_scores"] = scores
        p["week_cycle_days"] = []
    day_in_week = _cycle_week_day_streak(p)
    if day_in_week is not None:
        p["display_streak"] = day_in_week
    else:
        p["display_streak"] = 1
    journey_days = _program_journey_days(p)
    if journey_days is not None:
        p["program_day"] = journey_days
    else:
        p["program_day"] = max(1, int(p.get("streak") or 0))
    if summaries is not None:
        return p
    if with_summaries and tid:
        summaries = db_store.list_daily_summaries(tid)
        completed_count = sum(
            1 for s in summaries if s.get("task_completed") == "true"
        )
        p["completed_tasks_count"] = completed_count
        p["level"] = _calculate_user_level(completed_count)
    else:
        p["completed_tasks_count"] = 0
        p["level"] = _calculate_user_level(0)
    return p


# Глобальное состояние процесса: Telegram Application и scheduler инициализируются
# в lifespan FastAPI, чтобы один процесс держал и polling-бота, и HTTP API.
telegram_app: Application | None = None
scheduler: AsyncIOScheduler | None = None


def _register_telegram_handlers(app_: Application) -> None:
    ob.register_flow_outgoing_prepare(
        lambda cid, text: _prepare_bot_outgoing(
            cid,
            text,
            user_profiles.get(str(cid)) or db_store.get_profile(cid) or {},
        )
    )
    app_.add_handler(CommandHandler("start", cmd_start))
    app_.add_handler(CommandHandler("app", app_command))
    app_.add_handler(CommandHandler(["planner", "planer"], cmd_planner))
    app_.add_handler(CommandHandler("stop", cmd_stop))
    app_.add_handler(CommandHandler("reset", cmd_reset))
    app_.add_handler(CommandHandler("reonboard", cmd_reonboard))
    app_.add_handler(CommandHandler("setup", cmd_reonboard))
    app_.add_handler(CommandHandler("weektest", cmd_weektest))
    app_.add_handler(CommandHandler("sendmorning", cmd_sendmorning))
    app_.add_handler(CommandHandler("admin", cmd_admin))
    app_.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app_.add_handler(CommandHandler(["support", "help"], cmd_support))
    app_.add_handler(
        ChatMemberHandler(handle_bot_added_to_chat, ChatMemberHandler.MY_CHAT_MEMBER)
    )
    app_.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post_id))
    app_.add_handler(CommandHandler("lavacheck", cmd_lavacheck))
    app_.add_handler(MessageHandler(filters.VOICE, on_voice))
    app_.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app_.add_handler(
        CallbackQueryHandler(
            handle_task_completion_callback,
            pattern=r"^task_(done|partial|missed)$",
        )
    )
    app_.add_handler(
        CallbackQueryHandler(
            handle_reengagement_callback,
            pattern=r"^reengagement:(continue|new_goal)$",
        )
    )
    app_.add_handler(
        CallbackQueryHandler(
            handle_open_subscription_callback,
            pattern=r"^open_subscription$",
        )
    )
    app_.add_handler(
        CallbackQueryHandler(handle_lava_callback, pattern=r"^lava:")
    )
    app_.add_handler(CallbackQueryHandler(handle_fe_callback, pattern=r"^fe:"))
    app_.add_handler(
        CallbackQueryHandler(
            handle_survey_callback, pattern=r"^survey:(forgot|steps|many|price|other)$"
        )
    )
    app_.add_handler(
        CallbackQueryHandler(
            handle_safety_callback,
            pattern=r"^safety:(pause|keep|resume)$",
        )
    )
    app_.add_handler(
        CallbackQueryHandler(handle_vision_callback, pattern=r"^ob_vis:[a-z]+$")
    )
    app_.add_handler(
        CallbackQueryHandler(handle_name_callback, pattern=r"^ob_name:(tg|other)$")
    )
    app_.add_handler(
        CallbackQueryHandler(handle_card_callback, pattern=r"^ob_card:(yes|fix)$")
    )
    app_.add_handler(
        CallbackQueryHandler(handle_time_callback, pattern=r"^ob_time:(8-20|9-21|10-22|other)$")
    )
    app_.add_handler(
        CallbackQueryHandler(handle_tz_callback, pattern=r"^ob_tz:(et|ct|mt|pt|other)$")
    )
    app_.add_handler(
        CallbackQueryHandler(handle_age_callback, pattern=r"^ob_age:(yes|no)$")
    )
    app_.add_handler(
        CallbackQueryHandler(
            handle_source_callback,
            pattern=r"^ob_src:(tt|rl|th|tg|fr|other|skip)$",
        )
    )
    app_.add_handler(PreCheckoutQueryHandler(pre_checkout_handler))
    app_.add_handler(
        MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_handler)
    )
    app_.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app_.add_handler(TypeHandler(Update, _persist_flow_after_update), group=99)


async def _bootstrap_bot() -> None:
    """Запускает Telegram polling и scheduler в фоне. Не блокирует."""
    global telegram_app, scheduler

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.error("TELEGRAM_BOT_TOKEN не задан — пропускаю запуск бота (API всё равно поднимется).")
        return

    configure_claude()
    model_name = select_model_id()
    model_chain = build_model_chain(model_name)

    async def _notify_channel_hello() -> None:
        """Once per channel: confirm in the owner's channel that notices will come there."""
        chat_id = admin_notify_chat_id()
        if not chat_id or not telegram_app:
            return
        flag = f"notify_channel_ok_{chat_id}"
        # Kept in app_kv, not in the owner's profile: her /reset full wiped the
        # profile flag and the hello came again (21.11.2026).
        try:
            sent = db_store.kv_get("notify_channel_hello") or {}
            admin_prof = db_store.get_profile(ADMIN_TELEGRAM_ID) or {}
        except Exception:
            return
        if sent.get(str(chat_id)) or (admin_prof and db_store.cycle_flag_sent(admin_prof, flag)):
            if not sent.get(str(chat_id)):
                db_store.kv_set("notify_channel_hello", {**sent, str(chat_id): True})
            return
        if not admin_prof:
            return
        await asyncio.sleep(5)
        try:
            await telegram_app.bot.send_message(
                chat_id=int(chat_id),
                text="✅ Уведомления подключены: сюда будут приходить новые люди, знакомства и оплаты.",
            )
            db_store.kv_set("notify_channel_hello", {**sent, str(chat_id): True})
            db_store.mark_cycle_flag(ADMIN_TELEGRAM_ID, flag)
        except Exception as e:
            log.warning("notify channel hello failed: %s", e)

    asyncio.create_task(_notify_channel_hello())

    if lava_pay.enabled():
        async def _lava_startup_check() -> None:
            try:
                found = await lava_pay.load_offers(force=True)
                if not found:
                    log.warning("lava startup: no subscription offers found")
            except Exception as e:
                log.warning("lava startup: offers request failed: %s", e)

        asyncio.create_task(_lava_startup_check())

    tz = _get_timezone()
    scheduler = AsyncIOScheduler(
        timezone=tz,
        job_defaults={"coalesce": True, "max_instances": 2},
    )

    import dialog_log

    telegram_app = dialog_log.build_application(token)
    if dialog_log.enabled():
        log.warning("LOG_DIALOG_TEXT=1: dialog text is written to a file — test bot only")
    telegram_app.bot_data["claude_model_names"] = model_chain
    telegram_app.bot_data["mini_app_url"] = _mini_app_url()
    telegram_app.bot_data["trial_intro_text"] = trial_intro_text
    telegram_app.bot_data["notify_onboarding_done"] = notify_onboarding_done
    telegram_app.bot_data["fe_fly"] = _fe_fly  # the gift and the offer after the first evening
    telegram_app.bot_data["fe_pdf"] = _fe_send_pdf_gift  # the PDF gift with the planner button
    telegram_app.bot_data["fe_gift_timer"] = _fe_gift_timer  # «Идём дальше» by itself after 1.5 min
    telegram_app.bot_data["fe_step2"] = _fe_step2  # no PDF (English): the program / the planner at once
    telegram_app.bot_data["fe_new"] = _fe_new_evening  # a new first evening clears the marks of the last one
    telegram_app.bot_data["post_weekly_goal_morning"] = _post_weekly_goal_morning
    telegram_app.bot_data["post_today_task_after_weekly"] = _post_today_task_after_weekly
    telegram_app.bot_data["after_weekly_goal_saved"] = _after_weekly_goal_saved
    _register_telegram_handlers(telegram_app)

    bot = telegram_app.bot

    async def daily_check_job() -> None:
        try:
            # DB reads off the event loop and in one request (21.11.2026): read one by
            # one, 2-3 times per person, they froze the whole bot ~16 s every minute.
            subscribers.update(await asyncio.to_thread(db_store.load_subscribers))
            if not subscribers:
                log.warning("daily_check_job: no subscribers — nobody gets morning/evening")
            t_read = time.perf_counter()
            try:
                fresh_all = await asyncio.to_thread(db_store.get_profiles, list(subscribers))
            except db_store.ProfileReadError:
                log.warning("daily_check profiles read failed, run skipped")
                return
            log.info(
                "daily_check_job: subscribers=%s profiles=%s read_ms=%.0f",
                len(subscribers), len(fresh_all), (time.perf_counter() - t_read) * 1000,
            )
            for cid in list(subscribers):
                key = str(cid)
                profile = fresh_all.get(key)
                if not isinstance(profile, dict):
                    continue
                user_profiles[key] = profile

                tz_name = _profile_timezone_name(profile)
                try:
                    user_tz = ZoneInfo(tz_name)
                except Exception:
                    user_tz = tz
                now_local = datetime.now(user_tz)
                now_hm = now_local.strftime("%H:%M")
                today = now_local.strftime("%Y-%m-%d")

                morning_time = _sane_morning(_normalize_profile_hm(
                    profile.get("morning_time") or profile.get("daily_time"),
                    "09:30",
                ))
                evening_time = _normalize_profile_hm(
                    profile.get("evening_time"), "21:00"
                )
                ulang = _user_lang(profile)
                morning_sent = _daily_slot_sent_today(
                    profile, "last_morning_sent_date", today
                )
                evening_sent = _daily_slot_sent_today(
                    profile, "last_evening_sent_date", today
                )
                in_morning = _time_ready_for_daily_send(
                    morning_time,
                    now_hm,
                    already_sent_today=morning_sent,
                    catchup_minutes=MORNING_CATCHUP_MINUTES,
                )
                in_evening = _time_ready_for_daily_send(
                    evening_time,
                    now_hm,
                    already_sent_today=evening_sent,
                )

                # Say why a slot is skipped, once, at the slot minute — silent skips
                # made «вечер не пришёл» impossible to explain from the logs.
                at_slot = now_hm in (morning_time, evening_time)
                skip_reason = ""
                if profile_is_blocked(profile):
                    skip_reason = "bot blocked by user"
                elif not _profile_daily_enabled(profile):
                    skip_reason = "daily messages turned off"
                elif not ob.profile_onboarding_complete(profile):
                    skip_reason = "onboarding not finished"
                if skip_reason:
                    if at_slot:
                        log.info(
                            "daily_check skipped cid=%s: %s now=%s morning=%s evening=%s",
                            cid, skip_reason, now_hm, morning_time, evening_time,
                        )
                    continue
                if now_hm == morning_time and morning_sent:
                    log.info(
                        "daily_check skipped morning cid=%s: already marked sent today (%s)",
                        cid, profile.get("last_morning_sent_date"),
                    )
                if now_hm == evening_time and evening_sent:
                    log.info(
                        "daily_check skipped evening cid=%s: already marked sent today (%s)",
                        cid, profile.get("last_evening_sent_date"),
                    )

                profile = _ensure_cycle_start_date(
                    cid, profile, now_local.date()
                )
                user_profiles[key] = profile

                today_date = now_local.date()
                await _run_subscription_maintenance(
                    bot, cid, profile, today_date, user_profiles
                )
                profile = user_profiles.get(key) or profile

                if not _profile_has_daily_access(profile, today_date):
                    if fe.is_on(profile):
                        await _fe_week_touch(bot, cid, profile, now_local, user_profiles)
                    elif in_morning:
                        await _maybe_send_trial_pause(
                            bot, cid, profile, today_date, user_profiles
                        )
                    if in_morning or in_evening:
                        log.info(
                            "daily_check skipped cid=%s: no access (trial over, no paid days) now=%s",
                            cid,
                            now_hm,
                        )
                    continue

                days_silent = _days_since_user_message(profile, today_date)
                reengage_sent_now = False
                if days_silent is not None and days_silent >= 4:
                    sent = _parse_reengagement_sent(
                        profile.get("reengagement_sent_date")
                    )
                    reengage_slot: str | None = None
                    if days_silent >= 15 and not sent.get("day15"):
                        reengage_slot = "day15"
                    elif days_silent >= 8 and not sent.get("day8"):
                        reengage_slot = "day8"
                    elif not sent.get("day4"):
                        reengage_slot = "day4"

                    if reengage_slot and in_morning:
                        ok = await _send_reengagement_message(
                            bot,
                            cid,
                            profile,
                            model_chain,
                            today=today,
                            days_silent=days_silent,
                            slot=reengage_slot,
                        )
                        if ok:
                            sent[reengage_slot] = today
                            patch: dict[str, object] = {
                                "reengagement_sent_date": _serialize_reengagement_sent(
                                    sent
                                ),
                            }
                            if reengage_slot == "day15":
                                patch["daily_enabled"] = False
                                profile["daily_enabled"] = False
                            profile["reengagement_sent_date"] = patch[
                                "reengagement_sent_date"
                            ]
                            db_store.update_profile(cid, patch)
                            user_profiles[key] = profile
                            if reengage_slot == "day15":
                                log.info(
                                    "reengagement day15 disabled daily cid=%s",
                                    cid,
                                )
                                continue
                            reengage_sent_now = True

                days_since_start = _days_since_cycle_start(
                    profile, now_local.date()
                )
                is_week_end = _is_program_week_end(days_since_start)
                current_week = int(profile.get("current_week") or 1)
                if days_since_start is not None:
                    current_week = max(
                        1, min(12, (days_since_start // 7) + 1)
                    )
                    # the profile was read fresh for this run above; no second read here
                    if int(profile.get("current_week") or 1) != current_week:
                        profile["current_week"] = current_week
                        db_store.update_profile(
                            cid, {"current_week": current_week}
                        )
                        user_profiles[key] = profile

                new_week_st = (
                    _unanswered_new_week_flow(cid, profile, today)
                    if in_morning and not reengage_sent_now
                    else None
                )
                if new_week_st is not None:
                    if await _deliver_new_week_goal_nudge(
                        bot,
                        cid,
                        profile,
                        new_week_st,
                        today=today,
                        user_profiles=user_profiles,
                    ):
                        log.info("daily_check new-week goal nudge cid=%s", cid)
                elif in_morning:
                    skip_regular_morning = reengage_sent_now or _should_skip_morning_for_weekly_flow(
                        cid, profile, today
                    )

                    if skip_regular_morning:
                        log.info(
                            "daily_check morning skipped (same-day weekly change) cid=%s",
                            cid,
                        )
                    else:
                        log.info(
                            "daily_check morning cid=%s now=%s target=%s tz=%s "
                            "already_sent=%s",
                            cid,
                            now_hm,
                            morning_time,
                            tz_name,
                            morning_sent,
                        )
                        sent = await _deliver_scheduled_morning(
                            bot,
                            cid,
                            profile,
                            model_chain,
                            today=today,
                            user_profiles=user_profiles,
                        )
                        if not sent and not morning_sent:
                            log.warning(
                                "daily_check morning cid=%s: slot blocked in DB "
                                "(last_morning_sent_date may be stuck on %s)",
                                cid,
                                today,
                            )
                        elif sent:
                            profile = user_profiles.get(key) or profile

                elif not morning_sent:
                    mins_after = _minutes_after_target(morning_time, now_hm)
                    if (
                        mins_after is not None
                        and mins_after >= MORNING_CATCHUP_MINUTES
                    ):
                        missed_logged = telegram_app.bot_data.setdefault(
                            "morning_missed_logged", set()
                        )
                        miss_key = f"{cid}:{today}"
                        if miss_key not in missed_logged:
                            missed_logged.add(miss_key)
                            log.warning(
                                "daily_check morning missed cid=%s now=%s "
                                "target=%s tz=%s mins_after=%s "
                                "weekly_flow=%s",
                                cid,
                                now_hm,
                                morning_time,
                                tz_name,
                                mins_after,
                                _in_weekly_special_flow(cid, profile, today),
                            )

                if in_evening:
                    send_regular_evening = True
                    if is_week_end and days_since_start is not None:
                        weekly_sent_key = f"weekly_sent_day_{days_since_start}"
                        if not db_store.cycle_flag_sent(
                            profile, weekly_sent_key
                        ) and not _in_weekly_special_flow(cid, profile, today):
                            sent = await _deliver_weekly_recap_evening(
                                bot,
                                cid,
                                profile,
                                model_chain,
                                days_since_start=days_since_start,
                                today=today,
                                user_profiles=user_profiles,
                            )
                            if sent:
                                send_regular_evening = False
                        elif db_store.cycle_flag_sent(profile, weekly_sent_key):
                            # The recap stands in for the evening only on the day it went out;
                            # a flag left from an earlier cycle must not swallow tonight's evening.
                            recap_day = str(profile.get("last_weekly_recap_date") or "")[:10]
                            send_regular_evening = recap_day != today
                            log.info(
                                "daily_check evening cid=%s week-end day=%s recap_day=%s regular=%s",
                                cid,
                                days_since_start,
                                recap_day or "-",
                                send_regular_evening,
                            )

                    if send_regular_evening:
                        claimed = db_store.claim_send_slot(
                            cid, "last_evening_sent_date", today
                        )
                        log.info(
                            "daily_check evening cid=%s now=%s target=%s tz=%s "
                            "already_sent=%s claimed=%s",
                            cid,
                            now_hm,
                            evening_time,
                            tz_name,
                            evening_sent,
                            claimed,
                        )
                        if not claimed and not evening_sent:
                            log.warning(
                                "daily_check evening cid=%s: slot blocked in DB "
                                "(last_evening_sent_date may be stuck on %s)",
                                cid,
                                today,
                            )
                        if claimed:
                            profile["last_evening_sent_date"] = today
                            user_profiles[key] = profile

                            try:
                                pending_evening[cid] = {
                                    "date": today,
                                    "replied": False,
                                }
                                await _restore_history_from_db(
                                    cid, "evening message"
                                )
                                async with typing_while(bot, cid):
                                    evening_text = await _evening_message_text(
                                        cid, profile, model_chain
                                    )
                                keyboard = _evening_message_keyboard(cid, profile)
                                await bot.send_message(
                                    chat_id=cid,
                                    text=sanitize_bot_reply(evening_text),
                                    reply_markup=keyboard,
                                )
                                histories.setdefault(cid, []).append(
                                    {"role": "model", "parts": [evening_text]}
                                )
                                await _save_scheduled_turn(cid, evening_text, "evening")
                                await _maybe_send_trial_evening_message(
                                    bot, cid, profile, today_date, user_profiles
                                )
                            except Exception as e:
                                log.warning(
                                    "Evening message failed for %s: %s", cid, e
                                )
                                if is_telegram_block_error(e):
                                    _mark_telegram_blocked(cid, profile)
                                if isinstance(e, ClaudeBillingError):
                                    raise
        except ClaudeBillingError as e:
            log.error("daily_check stopped: Claude billing error: %s", e)
        except Exception as e:
            log.exception("daily_check_job crashed: %s", e)

    async def task_reminder_job() -> None:
        try:
            await _run_task_reminders(bot)
        except Exception as e:
            log.exception("task_reminder_job crashed: %s", e)

    async def onboarding_reminder_job() -> None:
        """One reminder if onboarding stalled 2+ hours after user shared their name."""
        now = datetime.now(tz)
        if not reminder_flows_restored:
            reminder_flows_restored.append(True)
            n = await asyncio.to_thread(_restore_recent_flows)
            log.info("onboarding_reminder: restored %s onboarding states after start", n)
            try:
                moved = await asyncio.to_thread(_fix_guessed_timezones)
                if moved:
                    log.info("timezone fix: %s Russian-speaking profiles moved to Moscow", moved)
            except Exception as e:
                log.warning("timezone fix failed: %s", e)
        for cid, st in list(onboarding.items()):
            if not isinstance(st, dict):
                continue
            if st.get("reminder_sent"):
                continue
            first_done = bool(st.get("reminder_wait_sent"))  # 30.11.2026: «я тебя жду» after 15 min
            step = st.get("step")
            if step in (ob.OB_DONE, None):
                continue
            if cid in pending_morning or cid in pending_evening:
                continue
            prof_rem = user_profiles.get(str(cid)) or db_store.get_profile(cid)
            if isinstance(prof_rem, dict) and str(prof_rem.get("main_goal") or "").strip():
                wrote_today = (
                    str(prof_rem.get("last_user_message_date") or "")[:10]
                    == _profile_local_date(prof_rem).isoformat()
                )
                if wrote_today:
                    continue
            # no name yet: she pressed start and went quiet. One short nudge for the
            # name too (Anya, 22.11.2026: 38% of starts never answer the greeting)
            no_name = not str(st.get("name") or "").strip()
            if no_name and (step != ob.OB_NAME or st.get("age_blocked")):
                continue
            last_activity = st.get("last_activity_at")
            if not last_activity:
                continue
            if isinstance(last_activity, str):
                try:
                    last_activity = datetime.fromisoformat(last_activity)
                except ValueError:
                    continue
            if last_activity.tzinfo is None:
                # stored as the server's naive local time (datetime.now()); `now` here is in
                # the bot's zone (UTC+7), so comparing it naively made every pause look 7
                # hours long and the "ты там?" reminder came minutes after her last reply
                minutes_idle = (datetime.now() - last_activity).total_seconds() / 60
            else:
                minutes_idle = (now - last_activity).total_seconds() / 60
            if minutes_idle < (120 if first_done else ONBOARDING_REMINDER_FIRST_MIN):
                continue
            if minutes_idle > ONBOARDING_REMINDER_MAX_IDLE_MIN:
                continue  # stalled days ago: the win-back messages take it from here
            if _onboarding_reminder_quiet(st, prof_rem if isinstance(prof_rem, dict) else None, now):
                continue  # night where she is: the reminder waits for the morning
            try:
                lang = str(st.get("lang") or st.get("language_code") or "en")
                name = names.real_name(st.get("name"))
                if no_name:
                    text = ob.s("onboarding_reminder_noname", lang)
                else:
                    reminder = ob.s("onboarding_reminder" if first_done else "onboarding_reminder_wait", lang)
                    text = f"{name}, {reminder}" if name else names.cap(reminder)
                await bot.send_message(chat_id=cid, text=text)
                if no_name or first_done:
                    st["reminder_sent"] = True
                else:
                    st["reminder_wait_sent"] = True
                _persist_cid_flow(cid)  # so a restart doesn't send it twice
            except Exception as e:
                log.warning("onboarding_reminder failed cid=%s: %s", cid, e)

    scheduler.add_job(
        daily_check_job,
        IntervalTrigger(minutes=1, timezone=tz),
        id="daily_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        task_reminder_job,
        IntervalTrigger(
            minutes=1,
            timezone=tz,
            start_date=datetime.now(tz).replace(second=30, microsecond=0),
        ),
        id="task_reminders",
        replace_existing=True,
    )
    scheduler.add_job(
        onboarding_reminder_job,
        IntervalTrigger(minutes=15, timezone=tz),
        id="onboarding_reminder_job",
        misfire_grace_time=300,  # the loop is often ~10 s late; the default 1 s skipped runs
        replace_existing=True,
    )

    async def winback_job() -> None:
        """Evening messages to people who went quiet (winback.py)."""
        import winback

        try:
            plan = await asyncio.to_thread(_winback_plan, datetime.now(timezone.utc))
            if not plan:
                return
            state = await asyncio.to_thread(db_store.kv_get, winback.KV_KEY) or {}
            for item in plan[:WINBACK_PER_RUN]:
                if await _winback_send(bot, item, model_chain):
                    st = state.get(str(item["cid"])) if isinstance(state.get(str(item["cid"])), dict) else {}
                    state[str(item["cid"])] = winback.after_send(st, item["anchor"], item["today"], item["kind"])
                    await asyncio.to_thread(db_store.kv_set, winback.KV_KEY, state)
        except ClaudeBillingError as e:
            log.error("winback stopped: Claude billing error: %s", e)
        except Exception as e:
            log.exception("winback_job crashed: %s", e)

    async def survey_job() -> None:
        try:
            import survey

            if not survey.window_open(datetime.now(timezone.utc)):
                return
            plan = await asyncio.to_thread(_survey_plan, datetime.now(timezone.utc))
            left = survey.left_to_send(await asyncio.to_thread(db_store.kv_get_strict, survey.KV_KEY))
            for item in plan[:min(SURVEY_PER_RUN, left)]:
                if survey.window_open(datetime.now(timezone.utc)):
                    await _survey_send(bot, item)
        except Exception as e:
            log.exception("survey_job crashed: %s", e)

    if SURVEY_SEND:
        scheduler.add_job(
            survey_job,
            IntervalTrigger(minutes=20, timezone=tz),
            id="survey_job",
            misfire_grace_time=300,
            replace_existing=True,
        )

    if WINBACK_ENABLED:
        scheduler.add_job(
            winback_job,
            IntervalTrigger(minutes=20, timezone=tz),
            id="winback_job",
            misfire_grace_time=300,  # the loop is often ~10 s late; the default 1 s skipped runs
            replace_existing=True,
        )

    async def threads_publish_job() -> None:
        try:
            def _tick() -> list[str]:
                items = threads_publisher.load(db_store.kv_get)
                notes: list[str] = []
                # each account with something still to do gets its own tick and token
                for account in threads_publisher.ACCOUNTS:
                    if not any(
                        threads_publisher.account_of(x) == account
                        and (x.get("status") == "queued"
                             or (x.get("status") == "posted" and x.get("reply") and not x.get("chain")))
                        for x in items
                    ):
                        continue
                    token = _threads_token(account)
                    notes += threads_publisher.run_once(
                        db_store.kv_get, db_store.kv_set, token, account=account
                    )
                return notes

            for note in await asyncio.to_thread(_tick):
                await notify_admin(bot, note)
        except Exception as e:
            log.warning("threads_publish_job failed: %s", str(e)[:200])

    scheduler.add_job(
        threads_publish_job,
        IntervalTrigger(
            minutes=1,
            timezone=tz,
            start_date=datetime.now(tz).replace(second=45, microsecond=0),
        ),
        id="threads_publish",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        # the loop is often a few seconds late; the default 1 s grace skipped every run
        misfire_grace_time=50,
    )
    scheduler.start()
    log.info(
        "Scheduler started: daily_check (:00), task_reminders (:30), onboarding_reminder (15m) (%s)",
        tz,
    )

    await telegram_app.initialize()
    await telegram_app.start()
    await bot.delete_webhook(drop_pending_updates=False)
    await asyncio.sleep(3)
    await telegram_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    global _bot_loop
    _bot_loop = asyncio.get_running_loop()  # the Mini App API (worker threads) starts bot jobs here
    log.info(
        "Telegram polling started. Claude primary=%s chain=%s",
        model_chain[0],
        model_chain[:5],
    )

    try:
        await bot.set_my_commands([])
        log.info("Bot commands menu cleared.")
    except Exception as e:
        log.warning("set_my_commands failed: %s", e)


async def _shutdown_bot() -> None:
    global telegram_app, scheduler
    if telegram_app is not None:
        with suppress(Exception):
            if telegram_app.updater and telegram_app.updater.running:
                await telegram_app.updater.stop()
        with suppress(Exception):
            await telegram_app.stop()
        with suppress(Exception):
            await telegram_app.shutdown()
        telegram_app = None
    if scheduler is not None:
        with suppress(Exception):
            scheduler.shutdown(wait=False)
        scheduler = None
    log.info("Bot polling and scheduler stopped.")


BOOTSTRAP_ATTEMPTS = 4


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 20.11.2026: a Telegram timeout during startup left the bot silent for an hour
    # while /health said ok. Retry a few times, then exit so Railway restarts us.
    for attempt in range(1, BOOTSTRAP_ATTEMPTS + 1):
        try:
            await _bootstrap_bot()
            break
        except Exception:
            log.exception("Bootstrap failed (attempt %s/%s)", attempt, BOOTSTRAP_ATTEMPTS)
            await _shutdown_bot()
            if attempt == BOOTSTRAP_ATTEMPTS:
                log.error("Bot could not start; exiting so Railway restarts the service")
                os._exit(1)
            await asyncio.sleep(10 * attempt)
    try:
        yield
    finally:
        await _shutdown_bot()


# Глобальный ASGI-объект, который ищет Railway / uvicorn: `uvicorn main:app`
app = FastAPI(title="SpiceSpace Bot API", version="1.0.0", lifespan=_lifespan)


@app.middleware("http")
async def _no_cache_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    elif path.startswith("/webapp/") and (
        path.endswith(".js")
        or path.endswith(".html")
        or path.endswith(".css")
    ):
        # ?v=... changes with every release, so such a file never needs to be asked about again
        if request.query_params.get("v") and response.status_code == 200 and not path.endswith(".html"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
    elif path.startswith("/webapp/assets/") and response.status_code == 200:
        response.headers["Cache-Control"] = "public, max-age=604800"
    return response


# allow_credentials must be False when allow_origins is ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

if (WEBAPP_DIR / "index.html").is_file():
    app.mount(
        "/webapp",
        StaticFiles(directory=str(WEBAPP_DIR), html=True),
        name="webapp",
    )
    log.info("Mini App static files mounted at /webapp")


@app.get("/")
async def root() -> dict:
    """Полезный ответ для тех, кто открыл Railway URL руками вместо Mini App."""
    return {
        "service": "SpiceSpace Bot API",
        "ok": True,
        "endpoints": [
            "/health",
            "/api/profile?telegram_id=<digits>",
            "/api/calendar",
            "/api/milestone",
            "/api/tasks",
        ],
        "miniapp": _mini_app_url(),
        "webapp_static": (WEBAPP_DIR / "index.html").is_file(),
    }


@app.middleware("http")
async def _log_slow_api(request: Request, call_next):
    t0 = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    if request.url.path.startswith("/api/") and ms > 300:
        log.info("slow api %s %s %.0fms", request.method, request.url.path, ms)
    return response


@app.get("/health")
async def health() -> dict[str, str | bool]:
    from onboarding_flow import BOT_BUILD

    return {"ok": True, "build": BOT_BUILD}


def _is_admin_request(request: Request) -> bool:
    """Admin = secret ADMIN_STATS_KEY in the X-Admin-Key header, or Telegram-signed
    initData of the admin account. A bare admin id is not enough: ids are not secret."""
    expected = os.getenv("ADMIN_STATS_KEY", "").strip()
    given = request.headers.get("X-Admin-Key", "").strip()
    if expected and given and hmac.compare_digest(given.encode(), expected.encode()):
        return True
    init_data = _extract_init_data(request)
    if init_data:
        user_obj = _validate_init_data(init_data)
        if user_obj and str(user_obj.get("id")) == str(ADMIN_TELEGRAM_ID):
            return True
    return False


@app.get("/api/admin/claude_balance")
async def admin_claude_balance(request: Request) -> dict:
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")
    import claude_balance

    now = datetime.now(timezone.utc)
    stored = await asyncio.to_thread(db_store.kv_get, claude_balance.KV_KEY)
    since = now - timedelta(days=8)
    at = claude_balance.parse_ts((stored or {}).get("at"))
    if at is not None and at < since:
        since = at
    rows = await asyncio.to_thread(db_store.claude_usage_rows_since, since.isoformat(timespec="seconds"))
    out = claude_balance.summarize(rows or [], stored, now, spice_stats._tz())
    out["usage_readable"] = rows is not None
    return out


@app.post("/api/admin/claude_balance")
async def admin_claude_balance_set(request: Request) -> dict:
    """The owner types the balance she sees in the Anthropic console."""
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")
    import claude_balance

    try:
        body = await request.json()
        value = round(float(str(body.get("balance_usd")).replace(",", ".")), 2)
    except Exception:
        raise HTTPException(status_code=400, detail="balance_usd")
    if not (0 <= value <= 100000):
        raise HTTPException(status_code=400, detail="balance_usd")
    rec = {"balance_usd": value, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if not await asyncio.to_thread(db_store.kv_set, claude_balance.KV_KEY, rec):
        raise HTTPException(status_code=500, detail="not saved")
    return {"ok": True, **rec}


@app.get("/api/admin/lava_balance")
async def admin_lava_balance(request: Request) -> dict:
    """Earned on lava.top after its fee (amounts only, no buyers)."""
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")
    import lava_balance

    stored = await asyncio.to_thread(db_store.kv_get, lava_balance.KV_KEY)
    try:
        invoices = await lava_pay.list_invoices()
    except Exception as e:
        log.warning("lava invoices not read: %s", e)
        raise HTTPException(status_code=502, detail="lava unavailable") from e
    return lava_balance.summarize(invoices, stored, datetime.now(timezone.utc), spice_stats._tz())


@app.post("/api/admin/lava_balance")
async def admin_lava_balance_set(request: Request) -> dict:
    """The owner types the balance she sees in lava (after a withdrawal, say)."""
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")
    import lava_balance

    try:
        body = await request.json()
        code = str(body.get("currency") or "").upper()
        value = round(float(str(body.get("value")).replace(",", ".")), 2)
    except Exception:
        raise HTTPException(status_code=400, detail="value")
    if code not in lava_balance.CURRENCIES or not (0 <= value <= 100_000_000):
        raise HTTPException(status_code=400, detail="value")
    stored = await asyncio.to_thread(db_store.kv_get, lava_balance.KV_KEY)
    stored = dict(stored) if isinstance(stored, dict) else {}
    stored[code] = {"value": value, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if not await asyncio.to_thread(db_store.kv_set, lava_balance.KV_KEY, stored):
        raise HTTPException(status_code=500, detail="not saved")
    return {"ok": True}


@app.get("/api/admin/stats")
async def admin_stats(request: Request) -> dict:
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")

    now = datetime.now(timezone.utc)
    # days by the owner's clock (Saigon), not UTC (Anya, 23.11.2026)
    owner_now = now.astimezone(spice_stats._tz())
    today = owner_now.strftime("%Y-%m-%d")
    week_ago = (owner_now - timedelta(days=7)).strftime("%Y-%m-%d")
    day3_ago = (owner_now - timedelta(days=3)).strftime("%Y-%m-%d")
    day_start_utc = (
        owner_now.replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    )

    profiles = db_store.load_all_profiles()
    message_counts: dict[str, int] = {}
    total_message_counts: dict[str, int] = {}
    replied_today: set[str] = set()
    if getattr(db_store, "_use_supabase", False):
        rows = db_store._request(
            "GET",
            f"conversation_history?role=eq.user&created_at=gte.{day_start_utc}&select=user_id",
        ) or []
        for r in rows:
            if isinstance(r, dict):
                uid = str(r.get("user_id"))
                if not uid:
                    continue
                replied_today.add(uid)
                message_counts[uid] = message_counts.get(uid, 0) + 1
        all_rows = db_store._request(
            "GET",
            "conversation_history?role=eq.user&select=user_id",
        ) or []
        for r in all_rows:
            if isinstance(r, dict):
                uid = str(r.get("user_id"))
                if not uid:
                    continue
                total_message_counts[uid] = total_message_counts.get(uid, 0) + 1
    users: list[dict] = []
    for uid, prof in profiles.items():
        if not isinstance(prof, dict):
            continue
        uid_str = str(uid)
        last_morning = str(prof.get("last_morning_sent_date") or "")
        last_evening = str(prof.get("last_evening_sent_date") or "")
        last_active = max(last_morning, last_evening) if (last_morning or last_evening) else ""
        # the day she came, by the owner's clock (Saigon), like «today» (Anya, 23.11.2026)
        created_day = spice_stats.local_day(prof.get("created_at"))
        created = created_day.isoformat() if created_day else ""
        users.append(
            {
                "created": created,
                "user_id": uid_str,
                "name": prof.get("name") or "—",
                "main_goal": str(prof.get("main_goal") or "")[:60],
                "streak": int(prof.get("streak") or 0),
                "current_week": int(prof.get("current_week") or 1),
                "last_active": last_active,
                "timezone": prof.get("timezone") or "—",
                "has_goal": bool(prof.get("main_goal")),
                "onboarding_done": bool(prof.get("name") and prof.get("main_goal")),
                "active_today": last_active == today,
                # people still in onboarding are not counted as «replied»
                "replied_today": uid_str in replied_today
                and bool(prof.get("name") and prof.get("main_goal"))
                and not onboarding.get(int(uid_str) if uid_str.lstrip("-").isdigit() else 0),
                "messages_today": message_counts.get(uid_str, 0),
                "messages_total": total_message_counts.get(uid_str, 0),
                "active_week": last_active >= week_ago if last_active else False,
                "churned": last_active < day3_ago if last_active else True,
            }
        )

    users.sort(key=lambda x: x.get("last_active") or "", reverse=True)
    total = len(users)
    onboarded = sum(1 for u in users if u.get("onboarding_done"))
    active_today = sum(1 for u in users if u.get("active_today"))
    replied_today_count = sum(1 for u in users if u.get("replied_today"))
    active_week = sum(1 for u in users if u.get("active_week"))
    churned = sum(1 for u in users if u.get("churned") and u.get("onboarding_done"))
    streak_3plus = sum(1 for u in users if int(u.get("streak") or 0) >= 3)
    new_today = sum(1 for u in users if u.get("created") == today)
    new_week = sum(1 for u in users if (u.get("created") or "") >= week_ago)
    # Paid = an active lava.top plan. Premium without it is free access given by hand
    # (the focus group from May-June, until 31.12): it used to be counted as paying.
    premium = [
        p for p in profiles.values()
        if isinstance(p, dict) and _profile_is_premium_active(p, now.date())
    ]
    paying = sum(1 for p in premium if str(p.get("plan") or "").startswith("lava_"))
    free_access = len(premium) - paying

    return {
        "stats": {
            "total": total,
            "onboarded": onboarded,
            "active_today": active_today,
            "replied_today": replied_today_count,
            "active_week": active_week,
            "churned": churned,
            "streak_3plus": streak_3plus,
            "new_today": new_today,
            "new_week": new_week,
            "paying": paying,
            "free_access": free_access,
        },
        "users": users,
    }


def _stats_key_ok(request: Request) -> bool:
    expected = os.getenv("STATS_EXPORT_KEY", "").strip()
    given = request.headers.get("X-Stats-Key", "").strip()
    if expected and given and hmac.compare_digest(given.encode(), expected.encode()):
        return True
    return _is_admin_request(request)


def _add_trial_funnel(spice: dict, profiles: dict, msg_rows: list[dict], report_day: date) -> None:
    """Trial funnel by day (Anya, 23.11.2026): counts only, merged into the daily stats."""
    people: dict[str, dict] = {}
    for uid, p in (profiles or {}).items():
        if not isinstance(p, dict):
            continue
        flags = p.get("cycle_flags") if isinstance(p.get("cycle_flags"), dict) else {}
        if not (spice_stats._onboarded(p) or flags.get("ob_time")):
            continue  # still in onboarding: no trial yet
        raw = str(p.get("trial_start_date") or p.get("cycle_start_date") or "").strip()[:10]
        try:
            start = date.fromisoformat(raw)
        except ValueError:
            continue
        people[str(uid)] = {
            "start": start,
            "tz": resolve_user_timezone(p),
            "label": spice_stats.profile_label(p),
            "done_at": flags.get("ob_done_at") if isinstance(flags.get("ob_done_at"), str) else None,
            "flags": flags,
        }
    times: dict[str, list[str]] = {}
    for r in msg_rows or []:
        uid = str(r.get("user_id") or "")
        if uid in people and r.get("created_at"):
            times.setdefault(uid, []).append(str(r["created_at"]))
    funnel = spice_stats.build_trial_funnel(people, times, report_day)
    day = spice.setdefault("day_by_label", {})
    totals = spice.setdefault("day_totals", {})
    for label, counts in funnel["day_by_label"].items():
        b = day.setdefault(label, spice_stats._empty_counts())
        for k, v in counts.items():
            b[k] = b.get(k, 0) + v
    for k in spice_stats._empty_trial():
        totals[k] = sum(int(b.get(k) or 0) for b in day.values())
    spice["trial_cohorts"] = funnel["cohorts"]
    spice.setdefault("notes", {})["trial_funnel"] = spice_stats.TRIAL_FUNNEL_NOTE


def _message_days_by_user(rows: list[dict]) -> dict[str, set]:
    out: dict[str, set] = {}
    for r in rows:
        uid = str(r.get("user_id") or "")
        d = spice_stats.local_day(r.get("created_at"))
        if uid and d:
            out.setdefault(uid, set()).add(d)
    return out


@app.get("/api/winback/preview")
async def winback_preview(request: Request) -> dict:
    """Owner-only: who would get a win-back message today (no names, no texts sent)."""
    if not _stats_key_ok(request):
        raise HTTPException(status_code=403, detail="forbidden")
    plan = await asyncio.to_thread(_winback_plan, datetime.now(timezone.utc), check_hour=False)
    counts: dict[str, int] = {}
    for it in plan:
        key = f"{it['kind']}_{it['n']}"
        counts[key] = counts.get(key, 0) + 1
    return {"enabled": WINBACK_ENABLED, "due_today": len(plan), "by_kind_and_step": counts}


def _threads_token(account: str) -> str:
    """Token of a Threads account (ru: THREADS_ACCESS_TOKEN, en: THREADS_ACCESS_TOKEN_EN),
    the weekly-refreshed copy from app_kv when there is one. Never logged or returned."""
    spec = threads_publisher.ACCOUNTS[threads_publisher.norm_account(account)]
    token, _info = meta_stats.current_token(
        spec["kind"], spec["env"], meta_stats.THREADS_REFRESH_URL,
        "th_refresh_token", db_store.kv_get, db_store.kv_set,
    )
    return token


@app.get("/api/admin/threads_search")
async def admin_threads_search(
    request: Request,
    q: str = Query(..., min_length=1, max_length=100),
    search_type: str = Query(default="TOP"),
    account: str = Query(default="ru"),
) -> dict:
    """Threads keyword search for the owner (Anya, 30.11.2026: for Meta App Review of threads_keyword_search,
    then for finding viral topics). Until Meta approves it, Threads searches only the account's own posts."""
    if not _is_admin_request(request):
        raise HTTPException(status_code=403, detail="forbidden")
    st = "RECENT" if str(search_type).upper() == "RECENT" else "TOP"
    token = await asyncio.to_thread(_threads_token, account)
    if not token:
        return {"ok": False, "error": "no Threads token for this account", "items": []}

    def _search() -> dict:
        import urllib.error
        import urllib.parse
        import urllib.request

        params = urllib.parse.urlencode({
            "q": q, "search_type": st, "limit": 50, "access_token": token,
            "fields": "id,text,permalink,timestamp,username,media_type,has_replies",
        })
        try:
            with urllib.request.urlopen(f"https://graph.threads.net/v1.0/keyword_search?{params}", timeout=30) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace").replace(token, "<token>")
            try:
                msg = json.loads(body).get("error", {}).get("message") or body
            except ValueError:
                msg = body
            return {"ok": False, "error": f"Threads {e.code}: {str(msg)[:200]}", "items": []}
        items = [{k: x.get(k) for k in ("id", "text", "permalink", "timestamp", "username", "media_type", "has_replies")}
                 for x in data.get("data") or []]
        return {"ok": True, "items": items}

    out = await asyncio.to_thread(_search)
    out.update({"q": q, "search_type": st})
    return out


@app.get("/api/threads/queue")
async def threads_queue_get(request: Request) -> dict:
    """Owner-only: what is queued / posted in Threads (no tokens). Every item has
    `account` ("ru" / "en"); ?account=en shows one account only."""
    if not _stats_key_ok(request):
        raise HTTPException(status_code=403, detail="forbidden")
    items = await asyncio.to_thread(threads_publisher.load, db_store.kv_get)
    out = threads_publisher.summary(items)
    only = str(request.query_params.get("account") or "").strip()
    if only:
        out = [x for x in out if x["account"] == threads_publisher.norm_account(only)]
    links_day = str(request.query_params.get("links") or "").strip()
    if links_day:
        # ?links=YYYY-MM-DD: public links to that day's threads and replies, so the
        # owner can open them (permalinks only, never the token)
        def _links() -> None:
            tokens: dict[str, str] = {}
            for x in out:
                if x.get("day") != links_day:
                    continue
                acc = x["account"]
                if acc not in tokens:
                    tokens[acc] = _threads_token(acc)
                for k in ("post_id", "reply_id", "reply2_id", "reply3_id"):
                    if x.get(k) and tokens[acc]:
                        x[k.replace("_id", "_link")] = threads_publisher.permalink(tokens[acc], x[k])
        await asyncio.to_thread(_links)
    return {"items": out}


@app.post("/api/threads/queue")
async def threads_queue_put(request: Request) -> dict:
    """Owner-only: the day's picked threads → scheduled into pools (ru from 2.12.2026: morning 7-9,
    day 12-14, evening 19-21:30, night 23-01 Moscow, 10 each).
    Body: {"date": "YYYY-MM-DD", "account": "ru"|"en" (default "ru"),
           "items": [{tid, pool?, text, reply?, reply2?, reply3?}], "cancel": false}
    The date is the account's own calendar day (Moscow for ru, US Eastern for en)."""
    if not _stats_key_ok(request):
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        body = await request.json()
        day = date.fromisoformat(str(body.get("date") or ""))
    except Exception:
        raise HTTPException(status_code=400, detail="need date YYYY-MM-DD and items")
    raw_account = str(body.get("account") or "ru").strip().lower()
    if raw_account not in threads_publisher.ACCOUNTS:
        raise HTTPException(status_code=400, detail="account must be ru or en")
    account = raw_account
    if body.get("cancel"):
        n = await asyncio.to_thread(
            threads_publisher.cancel_day, db_store.kv_get, db_store.kv_set, day, account
        )
        return {"account": account, "cancelled": n}
    items = body.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="items must be a non-empty list")
    try:
        queued = await asyncio.to_thread(
            threads_publisher.put_day, db_store.kv_get, db_store.kv_set, day, items, None, account
        )
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)[:200])
    token_set = bool(os.getenv(threads_publisher.ACCOUNTS[account]["env"], "").strip())
    out: dict = {"account": account, "items": threads_publisher.summary(queued)}
    if not token_set:
        out["warning"] = f"{threads_publisher.ACCOUNTS[account]['env']} is not set in Railway: nothing will be posted"
    return out


@app.get("/api/stats/daily")
async def stats_daily(request: Request) -> dict:
    """Numbers for the owner's content dashboard. No tokens or personal data inside:
    only counts by ?start= label, plus Threads/Instagram post numbers."""
    if not _stats_key_ok(request):
        raise HTTPException(status_code=403, detail="forbidden")
    raw_day = str(request.query_params.get("date") or "").strip()
    try:
        report_day = date.fromisoformat(raw_day) if raw_day else spice_stats.owner_yesterday()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    want_meta = str(request.query_params.get("meta") or "1") != "0"

    since = datetime.combine(
        report_day - timedelta(days=spice_stats.COHORT_DAYS + 5), datetime.min.time(), tzinfo=timezone.utc
    ).isoformat(timespec="seconds")
    profiles = await asyncio.to_thread(db_store.load_all_profiles)
    msg_rows = await asyncio.to_thread(db_store.user_message_times_since, since)
    payments = await asyncio.to_thread(db_store.lava_payments_all)
    spice = spice_stats.build_spice_stats(
        profiles, _message_days_by_user(msg_rows), payments, report_day
    )
    _add_trial_funnel(spice, profiles, msg_rows, report_day)
    out: dict = {
        "date": report_day.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "spice": spice,
    }
    import survey

    out["survey"] = survey.stats(await asyncio.to_thread(db_store.kv_get, survey.KV_KEY))
    if want_meta:
        out.update(
            await asyncio.to_thread(meta_stats.collect_all, db_store.kv_get, db_store.kv_set)
        )
    return out


@app.get("/api/profile")
def get_profile(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    """
    Profile lookup for the Mini App.

    Two auth paths are supported:
    - Telegram initData (preferred) — HMAC validated against TELEGRAM_BOT_TOKEN.
    - ?telegram_id=<digits> — simple MVP path for local/manual checks.
    """
    tid = _auth_telegram_id(request, telegram_id)

    profile = db_store.get_profile(tid)
    if not isinstance(profile, dict):
        log.info("api/profile 404 user_id=%s (нет профиля в БД)", tid)
        raise HTTPException(status_code=404, detail="profile not found")
    user_profiles.pop(tid, None)
    user_profiles[tid] = profile
    _note_fe_opened(tid, profile)
    summaries = db_store.list_daily_summaries(tid)

    user_obj = _validate_init_data(_extract_init_data(request))
    return {
        "profile": _enrich_profile_for_api(
            profile, tid, with_summaries=False, summaries=summaries
        ),
        "user": user_obj if isinstance(user_obj, dict) else None,
    }


def _purge_user_runtime(chat_id: int) -> None:
    """Очистка RAM-состояния пользователя после сброса профиля."""
    tid = str(chat_id)
    histories.pop(chat_id, None)
    db_store.delete_user_facts(chat_id)
    db_store.delete_personality(chat_id)
    db_store.delete_history(chat_id)
    onboarding.pop(chat_id, None)
    pending_morning.pop(chat_id, None)
    pending_evening.pop(chat_id, None)
    pending_natural_reminder.pop(chat_id, None)
    flow_mismatch_streak.pop(chat_id, None)
    last_bot_outgoing_text.pop(chat_id, None)
    last_reminder_task_id.pop(chat_id, None)
    subscribers.discard(chat_id)
    user_profiles.pop(tid, None)
    db_store.delete_all_tasks(chat_id)
    with tasks_lock:
        before = len(tasks_store)
        tasks_store[:] = [
            t for t in tasks_store if int(t.get("telegram_id") or 0) != chat_id
        ]
        if len(tasks_store) != before:
            _save_tasks_to_disk_locked()


@app.post("/api/profile/reset")
async def reset_profile_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    _purge_user_runtime(int(tid))
    if not db_store.delete_profile(tid):
        raise HTTPException(status_code=500, detail="reset incomplete: profile still present")
    _purge_user_runtime(int(tid))  # again: nothing may have been re-cached meanwhile
    db_store.delete_flow_blob(tid)
    return {"ok": True}


@app.post("/api/profile/stop")
async def stop_profile_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    cid = int(tid)
    subscribers.discard(cid)
    pending_morning.pop(cid, None)
    pending_evening.pop(cid, None)
    db_store.save_subscriber(cid, False)
    prof = user_profiles.get(tid) or db_store.get_profile(tid)
    if isinstance(prof, dict):
        prof["daily_enabled"] = False
        db_store.upsert_profile(cid, prof)
        user_profiles[tid] = prof
    return {"ok": True}


class SubscribePayload(BaseModel):
    plan: str = Field(default="4weeks", max_length=32)


@app.post("/api/subscribe")
async def subscribe_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
    body: SubscribePayload | None = Body(default=None),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    if lava_pay.enabled():
        if not telegram_app or not telegram_app.bot:
            raise HTTPException(status_code=503, detail="bot unavailable")
        prof = _resolve_user_profile(tid)
        prof = prof if isinstance(prof, dict) else {}
        plan = (body.plan if body else "").strip()
        if plan in lava_pay.PLANS:
            # chosen on the Mini App card: no second «choose a period» step in the chat
            with suppress(Exception):
                await lava_pay.load_offers()
            if plan in lava_pay.available_plans():
                _pay_mark(int(tid), "open", prof)
                await _lava_choose(telegram_app.bot, int(tid), prof, plan)
                return {"ok": True, "chat": True}
        await _lava_send_start(telegram_app.bot, int(tid), prof)
        return {"ok": True, "chat": True}
    if not SUBSCRIPTIONS_ENABLED:
        raise HTTPException(status_code=503, detail="subscriptions disabled")
    plan = (body.plan if body else "4weeks").strip()
    if plan not in SUBSCRIPTION_PLANS:
        raise HTTPException(status_code=400, detail="invalid plan")
    if not telegram_app or not telegram_app.bot:
        raise HTTPException(status_code=503, detail="bot unavailable")
    try:
        await send_subscription_invoice(int(tid), plan, telegram_app.bot)
    except Exception as e:
        log.exception("subscribe invoice failed tid=%s plan=%s: %s", tid, plan, e)
        raise HTTPException(status_code=500, detail="invoice failed") from e
    return {"ok": True}


@app.post("/api/lava/webhook")
async def lava_webhook(request: Request) -> dict:
    """lava.top payment events.

    With LAVA_WEBHOOK_KEY set, the secret in the request must match. Without it,
    every event is checked against lava's own record of the contract (fetched with
    our API key), so a forged request cannot open access.
    """
    signed = lava_pay.webhook_authorized(dict(request.headers))
    if lava_pay.webhook_secret_set() and not signed:
        raise HTTPException(status_code=401, detail="unauthorized")
    if not lava_pay.enabled():
        raise HTTPException(status_code=503, detail="lava not configured")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="bad json")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="bad body")
    ev = lava_pay.parse_event(body)
    if ev["kind"] == "other":
        log.info("lava webhook ignored event=%s status=%s", ev["event"], body.get("status"))
        return {"ok": True}
    if not signed:
        try:
            contract = await lava_pay.get_contract(ev["contract_id"])
        except Exception as e:
            log.warning("lava webhook check failed contract=%s: %s", ev["contract_id"], e)
            raise HTTPException(status_code=503, detail="check failed") from e
        if not lava_pay.contract_confirms(ev, contract):
            log.warning("lava webhook not confirmed event=%s contract=%s", ev["event"], ev["contract_id"])
            raise HTTPException(status_code=401, detail="unconfirmed")
    if not telegram_app or not telegram_app.bot:
        raise HTTPException(status_code=503, detail="bot unavailable")
    try:
        found = await _lava_apply_event(telegram_app.bot, ev)
    except HTTPException:
        raise
    except Exception as e:
        log.exception("lava webhook failed event=%s: %s", ev["event"], e)
        raise HTTPException(status_code=500, detail="failed") from e
    return {"ok": True, "matched": found}


@app.post("/api/subscription/cancel")
async def cancel_subscription_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    """Turn off auto-renewal; access stays until the paid end."""
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    tag = lava_pay.parse_profile_tag(profile.get("plan"))
    if not tag or not tag.get("root") or not tag.get("email"):
        raise HTTPException(status_code=400, detail="no lava subscription")
    if not tag.get("cancelled"):
        try:
            await lava_pay.cancel_subscription(tag["root"], tag["email"])
        except lava_pay.LavaError as e:
            log.warning("lava cancel failed tid=%s: %s", tid, e)
            raise HTTPException(status_code=502, detail="cancel failed") from e
        updated = db_store.update_profile(
            int(tid),
            {"plan": lava_pay.profile_tag(tag["plan"], tag["root"], tag["email"], cancelled=True)},
        )
        if isinstance(updated, dict):
            user_profiles[tid] = updated
            profile = updated
        end = str(profile.get("subscription_end") or "")[:10]
        lang = ui_lang(profile)
        if telegram_app and telegram_app.bot and end:
            with suppress(Exception):
                await telegram_app.bot.send_message(
                    chat_id=int(tid),
                    text=lava_pay.t(lang, "cancelled", end=_lava_end_text(end, lang)),
                )
        log.info("lava auto-renew cancelled from mini app tid=%s", tid)
    return {"ok": True, "subscription": _subscription_info(profile)}


class TimezonePayload(BaseModel):
    timezone: str = Field(min_length=1, max_length=64)


class ProfilePatchPayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=50)


class TimesPatchPayload(BaseModel):
    morning_time: str | None = None
    evening_time: str | None = None


class LanguagePayload(BaseModel):
    language_code: str = Field(min_length=2, max_length=10)


@app.patch("/api/profile/language")
def patch_language(
    request: Request,
    payload: LanguagePayload,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    new_lang = payload.language_code.strip()[:10]
    if str(profile.get("language_code") or "") == new_lang:
        return {"ok": True}  # sent on every Mini App open; skip the write when unchanged
    profile["language_code"] = new_lang
    db_store.upsert_profile(int(tid), profile)
    user_profiles[tid] = profile
    return {"ok": True}


async def _begin_goal_change_from_webapp(tid: str, mode: str) -> dict:
    """Start change-weekly or change-12w dialog; notify user in Telegram chat."""
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    if not str(profile.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="profile incomplete")

    cid = int(tid)
    bot = telegram_app.bot if telegram_app else None
    model_chain = build_model_chain(select_model_id())

    if not bot:
        raise HTTPException(status_code=503, detail="bot unavailable")

    if mode == "weekly":
        sent = await ob.kickoff_change_weekly_dialog(
            bot, cid, profile, onboarding, model_chain
        )
        if not sent:
            onboarding.pop(cid, None)
            raise HTTPException(status_code=502, detail="telegram send failed")
    elif mode == "12w":
        message = ob.start_change_12w(
            onboarding, cid, profile, list(histories.get(cid) or [])
        )
        try:
            await bot.send_message(chat_id=cid, text=sanitize_bot_reply(message))
        except Exception as e:
            onboarding.pop(cid, None)
            log.warning("goal_change send failed cid=%s mode=%s: %s", cid, mode, e)
            raise HTTPException(status_code=502, detail="telegram send failed") from e
    else:
        raise HTTPException(status_code=400, detail="invalid mode")

    return {"ok": True, "mode": mode}


@app.post("/api/profile/change-weekly")
async def change_weekly_goal_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    return await _begin_goal_change_from_webapp(tid, "weekly")


@app.post("/api/profile/change-12w")
async def change_12w_goal_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    return await _begin_goal_change_from_webapp(tid, "12w")


@app.patch("/api/profile")
async def patch_profile_endpoint(
    request: Request,
    payload: ProfilePatchPayload,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    if payload.name is None:
        raise HTTPException(status_code=400, detail="name is required")

    new_name = payload.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="name is required")
    profile["name"] = new_name[:50]

    db_store.upsert_profile(int(tid), profile)
    user_profiles[tid] = profile
    return {"ok": True, "profile": _enrich_profile_for_api(profile, tid)}


@app.patch("/api/profile/times")
async def patch_profile_times_endpoint(
    request: Request,
    payload: TimesPatchPayload,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    if payload.morning_time is None and payload.evening_time is None:
        raise HTTPException(status_code=400, detail="at least one time is required")

    profile, err = db_store.patch_profile_times(
        int(tid),
        morning_time=payload.morning_time.strip() if payload.morning_time else None,
        evening_time=payload.evening_time.strip() if payload.evening_time else None,
    )
    if err == "invalid_morning_time":
        raise HTTPException(status_code=400, detail="invalid morning_time")
    if err == "invalid_evening_time":
        raise HTTPException(status_code=400, detail="invalid evening_time")
    if err or not isinstance(profile, dict):
        log.error("api/profile/times save_failed uid=%s err=%s", tid, err)
        raise HTTPException(status_code=503, detail="save_failed")

    user_profiles[tid] = profile
    log.info(
        "api/profile/times saved uid=%s morning=%s evening=%s",
        tid,
        profile.get("morning_time") or profile.get("daily_time"),
        profile.get("evening_time"),
    )
    return {"ok": True, "profile": _enrich_profile_for_api(profile, tid)}


@app.patch("/api/profile/timezone")
def patch_profile_timezone_endpoint(
    request: Request,
    payload: TimezonePayload,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    new_tz = payload.timezone.strip()
    if not new_tz:
        raise HTTPException(status_code=400, detail="timezone is required")
    try:
        ZoneInfo(new_tz)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid timezone") from exc

    if str(profile.get("timezone") or "") == new_tz and _tz_confirmed(profile):
        return {"ok": True}  # sent on every Mini App open; skip the write when unchanged
    flags = profile.get("cycle_flags")
    said = flags.get("tz_said_at") if isinstance(flags, dict) else None
    if said and str(profile.get("timezone") or "") != new_tz:
        with suppress(ValueError, TypeError):
            if datetime.now(timezone.utc) - datetime.fromisoformat(str(said)) < timedelta(days=30):
                return {"ok": True}  # she told us herself; a wrong phone zone must not undo it
    _confirm_timezone(int(tid), profile, new_tz)  # the phone's zone beats our guess
    return {"ok": True, "profile": _enrich_profile_for_api(profile, tid)}


def _profile_cycle_start(profile: dict, user_id: str | int) -> date:
    raw = str(profile.get("cycle_start_date") or "").strip()[:10]
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    rows = db_store.list_daily_summaries(user_id)
    if rows:
        try:
            return date.fromisoformat(rows[0]["date"])
        except ValueError:
            pass
    return _profile_local_date(profile)


def _milestone_prompt(
    name: str, main_goal: str, vision: str, completed_days: int, lang: str
) -> str:
    if is_ru(lang):
        return f"""Напиши короткое персональное поздравление для пользователя.

Имя: {name}
Цель на 12 недель: {main_goal}
Мечта: {vision}
Выполнено дней подряд: {completed_days}

Правила:
- 2-3 предложения максимум
- Говори про ЕЁ конкретную цель — не общие слова
- Тон: тёплая подруга которая искренне радуется
- Упомяни цифру {completed_days} дней
- Свяжи с её целью или мечтой
- Каждый раз разный текст
- Без markdown, без восклицательных знаков через слово
- Один эмодзи максимум"""
    return f"""Write a short personal congratulation for the user.

Name: {name}
12-week goal: {main_goal}
Dream: {vision}
Days completed in a row: {completed_days}

Rules:
- 2-3 sentences at most
- Talk about HER specific goal, not general words
- Tone: a warm friend who is genuinely happy for her
- Mention the number {completed_days} days
- Connect it to her goal or dream
- Different text every time
- No markdown, no exclamation mark in every sentence
- One emoji at most
- Write in English"""


def _milestone_system(lang: str) -> str:
    if is_ru(lang):
        return "Пиши тепло и лично. Только текст поздравления."
    return "Write warmly and personally. Only the congratulation text."


def _milestone_fallback(name: str, completed_days: int, lang: str) -> str:
    if is_ru(lang):
        return names.lead(name, f"{completed_days} дней — ты реально двигаешься к своей цели 💚")
    return names.lead(name, f"{completed_days} days — you're really moving toward your goal 💚")


@app.get("/api/milestone")
def get_milestone(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    summaries = db_store.list_daily_summaries(tid)
    completed_days = sum(
        1 for s in summaries if s.get("task_completed") == "true"
    )

    if completed_days not in MILESTONE_DAYS:
        return {"milestone": None}

    fresh_profile = db_store.get_profile(tid)
    if not isinstance(fresh_profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    if db_store.milestone_already_shown(fresh_profile, completed_days):
        return {"milestone": None}

    name = names.real_name(fresh_profile.get("name"))
    main_goal = str(fresh_profile.get("main_goal") or "").strip()
    vision = str(fresh_profile.get("vision") or "").strip()
    lang = str(fresh_profile.get("language_code") or "en")

    prompt = _milestone_prompt(name, main_goal, vision, completed_days, lang)

    def generate_message() -> str:
        model_names = build_model_chain(select_model_id())
        for mid in model_names:
            try:
                text = claude_generate(
                    mid,
                    [{"role": "user", "content": prompt}],
                    system=(_milestone_system(lang) + "\n" + address_rule(fresh_profile)).strip() + "\n\n" + safety.medical_rule(lang),
                    max_tokens=150,
                    lang=lang,
                    feature="milestone",
                ).strip()
                if text:
                    return sanitize_bot_reply(text)
            except Exception as e:
                log.warning("milestone generate %s: %s", mid, e)
        return _milestone_fallback(name, completed_days, lang)

    message = generate_message()  # sync endpoint: already off the event loop

    fresh_profile = db_store.mark_milestone_shown(int(tid), completed_days)
    if isinstance(fresh_profile, dict):
        user_profiles[tid] = fresh_profile

    return {
        "milestone": {
            "days": completed_days,
            "message": message,
            "name": name,
        }
    }


@app.get("/api/calendar")
def calendar_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    start = _profile_cycle_start(profile, tid)
    today = _profile_local_date(profile)
    by_date: dict[str, str | None] = {}
    for r in db_store.list_daily_summaries(tid):
        d = str(r.get("date", ""))[:10]
        if d:
            by_date[d] = _effective_task_completed_from_row(r)
    today_summ = db_store.get_daily_summary(tid, today)
    if isinstance(today_summ, dict):
        by_date[today.isoformat()] = _effective_task_completed(today_summ)
    days: list[dict] = []
    for i in range(84):
        d = start + timedelta(days=i)
        iso = d.isoformat()
        day_index = i % 7
        days.append(
            {
                "date": iso,
                "task_completed": by_date.get(iso),
                "is_today": iso == today.isoformat(),
                "is_future": d > today,
                "week_index": i // 7,
                "day_index": day_index,
                "is_recap_day": day_index == 6,
            }
        )
    cw = max(1, min(12, int(profile.get("current_week") or 1)))
    weekly_score = _compute_weekly_score(profile, tid)
    return {
        "cycle_start_date": start.isoformat(),
        "current_week": cw,
        "weekly_score": weekly_score,
        "days": days,
    }


def _planner_paid(profile: dict, today: date) -> bool:
    if not SUBSCRIPTIONS_ENABLED or _is_owner(profile):
        return True
    return _profile_is_premium_active(profile, today) or _profile_in_trial(profile, today)


def _planner_payload(tid: str, profile: dict) -> dict:
    start = _profile_cycle_start(profile, tid)
    today = _profile_local_date(profile)
    weekly = str(profile.get("weekly_goal") or "").strip()
    days: dict[str, dict] = {}
    for r in db_store.list_daily_summaries(tid):
        d = str(r.get("date") or "")[:10]
        if not d:
            continue
        raw = db_store.normalize_task_completed(r.get("task_completed"))
        days[d] = {
            "task": _sanitize_today_task(str(r.get("task") or ""), weekly_goal=weekly),
            "mark": raw or _effective_task_completed_from_row(r),
        }
    try:
        summaries = db_store.load_cycle_weekly_summaries(tid, start.isoformat())
    except Exception as e:
        log.warning("planner weekly summaries uid=%s: %s", tid, e)
        summaries = []
    payload = planner.build(
        profile,
        start=start,
        today=today,
        days=days,
        week_summaries=summaries,
        paid=_planner_paid(profile, today),
        lang=ui_lang(profile),
    )
    return _planner_with_steps(payload, profile, start=start, today=today, days=days)


def _planner_with_steps(payload: dict, profile: dict, *, start: date, today: date, days: dict) -> dict:
    """Anya, 7.12.2026: the goal's steps - the checklist of today, the week tracker, «мой путь»."""
    n = max(1, (today - start).days + 1)
    day_marks = {d: (v or {}).get("mark") for d, v in days.items()}
    payload["path"] = {
        "day": min(84, n),
        "of": 84,
        "streak": goal_steps.streak(day_marks, today, start),
        "left": max(0, 84 - n),
    }
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    lang = ui_lang(profile)
    st = goal_steps.load(flags, lang)
    payload["today_steps"] = []
    payload["steps_all"] = goal_steps.brief(st, lang)
    if not st:
        return payload
    marks = goal_steps.marks_of(flags)

    def can(d: date) -> bool:
        return planner.mark_allowed(start, today, d)

    for wk in payload.get("weeks") or []:
        if wk.get("locked"):
            continue
        try:
            ws = date.fromisoformat(str(wk.get("start")))
        except ValueError:
            continue
        tr = goal_steps.week(st, marks, ws, today, can, lang)
        wk["steps"] = tr["steps"]
        if "pct" in tr:
            wk["pct"] = tr["pct"]
        if wk.get("current"):
            payload["today_steps"] = goal_steps.today_list(st, marks, today, lang)
    return payload


@app.post("/api/planner/step")
def planner_step_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
    body: dict | None = Body(default=None),
) -> dict:
    """A mark on one step of the goal (Anya, 7.12.2026): done / min / pause, or "" to take it away.
    Today and yesterday; the day's mark follows the steps (steps.py)."""
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    body = body if isinstance(body, dict) else {}
    mark = str(body.get("mark") or "")
    tc = goal_steps.MARKS.get(mark) if mark else None
    sid = str(body.get("step") or "")[:24]
    try:
        day = date.fromisoformat(str(body.get("date") or "")[:10])
    except ValueError:
        day = None
    start = _profile_cycle_start(profile, tid)
    today = _profile_local_date(profile)
    if (mark and tc is None) or day is None or not planner.mark_allowed(start, today, day):
        raise HTTPException(status_code=400, detail="invalid mark")
    if planner.week_of(start, day) > 1 and not _planner_paid(profile, today):
        raise HTTPException(status_code=403, detail="week locked")
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    st = goal_steps.load(flags, ui_lang(profile))
    if sid not in {s["id"] for s in goal_steps.planned(st, day)}:
        raise HTTPException(status_code=400, detail="no such step")
    marks = goal_steps.set_mark(goal_steps.marks_of(flags), day, sid, tc, today)
    summ = db_store.get_daily_summary(int(tid), day) or {}
    current = db_store.normalize_task_completed(summ.get("task_completed"))
    final, marks = goal_steps.resolve_day(marks, st, day, current)
    updated = db_store.mark_cycle_flag(int(tid), goal_steps.MARKS_KEY, json.dumps(marks, ensure_ascii=False))
    if isinstance(updated, dict):
        profile = updated
    if final != current:
        db_store.patch_daily_summary(int(tid), day, task_completed=final, completed=final == "true")
    if day == today and final in ("true", "partial"):  # Anya 7.12 «А»: a minimum counts in the streak
        _bump_streak_on_mark(profile, today)
    if final != current:  # the day's mark did not change: the week score stays (7.12: «очень тупит»)
        profile["week_scores"] = _week_scores_array(profile, tid)  # sets weekly_score too
    db_store.update_profile(
        int(tid),
        {
            "streak": int(profile.get("streak") or 0),
            "last_streak_date": str(profile.get("last_streak_date") or ""),
            "weekly_score": int(profile.get("weekly_score") or 0),
            "week_scores": profile.get("week_scores") or [0] * 12,
        },
    )
    user_profiles[tid] = profile
    return _planner_payload(tid, profile)


@app.post("/api/planner/steps")
def planner_steps_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
    body: dict | None = Body(default=None),
) -> dict:
    """Her steps changed in the app: titles, days, a new step, a step taken away (Anya, 7.12.2026).
    Saved as her own list (cycle_flags["steps"]); the marks stay with the steps' ids."""
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    body = body if isinstance(body, dict) else {}
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    current = goal_steps.load(flags, ui_lang(profile))
    try:
        new_steps = goal_steps.edited(current, body.get("steps"), salt=datetime.now(timezone.utc).isoformat())
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid steps")
    if not new_steps:
        raise HTTPException(status_code=400, detail="no steps")
    updated = db_store.mark_cycle_flag(int(tid), goal_steps.STATE, json.dumps(new_steps, ensure_ascii=False))
    if isinstance(updated, dict):
        profile = updated
    user_profiles[tid] = profile
    return _planner_payload(tid, profile)


@app.get("/api/planner")
def planner_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    _note_fe_opened(tid, profile)
    return _planner_payload(tid, profile)


@app.post("/api/planner/mark")
def planner_mark_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
    body: dict | None = Body(default=None),
) -> dict:
    """A mark on the planner: done / minimum / pause, today or yesterday."""
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    body = body if isinstance(body, dict) else {}
    tc = planner.MARKS.get(str(body.get("mark") or ""))
    try:
        day = date.fromisoformat(str(body.get("date") or "")[:10])
    except ValueError:
        day = None
    start = _profile_cycle_start(profile, tid)
    today = _profile_local_date(profile)
    if tc is None or day is None or not planner.mark_allowed(start, today, day):
        raise HTTPException(status_code=400, detail="invalid mark")
    if planner.week_of(start, day) > 1 and not _planner_paid(profile, today):
        raise HTTPException(status_code=403, detail="week locked")
    if day == today:
        _apply_task_outcome_to_profile(int(tid), profile, tc, telegram_id=tid)
    else:
        db_store.patch_daily_summary(int(tid), day, task_completed=tc, completed=tc == "true")
        profile["weekly_score"] = _compute_weekly_score(profile, tid)
        profile["week_scores"] = _week_scores_array(profile, tid)
        db_store.update_profile(
            int(tid),
            {
                "weekly_score": int(profile.get("weekly_score") or 0),
                "week_scores": profile.get("week_scores") or [0] * 12,
            },
        )
        user_profiles[tid] = profile
    return _planner_payload(tid, profile)


@app.post("/api/mark-day")
def mark_day_endpoint(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
    body: dict | None = Body(default=None),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    profile = _resolve_user_profile(tid)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profile not found")

    if isinstance(body, dict) and body.get("streak_only"):
        _touch_streak_for_activity(int(tid), profile)
        # The Mini App only needs the numbers here; rebuilding the whole profile
        # cost several extra Supabase calls on every open.
        return {
            "ok": True,
            "streak": int(profile.get("streak") or 0),
            "display_streak": _cycle_week_day_streak(profile) or 1,
        }

    tc = None
    if isinstance(body, dict) and body.get("task_completed"):
        tc = db_store.normalize_task_completed(body["task_completed"])

    if tc in ("true", "partial", "false"):
        _apply_task_outcome_to_profile(int(tid), profile, tc, telegram_id=tid)

    user_profiles[tid] = profile
    return {"profile": _enrich_profile_for_api(profile, tid)}


class TaskCreatePayload(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(default="", max_length=2000)
    date: str = Field(min_length=10, max_length=10)
    time: str = Field(default="", max_length=5)
    repeat: str = Field(default="none")
    days_of_week: list[str] = Field(default_factory=list)
    remind_before_minutes: int = Field(default=0, ge=0, le=24 * 60)
    timezone: str | None = None


@app.get("/api/tasks")
def list_tasks(
    request: Request,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    return {"tasks": _tasks_for_user(int(tid))}


@app.post("/api/tasks")
async def create_task_endpoint(
    request: Request,
    payload: TaskCreatePayload,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    prof = user_profiles.get(tid) or _resolve_user_profile(tid)  # 7.12: also right after a restart
    if not isinstance(prof, dict):
        raise HTTPException(status_code=404, detail="profile not found")
    if payload.repeat not in ("none", "daily", "weekly"):
        raise HTTPException(status_code=400, detail="invalid repeat")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", payload.date.strip()):
        raise HTTPException(status_code=400, detail="invalid date")
    if payload.time.strip() and _parse_hhmm(payload.time.strip()) is None:
        raise HTTPException(status_code=400, detail="invalid time")
    try:
        body = payload.model_dump()
        task = _create_task_from_payload(int(tid), prof, body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return task


@app.patch("/api/tasks/{task_id}")
async def patch_task_endpoint(
    request: Request,
    task_id: str,
    body: dict = Body(default_factory=dict),
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    allowed = {
        "title",
        "description",
        "date",
        "time",
        "timezone",
        "repeat",
        "days_of_week",
        "remind_before_minutes",
        "status",
        "snooze_until",
        "done",
        "last_sent_at",
    }
    patch = {k: v for k, v in body.items() if k in allowed}
    if not patch:
        raise HTTPException(status_code=400, detail="empty patch")
    if "repeat" in patch and str(patch["repeat"]) not in ("none", "daily", "weekly"):
        raise HTTPException(status_code=400, detail="invalid repeat")
    if "date" in patch and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(patch["date"]).strip()):
        raise HTTPException(status_code=400, detail="invalid date")
    if "time" in patch and str(patch["time"] or "").strip() and _parse_hhmm(str(patch["time"])) is None:
        raise HTTPException(status_code=400, detail="invalid time")
    if "days_of_week" in patch and not isinstance(patch["days_of_week"], list):
        raise HTTPException(status_code=400, detail="invalid days_of_week")
    updated = _update_task_by_id(task_id, int(tid), patch)
    if updated is None:
        raise HTTPException(status_code=404, detail="task not found")
    return updated


@app.post("/api/tasks/{task_id}/done")
async def mark_task_done_endpoint(
    request: Request,
    task_id: str,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    ok = _mark_task_done_by_id(task_id, int(tid))
    if not ok:
        raise HTTPException(status_code=404, detail="task not found")
    out: dict = {}
    with tasks_lock:
        idx = _find_task_index(task_id)
        if idx is not None:
            out = dict(tasks_store[idx])
    if not out:
        for t in _tasks_for_user(int(tid)):
            if str(t.get("id")) == str(task_id):
                out = dict(t)
                out["done"] = True
                out["status"] = "completed"
                break
    return out


@app.delete("/api/tasks/{task_id}")
async def delete_task_endpoint(
    request: Request,
    task_id: str,
    telegram_id: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict:
    tid = _auth_telegram_id(request, telegram_id)
    if not _delete_task_by_id(task_id, int(tid)):
        raise HTTPException(status_code=404, detail="task not found")
    return {"ok": True}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
