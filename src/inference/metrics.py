"""Optional Prometheus metrics. Inert unless INFER_METRICS_PORT is set.

Worker metrics are derived from the same events the worker writes to stderr,
so logs and metrics cannot disagree. prometheus_client is imported lazily and
is only needed with the `observability` extra.
"""

import os

_worker = None


class _WorkerMetrics:
    def __init__(self, registry):
        from prometheus_client import Counter, Histogram

        self.claims = Counter(
            "infer_claims", "Jobs claimed by this worker", registry=registry
        )
        self.settled = Counter(
            "infer_settled",
            "Attempts settled by this worker",
            ["outcome"],
            registry=registry,
        )
        self.stale = Counter(
            "infer_stale_completions",
            "Completions rejected after lease expiry or a newer generation",
            ["outcome"],
            registry=registry,
        )
        self.duration = Histogram(
            "infer_attempt_duration_seconds",
            "Wall time from claim to settlement",
            ["outcome"],
            buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120),
            registry=registry,
        )
        self.charged = Counter(
            "infer_charged_units",
            "Synthetic budget units charged on accepted settlements",
            registry=registry,
        )
        self.estimated_usd = Counter(
            "infer_estimated_cost_usd",
            "Estimated USD for accepted settlements with a known price (not billed)",
            registry=registry,
        )
        self.db_unavailable = Counter(
            "infer_database_unavailable",
            "Polls that failed with a database connection error",
            registry=registry,
        )

    def observe(self, name, fields):
        match name:
            case "claimed":
                self.claims.inc()
            case "settled" | "stale":
                outcome = fields["outcome"]
                counter = self.settled if name == "settled" else self.stale
                counter.labels(outcome).inc()
                self.duration.labels(outcome).observe(fields["duration_ms"] / 1000)
                self.charged.inc(fields.get("charged", 0))
                self.estimated_usd.inc(fields.get("estimated_cost_usd", 0))
            case "database_unavailable":
                self.db_unavailable.inc()


def _port():
    raw = os.environ.get("INFER_METRICS_PORT", "").strip()
    if not raw:
        return None
    port = int(raw)
    if not 0 < port < 65536:
        raise ValueError("INFER_METRICS_PORT must be 1-65535")
    return port


def _serve(registry, port):
    from prometheus_client import start_http_server

    # Loopback only, like every other service in this repository.
    start_http_server(port, addr="127.0.0.1", registry=registry)


def start_worker(registry=None, port=None):
    """Enable worker metrics. Returns False (and does nothing) when disabled."""
    global _worker
    port = port if port is not None else _port()
    if registry is None and port is None:
        return False
    if registry is None:
        from prometheus_client import CollectorRegistry

        registry = CollectorRegistry()
        _serve(registry, port)
    _worker = _WorkerMetrics(registry)
    return True


def stop_worker():
    global _worker
    _worker = None


def observe(name, fields):
    if _worker is not None:
        _worker.observe(name, fields)


class QueueCollector:
    """Queue and budget gauges, read from one `queue.stats()` snapshot per scrape."""

    def describe(self):
        return []

    def collect(self):
        from prometheus_client.core import GaugeMetricFamily

        from inference import queue

        stats = queue.stats()
        jobs = GaugeMetricFamily("infer_jobs", "Jobs by state", labels=["state"])
        for state, count in stats["jobs"].items():
            jobs.add_metric([state], count)
        yield jobs
        simple = {
            "infer_ready_jobs": ("Queued jobs available now", stats["ready"]),
            # No ready job means no lag.
            "infer_oldest_ready_seconds": (
                "Age of the oldest available queued job",
                stats["oldest_ready_seconds"] or 0,
            ),
            "infer_expired_leases": (
                "Running jobs whose lease has expired",
                stats["expired_leases"],
            ),
            "infer_budget_capacity_units": ("Budget capacity", stats["capacity"]),
            "infer_budget_spent_units": ("Units charged", stats["spent"]),
            "infer_budget_held_units": ("Units reserved, unsettled", stats["held"]),
        }
        for name, (doc, number) in simple.items():
            yield GaugeMetricFamily(name, doc, value=number)


def exporter_registry():
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    registry.register(QueueCollector())
    return registry


def serve_exporter(port):
    import time

    _serve(exporter_registry(), port)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return {"stopped": True}
