"""Seeded random interleavings that must preserve the documented invariants.

The seed fixes every random choice the test makes. Concurrent claims still race
in the database, so the exact trajectory can differ between runs; the invariants
must hold under any interleaving. Leases last an hour, so a lease only expires
when the test expires it itself.
"""

import random
from concurrent.futures import ThreadPoolExecutor

import pytest

from inference import queue as q

KEYS = [f"k{i}" for i in range(8)]
TERMINAL = ("succeeded", "failed", "cancelled")


def check(db, seed, step, terminal, charges):
    where = f"seed={seed} step={step}"
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cap = db.execute("SELECT capacity FROM budget").fetchone()["capacity"]
        spent = db.execute(
            "SELECT COALESCE(sum(charged),0)::int AS n FROM attempts"
        ).fetchone()["n"]
        held = db.execute(
            """SELECT COALESCE(sum(a.reserved),0)::int AS n FROM jobs j
            JOIN attempts a ON a.job=j.id AND a.generation=j.generation
            WHERE j.state='running' AND a.finished IS NULL"""
        ).fetchone()["n"]
        unfinished = db.execute(
            "SELECT count(*) AS n FROM attempts WHERE finished IS NULL"
        ).fetchone()["n"]
        running = db.execute(
            "SELECT count(*) AS n FROM jobs WHERE state='running'"
        ).fetchone()["n"]
        jobs = {r["id"]: r for r in db.execute("SELECT * FROM jobs")}
        charged = {
            r["job"]: r["charged"]
            for r in db.execute(
                "SELECT job, charged FROM attempts WHERE charged IS NOT NULL AND outcome='succeeded'"
            )
        }
        bad = db.execute(
            """SELECT count(*) AS n FROM attempts a JOIN jobs j ON j.id=a.job
            WHERE a.reserved<>j.ceiling OR a.charged>a.reserved"""
        ).fetchone()["n"]
    assert bad == 0, f"{where} reservation or charge out of bounds"
    assert spent + held <= cap, where
    assert q.balance() == {"capacity": cap, "spent": spent, "held": held}, where
    assert unfinished == running, where  # held == holds of running jobs only
    for jid, state in terminal.items():
        assert jobs[jid]["state"] == state, f"{where} job={jid} left terminal state"
    for jid, row in jobs.items():
        if row["state"] in TERMINAL:
            terminal[jid] = row["state"]
    for jid, cost in charges.items():  # settled charges recorded by the test
        assert charged.get(jid) == cost, f"{where} job={jid} charge"


def finish_expected(db, ticket):
    row = db.execute(
        """SELECT state='running' AND generation=%s AND expires>clock_timestamp() AS ok
        FROM jobs WHERE id=%s""",
        (ticket["generation"], ticket["id"]),
    ).fetchone()
    return row["ok"]


def states(db):
    return {r["id"]: r["state"] for r in db.execute("SELECT id, state FROM jobs")}


def running_ids(db):
    return sorted(i for i, state in states(db).items() if state == "running")


def expire(db, job_id):
    db.execute("UPDATE jobs SET expires=clock_timestamp() WHERE id=%s", (job_id,))


def latest_ticket(tickets, job_id):
    mine = [t for t in tickets if t["id"] == job_id]
    return max(mine, key=lambda t: t["generation"]) if mine else None


@pytest.mark.parametrize("seed", [1, 7, 2026])
def test_random_interleavings_keep_invariants(database, seed):
    rng = random.Random(seed)
    ids = {}  # key -> (job id, request)
    tickets = []
    terminal = {}
    charges = {}
    late_rejected = 0
    # One connection for the test's own queries keeps connection churn low.
    db = q.connect()
    db.autocommit = True
    with db, ThreadPoolExecutor(3) as pool:
        for step in range(60):
            action = rng.choice(
                ["submit"] * 3
                + ["claim", "claim_many", "cancel"]
                + ["finish"] * 4
                + ["expire"] * 2
                + ["late"] * 2
                + ["advance"] * 4
            )
            msg = f"seed={seed} step={step} action={action}"
            if action == "submit":
                key = rng.choice(KEYS)
                req = ids.get(key, (None, None))[1] or {
                    "prompt": f"synthetic {rng.randrange(1000)}",
                    "ceiling": rng.randint(1, 4),
                    "max_attempts": rng.randint(2, 3),
                    "timeout_seconds": 3600,
                }
                jid = q.submit(key, **req)
                assert ids.setdefault(key, (jid, req))[0] == jid, msg
                assert q.submit(key, **req) == jid, msg
                with pytest.raises(ValueError):
                    q.submit(key, **{**req, "prompt": req["prompt"] + " changed"})
            elif action == "claim":
                if ticket := q.claim():
                    tickets.append(ticket)
            elif action == "claim_many":
                futures = [pool.submit(q.claim) for _ in range(3)]
                got = [t for t in (f.result() for f in futures) if t]
                tickets.extend(sorted(got, key=lambda t: t["id"]))
            elif action == "finish" and tickets:
                # Mostly target tickets of running jobs, current or stale.
                now = states(db)
                live = [t for t in tickets if now[t["id"]] == "running"]
                ticket = rng.choice(live if live and rng.random() < 0.8 else tickets)
                outcome = rng.choice(["succeeded", "transient", "timeout", "error"])
                cost = (
                    rng.randint(0, ticket["ceiling"])
                    if outcome == "succeeded"
                    else None
                )
                expected = finish_expected(db, ticket)
                result = "out" if outcome == "succeeded" else None
                assert q.finish(ticket, outcome, cost, result) == expected, msg
                if expected and outcome == "succeeded":
                    charges[ticket["id"]] = cost
            elif action == "cancel" and ids:
                q.cancel(rng.choice(list(ids.values()))[0])
            elif action == "expire":
                if running := running_ids(db):
                    expire(db, rng.choice(running))
            elif action == "late":
                # A completion after the lease expired must be rejected, and the
                # job stays running until a claim recovers it.
                if running := running_ids(db):
                    jid = rng.choice(running)
                    ticket = latest_ticket(tickets, jid)
                    if ticket:
                        expire(db, jid)
                        assert not q.finish(ticket, "succeeded", 0, "late"), msg
                        assert states(db)[jid] == "running", msg
                        late_rejected += 1
            elif action == "advance":
                # Reap expired leases, skip retry backoff, then claim again.
                for _ in range(2):
                    if ticket := q.claim():
                        tickets.append(ticket)
                    db.execute(
                        "UPDATE jobs SET available=clock_timestamp() WHERE state='queued'"
                    )
            check(db, seed, step, terminal, charges)
        # Every issued ticket is now either settled or stale: none may complete again.
        now = states(db)
        for ticket in tickets:
            if now[ticket["id"]] in TERMINAL:
                assert not q.finish(ticket, "succeeded", 0, "late"), f"seed={seed}"
        check(db, seed, "end", terminal, charges)
    assert late_rejected > 0, f"seed={seed}: no late completion was exercised"
