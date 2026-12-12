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
