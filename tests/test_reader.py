"""Our own small model (app/support/reader.py), and how it and the word rules share the work (understand.py)."""

import asyncio
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.support import reader
from app.support.understand import MOST_PARTS, MOST_WAITING, SURE_ENOUGH, Reading, by_rules, understand, understand_beside
from tests.helpers import auth
from tests.test_support_matrix import states
from training.check import TESTS
from training.check import test_questions as questions_from_outside

TRAINING = Path(__file__).parent.parent / "training"
ORIGINAL = json.loads((TRAINING / "original.json").read_text(encoding="utf-8"))


# ---------- the model itself ----------


def test_our_code_reads_like_the_original():
    """training/train.py wrote down what the original libraries make of 170 questions. The server multiplies the rounded numbers itself."""
    ours = reader.reader()
    assert len(ORIGINAL) == sum(len(questions_from_outside(file)) for file in TESTS)
    for question, ids, by_meaning, by_letters in ORIGINAL:
        assert ours.ids(question) == ids, question
        for (topic, sure), chances, close in ((by_meaning, ours.by_meaning([question])[0], 0.1), (by_letters, ours.by_letters(question), 0.005)):
            best = chances.argmax()
            assert abs(chances[best] - sure) < close and (ours.topics[best] == topic or sure < 0.5), (question, topic, sure)


def test_a_topic_has_to_convince_both_readers():
    ours, question = reader.reader(), "bhai rehne do, bahar kha liya"
    both = ours.by_meaning([question])[0] * ours.by_letters(question)
    assert abs(ours.chances([question])[0] - both / both.sum()).max() < 1e-6


def test_groups_of_letters():
    assert reader.letter_groups("nhi do") == [" n", "nh", "hi", "i ", " nh", "nhi", "hi ", " nhi", "nhi ", " nhi ", " d", "do", "o ", " do", "do ", " do ", "nhi do"]
    assert reader.letter_groups("") == [] and set(reader.letter_groups("a")) == {" a", "a ", " a "}


def test_reading_several_at_once_changes_nothing():
    """They share the multiplications and nothing else: a word never looks at the words of another question."""
    asked = [question for question, _ in questions_from_outside()][:12]
    alone = [reader.read([question])[0] for question in asked]
    for (topic, sure), (same, just_as_sure) in zip(alone, reader.read(asked), strict=True):
        assert topic == same and abs(sure - just_as_sure) < 1e-3


@pytest.mark.parametrize(("file", "at_least"), [("test.txt", 48), ("casual.txt", 54), ("hindi.txt", 53)])
def test_questions_it_never_practised_are_understood(file, at_least):
    """If somebody trains the model anew, it must not get worse. What it reaches now is in reports/reader.json."""
    asked = questions_from_outside(file)
    understood = [bool(set(understand(question).topics) & fair) for question, fair in asked]
    by_words = [bool(set(by_rules(question).topics) & fair) for question, fair in asked]
    assert len(asked) >= 50 and sum(understood) >= at_least and sum(understood) > sum(by_words)


@pytest.mark.parametrize(
    ("word", "question", "topic"),
    [("ditch", "ditch my order", "cancel"), ("dough", "i want my dough back", "refund"), ("rancid", "the chicken was rancid", "complaint"),
     ("terminate", "terminate the order", "cancel"), ("moldy", "the bread is moldy", "complaint"), ("famished", "im famished, how much longer", "when")],
)  # fmt: skip
def test_it_understands_words_it_never_practised(word, question, topic):
    """That is what the open model brings along."""
    practised = "".join((TRAINING / file).read_text(encoding="utf-8").lower() for file in ("practice.txt", "practice-hindi.txt"))
    assert word not in practised and understand(question).topics == (topic,) and understand(question).by == "our model"


@pytest.mark.parametrize(
    ("hindi", "latin"),
    [
        ("मेरा ऑर्डर कहाँ है?", "mera order kahan hai"), ("मेरा ऑर्डर कहां है", "mera order kahan hai"), ("कितनी देर लगेगी", "kitni der lagegi"),
        ("रद्द कर दो", "radd kar do"), ("राइडर का नंबर दीजिए", "rider ka number dijie"), ("पता बदलना है", "pata badalna hai"),
        ("फ़ोन नहीं उठा रहा", "phone nahi utha raha"), ("बिल ₹240 का क्यों?", "bill 240 ka kyu"), ("Order कब आएगा", "order kab aega"),
        ("न", "na"), ("्", ""), ("ा", ""), ("ं", "n"), ("café naïve", "cafe naive"),
    ],
)  # fmt: skip
def test_hindi_letters_are_read_as_people_type_them(hindi, latin):
    assert reader.simple(hindi).replace("aayega", "aega") == latin


