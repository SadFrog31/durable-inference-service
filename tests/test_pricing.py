import json

import pytest
from prometheus_client import CollectorRegistry
from test_openai import completion, stub  # noqa: F401 (fixture)

from inference import metrics, pricing, worker
from inference import queue as q


def test_packaged_table_cites_sources():
    table = pricing._table()
    for model, entry in table.items():
        if model.startswith("_"):
            continue
        assert entry["source"].startswith("https://") and entry["retrieved"]


def test_estimate_uses_prompt_tier():
    table = {
        "m": {
            "input_usd_per_mtok": 1.0,
            "output_usd_per_mtok": 4.0,
            "long_prompt": {
                "above_prompt_tokens": 100,
                "input_usd_per_mtok": 2.0,
                "output_usd_per_mtok": 8.0,
            },
        }
    }
    assert pricing.estimate("m", 100, 10, table) == pytest.approx(140 / 1e6)
    assert pricing.estimate("m", 101, 10, table) == pytest.approx(282 / 1e6)
    assert pricing.estimate("unknown", 100, 10, table) is None


def test_override_file(tmp_path, monkeypatch):
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps({"x": {"input_usd_per_mtok": 3, "output_usd_per_mtok": 0}})
    )
    monkeypatch.setenv("INFER_PRICES_FILE", str(path))
    assert pricing.estimate("x", 1_000_000, 5) == 3


def test_estimate_recorded_and_counted(database, stub):  # noqa: F811
    stub.replies.append(completion(total=30))
    registry = CollectorRegistry()
    metrics.start_worker(registry=registry)
    try:
        jid = q.submit(
            "p1", "synthetic", provider="openai", model="claude-haiku-5-5", ceiling=200
        )
        assert worker.once()
    finally:
        metrics.stop_worker()
    expected = (12 * 0.10 + 18 * 0.50) / 1e6
    (a,) = q.inspect(jid)["attempts"]
    assert a["metadata"]["estimated_cost_usd"] == pytest.approx(expected)
    assert a["charged"] == 30  # the budget charges tokens, not dollars
    total = registry.get_sample_value("infer_estimated_cost_usd_total")
    assert total == pytest.approx(expected)


def test_unpriced_model_has_no_estimate(database, stub):  # noqa: F811
    stub.replies.append(completion())
    jid = q.submit("p2", "synthetic", provider="openai", model="qwen", ceiling=200)
    assert worker.once()
    assert "estimated_cost_usd" not in q.inspect(jid)["attempts"][0]["metadata"]
