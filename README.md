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

## Results

**The second job exceeded the remaining budget.** In the [recorded demo](docs/operations.md#verification), the first job returned `fake: hello` and spent one of two units. The next job needed a two-unit reservation, so the worker declined it with reason `budget`.

In a [separate local Ollama run](STATUS.md#live-observations), identical submissions returned job ID 1 before and after generation. The next poll claimed no work.

## Operations

The continuous worker emits JSON events on stderr, including each attempt's duration and charge, and resumes polling with backoff after connection failures. Ctrl-C or SIGTERM finishes the current job before exiting. `infer stats` shows queue depth, the oldest ready job and expired leases. If a completion arrives after lease expiry, PostgreSQL rejects it. Recovery charges the expired reservation and may repeat inference. [Settlement and retry rules](docs/operations.md)

## Limits

This is a CLI and worker for one trusted installation. There is no HTTP API or tenant isolation. PostgreSQL stores prompts and outputs in plaintext. Budget units are synthetic and do not represent tokens or money. Sustained load and database loss remain untested.

## Design decisions

- **Reserve before generation.** One transaction claims the job and reserves its ceiling. The worker calls the provider after committing, so inference holds no database lock.
- **Reject late results.** A generation number and lease deadline protect the stored result. A retry can still repeat provider work after a crash.
- **Recover on polling.** An eligible failed attempt requeues with backoff. Workers must keep polling for recovery to progress. [Execution and accounting](docs/operations.md#execution-and-accounting).
