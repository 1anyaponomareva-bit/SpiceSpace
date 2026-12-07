"""Steps of the goal (Anya, 7.12.2026, ТЗ «чек-лист постоянных шагов»).

A goal holds several regular steps, each on its own weekdays: training Mon/Wed/Fri, sleep every day.
Every day she sees the steps planned for today and ticks them: done / minimum / pause.

Where the steps come from:
- cycle_flags["steps"] - her own list (Space in the chat and «+ новый шаг» will write it, stages 3-4);
- otherwise they are read from the first evening's plan (cycle_flags["planner"]): the actions of the
  plan («заниматься дома 3 раза в неделю; делать массаж через день») with their days, or the one step.
Marks live in cycle_flags["step_marks"]: {"d": {date: {step id: 'true'/'partial'/'false'}},
"x": {date: a mark of the day made elsewhere}, "w": {date: what the steps last wrote to the day}}.

The day's mark (daily_summaries.task_completed) follows the steps, so the week score, the evening,
the calendar and the win-back keep working: all steps of the day done - 'true', some done or
minimum - 'partial', only pauses - 'false'. A mark of the day made elsewhere (the chips «шаг на
сегодня», the evening, the chat) is never lowered by the steps.

Formula, Anya 7.12.2026 («А»): in the week percent a minimum is half a step; in the streak a minimum
counts as done, a day goes into the streak when at least one step of the day is done or minimum.
The week percent is of the whole week's planned steps (Anya, 30.11.2026: 1.5 of 7 is 21%, not 75%).

Pure functions; main.py reads and writes the database."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta

STATE = "steps"
MARKS_KEY = "step_marks"
MARKS = {"done": "true", "min": "partial", "pause": "false"}
MARK_OF = {v: k for k, v in MARKS.items()}
ALL = (0, 1, 2, 3, 4, 5, 6)
WORKDAYS = (0, 1, 2, 3, 4)
MAX_STEPS = 8
KEEP_DAYS = 120
_RANK = {None: 0, "false": 1, "partial": 2, "true": 3}

DOW = {
    "ru": ("пн", "вт", "ср", "чт", "пт", "сб", "вс"),
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
}
EVERY = {"ru": "каждый день", "en": "every day"}
WEEKDAYS_LABEL = {"ru": "по будням", "en": "on weekdays"}

# a few times a week -> spread over the week
_SPREAD = {1: (2,), 2: (1, 3), 3: (0, 2, 4), 4: (0, 1, 3, 4), 5: WORKDAYS, 6: (0, 1, 2, 3, 4, 5), 7: ALL}
_DAY_WORDS = (
    (0, r"понедельник\w*|\bпн\b|monday|\bmon\b"),
    (1, r"вторник\w*|\bвт\b|tuesday|\btue\b"),
    (2, r"сред[аыу]\w*|\bср\b|wednesday|\bwed\b"),
    (3, r"четверг\w*|\bчт\b|thursday|\bthu\b"),
    (4, r"пятниц\w*|\bпт\b|friday|\bfri\b"),
    (5, r"суббот\w*|\bсб\b|saturday|\bsat\b"),
    (6, r"воскресень\w*|\bвс\b|sunday|\bsun\b"),
)
_WORDNUM = {"один": 1, "одн": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
            "once": 1, "twice": 2, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
# how often, cut from a step's name (the days are shown under it)
_FREQ_CUT = re.compile(
    r",?\s*(?:каждый\s+день|ежедневно|по\s+будням|через\s+день|"
    r"(?:\d+|один|одн\w*|два|две|три|четыре|пять|шесть)(?:\s*-\s*\d+)?\s+раз\w*\s+в\s+неделю|"
    r"раз\s+в\s+неделю|every\s+day|daily|on\s+weekdays|every\s+other\s+day|"
    r"(?:\d+|once|twice|two|three|four|five|six)(?:\s*-\s*\d+)?\s*(?:times?\s+)?(?:a|per)\s+week)",
    re.I,
)


def _ru(lang: str) -> bool:
    return str(lang or "ru").lower().startswith("ru")


def _load(raw: object) -> object:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        return None


def _clean(v: object, limit: int = 120) -> str:
    return " ".join(str(v or "").split())[:limit]


def _hm(v: object) -> str:
    m = re.search(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b", str(v or ""))
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


def days_of(text: object) -> tuple[int, ...] | None:
    """The weekdays a step's words name; None if they name none."""
    low = str(text or "").lower().replace("ё", "е")
    if not low.strip():
        return None
    if re.search(r"каждый\s+день|ежедневно|every\s*day|daily|7\s+раз|7\s+(times|days)", low):
        return ALL
    if re.search(r"будн|weekdays|workdays", low):
        return WORKDAYS
    if re.search(r"через\s+день|every\s+other\s+day", low):
        return (0, 2, 4, 6)
    named = tuple(d for d, rx in _DAY_WORDS if re.search(rx, low))
    if named:
        return named
    weekly = re.search(r"в\s+неделю|a\s+week|per\s+week|weekly", low)
    # Anya 7.12.2026: «есть три раза в день» is every day, not 3 days a week
    if not weekly and re.search(r"в\s+день|a\s+day|per\s+day|в\s+сутки", low):
        return ALL
    m = re.search(r"(\d)\s*(?:-\s*\d\s*)?(?:раз|times|x\b|р\b)", low) or re.search(r"(\d)\s*(?:-\s*\d\s*)?(?:a|per|в)\s+(?:week|неделю)", low)
    if m:
        return _SPREAD.get(max(1, min(7, int(m.group(1)))))
    for word, n in _WORDNUM.items():
        if re.search(rf"\b{word}\w*\s+(?:раз|times)", low) or (word in ("once", "twice") and re.search(rf"\b{word}\b", low)):
            return _SPREAD[n]
    if re.search(r"раз\s+в\s+неделю|once\s+a\s+week", low):
        return _SPREAD[1]
    return None


