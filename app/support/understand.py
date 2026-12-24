"""What does the customer want to know? The word rules (topics.py) say what a question is about."""

from dataclasses import dataclass

from app.support.topics import complains, says_it_never_came, topics_of


@dataclass(frozen=True)
class Reading:
    topics: tuple[str, ...]  # the main one first


def by_rules(question: str) -> Reading:
    topics = topics_of(question)
    if says_it_never_came(question):
        topics.append("missing")
    if complains(question) and "change" not in topics:  # "I gave you the wrong address" is no complaint
        topics = [topic for topic in topics if topic != "someone_else"] + ["complaint"]  # and "I got someone else's food" is one
    return Reading(tuple(topics))
