import http.client
import json
import os
import signal
import time

from inference import queue


class Transient(Exception):
    """Known rejection before execution."""


def _post(path, body, timeout):
    # Direct connection ignores proxy and Ollama host environment variables.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request(
            "POST", path, json.dumps(body), {"Content-Type": "application/json"}
        )
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("local provider rejected request")
        data = json.loads(response.read())
        if not isinstance(data, dict) or "error" in data:
            raise ValueError("invalid response")
        return data
    finally:
        conn.close()


def generate(job):
    if job["provider"] == "fake":
        return "fake: " + job["prompt"], min(1, job["ceiling"])
    model = job["model"]
    if (
        job["provider"] != "ollama"
        or model != "qwen2.5:0.5b"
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
    data = _post(
        "/api/generate",
        {"model": model, "prompt": job["prompt"], "stream": False},
        timeout,
    )
    if data.get("done") is not True or not isinstance(data.get("response"), str):
        raise ValueError("incomplete generation")
    return data["response"], 0


def _deadline(*_):
    raise TimeoutError


def once():
    job = queue.claim()
    if not job:
        return False
    previous = signal.signal(signal.SIGALRM, _deadline)
    try:
        try:
            signal.alarm(job["timeout_seconds"])
            result, cost = generate(job)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    except TimeoutError:
        queue.finish(job, "timeout")
    except (Transient, ConnectionRefusedError):
        queue.finish(job, "transient", 0)
    except (ValueError, OSError, http.client.HTTPException):
        queue.finish(job, "error")
    else:
        queue.finish(job, "succeeded", cost, result)
    return True


def run(single):
    while True:
        worked = once()
        if single:
            return {"claimed": worked}
        if not worked:
            time.sleep(0.25)
