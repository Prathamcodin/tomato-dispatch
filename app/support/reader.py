"""Our own small model: which topic is a question about, in English, Hindi or Hinglish?

Two readers look at each question, and a topic has to convince both, because their chances are multiplied:

- One knows what words mean. It is a small open language model (all-MiniLM-L6-v2, 23 million numbers, Apache License 2.0) that we
  taught our topics. So it understands "ditch my order", although that word is in none of the practice questions.
- One knows how words are spelled. It counts groups of letters, and learned from nothing but our practice questions which of them
  are typical for a topic. So "nahi", "nhi" and "nahin" are nearly the same to it, and it is better at Hinglish.

They pick a topic and say how sure they are, and that is all. They never write a word, so they cannot invent anything: the answer is
put together from the database, as always (fallback.py). Both were trained with training/train.py. Reading means multiplying tables of
numbers, so that is written out here, and the server needs no large library for it.
"""

import logging
import os
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path

from app.support.latin import in_latin_letters

log = logging.getLogger("tomato.support")

FILE = Path(__file__).with_name("reader.npz")
LONGEST = 64  # pieces of words. A longer question is read up to here
HEADS = 12


def simple(text: str) -> str:
    """Small Latin letters, digits and apostrophes: all that the model knows. The practice questions went through this as well."""
    text = re.sub("[\u0900-\u097f]+", lambda word: in_latin_letters(word[0]), unicodedata.normalize("NFD", text))
    letters = unicodedata.normalize("NFKD", text.lower().replace("’", "'"))
    letters = "".join(letter for letter in letters if not unicodedata.combining(letter))
    return " ".join(re.sub(r"[^a-z0-9']+", " ", letters).split())


def letter_groups(text: str) -> list[str]:
    """All that stands together in a word, two to five letters at a time, where a space is the beginning or the end of the word;
    and every two words that follow each other."""
    words = text.split()
    inside = [f" {word} "[i : i + n] for word in words for n in range(2, 6) for i in range(len(word) + 3 - n)]
    return inside + [f"{one} {next_one}" for one, next_one in zip(words, words[1:], strict=False)]


