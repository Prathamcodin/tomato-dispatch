"""The load simulator's own verdict: a run that proves nothing must not pass."""

import pytest

from scripts.simulate import Outcome, problems


def good_run(**changes: object) -> Outcome:
    base = dict(expected=300, created=300, paid=300, ready=300, checked=300, assigned=300, placing_seconds=121.0, duration=120.0)
    return Outcome(**{**base, **changes})


def test_a_clean_run_passes():
    assert problems(good_run()) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"created": 0, "paid": 0, "ready": 0, "checked": 0, "assigned": 0, "errors": {"create:500": 300}},
        {"created": 299},
        {"paid": 299},
        {"ready": 299},
        {"errors": {"network:ReadTimeout": 1}},
        {"checked": 299},
        {"assigned": 200},
        {"crashed": ["rider: KeyError('x')"]},
        {"placing_seconds": 200.0},
        {"double": 1},
        {"mismatched": 1},
        {"over_capacity": 1},
        {"server_invariants": None},
        {"server_invariants": {"riders_over_capacity": 1, "orders_with_two_accepted_offers": 0}},
        {"needless_waits": 1},
        {"waiting_checks": 0},
    ],
    ids=str,
)
def test_anything_missing_broken_or_unverified_fails(changes):
    assert problems(good_run(**changes))


def test_without_an_admin_login_the_run_only_passes_when_that_was_asked_for():
    unseen = {"server_invariants": None, "waiting_checks": 0}
    assert problems(good_run(**unseen))
    assert problems(good_run(**unseen, client_only=True)) == []
