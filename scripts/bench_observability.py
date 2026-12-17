"""Per-job worker overhead of the optional metrics and tracing.

Real PostgreSQL with the fake provider, in a temporary schema. Each round runs
the three configurations in turn on fresh jobs and times `worker.once()` (claim,
generate, settle). Spans go to an in-memory exporter unless
OTEL_EXPORTER_OTLP_ENDPOINT is set, in which case the batch OTLP exporter is used.
"""

import argparse
import json
import os
import statistics
import time
import uuid
from contextlib import redirect_stderr

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from inference import metrics, queue, tracing, worker


def configure(name):
    metrics.stop_worker()
    tracing.shutdown()
    if name in ("metrics", "metrics+tracing"):
        from prometheus_client import CollectorRegistry

        metrics.start_worker(registry=CollectorRegistry())
    if name == "metrics+tracing":
        if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            tracing.start()
        else:
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
                InMemorySpanExporter,
            )

            tracing.start(InMemorySpanExporter())


def run_rounds(args, configs, samples):
    n = 0
    for _ in range(args.rounds):
        for name in configs:
            configure(name)
            for _ in range(args.jobs):
                queue.submit(f"b{n}", "synthetic")
                n += 1
                started = time.perf_counter()
                assert worker.once()
                samples[name].append((time.perf_counter() - started) * 1000)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=200, help="per config per round")
    parser.add_argument("--rounds", type=int, default=5)
    args = parser.parse_args()
    configs = ("off", "metrics", "metrics+tracing")
    samples = {name: [] for name in configs}
    url = os.environ["DATABASE_URL"]
    schema = "bench_" + uuid.uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        os.environ["DATABASE_URL"] = make_conninfo(
            url, options=f"-c search_path={schema}"
        )
        try:
            queue.init(10**9)
            # Silence worker events; the timing still includes writing them.
            with open(os.devnull, "w") as sink, redirect_stderr(sink):
                run_rounds(args, configs, samples)
            configure("off")
        finally:
            os.environ["DATABASE_URL"] = url
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

    def summary(values):
        values = sorted(values)
        return {
            "n": len(values),
            "median_ms": round(statistics.median(values), 2),
            "p95_ms": round(values[int(0.95 * (len(values) - 1))], 2),
        }

    results = {name: summary(values) for name, values in samples.items()}
    base = results["off"]["median_ms"]
    for name in configs[1:]:
        results[name]["median_overhead_ms"] = round(
            results[name]["median_ms"] - base, 2
        )
    report = {
        "setup": "real PostgreSQL 17.9 (local Docker), fake provider, one worker",
        "exporter": (
            "otlp-batch"
            if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            else "in-memory"
        ),
        "results": results,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
