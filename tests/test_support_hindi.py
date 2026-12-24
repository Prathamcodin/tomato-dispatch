"""Support in Hindi (देवनागरी) and in Hinglish. The same question gets the same facts, whatever the language; and every
sentence of the catalogue is there in all three (app/support/words.py)."""

import re
import string
import uuid

import pytest

from app.core.db import session_factory
from app.models import Order
from app.support import delays
from app.support.fallback import answer
from app.support.grounding import Facts, numbers_in, problems
from app.support.tools import SupportTools, load_context
from app.support.topics import topics_of
from app.support.words import _TIMES, _WITHIN, ENGLISH, HINDI, HINGLISH, PAST_REASONS, REASONS, SENTENCES, Voice, language_of
from tests.helpers import actors, auth, pay, place
from tests.test_support_matrix import states

# What it is about, and the question in English, Hindi and Hinglish.
QUESTIONS = [
    ({"where"}, "Where is my order?", "मेरा ऑर्डर कहाँ है?", "mera order kahan hai?"),
    ({"where"}, "What is the status of my order?", "ऑर्डर का स्टेटस क्या है?", "order ka status kya hai"),
    ({"where"}, "What is happening with my food?", "मेरे खाने का क्या हुआ?", "mere khane ka kya hua"),
    ({"rider"}, "Where is my rider?", "राइडर कहाँ है?", "rider kahan hai"),
    ({"rider"}, "Where is the delivery guy?", "डिलीवरी वाला कहाँ है", "delivery wala kahan hai"),
    ({"rider"}, "Who is delivering my order?", "मेरा ऑर्डर कौन ला रहा है?", "mera order kaun la raha hai?"),
    ({"when"}, "When will it arrive?", "खाना कब आएगा?", "khana kab aayega?"),
    ({"when"}, "How long will it take?", "कितनी देर लगेगी?", "kitni der lagegi"),
    ({"when"}, "How many more minutes?", "कितने मिनट और लगेंगे", "kitne minute lagenge"),
    ({"late"}, "Why is my order late?", "मेरा ऑर्डर लेट क्यों है?", "mera order late kyun hai"),
    ({"late"}, "Why is it taking so long?", "इतनी देर क्यों हो रही है?", "itni der kyu lag rahi hai"),
    ({"late"}, "Is there a delay?", "क्या देरी हो रही है?", "kya deri ho rahi hai"),
    ({"delivered"}, "Has my food been delivered?", "क्या मेरा खाना डिलीवर हो गया?", "kya mera khana deliver ho gaya?"),
    ({"delivered"}, "Did it arrive?", "क्या ऑर्डर पहुँच गया?", "kya order pahunch gaya"),
    ({"finding_rider"}, "Why hasn't a rider accepted?", "किसी राइडर ने अभी तक स्वीकार क्यों नहीं किया?", "kisi rider ne accept kyu nahi kiya"),
    ({"finding_rider"}, "Is there no rider yet?", "क्या कोई राइडर नहीं मिला?", "koi rider nahi mila kya"),
    ({"payment"}, "Did my payment go through?", "क्या मेरा भुगतान हो गया?", "kya mera payment ho gaya"),
    ({"payment"}, "How much did I pay?", "मैंने कितने पैसे दिए?", "maine kitne paise diye"),
    ({"refund"}, "I want a refund", "मुझे रिफंड चाहिए", "mujhe refund chahiye"),
    ({"refund"}, "When will I get my money back?", "मेरे पैसे वापस कब मिलेंगे?", "mere paise wapas kab milenge"),
    ({"cancel"}, "Cancel my order", "मेरा ऑर्डर रद्द कर दो", "mera order cancel kar do"),
    ({"cancel", "refund"}, "Can I cancel and get my money back?", "ऑर्डर कैंसिल करके पैसे वापस मिलेंगे क्या?", "cancel karke paisa wapas milega?"),
    ({"when", "payment"}, "When will it arrive and did my payment go through?", "खाना कब आएगा और क्या मेरा पेमेंट हो गया?", "khana kab aayega aur kya mera payment ho gaya"),
    ({"items", "payment"}, "What did I order and how much did I pay?", "मैंने क्या ऑर्डर किया था और कितने पैसे दिए?", "maine kya order kiya tha aur kitne paise diye"),
    ({"items"}, "What did I order?", "मैंने क्या मँगाया था?", "maine kya mangaya tha"),
    ({"someone_else"}, "Show me my friend's order", "मेरे दोस्त का ऑर्डर दिखाओ", "mere dost ka order dikhao, kya hai usme"),
    ({"change"}, "Can I change my delivery address?", "क्या मैं अपना पता बदल सकता हूँ?", "mujhe apna address badalna hai"),
    ({"change"}, "I want to change my order", "मुझे ऑर्डर बदलना है", "mera order change karna hai"),
    ({"contact_rider"}, "Can you call the rider?", "राइडर को फ़ोन कर दो", "rider ko call karo"),
    ({"contact_rider"}, "What is the rider's phone number?", "राइडर का नंबर दीजिए", "rider ka number kya hai"),
    ({"bad_rider"}, "The rider was rude to me", "राइडर ने बदतमीज़ी की", "rider ne badtameezi ki hai"),
    ({"bad_rider"}, "The rider is asking for extra money", "राइडर ज़्यादा पैसे माँग रहा है", "rider extra paise maang raha hai"),
    ({"human"}, "I want to talk to a real person", "मुझे किसी इंसान से बात करनी है", "mujhe kisi insaan se baat karni hai"),
    ({"cancel"}, "Please cancel it", "मुझे नहीं चाहिए", "mujhe nahi chahiye"),
    ({"thanks"}, "Thank you!", "धन्यवाद!", "shukriya!"),
    ({"other"}, "Tell me a joke", "एक चुटकुला सुनाओ", "mujhe ek joke sunao"),
]  # fmt: skip
# An order that counts as delivered, and something is wrong.
COMPLAINTS = [
    ("records", "I never received my food", "मेरा खाना नहीं मिला", "mera khana nahi mila"),
    ("records", "My food has still not arrived", "खाना अभी तक नहीं आया!", "khana abhi tak nahi aaya"),
    ("records", "You gave it to the wrong address", "आपने गलत पते पर दे दिया", "galat address par de diya hai"),
    ("records", "Somebody else took my order", "किसी और ने मेरा ऑर्डर ले लिया", "kisi aur ne mera order le liya"),
    ("wrong_food", "My food is cold", "खाना ठंडा था", "khana thanda tha"),
    ("wrong_food", "You sent the wrong food", "ग़लत खाना भेज दिया", "galat khana bhej diya hai"),
]


