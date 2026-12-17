import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from prometheus_client import CollectorRegistry, generate_latest

from inference import metrics, openai_compat, tracing, worker
from inference import queue as q

KEY = "sk-test-NEVER-LEAK-4f1c"
PROMPT = "synthetic question"


def completion(content="synthetic answer", reason="stop", usage=True, total=30):
    body = {
        "model": "served-model-001",
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": reason,
            }
        ],
    }
    if usage:
        body["usage"] = {
            "prompt_tokens": 12,
            "completion_tokens": total - 12,
            "total_tokens": total,
        }
    return 200, json.dumps(body).encode()


class Stub:
    """Loopback HTTP server that records requests and plays scripted replies."""

    def __init__(self):
        self.replies = []
        self.requests = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                stub.requests.append(
                    {
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": json.loads(self.rfile.read(length)),
                    }
                )
                status, payload, *extra = stub.replies.pop(0)
                if extra:
                    time.sleep(extra[0])
                self.send_response(status)
                if status in (301, 302):
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub(database, monkeypatch):
    # Token ceilings exceed the shared fixture's 10-unit budget.
    with q.connect() as db:
        db.execute("UPDATE budget SET capacity = 100000")
    server = Stub()
    monkeypatch.setenv("INFER_OPENAI_BASE_URL", server.url)
    monkeypatch.delenv("INFER_OPENAI_API_KEY", raising=False)
    yield server
    server.close()


def submit(key="j", ceiling=200, **kwargs):
    return q.submit(
        key, PROMPT, provider="openai", model="m", ceiling=ceiling, **kwargs
    )


def attempt(jid):
    return q.inspect(jid)["attempts"][-1]


def test_success_charges_reported_tokens(database, stub):
    stub.replies.append(completion(total=30))
    jid = submit()
    assert worker.once()
    job = q.inspect(jid)
    assert job["state"] == "succeeded" and job["result"] == "synthetic answer"
    a = attempt(jid)
    assert a["charged"] == 30
    assert a["metadata"] == {
        "endpoint": "loopback",
        "finish_reason": "stop",
        "served_model": "served-model-001",
        "prompt_tokens": 12,
        "completion_tokens": 18,
        "total_tokens": 30,
    }
    (request,) = stub.requests
    assert request["path"] == "/v1/chat/completions"
    limit = 200 - len(PROMPT.encode()) - openai_compat.PROMPT_OVERHEAD_TOKENS
    assert request["body"] == {
        "model": "m",
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": limit,
        "stream": False,
    }
    assert "Authorization" not in request["headers"]
    assert q.balance()["spent"] == 30


def test_key_sent_only_as_bearer_header(database, stub, monkeypatch):
    monkeypatch.setenv("INFER_OPENAI_API_KEY", KEY)
    stub.replies.append(completion())
    submit()
    assert worker.once()
    assert stub.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"


def test_rate_limit_requeues_at_zero_cost(database, stub):
    stub.replies.append((429, b"{}"))
    jid = submit(max_attempts=2)
    assert worker.once()
    job = q.inspect(jid)
    assert job["state"] == "queued"
    assert attempt(jid)["outcome"] == "transient" and attempt(jid)["charged"] == 0


@pytest.mark.parametrize("status", [500, 400, 302])
def test_rejections_fail_conservatively_without_redirects(database, stub, status):
    stub.replies.append((status, b"{}"))
    jid = submit(ceiling=150)
    assert worker.once()
    assert q.inspect(jid)["state"] == "failed"
    assert attempt(jid)["outcome"] == "error" and attempt(jid)["charged"] == 150
    assert len(stub.requests) == 1  # a redirect is never followed


def test_truncated_generation_is_not_stored(database, stub):
    stub.replies.append(completion(reason="length"))
    jid = submit()
    assert worker.once()
    job = q.inspect(jid)
    assert job["state"] == "failed" and job["result"] is None


def test_missing_usage_charges_full_ceiling(database, stub):
    stub.replies.append(completion(usage=False))
    jid = submit(ceiling=120)
    assert worker.once()
    a = attempt(jid)
    assert a["charged"] == 120 and a["metadata"]["usage_missing"] is True


def test_usage_above_ceiling_is_capped_and_flagged(database, stub):
    stub.replies.append(completion(total=500))
    jid = submit(ceiling=100)
    assert worker.once()
    a = attempt(jid)
    assert a["charged"] == 100 and a["metadata"]["usage_exceeded_ceiling"] is True


@pytest.mark.parametrize(
    "payload",
    [b"not json", b'{"choices": []}', json.dumps({"x": 1}).encode()],
)
def test_malformed_response_is_an_error(database, stub, payload):
    stub.replies.append((200, payload))
    jid = submit()
    assert worker.once()
    assert attempt(jid)["outcome"] == "error"


def test_oversized_response_is_rejected(database, stub):
    stub.replies.append((200, b" " * (openai_compat.MAX_BYTES + 1)))
    jid = submit()
    assert worker.once()
    assert attempt(jid)["outcome"] == "error"


def test_timeout_charges_and_retries(database, stub):
    stub.replies.append((*completion(), 2.5))
    jid = submit(ceiling=90, max_attempts=2, timeout_seconds=1)
    assert worker.once()
    a = attempt(jid)
    assert a["outcome"] == "timeout" and a["charged"] == 90
    assert q.inspect(jid)["state"] == "queued"


