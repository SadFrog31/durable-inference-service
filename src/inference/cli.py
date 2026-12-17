import argparse
import json
import sys

import psycopg

from inference import metrics, queue, worker


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("--budget", type=int, required=True)
    commands.add_parser("balance")
    commands.add_parser("stats", help="job counts, queue lag and expired leases")
    for action in ("show", "cancel"):
        commands.add_parser(action).add_argument("id", type=int)
    submit = commands.add_parser("submit", help="read prompt from stdin until EOF")
    submit.add_argument("key")
    submit.add_argument(
        "--provider", choices=["fake", "ollama", "openai"], default="fake"
    )
    submit.add_argument("--model", default="qwen2.5:0.5b")
    submit.add_argument(
        "--ceiling", type=int, default=2, help="units; tokens for --provider openai"
    )
    submit.add_argument("--max-attempts", type=int, default=1)
    submit.add_argument("--timeout-seconds", type=int, default=30)
    commands.add_parser("worker").add_argument("--once", action="store_true")
    commands.add_parser(
        "exporter", help="serve queue and budget gauges for Prometheus (loopback)"
    ).add_argument("--port", type=int, default=9101)
    args = vars(parser.parse_args())
    command = args.pop("command")
    try:
        match command:
            case "init":
                queue.init(args["budget"])
                data = queue.balance()
            case "balance":
                data = queue.balance()
            case "stats":
                data = queue.stats()
            case "submit":
                # Read one character past the cap; submit() rejects oversize.
                prompt = sys.stdin.read(queue.MAX_PROMPT_BYTES + 1)
                data = {"id": queue.submit(prompt=prompt, **args)}
            case "show":
                data = queue.inspect(args["id"])
            case "cancel":
                data = {"cancelled": queue.cancel(args["id"])}
            case "worker":
                data = worker.run(args["once"])
            case "exporter":
                data = metrics.serve_exporter(args["port"])
    except (psycopg.Error, ValueError, KeyError) as exc:
        # Database exceptions can include complete rows.
        parser.error(
            f"{type(exc).__name__} (check request, DATABASE_URL and initialization)"
        )
    print(json.dumps(data, default=str))
