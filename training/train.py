"""Teaches our own small model which topic a question is about, and writes app/support/reader.npz.

    pip install torch transformers scikit-learn     (only for this script: the server needs none of them)
    python training/train.py           (about ten minutes on a laptop without a graphics card)
    python training/check.py           (how good is it now?)

The first reader starts from a small open language model that already knows which words mean nearly the same (all-MiniLM-L6-v2, Apache
License 2.0). On top comes one new layer with a number for each topic, and then all layers are trained. The second reader starts from
nothing and learns which groups of letters are typical for a topic. That takes seconds. The test questions never take part. At the end
the numbers are rounded, and the code that the server uses has to come to the same results with them.
"""

import json
import random
import sys
import time
from pathlib import Path

import numpy as np
import torch
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from transformers import AutoModel, AutoTokenizer

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
from app.support.reader import FILE, LONGEST, Reader, letter_groups, simple  # noqa: E402
from training.check import TESTS, test_questions  # noqa: E402

OPEN_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
ROUNDS, AVERAGED, AT_ONCE = 8, 3, 16

# People do not type like a list of practice questions. Now and then a question gets a greeting, a "pls" or a typing mistake.
BEFORE = ("hi", "hello", "hey", "please", "pls", "hey there", "excuse me", "bro", "sir", "ok so", "um", "listen", "can you help me",
          "quick question", "kindly", "sorry but", "hello team", "bhai", "yaar", "are bhai", "suno", "namaste", "bhaiya")  # fmt: skip
AFTER = ("please", "pls", "asap", "thanks", "now", "today", "bro", "man", "help", "what should i do", "please help", "yaar", "bhai", "batao",
         "jaldi batao")  # fmt: skip
# Hinglish has no fixed spelling, and people write as it sounds.
SPELLINGS = {
    "nahi": ("nhi", "nahin", "nai"), "kyu": ("kyun", "kyon", "q"), "kahan": ("kaha", "khan"), "mein": ("me", "mai"), "hu": ("hoon", "hun"),
    "hai": ("h", "he"), "raha": ("rha",), "rahi": ("rhi",), "bahut": ("bohot", "bht"), "khana": ("khaana",), "wapas": ("vapas", "waapis"),
    "kitna": ("kitnaa",), "kitne": ("kitny",), "aayega": ("ayega", "aega"), "gaya": ("gya",), "karo": ("kro",), "kya": ("kia", "ky"),
    "chahiye": ("chahie", "chaiye"), "paise": ("paisa", "pese"), "abhi": ("abi",), "aur": ("or",), "you": ("u",), "are": ("r",), "your": ("ur",),
    "please": ("plz", "pls"), "order": ("odr", "ordr"), "delivery": ("dilivery", "delivry"), "food": ("fud",), "because": ("cuz", "bcoz"),
}  # fmt: skip


def practice() -> list[tuple[str, str]]:
    rows = []
    for file in ("practice.txt", "practice-hindi.txt"):
        topic = None  # before the first topic the file explains itself
        for line in (HERE / file).read_text(encoding="utf-8").splitlines():
            if line.startswith("# "):
                topic = line[2:]
            elif line and topic:
                rows.append((simple(line), topic))
    seen = [set(simple(question).split()) for file in TESTS for question, _ in test_questions(file)]
    return [(q, t) for q, t in rows if all(len(set(q.split()) & s) / len(set(q.split()) | s) < 0.75 for s in seen)]


def as_people_type(question: str, luck: random.Random) -> str:
    if luck.random() < 0.25:
        question = f"{luck.choice(BEFORE)} {question}"
    if luck.random() < 0.2:
        question = f"{question} {luck.choice(AFTER)}"
    if luck.random() < 0.5:
        question = question.replace("'", "")
    question = " ".join(luck.choice(SPELLINGS[word]) if word in SPELLINGS and luck.random() < 0.25 else word for word in question.split())
    if luck.random() < 0.3 and len(question) > 6:
        i = luck.randrange(1, len(question) - 1)
        left_out, swapped = question[:i] + question[i + 1 :], question[:i] + question[i + 1] + question[i] + question[i + 2 :]
        question = luck.choice((left_out, swapped, question[: i + 1] + question[i:]))
    return simple(question)


