# Durable Inference Service

A job queue for running LLM jobs safely: PostgreSQL turns duplicate submissions into one job, retries work after a worker crash, and keeps spending within a budget (synthetic units, or tokens for hosted APIs).

![The worker leases a queued job and reserves its budget. Eligible failures return to the queue. Settlement replaces the attempt’s reservation with a charge.](docs/media/overview.svg)

## Key results

- **Refused a job that would overrun the budget.** In the recorded demo, the first job spent one of two synthetic units. The next needed a two-unit reservation, so the worker declined it with reason `budget` instead of overspending.
- **Monitoring matched the database exactly.** In a 397-job smoke run with the fake provider, PostgreSQL, Prometheus and Jaeger each counted 397 jobs. In a single benchmark run, metrics plus tracing added 0.63 ms median per job, within run-to-run noise.
- **Moving to a hosted API is a config change, and failures are reported.** The OpenAI-compatible provider has 30 offline tests, including that the API key never reaches the database, logs, metrics or traces. In a live local run, 7 of 10 jobs succeeded. The 3 failures, most likely from reasoning using up the token cap, were charged in full.

**Tech:** Python 3.12 · PostgreSQL · Docker Compose · Ollama / OpenAI-compatible APIs · Prometheus · Grafana · OpenTelemetry + Jaeger · GitHub Actions

## Quick start

Use Linux, Python 3.12, uv and Docker Compose v2. This demo creates a temporary schema in the development database and uses the built-in echo provider.

```bash
docker compose up -d --wait
export DATABASE_URL="postgresql://postgres:local-dev-only@$(docker compose port db 5432)/postgres"
uv sync --locked && uv run --locked python scripts/demo.py
```

