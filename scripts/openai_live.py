"""Opt-in live check of the openai provider against local Ollama's /v1 API.

Free: it calls only a loopback endpoint and refuses to run with an API key set.
Requires INFER_LOCAL_OLLAMA=1, DATABASE_URL and a model already installed in
Ollama. From WSL without mirrored networking, set INFER_OPENAI_TRANSPORT=windows.
Runs in a temporary schema with synthetic prompts and prints per-job latency
and token counts, plus what the same token counts would cost at a priced
model's list price (an estimate: tokenizers differ between models).
"""

import argparse
import json
import os
import statistics
import sys
import time
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from inference import openai_compat, pricing, queue, worker

PROMPTS = [
    "Reply with just the number 42.",
    "Name the capital of France in one word.",
    "Write one short sentence about queues.",
    "List three primary colors, comma separated.",
    "What is 7 times 6? Answer with the number only.",
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True, help="an installed Ollama model")
    parser.add_argument("--jobs", type=int, default=10)
    parser.add_argument("--ceiling", type=int, default=600)
    parser.add_argument("--timeout-seconds", type=int, default=180)
    parser.add_argument("--price-as", default="claude-haiku-5-5")
    args = parser.parse_args()
    if os.getenv("INFER_LOCAL_OLLAMA") != "1":
        sys.exit("live check requires INFER_LOCAL_OLLAMA=1")
    if os.getenv("INFER_OPENAI_API_KEY"):
        sys.exit(
            "refusing to run with INFER_OPENAI_API_KEY set: this check is free-only"
        )
    *_, loopback = openai_compat.endpoint()
    if not loopback:
        sys.exit("INFER_OPENAI_BASE_URL must be loopback for this check")

    url = os.environ["DATABASE_URL"]
    schema = "live_" + uuid.uuid4().hex
    rows = []
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        os.environ["DATABASE_URL"] = make_conninfo(
            url, options=f"-c search_path={schema}"
        )
        try:
            queue.init(args.jobs * args.ceiling)
            for i in range(args.jobs):
                prompt = PROMPTS[i % len(PROMPTS)]
                jid = queue.submit(
                    f"live-{i}",
                    prompt,
                    provider="openai",
                    model=args.model,
                    ceiling=args.ceiling,
                    timeout_seconds=args.timeout_seconds,
                )
                started = time.perf_counter()
                assert worker.once()
                seconds = time.perf_counter() - started
                job = queue.inspect(jid)
                attempt = job["attempts"][-1]
                rows.append(
                    {
                        "state": job["state"],
                        "outcome": attempt["outcome"],
                        "seconds": round(seconds, 3),
                        "charged_tokens": attempt["charged"],
                        **{
                            k: (attempt["metadata"] or {}).get(k)
                            for k in ("prompt_tokens", "completion_tokens")
                        },
                    }
                )
            balance = queue.balance()
        finally:
            os.environ["DATABASE_URL"] = url
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

    ok = [r for r in rows if r["state"] == "succeeded"]
    latencies = sorted(r["seconds"] for r in ok)
    prompt_tokens = sum(r["prompt_tokens"] or 0 for r in ok)
    completion_tokens = sum(r["completion_tokens"] or 0 for r in ok)
    estimate = pricing.estimate(args.price_as, prompt_tokens, completion_tokens)
    print(
        json.dumps(
            {
                "label": "live Ollama via OpenAI-compatible API (loopback, unbilled)",
                "model": args.model,
                "transport": os.getenv("INFER_OPENAI_TRANSPORT", "direct"),
                "jobs": len(rows),
                "succeeded": len(ok),
                "latency_s": {
                    "median": round(statistics.median(latencies), 3) if ok else None,
                    "max": latencies[-1] if ok else None,
                },
                "tokens": {"prompt": prompt_tokens, "completion": completion_tokens},
                "budget": balance,
                "estimate_if_billed": {
                    "price_as": args.price_as,
                    "usd": estimate,
                    "note": "same token counts at list price; tokenizers differ",
                },
                "jobs_detail": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
