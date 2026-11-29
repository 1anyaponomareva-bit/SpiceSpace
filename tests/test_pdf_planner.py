"""The filled PDF planner, the gift after «Взлетаем 🚀» (Anya, 29.11.2026)."""
import pymupdf

import first_evening as fe
import onboarding_flow as ob
import pdf_planner

FIELDS = {"why": "утром бодрая и нравлюсь себе", "step": "заниматься дома 4 раза в неделю по 15 минут; массаж",
          "when": "Утром до всех дел", "dream": "встаю, делаю зарядку и чувствую себя лёгкой"}
GOAL = "К 12-й неделе ты занимаешься дома 4 раза в неделю по 15 минут.\n\nПодходит такая цель?"


def test_values_drop_the_card_question():
    v = pdf_planner.values(FIELDS, GOAL, "заниматься дома; массаж")
    assert v["goal"] == "К 12-й неделе ты занимаешься дома 4 раза в неделю по 15 минут."
    assert v["deal"] == "заниматься дома 4 раза в неделю по 15 минут"
    assert v["week"] == "заниматься дома; массаж"


def _page(doc, title):
    return next(p for p in doc if pdf_planner._title(p) == title)


def test_build_prints_her_words_and_keeps_the_rest_fillable():
    data = pdf_planner.build(FIELDS, GOAL, "заниматься дома; массаж")
    assert data
    doc = pymupdf.open(stream=data)
    assert pdf_planner._title(doc[0]).replace(" ", "").startswith("ПЛАНЕР")  # the red cover first
    goal_page = _page(doc, "Моя цель на 12 недель")
    text = goal_page.get_text()
    assert "15 минут" in text and "утром бодрая" in text and "Утром до всех дел" in text
    assert "Подходит такая цель" not in text
    assert text.count("заниматься дома; массаж") == 1  # the week-1 row
    assert "заниматься дома; массаж" in _page(doc, "Неделя 1").get_text()
    left = [w for w in goal_page.widgets() if w.field_type_string == "Text"]
    assert len(left) == 11  # weeks 2-12 stay fillable
    titles = [pdf_planner._title(p) for p in doc]
    assert titles.index("С чего начать") < titles.index("Неделя 1")  # Anya: before the weeks
    assert "смешная" not in " ".join(p.get_text() for p in doc)
    assert "2 недели бесплатно" not in " ".join(p.get_text() for p in doc)


def test_dream_answer_from_the_talk():
    turns = [{"role": "assistant", "content": fe.t("ru", "dream_q")}, {"role": "user", "content": "я  лёгкая"},
             {"role": "assistant", "content": "q"}, {"role": "user", "content": "b"}]
    assert ob.fe_dream_answer(turns) == "я лёгкая"


def test_offer_text_storybrand():
    text = fe.offer_text(True, "ru")
    assert text.startswith("План у тебя есть, и первый шаг уже сделан")
    assert "сложно делать его каждый день" in text and "дарю ещё 2 недели" in text
    assert "подарок" in fe.t("ru", "gift_pdf")