def when_label(days: object, lang: str = "ru") -> str:
    """«каждый день», «по будням» or «пн, ср, пт»."""
    key = "ru" if _ru(lang) else "en"
    ds = tuple(sorted({int(d) for d in (days or ()) if str(d).lstrip("-").isdigit() and 0 <= int(d) <= 6}))
    if ds == ALL:
        return EVERY[key]
    if ds == WORKDAYS:
        return WEEKDAYS_LABEL[key]
    return ", ".join(DOW[key][d] for d in ds)


def _title(text: str) -> str:
    t = _FREQ_CUT.sub("", text)
    t = re.sub(r"\s{2,}", " ", t).strip(" ,;.-")
    t = t or text.strip()
    return (t[:1].upper() + t[1:])[:80]


def _sid(title: str, i: int) -> str:
    return "s" + hashlib.sha1(f"{i}:{title.lower()}".encode("utf-8")).hexdigest()[:8]


def derive(planner_fields: dict, lang: str = "ru") -> list[dict]:
    """The steps of the first evening's plan. Every action with its own days; the plan's
    «how often» for those that name none; every day if nothing is known."""
    f = planner_fields if isinstance(planner_fields, dict) else {}
    raw = str(f.get("step") or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in raw.split(";") if p.strip()] if ";" in raw else [raw]
    common = days_of(f.get("weekdays")) or ALL
    time = _hm(f.get("when")) if len(parts) == 1 else ""
    out = []
    for i, p in enumerate(parts[:MAX_STEPS]):
        title = _title(p)
        if not title:
            continue
        step = {"id": _sid(title, i), "title": title, "days": list(days_of(p) or common), "time": time}
        if i == 0 and _clean(f.get("step_min"), 200):
            step["min"] = _clean(f.get("step_min"), 200)
        out.append(step)
    return out


def _valid(raw: object) -> list[dict]:
    out = []
    seen = set()
    for i, s in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(s, dict):
            continue
        title = _clean(s.get("title"), 80)
        days = sorted({int(d) for d in (s.get("days") or []) if str(d).isdigit() and 0 <= int(d) <= 6})
        if not title or not days:
            continue
        sid = _clean(s.get("id"), 24) or _sid(title, i)
        if sid in seen:
            continue
        seen.add(sid)
        step = {"id": sid, "title": title, "days": days, "time": _hm(s.get("time"))}
        if _clean(s.get("min"), 200):
            step["min"] = _clean(s.get("min"), 200)
        out.append(step)
    return out[:MAX_STEPS]


def load(flags: object, lang: str = "ru") -> list[dict]:
    """Her own list if there is one, else the first evening's plan."""
    flags = flags if isinstance(flags, dict) else {}
    own = _valid(_load(flags.get(STATE)))
    if own:
        return own
    pf = _load(flags.get("planner"))
    return derive(pf if isinstance(pf, dict) else {}, lang)


def edited(current: list[dict], incoming: object, salt: str = "") -> list[dict]:
    """Her list after she changed it in the app (Anya, 7.12.2026: «я не могу откорректировать шаги»).
    incoming: [{id?, title, days}] in her order. A known id keeps its time and minimum; a new one
    gets a fresh id. Raises ValueError on an empty title, no days or too many steps."""
    if not isinstance(incoming, list) or len(incoming) > MAX_STEPS:
        raise ValueError("steps")
    known = {s["id"]: s for s in current or []}
    out = []
    seen = set()
    for i, s in enumerate(incoming):
        if not isinstance(s, dict):
            raise ValueError("step")
        title = _clean(s.get("title"), 80)
        days = sorted({int(d) for d in (s.get("days") or []) if str(d).isdigit() and 0 <= int(d) <= 6})
        if not title or not days:
            raise ValueError("step")
        sid = _clean(s.get("id"), 24)
        old = known.get(sid)
        if not old or sid in seen:
            sid = "n" + hashlib.sha1(f"{salt}:{i}:{title.lower()}".encode("utf-8")).hexdigest()[:8]
            while sid in seen or sid in known:
                sid = "n" + hashlib.sha1(sid.encode("utf-8")).hexdigest()[:8]
        seen.add(sid)
        step = {"id": sid, "title": title[:1].upper() + title[1:], "days": days, "time": (old or {}).get("time", "")}
        if old and old.get("min"):
            step["min"] = old["min"]
        out.append(step)
    return out


