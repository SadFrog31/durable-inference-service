"""Optional OpenTelemetry tracing. Inert unless OTEL_EXPORTER_OTLP_ENDPOINT is set.

One trace per claimed job: `job` -> `queue.claim`, `provider.generate`,
`queue.finish`. Attributes are IDs, provider, model and outcome only. Prompts,
outputs and exception messages are never recorded (they may contain prompts).
Idle polls create no spans.
"""

import os
from contextlib import contextmanager, nullcontext

_provider = None
_tracer = None


def start(exporter=None):
    """Enable tracing. Returns False (and does nothing) when disabled."""
    global _provider, _tracer
    if exporter is None and not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        processor = BatchSpanProcessor(OTLPSpanExporter())
    else:
        processor = SimpleSpanProcessor(exporter)
    service = os.environ.get("OTEL_SERVICE_NAME", "durable-inference-worker")
    _provider = TracerProvider(resource=Resource.create({"service.name": service}))
    _provider.add_span_processor(processor)
    # A private provider: no global state, so tests can start and stop freely.
    _tracer = _provider.get_tracer("inference")
    return True


def shutdown():
    global _provider, _tracer
    if _provider is not None:
        _provider.shutdown()  # flushes pending spans
    _provider = _tracer = None


@contextmanager
def job_span(job, claim_started_ns):
    if _tracer is None:
        yield None
        return
    attributes = {
        "job.id": job["id"],
        "job.generation": job["generation"],
        "job.provider": job["provider"],
        "job.model": job["model"],
    }
    with _tracer.start_as_current_span(
        "job",
        start_time=claim_started_ns,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        _tracer.start_span("queue.claim", start_time=claim_started_ns).end()
        yield span


def span(name):
    if _tracer is None:
        return nullcontext()
    return _span(name)


@contextmanager
def _span(name):
    from opentelemetry.trace import Status, StatusCode

    # The SDK would copy the exception message into the status; keep the type.
    with _tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except BaseException as exc:
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def settle(span, outcome, accepted, charged):
    if span is None:
        return
    span.set_attribute("job.outcome", outcome)
    span.set_attribute("job.accepted", accepted)
    if charged is not None:
        span.set_attribute("job.charged", charged)
