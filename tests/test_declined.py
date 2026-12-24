"""What a customer does not want is not what they ask for (app/support/declined.py): "Do not cancel it. Where is my order?" """

import time
from pathlib import Path

import pytest

from app.support.declined import without_declined
from app.support.topics import MONEY
from app.support.understand import by_rules, understand
from app.support.words import SENTENCES
from tests.helpers import auth
from tests.test_support_matrix import states

TRAINING = Path(__file__).parent.parent / "training"
REQUESTS = {*MONEY, "change"}


def sentences() -> list[tuple[set[str], set[str], str]]:
    """training/declined.txt: what they decline, what they ask about, and the sentence."""
    lines = [line for line in (TRAINING / "declined.txt").read_text(encoding="utf-8").splitlines() if " | " in line]
    split = [(*line.split(" | ", 1)[0].split(" > "), line.split(" | ", 1)[1]) for line in lines]
    return [(set(declined.split()) - {"-"}, set(asked.split()) - {"-"}, sentence) for declined, asked, sentence in split]


def misread(read) -> list[tuple]:
    wrong = []
    for declined, asked, sentence in sentences():
        reading = read(sentence)
        topics = set(reading.topics)
        # Nothing else asked: then anything will do that says how the order stands, and nothing that they never asked for
        if set(reading.declined) != declined or not (topics & asked if asked else not topics & REQUESTS):
            wrong.append((sentence, reading))
    return wrong


def test_what_they_decline_is_no_topic_and_what_they_want_still_is_one():
    """More than a third of these have a "not" in them and do want it: "why was it not cancelled", "cancel nahi ho raha hai"."""
    assert len(sentences()) > 290 and sum(not declined for declined, _, _ in sentences()) > 110
    assert misread(understand) == []


def test_the_word_rules_know_it_as_well():
    """They read alone in a flood of questions, or if our model cannot be loaded."""
    assert len(misread(by_rules)) <= 15


def test_ordinary_questions_decline_nothing():
    questions = [line for file in ("practice.txt", "practice-hindi.txt") for line in (TRAINING / file).read_text(encoding="utf-8").splitlines()]
    assert len(questions) > 2500
    assert [question for question in questions if without_declined(question)[1]] == ["it says cancelled but i did not cancel it"]


@pytest.mark.parametrize("question", ["i don't want " + "to " * 400, "cancel " + "order ko " * 120 + "x", "i don't want it " + "to be " * 160, "नहीं " * 200])
def test_no_question_keeps_it_busy(question):
    began = time.perf_counter()
    without_declined(question[:1000])  # the longest question we take
    assert time.perf_counter() - began < 1


SAID = [  # from a review, the first four word for word
    ("cancel", "Do not cancel it. Where is my order?"),
    ("refund", "I don't want a refund."),
    ("cancel", "Don't cancel my order."),
    ("change", "I never asked to change my address."),
    ("cancel", "Cancel mat karna, bas location batao."),
    ("cancel", "कैंसिल मत कीजिए, मेरा ऑर्डर कहाँ है?"),
    ("refund", "मुझे रिफंड नहीं चाहिए, खाना कब आएगा?"),
]
# How we begin to talk about cancelling, refunds and changes, in all three languages
ABOUT_IT = [words.split("{")[0] for name in ("can_cancel", "food_is_made", "cannot_cancel", "no_refund", "nothing_paid", "cannot_change") for words in SENTENCES[name]]


async def test_nobody_is_told_how_to_cancel_who_said_not_to(client):
    for name, (order, who) in (await states(client)).items():
        plain = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Where is my order?"}, headers=auth(who))).json()
        for declined, question in SAID:
            body = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(who))).json()
            told = (name, question, body["answer"])
            assert body["understood"]["declined"] == [declined] and not set(body["understood"]["topics"]) & REQUESTS, told
            assert not any(words in body["answer"] for words in ABOUT_IT), told
            assert any(words in body["answer"] for words in SENTENCES["we_change_nothing"]) == (name not in ("cancelled", "delivered")), told
            if body["language"] == "en" and name != "cancelled":  # and they hear how it stands
                assert plain["answer"].split(".")[0] in body["answer"], told
    unasked = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Cancel my order"}, headers=auth(who))).json()
    assert unasked["understood"]["declined"] == [] and unasked["understood"]["topics"] == ["cancel"]


async def test_who_never_cancelled_a_cancelled_order_hears_why_it_is_and_what_we_owe(client):
    order, who = (await states(client))["cancelled"]
    body = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": "I never cancelled it!"}, headers=auth(who))).json()
    assert "cancelled" in body["answer"] and "due back" in body["answer"], body["answer"]
