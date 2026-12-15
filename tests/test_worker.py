import http.client
import json
import multiprocessing
import time
from unittest.mock import Mock

import pytest
from test_queue import advance

from inference import queue as q
from inference import worker


def crash_target(pipe):
    def block(job):
        pipe.send(True)
        time.sleep(60)

    worker.generate = block
    worker.once()


def test_killed_worker(database):
    jid = q.submit("kill", "synthetic", max_attempts=2, timeout_seconds=1)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=crash_target, args=(child,))
    proc.start()
    try:
        assert parent.poll(5) and parent.recv()
    finally:
        proc.kill()
        proc.join(5)
    assert proc.exitcode == -9
    assert not worker.once()
    deadline = time.monotonic() + 12
    while not worker.once():
        assert time.monotonic() < deadline
        time.sleep(0.2)
    job = q.inspect(jid)
    assert job["result"] == "fake: synthetic"
    assert [a["outcome"] for a in job["attempts"]] == ["expired", "succeeded"]
    assert q.balance()["spent"] == 3


def test_timeout(database, monkeypatch):
    jid = q.submit("slow", "hi", timeout_seconds=1)
    monkeypatch.setattr(worker, "generate", lambda job: time.sleep(4))
    worker.once()
    assert q.inspect(jid)["reason"] == "timeout"
    assert q.balance()["spent"] == 2
    assert not worker.once()


def test_retry_limit(database, monkeypatch):
    jid = q.submit("busy", "hi", max_attempts=2)
    provider = Mock(side_effect=worker.Transient)
    monkeypatch.setattr(worker, "generate", provider)
    worker.once()
    assert not worker.once()
    advance()
    worker.once()
    advance()
    assert not worker.once()
    assert provider.call_count == 2
    assert q.inspect(jid)["state"] == "failed"
    assert q.balance()["spent"] == 0


@pytest.fixture
def local(monkeypatch):
    monkeypatch.delenv("INFER_OLLAMA_TRANSPORT", raising=False)
    monkeypatch.setenv("INFER_LOCAL_OLLAMA", "1")
    monkeypatch.setenv("HTTP_PROXY", "http://invalid")
    monkeypatch.setenv("OLLAMA_HOST", "https://invalid")
    connection = Mock()
    monkeypatch.setattr(worker.http.client, "HTTPConnection", connection)
    return connection


def ollama():
    return {
        "ceiling": 2,
        "provider": "ollama",
        "model": "qwen2.5:0.5b",
        "prompt": "secret",
        "timeout_seconds": 2,
    }


def response(data, status=200):
    obj = Mock(status=status, length=None)
    obj.read.return_value = json.dumps(data).encode()
    return obj


def test_loopback(local):
    local.return_value.getresponse.side_effect = [
        response({"model_info": {"x": 1}}),
        response({"done": True, "response": "ok", "model": ollama()["model"]}),
    ]
    assert worker.generate(ollama()) == ("ok", 1, {})
    assert len(local.call_args_list) == 2
    assert all(call.args == ("127.0.0.1", 11434) for call in local.call_args_list)
    assert local.return_value.request.call_args.args[1] == "/api/generate"


@pytest.mark.parametrize("override", [{"provider": "remote"}, {"model": "x:cloud"}, {}])
def test_closed(local, monkeypatch, override):
    if not override:
        monkeypatch.delenv("INFER_LOCAL_OLLAMA")
    with pytest.raises(ValueError):
        worker.generate(ollama() | override)
    local.assert_not_called()


@pytest.mark.parametrize(
    "reply",
    [
        response({}, 302),
        response({"remote_host": "x", "model_info": {"x": 1}}),
        response({}, 500),
    ],
)
def test_no_fallback(database, local, reply):
    jid = q.submit("x", **ollama(), max_attempts=3)
    local.return_value.getresponse.return_value = reply
    worker.once()
    assert q.inspect(jid)["state"] == "failed"
    assert local.call_count == 1
    assert "secret" not in str(local.return_value.request.call_args)


@pytest.mark.parametrize("metadata", ["invalid", ["invalid"]])
def test_malformed_metadata_never_releases_prompt(local, metadata):
    local.return_value.getresponse.side_effect = [
        response({"model_info": metadata}),
        response({"done": True, "response": "unexpected"}),
    ]
    with pytest.raises(ValueError):
        worker.generate(ollama())
    assert local.call_count == 1
    assert "secret" not in str(local.return_value.request.call_args)


