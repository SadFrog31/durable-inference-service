import socket
import subprocess
import sys
import urllib.request

import pytest
from prometheus_client import CollectorRegistry

from inference import metrics, worker
from inference import queue as q


@pytest.fixture
def registry():
    registry = CollectorRegistry()
    assert metrics.start_worker(registry=registry)
    yield registry
    metrics.stop_worker()


def value(registry, name, **labels):
    return registry.get_sample_value(name, labels) or 0


def test_disabled_by_default_and_never_imports_client(monkeypatch):
    monkeypatch.delenv("INFER_METRICS_PORT", raising=False)
    code = (
        "import sys\n"
        "from inference import metrics, worker\n"
        "assert metrics.start_worker() is False\n"
        "worker.event('claimed', job_id=1)\n"
        "assert 'prometheus_client' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True)


@pytest.mark.parametrize("raw", ["0", "70000", "abc"])
def test_rejects_invalid_port(monkeypatch, raw):
    monkeypatch.setenv("INFER_METRICS_PORT", raw)
    with pytest.raises(ValueError):
        metrics.start_worker()


def test_fake_job_moves_counters(database, registry):
    q.submit("m1", "synthetic")
    assert worker.once()
    assert value(registry, "infer_claims_total") == 1
    assert value(registry, "infer_settled_total", outcome="succeeded") == 1
    assert value(registry, "infer_charged_units_total") == 1
    count = "infer_attempt_duration_seconds_count"
    assert value(registry, count, outcome="succeeded") == 1
    # Metrics agree with the database's own accounting.
    assert q.balance()["spent"] == value(registry, "infer_charged_units_total")


def test_stale_and_reconnect_events(registry):
    worker.event("stale", job_id=1, generation=1, outcome="error", duration_ms=5.0)
    worker.event("database_unavailable", retry_seconds=0.25)
    assert value(registry, "infer_stale_completions_total", outcome="error") == 1
    assert value(registry, "infer_charged_units_total") == 0
    assert value(registry, "infer_database_unavailable_total") == 1


def test_serves_on_loopback(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("INFER_METRICS_PORT", str(port))
    try:
        assert metrics.start_worker()
        worker.event("claimed", job_id=1, generation=1)
        url = f"http://127.0.0.1:{port}/metrics"
        body = urllib.request.urlopen(url, timeout=5).read().decode()
    finally:
        metrics.stop_worker()
    assert "infer_claims_total 1.0" in body


def test_exporter_matches_stats(database):
    for key in ("e1", "e2", "e3"):
        q.submit(key, "synthetic")
    assert worker.once()
    registry = metrics.exporter_registry()
    stats = q.stats()
    for state, count in stats["jobs"].items():
        assert value(registry, "infer_jobs", state=state) == count
    assert value(registry, "infer_jobs", state="queued") == 2
    assert value(registry, "infer_ready_jobs") == stats["ready"] == 2
    assert value(registry, "infer_oldest_ready_seconds") > 0
    assert value(registry, "infer_expired_leases") == 0
    assert value(registry, "infer_budget_capacity_units") == 10
    assert value(registry, "infer_budget_spent_units") == 1
    assert value(registry, "infer_budget_held_units") == 0


def test_exporter_empty_queue_reports_zero_lag(database):
    registry = metrics.exporter_registry()
    assert value(registry, "infer_ready_jobs") == 0
    assert value(registry, "infer_oldest_ready_seconds") == 0