def test_no_test_question_was_practised():
    lines = [line for file in ("practice.txt", "practice-hindi.txt") for line in (TRAINING / file).read_text(encoding="utf-8").splitlines()]
    asked = {reader.simple(question) for file in TESTS for question, _ in questions_from_outside(file)}
    script = (TRAINING / "train.py").read_text(encoding="utf-8")
    assert "for file in TESTS for question, _ in test_questions(file)" in script  # it leaves them out, should one be there by chance
    assert len(asked & {reader.simple(line) for line in lines}) <= 4


@pytest.mark.parametrize(
    "question",
    ["", " ", "???", "🍕🍕🍕", "12345", "'", "''''", "a", "x" * 1000, "ab " * 333, "é" * 1000, "z" * 99 + " " + "q" * 101, "\u0000\n\t", "ನನ್ನ ಆರ್ಡರ್ ಎಲ್ಲಿದೆ?"],
)
def test_anything_can_be_asked(question):
    reading = understand(question)
    assert reading.topics and (reading.sure is None or 0 < reading.sure <= 1)


def test_nothing_to_read_is_not_read():
    assert reader.read(["???", "என் ஆர்டர் எங்கே?"]) == [("other", 0.0)] * 2 and reader.read([]) == []
    assert understand("ನನ್ನ ಆರ್ಡರ್ ಎಲ್ಲಿದೆ?").by == "word rules"


def test_a_long_question_takes_no_longer_than_a_few():
    reader.reader()
    start = time.perf_counter()
    understand(", ".join(f"where is number {n} of my orders" for n in range(28)))
    understand("supercalifragilistic" * 50)
    assert time.perf_counter() - start < 2
    assert MOST_PARTS < 10


def test_many_can_ask_at_once():
    asked = [question for question, _ in questions_from_outside()] * 4
    alone = [reader.read([question])[0] for question in asked[:50]]
    with ThreadPoolExecutor(8) as crowd:
        together = list(crowd.map(lambda question: reader.read([question])[0], asked))
    assert together == alone * 4


# ---------- who decides ----------


@pytest.fixture
def model_says(monkeypatch):
    """A model that answers what the test tells it to."""
    said: dict[str, tuple[str, float]] = {}
    monkeypatch.setattr(reader, "read", lambda questions: [said.get(question.strip(), ("other", 0.0)) for question in questions])
    understand.cache_clear()
    yield said
    understand.cache_clear()


def test_the_model_decides_only_when_it_is_sure(model_says):
    model_says["scrap it"] = ("cancel", 0.93)
    assert understand("scrap it") == Reading(("cancel",), "our model", 0.93)
    model_says["Where is my rider?"] = ("items", SURE_ENOUGH - 0.01)
    assert understand("Where is my rider?") == Reading(("rider",), "word rules", None)


def test_each_part_of_a_question_counts_but_only_the_whole_can_say_that_something_is_wrong(model_says):
    model_says["Where is my refund? It has not come."] = ("refund", 0.97)
    model_says["Where is my refund"] = ("refund", 0.99)
    model_says["It has not come"] = ("missing", 0.99)
    assert understand("Where is my refund? It has not come.").topics == ("refund",)
    model_says["Did I pay and when does it come?"] = ("payment", 0.8)
    model_says["Did I pay"], model_says["when does it come"] = ("payment", 0.9), ("when", 0.95)
    assert understand("Did I pay and when does it come?").topics == ("payment", "when")
    model_says["Tell me a joke, and when does it come?"] = ("other", 0.7)
    model_says["Tell me a joke"] = ("other", 0.99)
    assert understand("Tell me a joke, and when does it come?").topics == ("when",)


def test_where_it_hesitates_the_parts_can_decide(model_says):
    question = "The food was bad. Can I get my money back?"
    model_says[question] = ("complaint", SURE_ENOUGH - 0.01)
    model_says["The food was bad"], model_says["Can I get my money back"] = ("complaint", 0.95), ("refund", 0.9)
    assert understand(question) == Reading(("complaint", "refund"), "our model", 0.9)
    understand.cache_clear()
    model_says["Can I get my money back"] = ("refund", 0.4)  # then it does not know, and the rules read all of it
    assert understand(question).by == "word rules"


