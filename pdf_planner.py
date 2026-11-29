"""The «12 недель» PDF planner filled for her (Anya, 29.11.2026): a gift after «Взлетаем 🚀».

Template: assets/planner-12-ru.pdf, the red-cover planner (source «полезняшка/build-красный.py»), fillable
in a phone. Her goal, «why», when and the week-1 plan are printed on the pages; the rest stays fillable.
Fields are found by the labels on the page, so a rebuilt template keeps working.
The cjk font built into PyMuPDF has Cyrillic, so no font file is needed. Russian only for now.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

TEMPLATE = Path(__file__).parent / "assets" / "planner-12-ru.pdf"
FILENAME = "Мой планер 12 недель.pdf"
INK = (0.17, 0.14, 0.13)

# page title -> [(label above the field, data key, extra area above, extra area below, also covers next line)]
SPOTS = {
    "Моя цель на 12 недель": [
        ("Моё дело на 12 недель", "deal", 0, 0, False),
        ("Через 12 недель я хочу", "goal", 16, 26, True),
        ("Зачем мне это", "why", 0, 0, False),
        ("Мои 15 минут", "when", 0, 0, False),
        ("Неделя 1", "week", 0, 0, False),  # the row of the week-goals table

    ],
    "Неделя 1": [
        ("Моя цель на 12 недель", "goal_short", 0, 0, False),
        ("Цель этой недели", "week", 0, 0, False),
    ],
}


def _clean(v: object, limit: int = 400) -> str:
    return " ".join(str(v or "").split()).strip()[:limit]


def values(fields: dict, goal: str, weekly_goal: str) -> dict:
    """What goes where, from the planner fields (cycle_flags["planner"]) and the profile."""
    # the card question never belongs to the goal
    goal = re.sub(r"(Подходит такая цель\?|Does this goal [^?]*\?)\s*$", "", str(goal or "").strip())
    goal = _clean(goal, 500)
    deal = _clean(fields.get("step"), 120).split(";")[0].split(",")[0]
    return {
        "deal": deal,
        "goal": goal,
        "goal_short": goal[:110] + ("…" if len(goal) > 110 else ""),
        "why": _clean(fields.get("why"), 120),
        "when": _clean(fields.get("when"), 100),
        "week": _clean(weekly_goal or fields.get("step"), 160),
    }


def _kind(page) -> str:
    """Which page this is, by what is printed on it (the design changes, the words stay)."""
    text = page.get_text()
    if "Моё дело на 12 недель" in text:
        return "Моя цель на 12 недель"
    if re.search(r"(?<!\d)1 из 12", text) and re.search(r"шаг на сегодня", text, re.I):
        return "Неделя 1"
    return ""


def _title(page) -> str:
    for block in page.get_text("blocks"):
        line = str(block[4]).strip().split("\n")[0].strip()
        if line:
            return line
    return ""


def _put(page, rect, text: str, area_above: float, area_below: float = 0) -> None:
    import pymupdf

    box = pymupdf.Rect(rect.x0, rect.y0 - area_above, rect.x1, rect.y1 + 1 + area_below)
    if area_above:  # cover the grey hint under the label with the page colour: her own words go there
        pix = page.get_pixmap(clip=pymupdf.Rect(box.x0 - 6, box.y0, box.x0 - 4, box.y0 + 2))
        bg = tuple(c / 255 for c in pix.pixel(0, 0)[:3])
        page.draw_rect(box, color=None, fill=bg, overlay=True)
    for size in (11, 10, 9, 8, 7, 6):
        if page.insert_textbox(box, text, fontname="cjk", fontsize=size, color=INK, align=0) >= 0:
            return
    log.warning("pdf planner: text did not fit (%s chars)", len(text))


def _fill_page(page, spots, vals) -> None:
    import pymupdf

    page.insert_font(fontname="cjk", fontbuffer=pymupdf.Font("cjk").buffer)
    # plain copies: a widget object goes stale once another one is deleted
    texts = sorted(((w.field_name, pymupdf.Rect(w.rect)) for w in page.widgets() if w.field_type_string == "Text"),
                   key=lambda x: x[1].y0)
    used: set[str] = set()
    for label, key, above, below, covers_next in spots:
        text = vals.get(key) or ""
        hits = page.search_for(label) or page.search_for(label.lower())  # the design may print it in lower case
        if not text or not hits:
            continue
        lab = hits[0]
        if label.startswith("Неделя "):  # a table row: the field on the same line
            cands = [x for x in texts if abs(x[1].y0 - lab.y0) < 10 and x[0] not in used]
        else:
            cands = [x for x in texts if x[1].y0 > lab.y1 - 2 and x[0] not in used]
        if not cands:
            continue
        chosen = [cands[0]] + ([cands[1]] if covers_next and len(cands) > 1 else [])
        names = {name for name, _ in chosen}
        used |= names
        for name in names:  # printed now; the other lines stay fillable
            for w in page.widgets():
                if w.field_name == name:
                    page.delete_widget(w)
                    break
        _put(page, chosen[0][1], text, above, below)


def build(fields: dict, goal: str, weekly_goal: str) -> bytes | None:
    """The filled planner as PDF bytes, None when it cannot be made."""
    try:
        import pymupdf
    except ImportError:
        log.warning("pdf planner: PyMuPDF is not installed")
        return None
    if not TEMPLATE.exists():
        log.warning("pdf planner: no template %s", TEMPLATE)
        return None
    vals = values(fields or {}, goal, weekly_goal)
    try:
        doc = pymupdf.open(TEMPLATE)
        for page in doc:
            spots = SPOTS.get(_kind(page))
            if spots:
                _fill_page(page, spots, vals)
        try:
            doc.subset_fonts()  # only the letters used: the built-in font is large
        except Exception as e:
            log.warning("pdf planner: subset failed: %s", e)
        out = doc.tobytes(garbage=3, deflate=True)
        doc.close()
        return out
    except Exception as e:
        log.warning("pdf planner: %s", e, exc_info=True)
        return None
