import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from inference import openai_compat

# Prompts are stored in plaintext. Match the 1 MiB provider response cap.
MAX_PROMPT_BYTES = 1048576
STATES = ("queued", "running", "succeeded", "failed", "cancelled")


def connect():
    db = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
    # A statement after a uniqueness or budget lock wait needs a fresh snapshot.
    db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    return db


def init(capacity):
    with connect() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())
        db.execute(
            "INSERT INTO budget(capacity) VALUES (%s) ON CONFLICT DO NOTHING",
            (capacity,),
        )
        if db.execute("SELECT capacity FROM budget").fetchone()["capacity"] != capacity:
            raise ValueError("budget already initialized with another capacity")


def submit(
    key,
    prompt,
    provider="fake",
    model="local",
    ceiling=2,
    max_attempts=1,
    timeout_seconds=30,
):
    if provider == "ollama" and ceiling < 1:
        raise ValueError("Ollama requires at least one unit")
    if provider == "openai" and ceiling < 1:
        # The ceiling is the job's token limit (prompt plus completion).
        raise ValueError("openai requires a ceiling of at least one token")
    if provider == "openai" and openai_compat.completion_limit(prompt, ceiling) < 1:
        raise ValueError("ceiling must exceed the prompt's token bound")
    if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise ValueError("prompt exceeds 1 MiB")
    request = {
        "key": key,
        "prompt": prompt,
        "provider": provider,
        "model": model,
        "ceiling": ceiling,
        "max_attempts": max_attempts,
        "timeout_seconds": timeout_seconds,
    }
    with connect() as db:
        db.execute(
            """INSERT INTO jobs(key,prompt,provider,model,ceiling,max_attempts,timeout_seconds)
                   VALUES (%(key)s,%(prompt)s,%(provider)s,%(model)s,%(ceiling)s,%(max_attempts)s,%(timeout_seconds)s)
                   ON CONFLICT (key) DO NOTHING""",
            request,
        )
        job = db.execute("SELECT * FROM jobs WHERE key=%s", (key,)).fetchone()
        if any(job[k] != v for k, v in request.items()):
            raise ValueError("key reused with different request")
        return job["id"]


def inspect(job_id):
    with connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        job = db.execute("SELECT * FROM jobs WHERE id=%s", (job_id,)).fetchone()
        if not job:
            raise ValueError("unknown job")
        del job["prompt"]
        job["attempts"] = db.execute(
            "SELECT * FROM attempts WHERE job=%s ORDER BY generation", (job_id,)
        ).fetchall()
        return job


def _balance(db):
    return db.execute("""SELECT capacity,
        COALESCE(sum(charged),0)::bigint AS spent,
        COALESCE(sum(reserved) FILTER (WHERE charged IS NULL),0)::bigint AS held
        FROM budget LEFT JOIN attempts ON true GROUP BY capacity""").fetchone()


def balance():
    with connect() as db:
        return _balance(db)


def stats():
    """Queue depth and lease health from one snapshot. Contains no prompts."""
    with connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        counts = {
            row["state"]: row["jobs"]
            for row in db.execute(
                "SELECT state, count(*) AS jobs FROM jobs GROUP BY state"
            )
        }
        lag = db.execute("""SELECT
            extract(epoch FROM clock_timestamp() - min(available))::float AS oldest,
            count(*) AS ready
            FROM jobs WHERE state='queued' AND available<=clock_timestamp()""").fetchone()
        expired = db.execute(
            "SELECT count(*) AS n FROM jobs WHERE state='running' AND expires<=clock_timestamp()"
        ).fetchone()["n"]
        return {
            "jobs": {state: counts.get(state, 0) for state in STATES},
            "ready": lag["ready"],
            "oldest_ready_seconds": lag["oldest"],
            "expired_leases": expired,
            **_balance(db),
        }


