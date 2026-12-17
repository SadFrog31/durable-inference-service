import http.client
import json
import os
import signal
import subprocess
import sys
import time

import psycopg

from inference import metrics, openai_compat, queue, tracing


class Transient(Exception):
    """Known rejection before execution."""


MAX_BYTES = 1048576


def _windows_post(path, payload, timeout):
    # Disable curlrc before all other flags. No redirects, proxies or shell.
    cmd = [
        "curl.exe",
        "--disable",
        "--noproxy",
        "*",
        "--silent",
        "--max-time",
        str(timeout),
        "--max-filesize",
        str(MAX_BYTES),
        "--header",
        "Content-Type: application/json",
        "--data-binary",
        "@-",
        "--write-out",
        "%{http_code}",
        "http://127.0.0.1:11434" + path,
    ]
    try:
        proc = subprocess.run(
            cmd, check=False, input=payload, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError from None
    if proc.returncode == 28:
        raise TimeoutError
    if proc.returncode == 7:
        raise ConnectionRefusedError
    if proc.returncode or proc.stdout[-3:] != b"200":
        raise ValueError("local provider rejected request")
    return proc.stdout[:-3]


def _direct_post(path, payload, timeout):
    # Direct connection ignores proxy and Ollama host environment variables.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request("POST", path, payload, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("local provider rejected request")
        length = response.length
        if length is not None and length > MAX_BYTES:
            raise ValueError("oversized response")
        payload = response.read(MAX_BYTES + 1)
        if length is not None and len(payload) != length:
            raise ValueError("incomplete response")
        return payload
    finally:
        conn.close()


def _post(path, body, timeout):
    if path not in ("/api/show", "/api/generate"):
        raise ValueError("invalid endpoint")
    transport = os.getenv("INFER_OLLAMA_TRANSPORT", "direct")
    post = {"direct": _direct_post, "windows": _windows_post}.get(transport)
    if post is None:
        raise ValueError("invalid transport")
    raw = post(path, json.dumps(body).encode(), timeout)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized response")
    data = json.loads(raw)
    if not isinstance(data, dict) or "error" in data:
        raise ValueError("invalid response")
    return data


def _metadata(data):
    metrics = {}
    for key in (
        "prompt_eval_count",
        "eval_count",
        "total_duration",
        "load_duration",
        "prompt_eval_duration",
        "eval_duration",
    ):
        if key in data:
            value = data[key]
            if type(value) is not int or not 0 <= value < 2**63:
                raise ValueError("invalid metric")
            metrics[key] = value
    if data.get("done_reason") in ("stop", "length"):
        metrics["done_reason"] = data["done_reason"]
    return metrics


def generate(job):
    if job["provider"] == "fake":
        return "fake: " + job["prompt"], min(1, job["ceiling"]), None
    if job["provider"] == "openai":
        return openai_compat.generate(job)
    if job["ceiling"] < 1:
        raise ValueError("Ollama requires a positive reservation")
    model = job["model"]
    if (
        job["provider"] != "ollama"
        or model not in ("qwen2.5:0.5b", "qwen3.5:9b")
        or os.getenv("INFER_LOCAL_OLLAMA") != "1"
    ):
        raise ValueError("local model disabled")
    timeout = job["timeout_seconds"]
    info = _post("/api/show", {"model": model}, timeout)
    if (
        not isinstance(info.get("model_info"), dict)
        or not info["model_info"]
        or "remote_host" in info
        or "remote_model" in info
    ):
        raise ValueError("local model required")
    body = {"model": model, "prompt": job["prompt"], "stream": False}
    if model == "qwen3.5:9b":
        body["think"] = False
    data = _post("/api/generate", body, timeout)
    result = data.get("response")
    if (
        data.get("done") is not True
        or data.get("model") != model
        or not isinstance(result, str)
        or "\x00" in result
    ):
        raise ValueError("invalid generation")
    if data.get("done_reason") == "length":
        # A length stop means the output was cut off. Never store it as a result.
        raise ValueError("truncated generation")
    result.encode("utf-8")  # Reject unpaired surrogates before PostgreSQL settlement.
    return result, 1, _metadata(data)


def _deadline(*_):
    raise TimeoutError


def event(name, **fields):
    print(json.dumps({"event": name, **fields}), file=sys.stderr, flush=True)
    metrics.observe(name, fields)


def once():
    claim_started = time.time_ns()
    job = queue.claim()
    if not job:
        return False
    with tracing.job_span(job, claim_started) as span:
        _attempt(job, span)
    return True


def _attempt(job, span):
    fields = {"job_id": job["id"], "generation": job["generation"]}
    event("claimed", **fields)
    started = time.monotonic()
    previous = signal.signal(signal.SIGALRM, _deadline)
    try:
        try:
            signal.alarm(job["timeout_seconds"])
            with tracing.span("provider.generate"):
                result, cost, metadata = generate(job)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    except TimeoutError:
        outcome, args = "timeout", ()
    except (Transient, ConnectionRefusedError, openai_compat.RateLimited):
        outcome, args = "transient", (0,)
    except openai_compat.Disabled:
        # Refused by configuration before any request: nothing to charge.
        outcome, args = "error", (0,)
    except (ValueError, OSError, http.client.HTTPException):
        outcome, args = "error", ()
    else:
        outcome, args = "succeeded", (cost, result, metadata)
    with tracing.span("queue.finish"):
        accepted = queue.finish(job, outcome, *args)
    fields["duration_ms"] = round((time.monotonic() - started) * 1000, 1)
    if accepted:
        # Mirrors queue._settle: unknown usage is charged the full reservation.
        fields["charged"] = args[0] if args else job["ceiling"]
        usd = (args[2] or {}).get("estimated_cost_usd") if len(args) == 3 else None
        if usd is not None:
            fields["estimated_cost_usd"] = usd
    tracing.settle(span, outcome, accepted, fields.get("charged"))
    event("settled" if accepted else "stale", outcome=outcome, **fields)


def run(single):
    metrics.start_worker()
    tracing.start()
    try:
        return _run(single)
    finally:
        tracing.shutdown()


def _run(single):
    if single:
        return _poll(True, lambda: False)
    stop = []

    def request_stop(signum, _frame):
        # First signal: finish the current job, then exit. Second: stop now,
        # leaving the lease to expire and be recovered as usual.
        if stop:
            raise KeyboardInterrupt
        stop.append(signum)
        event("stopping", signal=signal.Signals(signum).name)

    handlers = {
        s: signal.signal(s, request_stop) for s in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        return _poll(False, lambda: bool(stop))
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def _poll(single, stopping):
    delay = 0.25
    while not stopping():
        try:
            worked = once()
        except (psycopg.OperationalError, psycopg.InterfaceError):
            if single:
                raise
            # A commit may have succeeded. Resume polling with a fresh
            # connection and let the database decide which leases are valid.
            event("database_unavailable", retry_seconds=delay)
            time.sleep(delay)
            delay = min(delay * 2, 15)
            continue
        if delay > 0.25:
            event("database_recovered")
        delay = 0.25
        if single:
            return {"claimed": worked}
        if not worked:
            time.sleep(0.25)
    event("stopped")
    return {"stopped": True}