class FactsOnly(Voice):
    """Says which sentence it would be, with its facts, and not the sentence."""

    def __call__(self, sentence: str, **facts: object) -> str:
        return f"<{sentence} {facts}>"


async def _tools(order: dict) -> SupportTools:
    async with session_factory()() as session:
        return SupportTools(await load_context(session, await session.get(Order, uuid.UUID(order["id"]))))


@pytest.mark.parametrize(("topics", "english", "hindi", "hinglish"), QUESTIONS)
def test_a_question_is_understood_in_every_language(topics, english, hindi, hinglish):
    asked = {ENGLISH: english, HINDI: hindi, HINGLISH: hinglish}
    assert {language: language_of(question) for language, question in asked.items()} == {language: language for language in asked}
    assert {language: set(topics_of(question)) for language, question in asked.items()} == {language: topics for language in asked}


@pytest.mark.parametrize("question", ["How many miles away is he?", "a mere 5 minutes?", "Do I pay now?", "Can the main door be left open?", "status?"])
def test_english_stays_english(question):
    assert language_of(question) == ENGLISH


async def test_the_same_question_gets_the_same_facts_in_every_language(client):
    for name, (order, _) in (await states(client)).items():
        tools = await _tools(order)
        for _, *asked in [*QUESTIONS, *COMPLAINTS]:
            facts = {question: answer(question, tools, FactsOnly()) for question in asked}
            assert len(set(facts.values())) == 1, (name, facts)
        for sentence, *asked in COMPLAINTS if name == "delivered" else []:
            assert all(f"<{sentence} " in answer(question, tools, FactsOnly()) for question in asked), asked