def test_ceiling_must_cover_prompt_bound(database):
    with pytest.raises(ValueError):
        q.submit("small", "x" * 100, provider="openai", model="m", ceiling=120)


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("http://api.example.com/v1", KEY),  # remote without TLS
        ("https://api.example.com/v1", None),  # remote without a key
        ("ftp://127.0.0.1/v1", None),
        ("https://user:pw@api.example.com/v1", KEY),
        ("https://api.example.com/v1?x=1", KEY),
    ],
)
def test_refused_configurations(monkeypatch, url, key):
    monkeypatch.setenv("INFER_OPENAI_BASE_URL", url)
    if key:
        monkeypatch.setenv("INFER_OPENAI_API_KEY", key)
    else:
        monkeypatch.delenv("INFER_OPENAI_API_KEY", raising=False)
    with pytest.raises(openai_compat.Disabled):
        openai_compat.endpoint()


def test_refused_configuration_costs_nothing(database, monkeypatch):
    with q.connect() as db:
        db.execute("UPDATE budget SET capacity = 100000")
    monkeypatch.setenv("INFER_OPENAI_BASE_URL", "http://api.example.com/v1")
    jid = submit(ceiling=100)
    assert worker.once()
    a = attempt(jid)
    assert a["outcome"] == "error" and a["charged"] == 0


def test_remote_uses_verified_tls(monkeypatch):
    monkeypatch.setenv("INFER_OPENAI_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("INFER_OPENAI_API_KEY", KEY)
    job = {"prompt": PROMPT, "model": "m", "ceiling": 200, "timeout_seconds": 5}
    with patch("http.client.HTTPSConnection") as conn:
        conn.return_value.getresponse.return_value.status = 429
        with pytest.raises(openai_compat.RateLimited):
            openai_compat.generate(job)
    host, port = conn.call_args.args
    context = conn.call_args.kwargs["context"]
    assert (host, port) == ("api.example.com", 443)
    assert context.verify_mode.name == "CERT_REQUIRED" and context.check_hostname
    (method, path, _body, headers), _ = conn.return_value.request.call_args
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert headers["Authorization"] == f"Bearer {KEY}"


def test_key_never_leaks(database, stub, monkeypatch, capfd):
    monkeypatch.setenv("INFER_OPENAI_API_KEY", KEY)
    registry = CollectorRegistry()
    metrics.start_worker(registry=registry)
    spans = InMemorySpanExporter()
    tracing.start(spans)
    try:
        stub.replies += [completion(), (500, b"{}"), (429, b"{}")]
        for i in range(3):
            submit(key=f"leak{i}")
            assert worker.once()
    finally:
        metrics.stop_worker()
        tracing.shutdown()
    with q.connect() as db:
        dump = json.dumps(
            [
                db.execute("SELECT * FROM jobs").fetchall(),
                db.execute("SELECT * FROM attempts").fetchall(),
            ],
            default=str,
        )
    out, err = capfd.readouterr()
    exposed = [
        dump,
        out,
        err,
        generate_latest(registry).decode(),
        json.dumps([s.to_json() for s in spans.get_finished_spans()]),
    ]
    assert len(stub.requests) == 3
    for text in exposed:
        assert KEY not in text


def _windows_job(monkeypatch, url="http://127.0.0.1:11434/v1", key=None):
    monkeypatch.setenv("INFER_OPENAI_TRANSPORT", "windows")
    monkeypatch.setenv("INFER_OPENAI_BASE_URL", url)
    if key:
        monkeypatch.setenv("INFER_OPENAI_API_KEY", key)
    else:
        monkeypatch.delenv("INFER_OPENAI_API_KEY", raising=False)
    return {"prompt": PROMPT, "model": "m", "ceiling": 200, "timeout_seconds": 5}


def test_windows_transport_success(monkeypatch):
    job = _windows_job(monkeypatch)
    _, payload = completion()
    with patch("subprocess.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = payload + b"200"
        result, cost, _meta = openai_compat.generate(job)
    assert (result, cost) == ("synthetic answer", 30)
    argv = run.call_args.args[0]
    assert argv[0] == "curl.exe" and argv[1] == "--disable"
    assert argv[-1] == "http://127.0.0.1:11434/v1/chat/completions"
    assert not any("Authorization" in a for a in argv)


@pytest.mark.parametrize(
    ("returncode", "stdout", "error"),
    [
        (0, b"{}429", openai_compat.RateLimited),
        (0, b"{}500", ValueError),
        (7, b"", ConnectionRefusedError),
        (28, b"", TimeoutError),
    ],
)
def test_windows_transport_errors(monkeypatch, returncode, stdout, error):
    job = _windows_job(monkeypatch)
    with patch("subprocess.run") as run:
        run.return_value.returncode = returncode
        run.return_value.stdout = stdout
        with pytest.raises(error):
            openai_compat.generate(job)


@pytest.mark.parametrize(
    ("url", "key"),
    [("http://127.0.0.1:11434/v1", KEY), ("https://api.example.com/v1", KEY)],
)
def test_windows_transport_refuses_keys_and_remote(monkeypatch, url, key):
    job = _windows_job(monkeypatch, url, key)
    with patch("subprocess.run") as run, pytest.raises(openai_compat.Disabled):
        openai_compat.generate(job)
    run.assert_not_called()


@pytest.mark.parametrize(
    "model", ["gpt-oss:120b-cloud", "qwen3-coder:cloud", "X-CLOUD"]
)
def test_loopback_refuses_cloud_proxied_models(database, stub, model):
    jid = q.submit("cloud", PROMPT, provider="openai", model=model, ceiling=200)
    assert worker.once()
    a = attempt(jid)
    assert a["outcome"] == "error" and a["charged"] == 0
    assert stub.requests == []  # nothing was sent


def test_cloudy_names_that_are_local_still_run(database, stub):
    stub.replies.append(completion())
    jid = q.submit("cl", PROMPT, provider="openai", model="cloudy:7b", ceiling=200)
    assert worker.once()
    assert q.inspect(jid)["state"] == "succeeded"
