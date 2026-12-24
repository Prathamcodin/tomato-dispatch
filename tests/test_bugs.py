"""The tool that puts bugs into the code on purpose (scripts/bugs.py) has to make the bugs it promises, and nothing else."""

import ast

from scripts.bugs import bugs_in

SOURCE = '''
LIMIT: int = 5
log = get("x")


def pay(order, amount: float = 0.5) -> bool | None:
    """At least 3 words."""
    if order.open and amount >= order.total:
        log.info("paid %s", 1 + 1)
        order.save(retry=True)
        return order.total - amount
    return None if not order.known else f"{amount:.2f}"
'''


def test_every_kind_of_bug_once_and_only_where_somebody_could_notice():
    found = [(bug.was.strip(), bug.now.strip()) for bug in bugs_in(SOURCE)]
    assert sorted(found) == sorted([
        ("and", "or"), (">=", ">"), ("-", "+"), ("0.5", "1.5"), ("True", "False"), ("not order.known", "(order.known)"),
        ("order.open and amount >= order.total", "True"), ("order.open and amount >= order.total", "False"),
        ("not order.known", "True"), ("not order.known", "False"), ("order.save(retry=True)", "pass"),
        ("order.total - amount", "None"), ('None if not order.known else f"{amount:.2f}"', "None"),
    ])  # fmt: skip


def test_every_bug_is_still_python():
    raw = SOURCE.encode()
    for bug in bugs_in(SOURCE):
        assert raw[bug.start : bug.end].decode() == bug.was
        ast.parse((raw[: bug.start] + bug.now.encode() + raw[bug.end :]).decode())