class Reader:
    def __init__(self, file: Path = FILE) -> None:
        # One processor is enough, and dispatch needs the others. This has to be said before numpy is loaded. And it is loaded
        # here and not above, because the workers never read a question.
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        import numpy as np

        self.np = np
        with np.load(file) as saved:
            numbers = {name: saved[name] for name in saved.files}
        self.topics = numbers.pop("topics").tobytes().decode().split("\n")
        self.pieces = {piece: n for n, piece in enumerate(numbers.pop("pieces").tobytes().decode().split("\n"))}
        self.groups = {group: n for n, group in enumerate(numbers.pop("groups").tobytes().decode().split("\n"))}
        self.words, self.word_steps = numbers.pop("words"), numbers.pop("words.step")  # the largest table stays small in memory
        # The other tables are saved in steps of 1/127 of the largest number in each row, which makes the file four times smaller.
        steps = {name.removesuffix(".step"): numbers.pop(name) for name in list(numbers) if name.endswith(".step")}
        self.tables = {name: (table * steps[name][:, None]).T.copy() if name in steps else table for name, table in numbers.items()}
        self.layers = sum(name.endswith(".wide") for name in self.tables)

    def ids(self, question: str) -> list[int]:
        """The question as numbers: each word whole if the model knows it, otherwise in the longest pieces it knows."""
        found = [self.pieces["[CLS]"]]
        for word in re.findall(r"[a-z0-9]+|'", simple(question)):
            pieces, start = [], 0
            while start < len(word) <= 100:
                ends = (end for end in range(len(word), start, -1) if ("##" if start else "") + word[start:end] in self.pieces)
                end = next(ends, None)
                if end is None:
                    break
                pieces.append(self.pieces[("##" if start else "") + word[start:end]])
                start = end
            found += pieces if start == len(word) else [self.pieces["[UNK]"]]
        return [*found[: LONGEST - 1], self.pieces["[SEP]"]]

    def _times(self, x, name: str):
        return x @ self.tables[name] + self.tables[name + ".plus"]

    def _even(self, x, name: str):
        """Brings every row to the same size, so that the numbers do not grow from layer to layer."""
        x = x - x.mean(-1, keepdims=True)
        return x / self.np.sqrt((x * x).mean(-1, keepdims=True) + 1e-12) * self.tables[name] + self.tables[name + ".plus"]

    def _look_around(self, x, strangers, layer: str):
        """Each word gathers from the others of its question what matters for it: in "money back", "money" learns of "back"."""
        np, n = self.np, len(x)
        asks, has, tells = (self._times(x, f"{layer}.{what}").reshape(n, HEADS, -1).swapaxes(0, 1) for what in ("asks", "has", "tells"))
        match = asks @ has.swapaxes(1, 2) / asks.shape[-1] ** 0.5
        match[:, strangers] = -np.inf
        match = np.exp(match - match.max(-1, keepdims=True))
        return self._times((match / match.sum(-1, keepdims=True) @ tells).swapaxes(0, 1).reshape(n, -1), f"{layer}.gathered")

    def _think(self, x, layer: str):
        """Then each word for itself."""
        x = self._times(x, f"{layer}.wide")
        x = 0.5 * x * (1 + self.np.tanh(0.7978845608028654 * (x + 0.044715 * x * x * x)))
        return self._times(x, f"{layer}.narrow")

    def _shares(self, points):
        """Points for each topic become chances that add up to 1."""
        points = self.np.exp(points - points.max(-1, keepdims=True))
        return points / points.sum(-1, keepdims=True)

    def by_meaning(self, questions: list[str]):
        """What the first reader thinks: a row for each question, with the chance of each topic, in the order of self.topics."""
        np, each = self.np, [self.ids(question) for question in questions]
        ids = np.concatenate(each)  # all of them one after the other, and
        belongs_to = np.repeat(np.arange(len(each)), [len(one) for one in each])
        strangers = belongs_to[:, None] != belongs_to  # no word looks at those of another question
        places = np.concatenate([self.tables["places"].T[: len(one)] for one in each])
        x = self._even(self.words[ids] * self.word_steps[ids, None] + places, "start")
        for layer in map(str, range(self.layers)):
            x = self._even(x + self._look_around(x, strangers, layer), f"{layer}.first")
            x = self._even(x + self._think(x, layer), f"{layer}.second")
        return self._shares(self._times(np.stack([x[belongs_to == n].mean(0) for n in range(len(each))]), "topic"))

    def by_letters(self, question: str):
        """What the second reader thinks. A group counts more if few questions have it, and only a little more if it is there twice."""
        np, found = self.np, Counter(group for group in letter_groups(simple(question)) if group in self.groups)
        rows = [self.groups[group] for group in found]
        weights = (1 + np.log(np.array(list(found.values()), np.float32))) * self.tables["rarity"][rows]
        weights /= np.sqrt(weights @ weights) + 1e-9
        return self._shares(weights @ self.tables["letters"][rows].astype(np.float32) + self.tables["letters.plus"])

    def chances(self, questions: list[str]):
        both = self.by_meaning(questions) * self.np.stack([self.by_letters(question) for question in questions])
        return both / both.sum(1, keepdims=True)


@lru_cache(maxsize=1)
def reader() -> Reader | None:
    """Loaded once in each process that needs it. If that fails, the word rules go on alone."""
    try:
        return Reader()
    except Exception:
        log.exception("our own model could not be loaded: the word rules read every question")
        return None


def read(questions: list[str]) -> list[tuple[str, float]]:
    """For each question its topic, and how sure the model is: from 0 to 1. In "???" and in Tamil there is nothing for it to read."""
    model = reader()
    if not model or not questions:
        return [("other", 0.0)] * len(questions)
    return [
        (model.topics[row.argmax()], float(row.max())) if re.search("[a-z]", simple(question)) else ("other", 0.0)
        for question, row in zip(questions, model.chances(questions), strict=True)
    ]