def brief(steps: list[dict], lang: str = "ru") -> list[dict]:
    """All her steps for the editor in the app."""
    return [{"id": s["id"], "title": s["title"], "days": list(s["days"]), "when": when_label(s["days"], lang)}
            for s in steps or []]


def planned(steps: list[dict], day: date) -> list[dict]:
    return [s for s in steps or [] if day.weekday() in s.get("days", ())]


def marks_of(flags: object) -> dict:
    raw = _load((flags if isinstance(flags, dict) else {}).get(MARKS_KEY))
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for k in ("d", "x", "w"):
        v = raw.get(k)
        out[k] = v if isinstance(v, dict) else {}
    return out


def set_mark(marks: dict, day: date, sid: str, tc: str | None, today: date) -> dict:
    """A copy of the marks with one step's mark on a day (None takes it away)."""
    out = {k: dict(marks.get(k) or {}) for k in ("d", "x", "w")}
    iso = day.isoformat()
    dm = dict(out["d"].get(iso) or {})
    if tc in _RANK and tc is not None:
        dm[sid] = tc
    else:
        dm.pop(sid, None)
    if dm:
        out["d"][iso] = dm
    else:
        out["d"].pop(iso, None)
    edge = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for k in out:
        out[k] = {d: v for d, v in out[k].items() if str(d) >= edge}
    return out


def day_from_steps(steps: list[dict], day_marks: dict | None, day: date) -> str | None:
    plan = planned(steps, day)
    dm = day_marks if isinstance(day_marks, dict) else {}
    vals = [dm.get(s["id"]) for s in plan if dm.get(s["id"]) in ("true", "partial", "false")]
    if not vals:
        return None
    if len(vals) == len(plan) and all(v == "true" for v in vals):
        return "true"
    if any(v in ("true", "partial") for v in vals):
        return "partial"
    return "false"


def resolve_day(marks: dict, steps: list[dict], day: date, current: str | None) -> tuple[str | None, dict]:
    """The day's mark after a step changed, and the marks with what was written.
    current: the day's task_completed now. A mark that the steps did not write came from
    elsewhere (chips, evening, chat): kept, never lowered."""
    out = {k: dict(marks.get(k) or {}) for k in ("d", "x", "w")}
    iso = day.isoformat()
    cur = current if current in _RANK else None
    if cur is not None and cur != out["w"].get(iso):
        out["x"][iso] = cur
    ext = out["x"].get(iso) if out["x"].get(iso) in _RANK else None
    derived = day_from_steps(steps, out["d"].get(iso), day)
    final = derived if _RANK[derived] >= _RANK[ext] else ext
    if final is None:
        out["w"].pop(iso, None)
    else:
        out["w"][iso] = final
    return final, out


def week(steps: list[dict], marks: dict, ws: date, today: date, can_mark, lang: str = "ru") -> dict:
    """The tracker of a week: rows - steps, columns - the 7 days from the week's start, and the percent.
    can_mark(day) -> bool."""
    dmarks = marks.get("d") or {}
    rows = []
    got = total = 0.0
    for s in steps:
        cells = []
        for i in range(7):
            d = ws + timedelta(days=i)
            on = d.weekday() in s["days"]
            tc = (dmarks.get(d.isoformat()) or {}).get(s["id"]) if on and d <= today else None
            mark = MARK_OF.get(str(tc or ""), "")
            if on:
                total += 1
                got += 1.0 if mark == "done" else 0.5 if mark == "min" else 0.0
            cells.append({
                "date": d.isoformat(),
                "planned": on,
                "mark": mark,
                "today": d == today,
                "future": d > today,
                "can_mark": bool(on and can_mark(d)),
            })
        row = {"id": s["id"], "title": s["title"], "when": when_label(s["days"], lang), "time": s.get("time", ""), "cells": cells}
        if s.get("min"):
            row["min"] = s["min"]
        rows.append(row)
    out = {"steps": rows}
    if total:
        out["pct"] = int(round(100 * got / total))
    return out


def today_list(steps: list[dict], marks: dict, today: date, lang: str = "ru") -> list[dict]:
    dm = (marks.get("d") or {}).get(today.isoformat()) or {}
    return [
        {
            "id": s["id"],
            "title": s["title"],
            "when": when_label(s["days"], lang),
            "time": s.get("time", ""),
            "mark": MARK_OF.get(str(dm.get(s["id"]) or ""), ""),
            **({"min": s["min"]} if s.get("min") else {}),
        }
        for s in sorted(planned(steps, today), key=lambda x: (not x.get("time"), x.get("time") or ""))
    ]


def streak(day_marks: dict, today: date, start: date) -> int:
    """Days in a row with the day marked done or minimum (Anya, 7.12: a minimum counts).
    Today not marked yet does not break it."""
    n = 0
    d = today
    if day_marks.get(d.isoformat()) not in ("true", "partial"):
        d -= timedelta(days=1)
    while d >= start and day_marks.get(d.isoformat()) in ("true", "partial"):
        n += 1
        d -= timedelta(days=1)
    return n
