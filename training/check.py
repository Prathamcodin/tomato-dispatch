"""How well do the word rules and our own model understand questions that neither was made for? Writes reports/reader.json.

    python training/check.py            the 50 questions of test.txt, and 60 casual ones each in English and in Hindi
    python training/check.py --public   and some thousand from a public dataset, read from huggingface.co (takes a few minutes)

The public questions (Bitext customer support, license CDLA-Sharing-1.0) were written by other people, for shops in general and with
many typing mistakes. They are used here and nowhere else: nothing is trained with them, and they are not part of this repository.
"""

import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))
from app.support import reader  # noqa: E402
from app.support.understand import SURE_ENOUGH, by_rules, understand  # noqa: E402

TESTS = ("test.txt", "casual.txt", "hindi.txt")
DATASET, KEPT = "bitext/Bitext-customer-support-llm-chatbot-training-dataset", HERE / "public.json"
OUR_WORDS = {
    "track_order": "where", "delivery_period": "when", "cancel_order": "cancel", "check_cancellation_fee": "cancel, payment",
    "get_refund": "refund", "track_refund": "refund", "check_refund_policy": "refund", "payment_issue": "payment",
    "check_payment_methods": "payment", "check_invoice": "payment", "get_invoice": "payment", "complaint": "complaint",
    "change_order": "change", "change_shipping_address": "change", "contact_customer_service": "human", "contact_human_agent": "human",
    "place_order": "other", "delivery_options": "other", "create_account": "other", "delete_account": "other", "edit_account": "other",
    "switch_account": "other", "recover_password": "other", "registration_problems": "other", "newsletter_subscription": "other", "review": "other",
}  # fmt: skip


def test_questions(file: str = "test.txt") -> list[tuple[str, set[str]]]:
    lines = (HERE / file).read_text(encoding="utf-8").splitlines()
    return [(line.split(" | ")[1], set(line.split(" | ")[0].split(", "))) for line in lines if " | " in line]


def public_questions() -> list[tuple[str, set[str]]]:
    if not KEPT.exists():
        rows = []
        for offset in range(0, 26_800, 420):
            asked = urllib.parse.urlencode({"dataset": DATASET, "config": "default", "split": "train", "offset": offset, "length": 60})
            for _ in range(8):
                try:
                    with urllib.request.urlopen(f"https://datasets-server.huggingface.co/rows?{asked}", timeout=20) as page:
                        rows += [(row["row"]["intent"], row["row"]["instruction"]) for row in json.load(page)["rows"]]
                    break
                except urllib.error.HTTPError as error:
                    if error.code != 429:
                        raise
                    time.sleep(20)  # too many questions in a short time, says the site: so we wait
            time.sleep(1)
        KEPT.write_text(json.dumps(rows), encoding="utf-8")
    rows = {(re.sub(r"\{\{.*?\}\}", "4512", question), intent) for intent, question in json.loads(KEPT.read_text(encoding="utf-8"))}
    return [(question, set(OUR_WORDS[intent].split(", "))) for question, intent in sorted(rows) if intent in OUR_WORDS]


def share(right: Iterable[bool]) -> float:
    right = list(right)
    return round(sum(right) / len(right), 3)


def measure(name: str, questions: list[tuple[str, set[str]]], report: dict) -> None:
    rules = [set(by_rules(question).topics) for question, _ in questions]
    model = [reader.read([question])[0] for question, _ in questions]
    both = [set(understand(question).topics) for question, _ in questions]
    fair = [topics for _, topics in questions]
    report[name] = {
        "questions": len(questions),
        "word_rules": share(bool(got & want) for got, want in zip(rules, fair, strict=True)),
        "our_model": share(topic in want for (topic, _), want in zip(model, fair, strict=True)),
        "together": share(bool(got & want) for got, want in zip(both, fair, strict=True)),
    }
    print(f"{name}: {report[name]}")
    sure = [
        f"{limit:.0%}: {share(topic in want if chance >= limit else bool(got & want) for (topic, chance), got, want in zip(model, rules, fair, strict=True)):.1%}"
        for limit in (0.4, 0.5, 0.6, 0.7, 0.8)
    ]
    print("   if the model decides from this certainty on:", ", ".join(sure))
    if name.endswith(".txt"):
        for (question, want), got in zip(questions, both, strict=True):
            if not got & want:
                print(f"   not understood: {question}  (wanted {', '.join(sorted(want))}, got {', '.join(sorted(got))})")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    report: dict = {"sure_enough": SURE_ENOUGH}
    for file in TESTS:
        measure(file, test_questions(file), report)
    if "--public" in sys.argv:
        measure("public dataset", public_questions(), report)
    start = time.perf_counter()
    for question, _ in test_questions():
        reader.read([question])
    report["milliseconds_a_question"] = round((time.perf_counter() - start) / len(test_questions()) * 1000, 1)
    print(f"{report['milliseconds_a_question']} ms a question")
    if "--public" in sys.argv:
        (HERE.parent / "reports" / "reader.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
