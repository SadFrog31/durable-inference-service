"""Estimated USD cost from token usage. Estimates only: never charged or billed.

Prices come from the packaged prices.json (each entry cites its source and
retrieval date) or from INFER_PRICES_FILE. Unknown models have no estimate.
"""

import json
import os
from pathlib import Path


def _table():
    path = os.environ.get("INFER_PRICES_FILE") or Path(__file__).with_name(
        "prices.json"
    )
    return json.loads(Path(path).read_text())


def estimate(model, prompt_tokens, completion_tokens, table=None):
    entry = (table if table is not None else _table()).get(model)
    if not isinstance(entry, dict):
        return None
    tier = entry
    long = entry.get("long_prompt")
    if long and prompt_tokens > long["above_prompt_tokens"]:
        tier = long
    cost = (
        prompt_tokens * tier["input_usd_per_mtok"]
        + completion_tokens * tier["output_usd_per_mtok"]
    ) / 1_000_000
    return round(cost, 10)