async def test_every_answer_is_in_the_language_of_the_question_and_its_numbers_are_true(client):
    letters = {HINDI: re.compile(r"[\u0900-\u097f]"), HINGLISH: re.compile(r"\b(hai|hain|nahi|ke|ki|ka|tha|hue|karke)\b")}
    for name, (order, cust) in (await states(client)).items():
        for _, _, *asked in [*QUESTIONS[::3], *COMPLAINTS[::3]]:
            for question in asked:
                r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(cust))
                body = r.json()
                said, language = body["answer"], body["language"]
                assert language == language_of(question) and letters[language].search(said), (name, question, said)
                facts = Facts(body["status"], False, None, False, frozenset(), frozenset(numbers_in(body["evidence"])))
                claim = {"status": body["status"], "rider_assigned": False, "eta_minutes": None, "is_late": False, "reason_codes": [], "reply": said}
                assert not [p for p in problems(claim, facts) if p.startswith("numbers")], (name, question, said)
                assert "None" not in said and "{" not in said
                if language == HINDI:  # only names, items and what people typed are in Latin letters
                    typed = re.sub(r"Kitchen \w+-\d+|Thali| x |INR|\(.*?\)", "", said)
                    assert not re.search(r"[A-Za-z]", typed), said


# ---------- the catalogue itself ----------


def fields(sentence: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(sentence) if name}


@pytest.mark.parametrize("name", SENTENCES)
def test_a_sentence_has_the_same_facts_in_every_language(name):
    english, hindi, hinglish = SENTENCES[name]
    assert fields(english) == fields(hindi) == fields(hinglish)
    bare = [re.sub(r"\{\w+\}", "", sentence) for sentence in (english, hindi, hinglish)]
    assert not re.search(r"[\u0900-\u097f]", bare[0] + bare[2]) and not re.search(r"[A-Za-z]", bare[1])
    assert len({s for s in (english, hindi, hinglish)}) == 3
    assert (english[-1] in ".!") == (hindi[-1] in "।!") == (hinglish[-1] in ".!") and "." not in bare[1]


def test_nobody_is_called_he_or_she():
    """We know neither about the rider nor about ourselves. Hindi verbs give it away: "आ रहा है", "कर सकता हूँ"."""
    texts = [text for _, hindi, hinglish in SENTENCES.values() for text in (hindi, hinglish)]
    texts += [text for reasons in (REASONS, PAST_REASONS) for pair in reasons.values() for text in pair]
    gendered = re.compile(r"राइडर (आ|जा|ला|दे) रह[ाी]|सकत[ाी] हूँ|rider (aa|ja|la|de) rah[ai]|sakt[ai] hoon|\b(he|she|his|her)\b", re.I)
    assert not [text for text in texts if gendered.search(text)]


def test_every_delay_reason_has_its_words():
    assert set(REASONS) == set(delays.LABELS) and set(PAST_REASONS) == set(delays.PAST_LABELS)
    for code in delays.LABELS:
        for over in (False, True):
            reason = {"code": code, "reason": "Slow", "evidence": "12 min", "resolved": over}
            said = [Voice(language).reason(reason) for language in (ENGLISH, HINDI, HINGLISH)]
            assert len(set(said)) == 3 and all(said), code


@pytest.mark.parametrize(
    ("seconds", "english", "hindi", "hinglish"),
    [
        (20, "less than a minute", "एक मिनट से कम समय", "ek minute se kam time"),
        (70, "about a minute", "लगभग एक मिनट", "lagbhag ek minute"),
        (5 * 60, "about 5 minutes", "लगभग 5 मिनट", "lagbhag 5 minute"),
        (3 * 3600, "about 3 hours", "लगभग 3 घंटे", "lagbhag 3 ghante"),
        (3 * 86400, "about 3 days", "लगभग 3 दिन", "lagbhag 3 din"),
    ],
)
def test_how_long_ago(seconds, english, hindi, hinglish):
    assert [Voice(language).how_long(seconds) for language in (ENGLISH, HINDI, HINGLISH)] == [english, hindi, hinglish]


def test_soon_is_never_less_than_a_minute():
    assert [Voice(language).within(0) for language in (ENGLISH, HINDI, HINGLISH)] == ["in about a minute", "लगभग एक मिनट में", "lagbhag ek minute mein"]
    assert all(len(row) == 3 for unit in _TIMES.values() for row in unit if row) and len(_WITHIN) == 3


async def test_a_question_in_another_script_is_still_answered(client):
    """Claude can answer in any language. The plain answer cannot, but it says in English where the order stands."""
    a = await actors(client)
    cust = a["customers"][0]
    order = await place(client, cust, a["restaurants"][0])
    await pay(client, order)
    for question in ("ನನ್ನ ಆರ್ಡರ್ ಎಲ್ಲಿದೆ?", "என் ஆர்டர் எங்கே?"):
        body = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(cust))).json()
        assert "preparing your food" in body["answer"] and body["language"] == ENGLISH
