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
    monkeypatch.setenv("INFER_LOCAL_OLLAMA", "1")
    monkeypatch.setenv("HTTP_PROXY", "http://invalid")
    monkeypatch.setenv("OLLAMA_HOST", "https://invalid")
    connection = Mock()
    monkeypatch.setattr(worker.http.client, "HTTPConnection", connection)
    return connection


def ollama():
    return {
        "provider": "ollama",
        "model": "qwen2.5:0.5b",
        "prompt": "secret",
        "timeout_seconds": 2,
    }


def response(data, status=200):
    obj = Mock(status=status)
    obj.read.return_value = json.dumps(data).encode()
    return obj


def test_loopback(local):
    local.return_value.getresponse.side_effect = [
        response({"model_info": {"x": 1}}),
        response({"done": True, "response": "ok"}),
    ]
    assert worker.generate(ollama()) == ("ok", 0)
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
