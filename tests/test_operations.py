"""Truncated output, prompt size, worker events, queue stats and shutdown."""

import json
import multiprocessing
import os
import signal
import subprocess
import time

import pytest
from test_queue import advance
from test_worker import local, ollama, response  # noqa: F401 (fixture)

from inference import queue as q
from inference import worker


def test_truncated_generation_is_an_error(database, local):  # noqa: F811
    local.return_value.getresponse.side_effect = [
        response({"model_info": {"x": 1}}),
        response(
            {
                "done": True,
                "model": ollama()["model"],
                "response": "cut o",
                "done_reason": "length",
            }
        ),
    ]
    jid = q.submit("cut", **ollama(), max_attempts=2)
    assert worker.once()
    job = q.inspect(jid)
    assert job["state"] == "failed" and job["result"] is None
    assert [a["outcome"] for a in job["attempts"]] == ["error"]
    # Inference ran, so the full reservation is charged and nothing is retried.
    assert q.balance()["spent"] == ollama()["ceiling"]
    assert not worker.once()


def test_stop_reason_still_succeeds(local):  # noqa: F811
    local.return_value.getresponse.side_effect = [
        response({"model_info": {"x": 1}}),
        response(
            {
                "done": True,
                "model": ollama()["model"],
                "response": "ok",
                "done_reason": "stop",
            }
        ),
    ]
    assert worker.generate(ollama()) == ("ok", 1, {"done_reason": "stop"})


def test_prompt_cap(database):
    q.submit("max", "x" * q.MAX_PROMPT_BYTES)
    with pytest.raises(ValueError, match="1 MiB"):
        q.submit("over", "x" * (q.MAX_PROMPT_BYTES + 1))
    # The cap counts UTF-8 bytes, not characters.
    with pytest.raises(ValueError):
        q.submit("wide", "é" * (q.MAX_PROMPT_BYTES // 2 + 1))
    assert q.stats()["jobs"]["queued"] == 1


def test_cli_rejects_oversized_stdin(database):
    result = subprocess.run(
        ["infer", "submit", "big"],
        check=False,
        input="x" * (q.MAX_PROMPT_BYTES + 10),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "x" * 100 not in result.stderr
    assert q.stats()["jobs"]["queued"] == 0


def test_stats(database):
    empty = q.stats()
    assert empty["jobs"] == dict.fromkeys(q.STATES, 0)
    assert empty["ready"] == 0 and empty["oldest_ready_seconds"] is None
    q.submit("a", "one")
    q.submit("b", "two", timeout_seconds=1)
    claimed = q.claim()
    stats = q.stats()
    assert stats["jobs"]["queued"] == 1 and stats["jobs"]["running"] == 1
    assert stats["ready"] == 1 and stats["oldest_ready_seconds"] >= 0
    assert stats["held"] == claimed["ceiling"] and stats["capacity"] == 10
    assert stats["expired_leases"] == 0
    advance()
    assert q.stats()["expired_leases"] == 1
    assert "one" not in json.dumps(q.stats(), default=str)


def test_settled_event_reports_charge_and_duration(database, capsys):
    q.submit("fake", "hello")
    assert worker.once()
    settled = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert settled["event"] == "settled" and settled["outcome"] == "succeeded"
    assert settled["charged"] == 1 and settled["duration_ms"] >= 0


def test_transient_event_reports_zero_charge(database, monkeypatch, capsys):
    q.submit("busy", "hi", max_attempts=2)
    monkeypatch.setattr(
        worker, "generate", lambda job: (_ for _ in ()).throw(worker.Transient)
    )
    worker.once()
    settled = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert (settled["outcome"], settled["charged"]) == ("transient", 0)


def test_first_signal_finishes_loop(monkeypatch):
    calls = []

    def poll():
        calls.append(1)
        os.kill(os.getpid(), signal.SIGTERM)
        return True

    monkeypatch.setattr(worker, "once", poll)
    before = signal.getsignal(signal.SIGTERM)
    assert worker.run(False) == {"stopped": True}
    assert len(calls) == 1
    assert signal.getsignal(signal.SIGTERM) is before


def test_second_signal_stops_immediately(monkeypatch):
    def poll():
        os.kill(os.getpid(), signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)
        return True

    monkeypatch.setattr(worker, "once", poll)
    with pytest.raises(KeyboardInterrupt):
        worker.run(False)


def graceful_target(pipe):
    def slow(job):
        pipe.send("claimed")
        time.sleep(2)
        return "done", 1, None

    worker.generate = slow
    pipe.send(worker.run(False))


def test_sigterm_settles_running_job(database):
    jid = q.submit("graceful", "synthetic", timeout_seconds=10)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=graceful_target, args=(child,))
    proc.start()
    try:
        assert parent.poll(10) and parent.recv() == "claimed"
        proc.terminate()  # SIGTERM while the job is in progress
        assert parent.poll(10) and parent.recv() == {"stopped": True}
        proc.join(10)
    finally:
        if proc.is_alive():
            proc.kill()
    assert proc.exitcode == 0
    job = q.inspect(jid)
    assert job["state"] == "succeeded" and job["result"] == "done"
    assert [a["outcome"] for a in job["attempts"]] == ["succeeded"]
    assert q.balance() == {"capacity": 10, "spent": 1, "held": 0}
