import subprocess
import sys

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from inference import queue as q
from inference import tracing, worker

PROMPT = "synthetic-secret-prompt"


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    assert tracing.start(exporter)
    yield exporter
    tracing.shutdown()


def test_disabled_by_default_and_never_imports_sdk(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    code = (
        "import sys\n"
        "from inference import tracing\n"
        "assert tracing.start() is False\n"
        "with tracing.job_span({}, 0) as s, tracing.span('x'):\n"
        "    tracing.settle(s, 'succeeded', True, 1)\n"
        "assert 'opentelemetry' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True)


def test_idle_poll_creates_no_spans(database, spans):
    assert not worker.once()
    assert spans.get_finished_spans() == ()


def test_job_trace_shape_and_redaction(database, spans):
    jid = q.submit("t1", PROMPT)
    assert worker.once()
    finished = spans.get_finished_spans()
    by_name = {s.name: s for s in finished}
    assert sorted(by_name) == [
        "job",
        "provider.generate",
        "queue.claim",
        "queue.finish",
    ]
    root = by_name["job"]
    assert root.parent is None
    for name in ("queue.claim", "provider.generate", "queue.finish"):
        child = by_name[name]
        assert child.parent.span_id == root.context.span_id
        assert child.context.trace_id == root.context.trace_id
    claim, gen, fin = (
        by_name[n] for n in ("queue.claim", "provider.generate", "queue.finish")
    )
    assert root.start_time == claim.start_time
    assert claim.end_time <= gen.start_time <= gen.end_time <= fin.start_time
    assert root.attributes["job.id"] == jid
    assert root.attributes["job.outcome"] == "succeeded"
    assert root.attributes["job.accepted"] is True
    assert root.attributes["job.charged"] == 1
    for span in finished:
        for value in span.attributes.values():
            assert PROMPT not in str(value)
        assert not span.events  # no exception events or messages


def test_provider_error_is_marked_without_message(database, spans, monkeypatch):
    def fail(job):
        raise ValueError(PROMPT)

    monkeypatch.setattr(worker, "generate", fail)
    q.submit("t2", "synthetic")
    assert worker.once()
    by_name = {s.name: s for s in spans.get_finished_spans()}
    gen = by_name["provider.generate"]
    assert not gen.status.is_ok
    assert gen.status.description == "ValueError" and not gen.events
    assert by_name["job"].attributes["job.outcome"] == "error"
