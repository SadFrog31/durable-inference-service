# Durable Inference Service

Submit local inference jobs through a CLI and let PostgreSQL coordinate polling workers, retries and a shared synthetic budget. A successful Ollama call costs one unit regardless of its length. PostgreSQL stores prompts and outputs in plaintext.

![The worker leases a queued job and reserves its budget. Eligible failures return to the queue. Settlement replaces the attempt’s reservation with a charge.](docs/media/overview.svg)

## Quick start

Use Linux, Python 3.12, uv and Docker Compose v2. This demo creates a temporary schema in the development database and uses the built-in echo provider.

```bash
docker compose up -d --wait
port=$(docker compose port db 5432)
export DATABASE_URL="postgresql://postgres:local-dev-only@$port/postgres"
uv sync --locked
uv run --locked python scripts/demo.py
docker compose stop
```

The [operations guide](docs/operations.md) covers individual CLI commands, upgrades and optional local Ollama setup.

## Architecture

```text
infer submit ──► PostgreSQL (jobs, attempts, budget) ◄── infer worker ×N ──► provider (fake | local Ollama)
                        ▲                                   │ optional: /metrics :9102, OTLP traces
                        │ one stats snapshot per scrape     ▼
                  infer exporter :9101 ──► Prometheus :9090 ──► Grafana :3000      Jaeger :16686
```

PostgreSQL is the only coordinator. Workers claim a job and reserve its ceiling in one transaction, call the provider after commit, then settle with a fenced update. Observability is optional and off by default. A worker started with `INFER_METRICS_PORT` serves counters and a duration histogram derived from the same JSON events it logs. `infer exporter` publishes queue depth, lag, expired leases and budget gauges from one read-only snapshot. `OTEL_EXPORTER_OTLP_ENDPOINT` turns on one trace per claimed job (`queue.claim`, `provider.generate`, `queue.finish`) carrying only IDs, model, outcome and charge. The `observability` Compose profile starts Prometheus, a provisioned Grafana dashboard and Jaeger, all on loopback. [Setup](docs/operations.md#observability)

## Results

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

This was a single run on one WSL2 machine, and the differences are within run-to-run noise. No live-model latency or dollar cost was measured: budget units are synthetic and no paid provider exists.

## Operations

The continuous worker emits JSON events on stderr, including each attempt's duration and charge, and resumes polling with backoff after connection failures. Ctrl-C or SIGTERM finishes the current job before exiting. `infer stats` shows queue depth, the oldest ready job and expired leases. If a completion arrives after lease expiry, PostgreSQL rejects it. Recovery charges the expired reservation and may repeat inference. [Settlement and retry rules](docs/operations.md)

## Limits

This is a CLI and worker for one trusted installation. There is no HTTP API or tenant isolation. PostgreSQL stores prompts and outputs in plaintext. Budget units are synthetic and do not represent tokens or money. Sustained load and database loss remain untested. The observability numbers cover only the fake provider. Each worker needs its own metrics port listed in `observability/prometheus.yml`.

## Design decisions

- **Reserve before generation.** One transaction claims the job and reserves its ceiling. The worker calls the provider after committing, so inference holds no database lock.
- **Reject late results.** A generation number and lease deadline protect the stored result. A retry can still repeat provider work after a crash.
- **Recover on polling.** An eligible failed attempt requeues with backoff. Workers must keep polling for recovery to progress. [Execution and accounting](docs/operations.md#execution-and-accounting).
