"""Force transactions to overlap at specific PostgreSQL locks."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from inference import queue as q


def wait_for_waiters(db, count):
    # Include sessions queued behind other waiters on the same row.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        waiting = db.execute("""SELECT count(DISTINCT pid) AS n FROM pg_locks
             WHERE relation IN ('budget'::regclass,'jobs'::regclass,'attempts'::regclass)
             AND cardinality(pg_blocking_pids(pid))>0""").fetchone()["n"]
        if waiting >= count:
            return
        time.sleep(0.01)
    pytest.fail("transactions did not overlap")


@pytest.fixture
def repeatable(database, monkeypatch):
    cfg = conninfo_to_dict(os.environ["DATABASE_URL"])
    cfg["options"] += r" -c default_transaction_isolation=repeatable\ read"
    monkeypatch.setenv("DATABASE_URL", make_conninfo(**cfg))


def test_waiting_claims_see_committed_holds(repeatable):
    for i in range(4):
        q.submit(str(i), "hi", ceiling=6)
    with ThreadPoolExecutor(4) as pool:
        with q.connect() as db:
            db.execute("SELECT * FROM budget FOR UPDATE")
            futures = [pool.submit(q.claim) for _ in range(4)]
            wait_for_waiters(db, 4)
        tickets = [f.result() for f in futures]
    assert q.balance() == {"capacity": 10, "spent": 0, "held": 6}
    assert sum(map(bool, tickets)) == 1


def test_duplicate_waits_for_uncommitted_insert(repeatable):
    with ThreadPoolExecutor(2) as pool:
        with q.connect() as db:
            jid = db.execute("""INSERT INTO jobs(key,prompt,provider,model,ceiling,max_attempts,timeout_seconds)
                VALUES ('x','same','fake','local',2,1,30) RETURNING id""").fetchone()[
                "id"
            ]
            same = pool.submit(q.submit, "x", "same")
            changed = pool.submit(q.submit, "x", "changed")
            wait_for_waiters(db, 2)
        assert same.result() == jid
        with pytest.raises(ValueError, match="different request"):
            changed.result()
    assert q.claim()["id"] == jid
    assert q.claim() is None


def test_lease_expires_while_settlement_blocked(database):
    jid = q.submit("x", "hi", max_attempts=2)
    ticket = q.claim()
    with q.connect() as db:
        db.execute("UPDATE jobs SET expires=clock_timestamp()+interval '1 second'")
    with ThreadPoolExecutor(1) as pool:
        with q.connect() as db:
            db.execute("SELECT * FROM attempts FOR UPDATE")
            future = pool.submit(
                q.finish, ticket, "succeeded", 0, "late", {"eval_count": 1}
            )
            wait_for_waiters(db, 1)
            db.execute(
                "SELECT pg_sleep(greatest(0,extract(epoch FROM expires-clock_timestamp()))) FROM jobs"
            )
        assert future.result() is False
    assert q.balance() == {"capacity": 10, "spent": 0, "held": 2}
    assert q.inspect(jid)["attempts"][0]["outcome"] is None
    assert q.inspect(jid)["attempts"][0]["metadata"] is None
    assert q.claim() is None
    assert q.inspect(jid)["state"] == "queued"
    assert q.balance() == {"capacity": 10, "spent": 2, "held": 0}


def test_cancel_and_finish_compete_for_one_settlement(database):
    jid = q.submit("x", "hi", max_attempts=3)
    ticket = q.claim()
    with ThreadPoolExecutor(2) as pool:
        with q.connect() as db:
            db.execute("SELECT * FROM jobs FOR UPDATE")
            finish = pool.submit(q.finish, ticket, "succeeded", 1, "ok")
            cancel = pool.submit(q.cancel, jid)
            wait_for_waiters(db, 2)
        assert finish.result() != cancel.result()
    job = q.inspect(jid)
    state, cost = ("succeeded", 1) if finish.result() else ("cancelled", 2)
    assert job["state"] == state
    assert [a["outcome"] for a in job["attempts"]] == [state]
    assert q.balance() == {"capacity": 10, "spent": cost, "held": 0}
    assert not q.finish(ticket, "timeout")
    assert not q.claim()


def test_waiter_picking_different_job_cannot_overbook(repeatable, monkeypatch):

    first = q.submit("first", "hi", ceiling=6)
    second = q.submit("second", "hi", ceiling=6)
    with ThreadPoolExecutor(1) as pool:
        with q.connect() as claimant, q.connect() as blocker:
            blocker.execute("SELECT id FROM jobs WHERE id=%s FOR UPDATE", (first,))
            # Keep the second job's reservation uncommitted as the waiter starts.
            with monkeypatch.context() as patch:
                patch.setattr(q, "connect", lambda: nullcontext(claimant))
                assert q.claim()["id"] == second
            waiter = pool.submit(q.claim)
            wait_for_waiters(blocker, 1)
            # Context exit unlocks the first job before releasing the budget lock.
        ticket = waiter.result()
    assert q.balance()["held"] == 6
    assert ticket is None


def test_uncommitted_refund_is_unavailable_to_claimants(database, monkeypatch):
    q.submit("first", "hi", ceiling=8)
    ticket = q.claim()
    next_id = q.submit("next", "hi", ceiling=9)
    with ThreadPoolExecutor(2) as pool:
        with q.connect() as settlement:
            with monkeypatch.context() as patch:
                patch.setattr(q, "connect", lambda: nullcontext(settlement))
                assert q.finish(ticket, "succeeded", 1, "ok")
            assert pool.submit(q.claim).result() is None
            assert q.balance() == {"capacity": 10, "spent": 0, "held": 8}
        futures = [pool.submit(q.claim) for _ in range(2)]
        tickets = [f.result() for f in futures]
    assert [t["id"] for t in tickets if t] == [next_id]
    assert q.balance() == {"capacity": 10, "spent": 1, "held": 9}


def test_concurrent_reapers_and_stale_failures(database):
    jid = q.submit("retry", "hi", max_attempts=2, ceiling=4)
    old = q.claim()
    with q.connect() as db:
        db.execute("UPDATE jobs SET expires=clock_timestamp()")
    with ThreadPoolExecutor(4) as pool:
        with q.connect() as db:
            db.execute("SELECT * FROM budget FOR UPDATE")
            polls = [pool.submit(q.claim) for _ in range(4)]
            wait_for_waiters(db, 4)
        for poll in polls:
            poll.result()
        with q.connect() as db:
            db.execute("UPDATE jobs SET available=clock_timestamp()")
        if q.inspect(jid)["state"] == "queued":
            assert q.claim()
        current = q.inspect(jid)
        assert current["generation"] == 2
        assert q.balance() == {"capacity": 10, "spent": 4, "held": 4}
        with q.connect() as db:
            db.execute("SELECT * FROM jobs FOR UPDATE")
            stale = pool.submit(q.finish, old, "transient", 0)
            last = pool.submit(q.finish, current, "timeout")
            wait_for_waiters(db, 2)
        assert not stale.result()
        assert last.result()
    job = q.inspect(jid)
    assert job["state"] == "failed"
    assert [a["outcome"] for a in job["attempts"]] == ["expired", "timeout"]
    assert q.balance() == {"capacity": 10, "spent": 8, "held": 0}
    assert q.claim() is None