class Model(torch.nn.Module):
    def __init__(self, topics: list[str]) -> None:
        super().__init__()
        self.topics, self.tokenizer = topics, AutoTokenizer.from_pretrained(OPEN_MODEL)
        self.body = AutoModel.from_pretrained(OPEN_MODEL, hidden_act="gelu_pytorch_tanh", add_pooling_layer=False)
        self.top = torch.nn.Linear(self.body.config.hidden_size, len(topics))

    def forward(self, questions: list[str]) -> torch.Tensor:
        words = self.tokenizer(questions, padding=True, truncation=True, max_length=LONGEST, return_tensors="pt")
        there = words["attention_mask"].unsqueeze(-1)
        mean = (self.body(**words).last_hidden_state * there).sum(1) / there.sum(1)
        return self.top(torch.nn.functional.dropout(mean, 0.1, self.training))

    def chances(self, questions: list[str]) -> np.ndarray:
        with torch.no_grad():
            return np.vstack([torch.softmax(self(questions[i : i + 64]), 1).numpy() for i in range(0, len(questions), 64)])


def train(rows: list[tuple[str, str]], topics: list[str]) -> Model:
    torch.manual_seed(1)
    luck, model = random.Random(1), Model(topics)
    answers = torch.tensor([topics.index(topic) for _, topic in rows])
    many = torch.bincount(answers, minlength=len(topics)).float()
    how_wrong = torch.nn.CrossEntropyLoss(weight=(many.mean() / many).sqrt(), label_smoothing=0.05)  # small topics count a bit more
    steps = ROUNDS * -(-len(rows) // AT_ONCE)
    learn = torch.optim.AdamW(
        [{"params": model.body.parameters(), "lr": 1e-4}, {"params": model.top.parameters(), "lr": 2e-3}], weight_decay=0.01
    )
    pace = torch.optim.lr_scheduler.LambdaLR(learn, lambda step: min((step + 1) / (0.1 * steps), (steps - step) / (0.9 * steps)))
    # Two trainings never end in quite the same place. The mean of the last rounds depends less on luck than the very last step.
    average = torch.optim.swa_utils.AveragedModel(model)
    model.train()
    for number in range(ROUNDS):
        order, total, start = list(range(len(rows))), 0.0, time.time()
        luck.shuffle(order)
        for i in range(0, len(order), AT_ONCE):
            now = order[i : i + AT_ONCE]
            wrong = how_wrong(model([as_people_type(rows[j][0], luck) for j in now]), answers[now])
            learn.zero_grad()
            wrong.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            learn.step()
            pace.step()
            if number >= ROUNDS - AVERAGED:
                average.update_parameters(model)
            total += wrong.item() * len(now)
        print(f"  round {number + 1} of {ROUNDS}: off by {total / len(rows):.2f}, {time.time() - start:.0f} s", flush=True)
    return average.module.eval()


class Letters:
    """The second reader. It learns from each question as it is written, and from two rough copies of it."""

    def __init__(self, rows: list[tuple[str, str]], topics: list[str]) -> None:
        luck = random.Random(3)
        rows = rows + [(as_people_type(question, luck), topic) for _ in range(2) for question, topic in rows]
        self.groups = TfidfVectorizer(analyzer=letter_groups, sublinear_tf=True, dtype=np.float32)
        table = self.groups.fit_transform([question for question, _ in rows])
        self.points = LogisticRegression(C=20, max_iter=4000, class_weight="balanced").fit(table, [topics.index(topic) for _, topic in rows])

    def chances(self, questions: list[str]) -> np.ndarray:
        return self.points.predict_proba(self.groups.transform(questions))


def write(model: Model, letters: Letters) -> None:
    """The numbers of the model under the names that reader.py uses, each table as whole numbers from -127 to 127 and a step for each row."""
    body, saved = {name: value.numpy() for name, value in model.body.state_dict().items()}, {}

    def table(name: str, values: np.ndarray) -> None:
        step = np.maximum(np.abs(values).max(1), 1e-9).astype(np.float32) / 127
        saved[name], saved[f"{name}.step"] = np.round(values / step[:, None]).astype(np.int8), step

    def layer(name: str, source: str) -> None:
        table(name, body[f"{source}.weight"])
        saved[f"{name}.plus"] = body[f"{source}.bias"]

    def even(name: str, source: str) -> None:
        saved[name], saved[f"{name}.plus"] = body[f"{source}.weight"], body[f"{source}.bias"]

    def allowed(piece: str) -> bool:  # what simple() leaves of a question can be made of these
        return piece in ("[CLS]", "[SEP]", "[UNK]", "'") or (letters := piece.removeprefix("##")).isascii() and letters.isalnum()

    vocabulary = sorted(model.tokenizer.get_vocab().items(), key=lambda entry: entry[1])
    kept = [(piece, number) for piece, number in vocabulary if allowed(piece)]
    saved["pieces"] = np.frombuffer("\n".join(piece for piece, _ in kept).encode(), np.uint8)
    saved["topics"] = np.frombuffer("\n".join(model.topics).encode(), np.uint8)
    table("words", body["embeddings.word_embeddings.weight"][[number for _, number in kept]])
    table("places", (body["embeddings.position_embeddings.weight"][:LONGEST] + body["embeddings.token_type_embeddings.weight"][0]))
    even("start", "embeddings.LayerNorm")
    for i in range(model.body.config.num_hidden_layers):
        source = f"encoder.layer.{i}"
        for name, part in {"asks": "attention.self.query", "has": "attention.self.key", "tells": "attention.self.value",
                           "gathered": "attention.output.dense", "wide": "intermediate.dense", "narrow": "output.dense"}.items():  # fmt: skip
            layer(f"{i}.{name}", f"{source}.{part}")
        even(f"{i}.first", f"{source}.attention.output.LayerNorm")
        even(f"{i}.second", f"{source}.output.LayerNorm")
    table("topic", model.top.weight.detach().numpy())
    saved["topic.plus"] = model.top.bias.detach().numpy()
    np.savez(FILE, **saved, **letters_as_saved(letters))


def letters_as_saved(letters: Letters) -> dict[str, np.ndarray]:
    return {
        "groups": np.frombuffer("\n".join(letters.groups.get_feature_names_out()).encode(), np.uint8),
        "rarity": letters.groups.idf_.astype(np.float32),
        "letters": letters.points.coef_.T.astype(np.float16),
        "letters.plus": letters.points.intercept_.astype(np.float32),
    }


def compare(model: Model, letters: Letters, questions: list[str]) -> None:
    """The server's own code with the rounded numbers, against the original."""
    ours, plain = Reader(), [simple(question) for question in questions]
    for question in questions:
        assert ours.ids(question) == [ours.pieces[p] for p in model.tokenizer.convert_ids_to_tokens(model.tokenizer(simple(question)).input_ids)]
    mine = np.vstack([ours.by_meaning(questions[i : i + 5]) for i in range(0, len(questions), 5)]), np.vstack([ours.by_letters(q) for q in questions])
    theirs = model.chances(plain), letters.chances(plain)
    for name, a, b in zip(("meaning", "letters"), mine, theirs, strict=True):
        same = (a.argmax(1) == b.argmax(1)).mean()
        print(f"by {name}, the server's code against the original: same topic for {same:.1%}, chances at most {np.abs(a - b).max():.3f} apart")
        assert same > 0.99
    # tests/test_reader.py asks the server's code the same again, on every machine
    some = [question for file in TESTS for question, _ in test_questions(file)]
    best = [[[model.topics[row.argmax()], round(float(row.max()), 3)] for row in rows[-len(some) :]] for rows in theirs]
    said = [[question, ours.ids(question), *both] for question, *both in zip(some, *best, strict=True)]
    (HERE / "original.json").write_text("[\n" + ",\n".join(json.dumps(row, ensure_ascii=False) for row in said) + "\n]\n", encoding="utf-8")


def main() -> None:
    rows = practice()
    topics = list(dict.fromkeys(topic for _, topic in rows))
    print(f"{len(rows)} practice questions, {len(topics)} topics")
    letters, model = Letters(rows, topics), train(rows, topics)
    write(model, letters)
    print(f"{FILE.name}: {FILE.stat().st_size / 1e6:.0f} MB")
    compare(model, letters, [question for question, _ in rows] + [question for file in TESTS for question, _ in test_questions(file)])


if __name__ == "__main__":
    main()
