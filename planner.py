"""«Мой планер» in the Mini App (Anya, 29.11.2026): a week page the bot fills in by itself.

Everything comes from what the person said and marked, nothing is made up:
- goal for 12 weeks and goal of the week - the profile; a past week's goal - the snapshot
  taken at its recap (cycle flag "planner_w<N>");
- the step of each day - the task of that day's summary;
- marks done / minimum / pause - the day's task_completed (the evening buttons write the same);
- «what worked / what got in the way» - the weekly summary written at the recap, 7 days from the start.
Fields the new first evening will bring (why, «in 12 weeks I am the one who…», the 2-minute
minimum, what knocks her off, time of day, weekdays) live in the cycle flag "planner" and are shown
once they are there.

Not paid: week 1 stays for good (a gift is not taken back); later weeks are filled only with a
subscription (or during the trial), a week filled while paid stays.

Pure functions; main.py reads the database and writes the marks."""

from __future__ import annotations

import json
from datetime import date, timedelta

STATE = "planner"
FIELDS = ("why", "identity", "step", "step_min", "when", "weekdays", "derail", "program")
WEEKS = 12
MARKS = {"done": "true", "min": "partial", "pause": "false"}
MARK_OF = {v: k for k, v in MARKS.items()}
DOW = {
    "ru": ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"),
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
}


def _load(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        out = {}
    return out if isinstance(out, dict) else {}


def _clean(v: object, limit: int = 600) -> str:
    return " ".join(str(v or "").split())[:limit]


def _clean_lines(v: object, limit: int = 2500) -> str:
    """Anya, 30.11.2026: the program keeps its lines (warm-up, exercises one per line) and is not cut."""
    lines = [" ".join(x.split()) for x in str(v or "").splitlines()]
    out, blank = [], False
    for x in lines:
        if not x:
            blank = bool(out)
            continue
        if blank:
            out.append("")
        out.append(x)
        blank = False
    return "\n".join(out)[:limit]


def fields(flags: object) -> dict:
    """The new first evening's answers; only the known keys, as text."""
    st = _load(flags.get(STATE) if isinstance(flags, dict) else None)
    out = {}
    for k in FIELDS:
        v = _clean_lines(st.get(k)) if k == "program" else _clean(st.get(k))
        if v:
            out[k] = v
    return out


def snapshot_key(week: int) -> str:
    return f"planner_w{int(week)}"


def snapshot(profile: dict) -> str:
    """What the week was about, kept before the next week's goal replaces it."""
    data = {"goal": _clean(profile.get("weekly_goal"), 2000)}
    data.update({k: v for k, v in fields(profile.get("cycle_flags")).items() if k in ("step", "step_min", "when", "weekdays", "derail")})
    return json.dumps(data, ensure_ascii=False)


def week_of(start: date, day: date) -> int:
    return (day - start).days // 7 + 1


def mark_allowed(start: date, today: date, day: date) -> bool:
    """She marks today and yesterday; earlier days stay as they were written."""
    return start <= day <= today and (today - day).days <= 1


def _result_for(week_start: date, summaries: list[dict]) -> dict:
    for r in summaries or []:
        try:
            ws = date.fromisoformat(str(r.get("week_start") or "")[:10])
        except ValueError:
            continue
        if abs((ws - week_start).days) <= 1:
            out = {
                "good": _clean(r.get("achievements"), 1000),
                "hard": _clean(r.get("challenges"), 1000),
            }
            return {k: v for k, v in out.items() if v}
    return {}


def build(
    profile: dict,
    *,
    start: date,
    today: date,
    days: dict[str, dict],
    week_summaries: list[dict],
    paid: bool,
    lang: str = "ru",
) -> dict:
    """days: ISO date -> {"task": cleaned task of the day, "mark": 'true'/'partial'/'false'/None}."""
    flags = profile.get("cycle_flags") if isinstance(profile.get("cycle_flags"), dict) else {}
    dow = DOW["ru" if str(lang).lower().startswith("ru") else "en"]
    current = max(1, min(WEEKS, week_of(start, today)))
    now_fields = fields(flags)
    weeks: list[dict] = []
    for n in range(1, current + 1):
        ws = start + timedelta(days=7 * (n - 1))
        snap = _load(flags.get(snapshot_key(n)))
        is_current = n == current
        filled_before = bool(snap)
        locked = n > 1 and not paid and not filled_before
        week: dict = {
            "n": n,
            "start": ws.isoformat(),
            "end": (ws + timedelta(days=6)).isoformat(),
            "current": is_current,
            "locked": locked,
        }
        if locked:
            weeks.append(week)
            continue
        src = now_fields if is_current else snap
        week["goal"] = _clean(profile.get("weekly_goal") if is_current else snap.get("goal"), 2000)
        for k in ("step", "step_min", "when", "weekdays", "derail"):
            if _clean(src.get(k)):
                week[k] = _clean(src.get(k))
        rows = []
        for i in range(7):
            d = ws + timedelta(days=i)
            info = days.get(d.isoformat()) or {}
            mark = MARK_OF.get(str(info.get("mark") or ""), "")
            rows.append({
                "date": d.isoformat(),
                "dow": dow[d.weekday()],
                "task": _clean(info.get("task"), 300) if d <= today else "",
                "mark": mark if d <= today else "",
                "today": d == today,
                "future": d > today,
                "can_mark": mark_allowed(start, today, d),
            })
        week["days"] = rows
        past = [r for r in rows if not r["future"]]
        if past:  # 12 Week Year: the week in percent of the plan, 85% is already great
            got = sum(1.0 if r["mark"] == "done" else 0.5 if r["mark"] == "min" else 0.0 for r in past)
            # Anya, 30.11.2026: of the whole week, like the 7 circles (1.5 of 7 days is 21%, not 75%)
            week["pct"] = int(round(100 * got / max(1, len(rows))))
        res = _result_for(ws, week_summaries)
        if res:
            week["result"] = res
        weeks.append(week)
    return {
        "current_week": current,
        "cycle_start": start.isoformat(),
        "goal": _clean(profile.get("main_goal"), 2000),
        "why": now_fields.get("why", ""),
        "identity": now_fields.get("identity", ""),
        "program": now_fields.get("program", ""),
        "paid": paid,
        "weeks": weeks,
    }
