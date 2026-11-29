"""The «12 недель» PDF planner filled for her (Anya, 29.11.2026): a gift after «Взлетаем 🚀».

Template: assets/planner-12-ru.pdf (made from «полезняшка/планер-12-недель.html», fillable in a phone).
Her goal, «why», the week-1 plan and her dream are printed on the pages; the rest stays fillable.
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

# page index -> {field name: (data key, extra area above the field in points)}
# page 4 «Моя цель на 12 недель», page 5 «Я через 12 недель», page 11 «Неделя 1»
FIELDS = {
    3: {"f8": ("deal", 0), "f9": ("goal", 36), "f10": ("why", 0), "f11": ("when", 0), "f239": ("week", 0)},
    4: {"f12": ("dream", 0), "f13": ("dream2", 0)},
    10: {"f21": ("goal_short", 0), "f22": ("week", 0)},
}


def _clean(v: object, limit: int = 400) -> str:
    return " ".join(str(v or "").split()).strip()[:limit]


def _split_two(text: str, chars: int = 95) -> tuple[str, str]:
    """Her dream over the two lines of «Я просыпаюсь утром и…»."""
    if len(text) <= chars:
        return text, ""
    cut = text.rfind(" ", 0, chars)
    cut = cut if cut > 20 else chars
    return text[:cut], text[cut:].strip()[: chars + 20]


def values(fields: dict, goal: str, weekly_goal: str) -> dict:
    """What goes where, from the planner fields (cycle_flags["planner"]) and the profile."""
    # the card question never belongs to the goal
    goal = re.sub(r"(Подходит такая цель\?|Does this goal [^?]*\?)\s*$", "", str(goal or "").strip())
    goal = _clean(goal, 500)
    deal = _clean(fields.get("step"), 120).split(";")[0].split(",")[0]
    dream1, dream2 = _split_two(_clean(fields.get("dream"), 220))
    return {
        "deal": deal,
        "goal": goal,
        "goal_short": goal[:110] + ("…" if len(goal) > 110 else ""),
        "why": _clean(fields.get("why"), 120),
        "when": _clean(fields.get("when"), 100),
        "week": _clean(weekly_goal or fields.get("step"), 160),
        "dream": dream1,
        "dream2": dream2,
    }


def _put(page, rect, text: str, area_above: float) -> None:
    import pymupdf

    box = pymupdf.Rect(rect.x0, rect.y0 - area_above, rect.x1, rect.y1 + 1)
    if area_above:  # cover the grey hint under the label with the page colour: her own words go there
        pix = page.get_pixmap(clip=pymupdf.Rect(box.x0 - 6, box.y0, box.x0 - 4, box.y0 + 2))
        bg = tuple(c / 255 for c in pix.pixel(0, 0)[:3])
        page.draw_rect(box, color=None, fill=bg, overlay=True)
    for size in (11, 10, 9, 8, 7, 6):
        rc = page.insert_textbox(box, text, fontname="cjk", fontsize=size, color=INK, align=0)
        if rc >= 0:
            return
    log.warning("pdf planner: text did not fit (%s chars)", len(text))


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
        for index, spots in FIELDS.items():
            page = doc[index]
            page.insert_font(fontname="cjk", fontbuffer=pymupdf.Font("cjk").buffer)
            for widget in list(page.widgets()):
                spot = spots.get(widget.field_name)
                if not spot:
                    continue
                text = vals.get(spot[0]) or ""
                if not text:
                    continue
                rect = pymupdf.Rect(widget.rect)
                page.delete_widget(widget)  # printed now; the other lines stay fillable
                _put(page, rect, text, spot[1])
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