def _settle(db, job, outcome, cost=None, result=None, metadata=None, retry=False):
    # Caller holds the job lock. Unknown usage consumes the entire reservation.
    if cost is None:
        cost = job["ceiling"]
    if outcome in ("succeeded", "cancelled"):
        state = outcome
    elif retry and job["generation"] < job["max_attempts"]:
        state = "queued"
    else:
        state = "failed"
    db.execute(
        """UPDATE attempts SET finished=clock_timestamp(),outcome=%s,charged=%s,metadata=%s
               WHERE job=%s AND generation=%s""",
        (
            outcome,
            cost,
            Jsonb(metadata) if metadata else None,
            job["id"],
            job["generation"],
        ),
    )
    # The attempt update can block past expiry. Fence the final job write
    # and roll back the tentative charge if the worker has lost its lease.
    changed = db.execute(
        """UPDATE jobs SET state=%s, expires=NULL, reason=%s, result=%s,
               available=clock_timestamp()+make_interval(secs=>least(60,1 << (generation-1)))
               WHERE id=%s AND (%s OR expires > clock_timestamp())""",
        (
            state,
            None if result is not None else outcome,
            result,
            job["id"],
            outcome in ("expired", "cancelled"),
        ),
    )
    if not changed.rowcount:
        db.rollback()
        return False
    return True


def claim():
    with connect() as db:
        # Serialize new holds. Settlements only decrease total commitments.
        db.execute("SELECT singleton FROM budget FOR UPDATE")
        for job in db.execute("""SELECT * FROM jobs WHERE state='running' AND expires<=clock_timestamp()
                              ORDER BY expires LIMIT 100 FOR UPDATE SKIP LOCKED""").fetchall():
            _settle(db, job, "expired", retry=True)
        b = _balance(db)
        remaining = b["capacity"] - b["spent"]
        free = remaining - b["held"]
        # Skip temporarily unaffordable jobs, fail permanently unaffordable ones.
        while True:
            job = db.execute(
                """SELECT * FROM jobs WHERE state='queued' AND available<=clock_timestamp()
                            AND (ceiling<=%s OR ceiling>%s)
                            ORDER BY available,id LIMIT 1 FOR UPDATE SKIP LOCKED""",
                (free, remaining),
            ).fetchone()
            if job is None:
                return None
            if job["ceiling"] <= free:
                break
            db.execute(
                "UPDATE jobs SET state='failed', reason='budget' WHERE id=%s",
                (job["id"],),
            )
        job = db.execute(
            """UPDATE jobs SET state='running', generation=generation+1,reason=NULL,
                        expires=clock_timestamp()+make_interval(secs=>timeout_seconds+5)
                        WHERE id=%s RETURNING *""",
            (job["id"],),
        ).fetchone()
        db.execute(
            "INSERT INTO attempts(job,generation,reserved) VALUES (%s,%s,%s)",
            (job["id"], job["generation"], job["ceiling"]),
        )
        return job


def finish(ticket, outcome, cost=None, result=None, metadata=None):
    if outcome not in ("succeeded", "transient", "timeout", "error"):
        raise ValueError("invalid outcome")
    with connect() as db:
        job = db.execute(
            "SELECT * FROM jobs WHERE id=%s FOR UPDATE", (ticket["id"],)
        ).fetchone()
        if job["state"] != "running" or job["generation"] != ticket["generation"]:
            return False
        if not db.execute(
            "SELECT clock_timestamp() < %s AS valid", (job["expires"],)
        ).fetchone()["valid"]:
            return False
        return _settle(
            db,
            job,
            outcome,
            cost,
            result,
            metadata,
            retry=outcome in ("transient", "timeout"),
        )


def cancel(job_id):
    with connect() as db:
        job = db.execute(
            "SELECT * FROM jobs WHERE id=%s FOR UPDATE", (job_id,)
        ).fetchone()
        if not job:
            raise ValueError("unknown job")
        if job["state"] == "running":
            _settle(db, job, "cancelled")
        elif job["state"] == "queued":
            db.execute(
                "UPDATE jobs SET state='cancelled',reason='cancelled' WHERE id=%s",
                (job_id,),
            )
        else:
            return False
        return True
