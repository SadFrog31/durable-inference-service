from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from inference import queue as q


def test_schema(database):
    q.init(10)
    with pytest.raises(ValueError):
        q.init(11)
    with pytest.raises(psycopg.errors.CheckViolation), q.connect() as db:
        db.execute("UPDATE budget SET capacity=-1")


def race(fn):
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(fn, range(8)))


def advance():
    with q.connect() as db:
        db.execute(
            "UPDATE jobs SET available=now(),expires=CASE WHEN state='running' THEN now() END"
        )


def test_idempotency(database):
    ids = race(lambda _: q.submit("one", "hello"))
    assert len(set(ids)) == 1
    with pytest.raises(ValueError):
        q.submit("one", "changed")
    assert sum(bool(t) for t in race(lambda _: q.claim())) == 1


def test_budget_race(database):
    for i in range(8):
        q.submit(str(i), "hi", ceiling=4)
    tickets = [t for t in race(lambda _: q.claim()) if t]
    assert len({t["id"] for t in tickets}) == 2
    assert q.balance() == {"capacity": 10, "spent": 0, "held": 8}
    with pytest.raises(psycopg.errors.CheckViolation):
        q.finish(tickets[0], "succeeded", 5, "bad")
    assert q.finish(tickets[0], "succeeded", 1, "ok")
    assert not q.finish(tickets[0], "succeeded", 1, "bad")
    assert q.claim()
    assert q.balance() == {"capacity": 10, "spent": 1, "held": 8}


def test_fencing(database):
    jid = q.submit("x", "hi", max_attempts=2)
    old = q.claim()
    advance()
    assert not q.finish(old, "succeeded", 0, "late")
    assert q.claim() is None
    advance()
    new = q.claim()
    assert not q.finish(old, "error")
    assert q.finish(new, "succeeded", 1, "done")
    assert q.inspect(jid)["result"] == "done"
    assert q.balance() == {"capacity": 10, "spent": 3, "held": 0}


@pytest.mark.parametrize("running", [True, False])
def test_cancel(database, running):
    jid = q.submit("x", "hi")
    if running:
        ticket = q.claim()
    assert q.cancel(jid)
    assert not q.cancel(jid)
    if running:
        assert not q.finish(ticket, "succeeded", 0, "late")
    assert not q.claim()
    assert q.balance() == {"capacity": 10, "spent": 2 if running else 0, "held": 0}


def test_budget_stops_retry(database):
    jid = q.submit("x", "hi", ceiling=6, max_attempts=3)
    q.finish(q.claim(), "timeout")
    advance()
    assert not q.claim()
    assert q.inspect(jid)["reason"] == "budget"
    assert q.balance()["spent"] == 6


def test_unaffordable_job_fails_at_first_claim_without_an_attempt(database):
    # Capacity is 10. A ceiling of 11 can never fit, even with every hold released.
    big = q.submit("big", "hi", ceiling=11)
    small = q.submit("small", "hi", ceiling=2)
    assert q.inspect(big)["state"] == "queued"  # submit() does not reject it up front
    ticket = q.claim()
    assert ticket["id"] == small  # the unaffordable job is failed in the same call
    job = q.inspect(big)
    assert (job["state"], job["reason"], job["generation"]) == ("failed", "budget", 0)
    assert job["attempts"] == []  # never claimed, so no attempt row
    assert q.balance() == {"capacity": 10, "spent": 0, "held": 2}
    # A terminal job cannot be cancelled or finished, with a stale or a made-up ticket.
    assert not q.cancel(big)
    for generation in (0, 1):
        assert not q.finish({"id": big, "generation": generation}, "succeeded", 0, "x")
    # The key still identifies the failed job, and more budget does not revive it.
    assert q.submit("big", "hi", ceiling=11) == big
    with q.connect() as db:
        db.execute("UPDATE budget SET capacity = 100")
    retry = q.submit("big-again", "hi", ceiling=11)
    assert q.finish(ticket, "succeeded", 2, "r")
    assert q.claim()["id"] == retry
    assert q.inspect(big)["state"] == "failed"
    assert q.inspect(big)["attempts"] == []


def test_temporarily_unaffordable_job_waits_but_a_hopeless_one_fails(database):
    hold = q.submit("hold", "hi", ceiling=6)
    held = q.claim()
    assert held["id"] == hold
    wait = q.submit("wait", "hi", ceiling=5)  # fits the capacity, not the free budget
    assert not q.claim()
    waiting = q.inspect(wait)
    assert (waiting["state"], waiting["reason"], waiting["attempts"]) == (
        "queued",
        None,
        [],
    )
    assert q.finish(held, "succeeded", 1, "r")  # spent 1, so 9 remain
    assert q.claim()["id"] == wait
    # 10 exceeds what is left (9) whatever is held, so it fails while another job runs.
    huge = q.submit("huge", "hi", ceiling=10)
    assert not q.claim()
    failed = q.inspect(huge)
    assert (failed["state"], failed["reason"], failed["attempts"]) == (
        "failed",
        "budget",
        [],
    )
    assert q.balance() == {"capacity": 10, "spent": 1, "held": 5}
