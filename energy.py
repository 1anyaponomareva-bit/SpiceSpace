"""«Сколько у тебя сегодня сил?» (texts approved by Anya, 25.11.2026).

Only people who finished their first onboarding in Russian after this went live (cycle flag
"energy_on"). The question ends onboarding and stands in for «как прошёл день» in the evening; the done /
partly / didn't buttons, the summary of the day and the calendar stay. A tap gives
one small ready-made thing to do, no model. Two evenings without a reply: one warm line instead
of morning and evening, then every second day.

State: cycle flag "energy" - JSON {"shown", "n", "ans_for", "used", "take_at", "fu", "warm"}.
Counts for the stats are separate flags energy_<event>_d<N>, N = day of the trial.
Pure functions; main.py reads, writes and sends."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone

ON = "energy_on"
STATE = "energy"
QUESTION = "Сколько у тебя сегодня сил?"
TASK_LINE = "Как с делом на сегодня: «{task}»?"
BUTTONS = (("yes", "🔋 есть"), ("low", "🪫 мало"), ("zero", "😴 ноль"))
ANSWER_WORDS = {"yes": "силы есть", "low": "сил мало", "zero": "сил ноль"}
OFFER = "вот маленькое дело: {deed}. можно прямо сейчас 🤍"
TAKE = "беру"
FOLLOW_UP = "ну как, получилось? 🤍"
FOLLOW_UP_BUTTONS = (("yes", "да"), ("no", "пока нет"))
FOLLOW_UP_REPLY = {
    "yes": "здорово 🤍 на сегодня этого хватит",
    "no": "ничего страшного, завтра выберем полегче",
}
WARM = "просто заглянула 🤍 как ты?"
MEDICAL = "напиши, что тебя сегодня больше всего волнует"
ZERO = (
    "тогда сегодня просто отдых 🤍 утром начнём с малого",
    "ничего делать не нужно. хочешь, расскажи, что вымотало, я рядом",
    "пусть этот вечер будет тихим 🤍 до завтра",
)
DEEDS: dict[str, dict[str, tuple[str, ...]]] = {
    "food": {
        "yes": ("добавь к ужину овощи, какие есть дома", "подумай, что вкусного съешь завтра на завтрак",
                "пройдись 10 минут, без цели"),
        "low": ("поставь рядом стакан воды", "вспомни, что сегодня было вкусно", "2 минуты у открытого окна"),
    },
    "body": {
        "yes": ("10 минут прогулки", "растянись 10 минут под музыку", "достань форму на завтра"),
        "low": ("потянись 2 минуты", "расслабь плечи и подыши", "положи коврик на видное место"),
    },
    "work": {
        "yes": ("найди 3 вакансии и сохрани", "напиши одному человеку по делу",
                "запиши 3 вещи, которые ты умеешь"),
        "low": ("сохрани одну вакансию", "запиши одну мысль о работе", "вспомни одно дело, которое получилось"),
    },
    "money": {
        "yes": ("запиши траты за сегодня", "найди одну ненужную подписку", "отложи любую сумму, хоть 50 ₽"),
        "low": ("запиши одну трату", "загляни в баланс, без выводов", "придумай, на что копишь"),
    },
    "business": {
        "yes": ("набросай пост, можно плохо", "спроси одного человека, что ему нужно",
                "напиши в трёх строках, что предлагаешь"),
        "low": ("одна идея в заметки", "кому это пригодится? запиши одно имя", "опиши своё дело одной фразой"),
    },
    "sleep": {
        "yes": ("убери телефон за полчаса до сна", "приглуши свет и умойся не спеша",
                "выпиши всё, что крутится в голове"),
        "low": ("поставь будильник, когда ложиться", "поставь телефон на зарядку подальше",
                "открой окно на 5 минут"),
    },
    "love": {
        "yes": ("напиши близкому тёплое слово", "позвони тому, о ком думаешь", "поужинай без телефона"),
        "low": ("отправь кому-нибудь «как ты?»", "вспомни, кто тебя сегодня порадовал",
                "отправь смешную картинку"),
    },
    "other": {
        "yes": ("10 минут по твоей теме", "найди один хороший урок", "запиши, что пока непонятно"),
        "low": ("открой тему на 2 минуты", "выучи одно новое слово", "реши, с чего начнёшь завтра"),
    },
}
# the first that matches wins: «заработать на своём деле» is business, not work
_CATEGORY = (
    ("business", r"бизнес|сво[её]\s+дел|клиент|продаж|блог|подписчик|запуст|магазин|маникюр|канал\b|бренд"),
    ("money", r"накоп|долг|кредит|деньг|финанс|бюджет|отлож|подушк|копить|коплю|тысяч|₽|рубл"),
    ("work", r"работ|ваканс|резюме|карьер|собеседован|уволи|должност|фриланс|зарплат|доход|зарабат|заработ"),
    ("sleep", r"сон\b|сна\b|спать|высып|выспа|бессонн|отбой|энерги|усталост|выгоран|отдых|режим"),
    ("food", r"похуд|вес\b|веса\b|сброс|кг\b|килограмм|питан|еда\b|еду\b|еды\b|сладк|сахар|перееда|калор|стройн|минус\s+\d"),
    ("body", r"спорт|трениров|зал\b|бег\b|бега|пресс\b|ягодиц|растяжк|йог|шаг(?:ов|и)\b|форм[аеу]\b|фигур|мышц|кубик|ходить|здоров"),
    ("love", r"отношен|муж|парн|жених|любов|друз|сем[ьей]|мам[аеуы]\b|пап[аеуы]\b|знаком|общен|одиноч|ребён|ребен|дет[яеь]"),
)
# any hint of these and a food / body goal: no deeds about food or body
_MEDICAL_RE = re.compile(
    r"(?<![а-яa-z])гсд(?![а-яa-z])|гестацион|диабет|беремен|кормлю|кормлени|\bгв\b|рпп|булими|анорекси|"
    r"рвот|инсулин|гипотиреоз|щитовид|гастрит|панкреатит|онколог|химиотерап|операци|болезн|заболева|"
    r"лекарств|таблетк|диагноз|гипертони|давлени|сахар\w*\s+в\s+крови|почк|эндокрин|врач|грыж|травм|перелом|артрит",
    re.I,
)
FU_AFTER = timedelta(hours=2)
FU_UNTIL = timedelta(hours=4)


def category(*texts: object) -> str:
    """Goals in order of weight: the 12-week one first."""
    for t in texts:
        low = str(t or "").lower()
        for name, pattern in _CATEGORY:
            if re.search(pattern, low):
                return name
    return "other"


def medical(*texts: object) -> bool:
    return any(_MEDICAL_RE.search(str(t or "")) for t in texts)


def load(flags: object) -> dict:
    raw = flags.get(STATE) if isinstance(flags, dict) else None
    try:
        out = json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        out = {}
    return out if isinstance(out, dict) else {}


def dump(state: dict) -> str:
    return json.dumps(state, ensure_ascii=False)


def is_on(profile: object) -> bool:
    flags = profile.get("cycle_flags") if isinstance(profile, dict) else None
    return (
        isinstance(flags, dict) and bool(flags.get(ON))
        and str(profile.get("language_code") or "").lower().startswith("ru")
    )


def _dt(raw: object) -> datetime | None:
    try:
        out = datetime.fromisoformat(str(raw or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def shown(state: dict, now: datetime, silent: int) -> dict:
    """The question has just been sent. silent: evenings in a row without a reply before it."""
    return {**state, "shown": now.isoformat(timespec="seconds"), "silent": silent, "n": int(state.get("n") or 0) + 1}


def shown_day(state: dict, zone) -> date | None:
    at = _dt(state.get("shown"))
    return at.astimezone(zone).date() if at else None


def replied(state: dict, user_times: list[object]) -> bool:
    """A tap on this question, or any message of hers after it."""
    at = _dt(state.get("shown"))
    if at is None:
        return True
    if state.get("ans_for") == state.get("shown"):
        return True
    return any(t is not None and t > at for t in (_dt(x) for x in user_times))


def silent_now(state: dict, user_times: list[object]) -> int:
    """Questions in a row without a reply, the last one included."""
    if not state.get("shown"):
        return 0
    return 0 if replied(state, user_times) else int(state.get("silent") or 0) + 1


def evening_kind(state: dict, silent: int, today: date, zone) -> str:
    """What to send tonight: 'question', 'warm' or 'none'."""
    if silent >= 2:
        last = _warm_day(state)
        return "warm" if last is None or (today - last).days >= 2 else "none"
    return "none" if shown_day(state, zone) == today else "question"


def _warm_day(state: dict) -> date | None:
    try:
        return date.fromisoformat(str(state.get("warm") or ""))
    except ValueError:
        return None


def answer(state: dict, level: str, cat: str, careful: bool) -> tuple[dict, str, bool]:
    """(state, text, with the «беру» button). careful: an illness, pregnancy and the like."""
    used = dict(state.get("used") or {})
    k = int(used.get(level) or 0)
    used[level] = k + 1
    out = {**state, "ans_for": state.get("shown"), "used": used, "silent": 0}
    if level == "zero":
        return out, ZERO[k % len(ZERO)], False
    if careful and cat in ("food", "body"):
        return out, MEDICAL, False
    deeds = DEEDS[cat][level]
    return out, OFFER.format(deed=deeds[k % len(deeds)]), True


def take(state: dict, now: datetime) -> dict:
    return {**state, "take_at": now.isoformat(timespec="seconds"), "fu": ""}


def _minutes(hm: object) -> int | None:
    try:
        h, m = str(hm or "").strip()[:5].split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        return None


def follow_up(state: dict, now: datetime, local: datetime, slots: list[object], user_times: list[object]) -> str:
    """'' not yet, 'send', 'drop' - two hours after «беру», once; never 21-9, within an hour of
    the morning / evening message, or when she has already written."""
    at = _dt(state.get("take_at"))
    if at is None or state.get("fu"):
        return ""
    if now - at < FU_AFTER:
        return ""
    if now - at > FU_UNTIL or any(t is not None and t > at for t in (_dt(x) for x in user_times)):
        return "drop"
    mins = local.hour * 60 + local.minute
    near = any(s is not None and abs(mins - s) <= 60 for s in (_minutes(x) for x in slots))
    if not 9 <= local.hour < 21 or near:
        return ""
    return "send"


def stats(profiles: dict) -> dict:
    """Counts only, for /api/stats/daily; new people on this version as a row of their own."""
    rows = []
    for p in (profiles or {}).values():
        f = p.get("cycle_flags") if isinstance(p, dict) else None
        if isinstance(f, dict) and f.get(ON):
            rows.append(f)
    out: dict = {"people": len(rows)}
    for n in range(1, 5):
        for level in ("yes", "low", "zero"):
            out[f"{level}_d{n}"] = sum(1 for f in rows if f.get(f"energy_ans_d{n}") == level)
        out[f"shown_d{n}"] = sum(1 for f in rows if f.get(f"energy_shown_d{n}"))
        out[f"took_d{n}"] = sum(1 for f in rows if f.get(f"energy_take_d{n}"))
        out[f"asked_2h_d{n}"] = sum(1 for f in rows if f.get(f"energy_fu_d{n}"))
        out[f"done_2h_d{n}"] = sum(1 for f in rows if f.get(f"energy_fu_d{n}") == "yes")
    out["two_days_in_a_row"] = sum(
        1 for f in rows if any(f.get(f"energy_ans_d{n}") and f.get(f"energy_ans_d{n + 1}") for n in range(1, 4))
    )
    return out