async def test_a_flood_of_questions_cannot_take_the_processors_from_dispatch(monkeypatch):
    """One question is read at a time, some wait, and for the rest the word rules answer at once."""
    reading, most = 0, 0

    def slow(questions: list[str]) -> list[tuple[str, float]]:
        nonlocal reading, most
        reading += 1
        most = max(most, reading)
        time.sleep(0.02)
        reading -= 1
        return [("where", 0.99)] * len(questions)

    monkeypatch.setattr(reader, "read", slow)
    understand.cache_clear()
    readings = await asyncio.gather(*(understand_beside(f"question number {n}") for n in range(60)))
    understand.cache_clear()
    assert most == 1 and sum(reading.by == "our model" for reading in readings) == MOST_WAITING
    assert all(reading.topics for reading in readings)


def test_without_its_file_the_word_rules_go_on_alone(monkeypatch, tmp_path, caplog):
    whole = reader.FILE.read_bytes()
    for broken in (None, b"", whole[: len(whole) // 2]):
        file = tmp_path / "broken.npz"
        file.unlink(missing_ok=True)
        if broken is not None:
            file.write_bytes(broken)
        monkeypatch.setattr(reader.Reader.__init__, "__defaults__", (file,))
        reader.reader.cache_clear()
        understand.cache_clear()
        caplog.clear()
        assert [understand(f"Cancel order {n}") for n in range(3)] == [Reading(("cancel",))] * 3
        assert sum("could not be loaded" in record.message for record in caplog.records) == 1  # and not once for every question
    monkeypatch.undo()
    reader.reader.cache_clear()
    understand.cache_clear()
    assert understand("Cancel my order").by == "our model"


def test_only_the_api_loads_it():
    """A worker never reads a question, so it should not pay for the model with its memory."""
    look = "import sys, app.worker, app.main; print('numpy' in sys.modules)"
    ran = subprocess.run([sys.executable, "-c", look], capture_output=True, text=True, timeout=60)
    assert ran.stdout.split() == ["False"], ran.stderr


# ---------- what the customer gets ----------


async def test_we_say_honestly_what_we_cannot_do(client):
    said = {
        "cooking": {
            "Can I change my delivery address after placing an order?": ("cannot be changed once it is placed", "You can still cancel it"),
            "Can you contact the delivery partner for me?": ("There is no rider yet",),
            "Can I speak to a human customer care executive?": ("I am a program",),
            "Why am I being charged extra delivery and platform fees?": ("no fees were added",),
            "changed my mind, dont want it anymore": ("You can still cancel it", "100.00 INR you paid is due back"),
            "is the chef done": ("preparing your food",),
        },
        "on_the_way": {
            "Can you contact the delivery partner for me?": ("I cannot call the rider from here", "km from you"),
            "The delivery partner is asking for extra money.": ("nothing more to pay",),
            "The delivery partner was rude to me.": ("I am sorry", "not what happened there"),
            "Can I add or remove items after placing my order?": ("cannot be changed once it is placed", "no longer be cancelled"),
            "My food arrived cold.": ("I am sorry", "I cannot see from here what was in the bag"),
            "my food never showed up": ("No, not yet", "should reach you"),
        },
        "delivered": {
            "my food never showed up": ("I am sorry", "Our records show"),
            "I received someone else's order.": ("I am sorry", "not what was in the bag"),
            "gimme my money back nothing showed up": ("I am sorry", "Our records show"),
            "The food quality is very poor. Can I get a refund?": ("I am sorry", "not what was in the bag"),
            "My refund shows as processed, but I haven't received it.": ("There is no refund due on this order",),
            "when did it get here": ("Your order was delivered about",),
            "I ordered two items but received only one.": ("I am sorry", "not what was in the bag"),
        },
        "cancelled": {
            "How long will it take to receive my refund?": ("100.00 INR is marked as due back to you", "on which day"),
            "The restaurant cancelled my order. When will I get my money back?": ("due back to you", "on which day"),
        },
    }
    made = await states(client)
    for name, asked in said.items():
        order, cust = made[name]
        for question, parts in asked.items():
            body = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(cust))).json()
            assert all(part in body["answer"] for part in parts), (name, question, body["answer"], body["understood"])
            assert body["source"] == "fallback" and body["understood"]["topics"] and body["understood"]["by"] in ("our model", "word rules")
