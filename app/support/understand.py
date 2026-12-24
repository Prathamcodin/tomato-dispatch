"""What does the customer want to know? Our own small model and the word rules, together.

The model (reader.py) understands words that nobody wrote a rule for: "ditch my order" as well as "cancel it". Where it is not sure, the word
rules decide (topics.py). How well that works is measured with questions that neither of them has seen (training/check.py).
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache

from app.support import reader
from app.support.declined import without_declined
from app.support.topics import PARTS, complains, says_it_never_came, topics_of

SURE_ENOUGH = 0.5  # below that the word rules decide. On practice questions that were kept back, 40% and 60% were hardly worse
MOST_PARTS = 6  # of one question
MOST_WAITING = 10  # questions in line for the model, in this process

# What a part of a longer question can ask for besides its main topic. "Where is my refund? I have not received it" must not
# become a report of lost food, so a part alone never says that something went wrong.
ASKED = {"where", "when", "late", "rider", "contact_rider", "finding_rider", "cancel", "change", "refund", "payment", "items", "human"}
SMALL_TALK = {"other", "thanks"}
# "I want my money back, the food was bad": the model hears the refund, and here the rules add the reason for it.
ALSO_WRONG = {"missing": {"refund", "payment", "late", "where", "when", "delivered", "rider", "cancel"}, "complaint": {"refund"}}


@dataclass(frozen=True)
class Reading:
    topics: tuple[str, ...]  # the main one first
    by: str = "word rules"  # or "our model"
    sure: float | None = None  # how sure the model was, from 0 to 1
    declined: tuple[str, ...] = ()  # what they do not want: "don't cancel it"


def _without_declined(question: str, read: Callable[[str], Reading]) -> Reading:
    """ "Do not cancel it. Where is my order?" only asks where it is. And after "Don't cancel my order", or "I don't want a refund,
    keep the money", there is no question left: then we say where the order stands."""
    rest, declined = without_declined(question)
    if not declined:
        return read(question)
    reading = read(rest) if rest else Reading(())
    topics = tuple(topic for topic in reading.topics if topic not in SMALL_TALK and topic not in declined)
    return replace(reading, topics=topics, declined=declined) if topics else Reading(("where",), declined=declined)


def by_rules(question: str) -> Reading:
    return _without_declined(question, _by_rules)


def _by_rules(question: str) -> Reading:
    topics = topics_of(question)
    if says_it_never_came(question):
        topics.append("missing")
    if complains(question) and "change" not in topics:  # "I gave you the wrong address" is no complaint
        topics = [topic for topic in topics if topic != "someone_else"] + ["complaint"]  # and "I got someone else's food" is one
    return Reading(tuple(topics))


@lru_cache(maxsize=2048)  # many ask the same
def understand(question: str) -> Reading:
    return _without_declined(question, _understand)


def _understand(question: str) -> Reading:
    parts = [part for part in PARTS.split(question) if len(part.split()) > 1][:MOST_PARTS]
    (topic, sure), *of_parts = reader.read([question, *(parts if len(parts) > 1 else [])])
    clear = [of_part for of_part, sure_of_it in of_parts if sure_of_it >= SURE_ENOUGH]
    if sure >= SURE_ENOUGH:
        topics = [topic, *(of_part for of_part in clear if of_part in ASKED)]
    elif clear and len(clear) == len(of_parts):  # "The food was bad. Can I get a refund?" It hesitates, because both are true
        topics, sure = clear, min(sure_of_it for _, sure_of_it in of_parts)
    else:
        return _by_rules(question)
    topics += [wrong for wrong in _by_rules(question).topics if topics[0] in ALSO_WRONG.get(wrong, ())]
    topics = list(dict.fromkeys(topics))
    return Reading(tuple(topic for topic in topics if topic not in SMALL_TALK) or (topics[0],), "our model", round(sure, 2))


_one_at_a_time = ThreadPoolExecutor(1, thread_name_prefix="reader")
_waiting = 0


async def understand_beside(question: str) -> Reading:
    """The same in a thread of its own, so that no other request waits while the model reads. One question after the other: the
    rest of the processors belongs to dispatch. In a flood of questions the word rules take those that would have to wait long."""
    global _waiting
    if _waiting >= MOST_WAITING:
        return by_rules(question)
    _waiting += 1
    try:
        return await asyncio.get_running_loop().run_in_executor(_one_at_a_time, understand, question)
    finally:
        _waiting -= 1
