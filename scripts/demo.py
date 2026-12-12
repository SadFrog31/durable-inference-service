"""Run installed CLI in an isolated temporary schema."""

import json
import os
import subprocess
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo


def main():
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