Stop the database with `docker compose stop`. A successful Ollama call costs one unit regardless of its length, and PostgreSQL stores prompts and outputs in plaintext (see [Limits](#limits)).

The [operations guide](docs/operations.md) covers individual CLI commands, upgrades and optional local Ollama setup.

## Architecture

```text
infer submit ──► PostgreSQL (jobs, attempts, budget) ◄── infer worker ×N ──► provider: fake | local Ollama
                                                                              | openai (any OpenAI-compatible URL)
                        ▲                                   │ optional: /metrics :9102, OTLP traces
                        │ one stats snapshot per scrape     ▼
                  infer exporter :9101 ──► Prometheus :9090 ──► Grafana :3000      Jaeger :16686
```

PostgreSQL is the only coordinator. The `openai` provider speaks the Chat Completions API to one endpoint set by worker configuration. It defaults to local Ollama (`http://127.0.0.1:11434/v1`, free, no key). Setting `INFER_OPENAI_BASE_URL` and `INFER_OPENAI_API_KEY` points it at a hosted API, such as OpenAI or Claude's compatibility endpoint, with no code change. For that provider the ceiling and charge are tokens, and an estimated USD figure comes from a cited [price table](src/inference/prices.json). Remote endpoints require HTTPS. There's no failover, and the key never reaches the database, logs, metrics or traces. [Configuration](docs/operations.md#openai-compatible-provider) Workers claim a job and reserve its ceiling in one transaction, call the provider after commit, then settle with a fenced update. Observability is optional and off by default. A worker started with `INFER_METRICS_PORT` serves counters and a duration histogram derived from the same JSON events it logs. `infer exporter` publishes queue depth, lag, expired leases and budget gauges from one read-only snapshot. `OTEL_EXPORTER_OTLP_ENDPOINT` turns on one trace per claimed job (`queue.claim`, `provider.generate`, `queue.finish`) carrying only IDs, model, outcome and charge. The `observability` Compose profile starts Prometheus, a provisioned Grafana dashboard and Jaeger, all on loopback. [Setup](docs/operations.md#observability)

## Results in detail

**The second job exceeded the remaining budget.** In the [recorded demo](docs/operations.md#verification), the first job returned `fake: hello` and spent one of two units. The next job needed a two-unit reservation, so the worker declined it with reason `budget`.

In a [separate local Ollama run](STATUS.md#live-observations), identical submissions returned job ID 1 before and after generation. The next poll claimed no work.

### Observability (real PostgreSQL, fake provider)

![Grafana dashboard: queue depth, budget spent rising toward capacity, about 2.5 settlements per second, p50 30 ms and p95 48 ms attempt duration, zero expired leases, stale completions and reconnects.](docs/media/grafana-dashboard.png)

**Monitoring agreed with the database.** In a [smoke run](scripts/observability_smoke.py), 397 synthetic jobs were submitted one at a time through the CLI over about 150 seconds, against a 400-unit budget. PostgreSQL recorded 397 succeeded jobs and 397 units spent. Prometheus counted 397 settlements, and Jaeger held 397 job traces.

**Tracing cost under a millisecond per job.** A [benchmark](scripts/bench_observability.py) timed 1,000 claim-to-settle cycles per configuration, interleaved over five rounds on one worker, with spans batch-exported to local Jaeger ([raw output](docs/evidence/observability-bench.json)).

| Configuration | Median | p95 | Median vs off |
| --- | ---: | ---: | ---: |
| Off (default) | 26.49 ms | 46.62 ms | — |
| Metrics | 26.35 ms | 50.94 ms | −0.14 ms |
| Metrics + tracing | 27.12 ms | 47.05 ms | +0.63 ms |

This was a single run on one WSL2 machine, and the differences are within run-to-run noise.

### OpenAI-compatible provider

**Offline behaviour is tested, live latency is not yet measured.** The 30 tests in `tests/test_openai.py`, most against a local stub server, cover token charging, 429 requeue at zero cost, conservative charges for timeouts, 5xx and missing usage, truncation, redirects, oversized responses, refused configurations at zero cost, verified TLS for remote URLs, and that the API key never appears in the database, events, metrics or traces. **Live local run: 7 of 10 jobs succeeded.** The [live check](scripts/openai_live.py) sent 10 synthetic prompts to `qwen3.5:9b` through Ollama's OpenAI-compatible API (loopback, Windows transport, unbilled), with a 600-token ceiling per job ([raw output](docs/evidence/openai-live.json)). Successful jobs took 12.0–29.2 s, with a median of 23.4 s, and used 142 prompt and 1,236 completion tokens. The model's hidden reasoning counts as completion tokens, about 100–240 per short answer. The three failures each ran about 62 s and were charged the full 600 tokens, consistent with reasoning exhausting `max_tokens` (failure reasons are not stored). At Claude Haiku 5.5 list prices, the succeeded jobs' token counts would cost about **$0.00063**. That is an estimate only: tokenizers differ, and no paid API was called.

## Operations

The continuous worker emits JSON events on stderr, including each attempt's duration and charge, and resumes polling with backoff after connection failures. Ctrl-C or SIGTERM finishes the current job before exiting. `infer stats` shows queue depth, the oldest ready job and expired leases. If a completion arrives after lease expiry, PostgreSQL rejects it. Recovery charges the expired reservation and may repeat inference. [Settlement and retry rules](docs/operations.md)

## Limits

This is a CLI and worker for one trusted installation. There is no HTTP API or tenant isolation. PostgreSQL stores prompts and outputs in plaintext. Budget units are synthetic and do not represent tokens or money. Sustained load and database loss remain untested. The observability numbers cover only the fake provider. Each worker needs its own metrics port listed in `observability/prometheus.yml`.

## Next steps for production

- **Scaling:** PostgreSQL already coordinates any number of workers. Next, load-test many concurrent workers (sustained load is untested). A shared deployment would also need an authenticated HTTP API and tenant isolation, which this project leaves out of scope.
- **Monitoring:** metrics, traces and a Grafana dashboard exist. Next, add alerts on queue lag, expired leases and budget nearing its cap.
- **Cost:** hosted-API jobs are budgeted in tokens with an estimated USD figure. Next, add per-tenant budgets and encrypt prompts and outputs at rest.

## Design decisions

- **Reserve before generation.** One transaction claims the job and reserves its ceiling. The worker calls the provider after committing, so inference holds no database lock.
- **Reject late results.** A generation number and lease deadline protect the stored result. A retry can still repeat provider work after a crash.
- **Recover on polling.** An eligible failed attempt requeues with backoff. Workers must keep polling for recovery to progress. [Execution and accounting](docs/operations.md#execution-and-accounting).
