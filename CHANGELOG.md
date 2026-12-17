# Changelog

Dates are commit dates. Evidence is in [STATUS.md](STATUS.md) and [docs/operations.md](docs/operations.md).

## Planned (not started)

- Load test with many concurrent workers and report throughput and lease-expiry behavior.

## 2026-12-17

- Optional Prometheus worker metrics, queue exporter and Grafana dashboard.
- Optional OpenTelemetry tracing, one trace per job.
- Observability smoke run: 397 jobs agreed across PostgreSQL, Prometheus and Jaeger.
- OpenAI-compatible provider with token budgeting and estimated USD cost; refuses cloud-proxied models on loopback endpoints.

## 2026-12-15

- Reject truncated generations, cap prompt size, add `infer stats`, stop workers gracefully.

## 2026-12-14

- Charge successful local jobs; worker polling recovers after database failures.

## 2026-12-13

- Opt-in Windows loopback Ollama; call metrics fenced with job settlement.
- Reject incomplete fixed-length responses; documented schema upgrade and live validation.

## 2026-12-12

- First version: PostgreSQL schema, fenced claims, reservation reconciliation under contention.
- Deadline-bound jobs via CLI; tests for crash recovery and privacy; offline CI.
