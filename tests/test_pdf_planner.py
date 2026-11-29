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


def test_build_prints_her_words_and_keeps_the_rest_fillable():
    data = pdf_planner.build(FIELDS, GOAL, "заниматься дома; массаж")
    assert data
    doc = pymupdf.open(stream=data)
    goal_page = doc[2].get_text()
    assert "15 минут" in goal_page and "утром бодрая" in goal_page
    assert "Подходит такая цель" not in goal_page
    assert "заниматься дома; массаж" in doc[3].get_text()  # week 1
    assert "12 недель" in doc[0].get_text()  # the red cover
    names = {w.field_name for w in doc[2].widgets()}
    assert "f10" not in names and "f12" not in names and "f232" in names  # printed gone, week 2 fillable


def test_dream_answer_from_the_talk():
    turns = [{"role": "assistant", "content": fe.t("ru", "dream_q")}, {"role": "user", "content": "я  лёгкая"},
             {"role": "assistant", "content": "q"}, {"role": "user", "content": "b"}]
    assert ob.fe_dream_answer(turns) == "я лёгкая"


def test_offer_text_storybrand():
    text = fe.offer_text(True, "ru")
    assert text.startswith("План у тебя есть, и первый шаг уже сделан")
    assert "сложно делать его каждый день" in text and "дарю ещё 2 недели" in text
    assert "подарок" in fe.t("ru", "gift_pdf")