def test_refused_connection_retries_only_loopback(database, monkeypatch):
    monkeypatch.delenv("INFER_OLLAMA_TRANSPORT", raising=False)
    monkeypatch.setenv("INFER_LOCAL_OLLAMA", "1")
    monkeypatch.setenv("OLLAMA_HOST", "https://invalid")
    monkeypatch.setenv("HTTP_PROXY", "http://invalid")
    connect = Mock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr("socket.create_connection", connect)
    jid = q.submit("refused", **ollama(), max_attempts=2)
    assert worker.once()
    advance()
    assert worker.once()
    assert q.inspect(jid)["state"] == "failed"
    assert q.balance() == {"capacity": 10, "spent": 0, "held": 0}
    assert [c.args[0] for c in connect.call_args_list] == [("127.0.0.1", 11434)] * 2


def curl_reply(data, status=200, code=0):
    return Mock(
        returncode=code, stdout=json.dumps(data).encode() + str(status).encode()
    )


MODEL = "qwen3.5:9b"
SUCCESS = {"done": True, "model": MODEL, "response": "42"}


@pytest.fixture
def windows(database, local, monkeypatch):
    monkeypatch.setenv("INFER_OLLAMA_TRANSPORT", "windows")
    run = Mock()
    monkeypatch.setattr(worker.subprocess, "run", run)
    yield run
    local.assert_not_called()


def test_windows_success(windows):
    metrics = {
        "prompt_eval_count": 8,
        "eval_count": 1,
        "total_duration": 200,
        "eval_duration": 3,
        "prompt_eval_duration": 10,
        "load_duration": 5,
        "done_reason": "stop",
    }
    windows.side_effect = [
        curl_reply({"model_info": {"x": 1}}),
        curl_reply(SUCCESS | metrics | {"thinking": "hidden", "context": [42]}),
    ]
    request = ollama() | {"model": MODEL}
    jid = q.submit("windows", **request)
    assert worker.once()
    assert q.submit("windows", **request) == jid
    assert not worker.once()
    job = q.inspect(jid)
    assert job["result"] == "42" and "prompt" not in job
    (attempt,) = job["attempts"]
    assert attempt["metadata"] == metrics and attempt["charged"] == 1
    assert q.balance() == {"capacity": 10, "spent": 1, "held": 0}
    assert windows.call_count == 2
    for call, endpoint in zip(windows.call_args_list, ("show", "generate")):
        (cmd,) = call.args
        assert cmd[:4] == ["curl.exe", "--disable", "--noproxy", "*"]
        assert cmd[-1] == "http://127.0.0.1:11434/api/" + endpoint
        assert "secret" not in str(cmd) and "@-" in cmd
        assert not call.kwargs.get("shell") and call.kwargs["capture_output"]
        assert call.kwargs["timeout"] == 2
        body = {"model": MODEL}
        if endpoint == "generate":
            body.update(prompt="secret", stream=False, think=False)
        assert json.loads(call.kwargs["input"]) == body


@pytest.mark.parametrize(
    "reply,reason,charge",
    [
        (curl_reply({}, code=7), "transient", 0),
        (curl_reply({}, code=28), "timeout", 2),
        (worker.subprocess.TimeoutExpired("curl.exe", 2), "timeout", 2),
        (curl_reply(SUCCESS, 302), "error", 2),
        (curl_reply({"error": "secret"}, 500), "error", 2),
        (curl_reply(SUCCESS | {"eval_count": True}), "error", 2),
        (curl_reply(SUCCESS | {"model": "wrong"}), "error", 2),
        (
            curl_reply(SUCCESS | {"response": "\x00"}),
            "error",
            2,
        ),
        (curl_reply(SUCCESS | {"response": "x" * worker.MAX_BYTES}), "error", 2),
    ],
)
def test_windows_failure(windows, reply, reason, charge):
    windows.side_effect = [curl_reply({"model_info": {"x": 1}}), reply]
    jid = q.submit("err", **(ollama() | {"model": MODEL}), max_attempts=2)
    assert worker.once()
    job = q.inspect(jid)
    assert job["state"] == ("failed" if reason == "error" else "queued")
    assert job["reason"] == reason and job["result"] is None
    (attempt,) = job["attempts"]
    assert attempt["metadata"] is None and attempt["outcome"] == reason
    assert attempt["charged"] == charge
    assert q.balance() == {"capacity": 10, "spent": charge, "held": 0}
    assert "secret" not in str(job)


