"""Run installed CLI in an isolated temporary schema."""

import argparse
import json
import os
import subprocess
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo


def live_demo(run):
    def submit():
        return run(
            "submit",
            "live",
            "--provider",
            "ollama",
            "--model",
            "qwen3.5:9b",
            "--timeout-seconds",
            "180",
            prompt="Reply with just the number 42.",
        )

    job = submit()
    jid = str(job["id"])
    queued = run("show", jid)
    assert queued["state"] == "queued" and not queued["attempts"]
    assert submit() == job
    assert run("worker", "--once")["claimed"]
    done = run("show", jid)
    assert done["state"] == "succeeded" and done["result"].strip() == "42"
    (attempt,) = done["attempts"]
    assert attempt["outcome"] == "succeeded" and attempt["charged"] == 1
    metrics = attempt["metadata"]
    assert metrics["eval_count"] > 0 and metrics["total_duration"] > 0
    assert submit() == job
    assert not run("worker", "--once")["claimed"]
    assert run("show", jid) == done
    balance = run("balance")
    assert balance == {"capacity": 2, "spent": 1, "held": 0}
    print(
        json.dumps(
            {
                **job,
                "model": done["model"],
                "output_chars": len(done["result"]),
                "metadata": metrics,
                **balance,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if args.live and os.getenv("INFER_LOCAL_OLLAMA") != "1":
        parser.error("live validation requires INFER_LOCAL_OLLAMA=1")
    name = "demo_" + uuid.uuid4().hex
    url = os.environ["DATABASE_URL"]
    isolated = make_conninfo(url, options=f"-c search_path={name}")

    def run(*args, prompt=""):
        return json.loads(
            subprocess.check_output(
                ["infer", *args],
                env={**os.environ, "DATABASE_URL": isolated},
                input=prompt,
                text=True,
            )
        )

    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            run("init", "--budget", "2")
            if args.live:
                return live_demo(run)
            job = run("submit", "demo", prompt="hello")
            assert run("submit", "demo", prompt="hello") == job
            assert run("worker", "--once")["claimed"]
            done = run("show", str(job["id"]))
            assert done["result"] == "fake: hello"
            second = run("submit", "over", prompt="hello")
            assert not run("worker", "--once")["claimed"]
            assert run("show", str(second["id"]))["reason"] == "budget"
            balance = run("balance")
            assert balance == {"capacity": 2, "spent": 1, "held": 0}
            print(json.dumps({"result": done["result"], "second": "budget", **balance}))
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


if __name__ == "__main__":
    main()
