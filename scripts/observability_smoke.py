"""End-to-end check of the optional observability profile with the fake provider.

Requires `uv sync --extra observability`, DATABASE_URL and
`docker compose --profile observability up -d --wait`. Runs in a temporary
schema, feeds synthetic jobs to one worker, and asserts that Prometheus scraped
the worker and queue series and that Jaeger received job traces. Use --hold to
keep feeding the dashboard (e.g. to take a screenshot).
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

PROMETHEUS = "http://127.0.0.1:9090"
JAEGER = "http://127.0.0.1:16686"


def get(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def prom(expr):
    query = urllib.parse.urlencode({"query": expr})
    result = get(f"{PROMETHEUS}/api/v1/query?{query}")["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def wait_for(check, what, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = check()
        except OSError:
            value = None
        if value:
            return value
        time.sleep(1)
    sys.exit(f"timed out waiting for {what}")


def job_traces(since):
    """Distinct trace IDs with a `job` root span, via Jaeger's v3 query API."""
    query = urllib.parse.urlencode(
        {
            "query.service_name": "durable-inference-worker",
            "query.start_time_min": since,
            "query.start_time_max": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60)
            ),
            "query.num_traces": 1000,
        }
    )
    data = get(f"{JAEGER}/api/v3/traces?{query}")["result"]["resourceSpans"]
    return {
        span["traceId"]
        for resource in data
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
        if span["name"] == "job"
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=30)
    parser.add_argument("--budget", type=int, default=25)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--hold", type=float, default=0, help="seconds to keep feeding")
    args = parser.parse_args()
    for url in (f"{PROMETHEUS}/-/ready", f"{JAEGER}/"):
        try:
            urllib.request.urlopen(url, timeout=5).close()
        except OSError:
            sys.exit(
                "start the profile: docker compose --profile observability up -d --wait"
            )

    name = "smoke_" + uuid.uuid4().hex
    url = os.environ["DATABASE_URL"]
    env = {
        **os.environ,
        "DATABASE_URL": make_conninfo(url, options=f"-c search_path={name}"),
        "INFER_METRICS_PORT": "9102",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
        "OTEL_SERVICE_NAME": "durable-inference-worker",
    }

    def infer(*argv, prompt=""):
        out = subprocess.check_output(
            ["infer", *argv], env=env, input=prompt, text=True
        )
        return json.loads(out)

    procs = []
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            infer("init", "--budget", str(args.budget))
            procs.append(
                subprocess.Popen(["infer", "exporter", "--port", "9101"], env=env)
            )
            procs.append(
                subprocess.Popen(
                    ["infer", "worker"], env=env, stderr=subprocess.DEVNULL
                )
            )
            started = time.monotonic()
            started_at = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5)
            )
            submitted = 0
            while submitted < args.jobs or time.monotonic() - started < args.hold:
                infer("submit", f"smoke-{submitted}", prompt=f"synthetic {submitted}")
                submitted += 1
                time.sleep(args.interval)
            wait_for(lambda: infer("stats")["jobs"]["queued"] == 0, "an empty queue")
            stats = infer("stats")
            spent = stats["spent"]
            wait_for(lambda: prom("infer_budget_spent_units") == spent, "queue gauges")
            wait_for(
                lambda: prom('infer_settled_total{outcome="succeeded"}') == spent,
                "worker counters",
            )
            succeeded = stats["jobs"]["succeeded"]
            traces = wait_for(
                lambda: (
                    len(job_traces(started_at)) >= succeeded and job_traces(started_at)
                ),
                "one Jaeger trace per settled job",
            )
            print(
                json.dumps(
                    {
                        "submitted": submitted,
                        "jobs": stats["jobs"],
                        "spent": spent,
                        "capacity": stats["capacity"],
                        "prometheus_settled": prom("sum(infer_settled_total)"),
                        "jaeger_traces_seen": len(traces),
                    }
                )
            )
        finally:
            for proc in procs:
                proc.send_signal(signal.SIGTERM)
            for proc in procs:
                proc.wait(10)
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


if __name__ == "__main__":
    main()