@pytest.mark.parametrize(
    "headers,body,error",
    [
        (b"Content-Length: 12", b"{}", ValueError),
        (b"Content-Length: 1048577", b"{}", ValueError),
        (b"Content-Length: 2", b"{}", None),
        (b"Content-Length: 1048576", b"{}" + b" " * 1048574, None),
        (b"Transfer-Encoding: chunked", b"2\r\n{}\r\n0\r\n\r\n", None),
        (b"Transfer-Encoding: chunked", b"2\r\n{}\r\n", http.client.IncompleteRead),
        (b"Connection: close", b"{}", None),
    ],
    ids=[
        "short",
        "oversized",
        "complete",
        "limit",
        "chunked",
        "truncated_chunk",
        "eof",
    ],
)
def test_native_framing(headers, body, error):
    from io import BytesIO
    from unittest.mock import patch

    def request():
        return json.loads(worker._direct_post("/api/show", b"{}", 2))

    with patch("socket.create_connection") as connect:
        connect.return_value.makefile.return_value = BytesIO(
            b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n\r\n" + body
        )
        if error:
            with pytest.raises(error):
                request()
        else:
            assert request() == {}


def test_short_generation_settles_as_error(monkeypatch):
    from io import BytesIO

    job = ollama() | {"id": 42, "generation": 1}
    monkeypatch.setenv("INFER_LOCAL_OLLAMA", "1")
    monkeypatch.setenv("INFER_OLLAMA_TRANSPORT", "direct")
    monkeypatch.setattr(q, "claim", lambda: job)
    finish = Mock()
    monkeypatch.setattr(q, "finish", finish)
    sock = Mock()
    monkeypatch.setattr("socket.create_connection", sock)

    def reply(data, extra=0):
        payload = json.dumps(data).encode()
        length = len(payload) + extra
        return BytesIO(
            f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode() + payload
        )

    sock.return_value.makefile.side_effect = [
        reply({"model_info": {"local": 1}}),
        reply({"done": True, "model": job["model"], "response": "ok"}, 10),
    ]
    assert worker.once()
    finish.assert_called_once_with(job, "error")


def test_zero_ollama_reservation(local):
    job = ollama() | {"ceiling": 0}
    with pytest.raises(ValueError):
        q.submit("test", **job)
    with pytest.raises(ValueError):
        worker.generate(job)
    local.assert_not_called()


def test_database_reconnect(monkeypatch, capsys):
    fail = worker.psycopg.OperationalError("private connection string")
    poll = Mock(side_effect=[fail] * 8 + [False, fail, KeyboardInterrupt])
    sleep = Mock()
    monkeypatch.setattr(worker, "once", poll)
    monkeypatch.setattr(worker.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        worker.run(False)
    assert [c.args[0] for c in sleep.call_args_list] == [
        0.25,
        0.5,
        1,
        2,
        4,
        8,
        15,
        15,
        0.25,
        0.25,
    ]
    logs = capsys.readouterr().err
    assert "private" not in logs
    assert json.loads(logs.splitlines()[-2])["event"] == "database_recovered"
    poll.side_effect = [fail]
    with pytest.raises(worker.psycopg.OperationalError):
        worker.run(True)


def test_late_result_log(monkeypatch, capsys):
    job = {
        "id": 5,
        "generation": 3,
        "provider": "fake",
        "prompt": "secret",
        "ceiling": 2,
        "timeout_seconds": 2,
    }
    monkeypatch.setattr(q, "claim", lambda: job)
    monkeypatch.setattr(q, "finish", lambda *args: False)
    assert worker.once()
    logs = capsys.readouterr().err
    assert "secret" not in logs
    stale = json.loads(logs.splitlines()[-1])
    assert stale.pop("duration_ms") >= 0
    # A stale result is not charged here; recovery charges the expired lease.
    assert stale == {
        "event": "stale",
        "job_id": 5,
        "generation": 3,
        "outcome": "succeeded",
    }
