# OpenAI-compatible provider

`--provider openai` calls one OpenAI-compatible Chat Completions endpoint,
defaulting to local Ollama's `/v1`. A hosted API needs only a base URL and key
in the environment. Budget units are tokens for this provider. Estimated USD
comes from a cited price table (Claude Haiku 5.5, retrieved 2026-12-17).
`bash scripts/check.sh` passed with 110 tests against real PostgreSQL 17.9
(mocked provider via a local stub server). Live check against local
Ollama (`qwen3.5:9b`, `/v1`, Windows transport): 7/10 succeeded, median 23.4 s;
3 hit the 600-token ceiling after ~62 s (see README). No paid API was called.

# Observability update

Optional Prometheus metrics (`INFER_METRICS_PORT`), an `infer exporter` for
queue and budget gauges, OpenTelemetry job traces (`OTEL_EXPORTER_OTLP_ENDPOINT`)
and an `observability` Compose profile (Prometheus, provisioned Grafana, Jaeger)
were added. They are off by default and installed as the `observability` extra.
With real PostgreSQL 17.9 and the fake provider, `bash scripts/check.sh` passed
with 71 tests. `scripts/observability_smoke.py` ran 397 jobs, and PostgreSQL,
Prometheus and Jaeger each counted 397. The overhead benchmark is in the README.
No live Ollama run was repeated. CI now installs the extra before the offline checks.
[Hosted CI](https://github.com/SadFrog31/durable-inference-service/actions/runs/50014867484)
passed on 1ed1004 with 71 tests.

# Operations update

Truncated Ollama generations (`done_reason` length) now settle as errors
instead of stored results. Prompts above 1 MiB are rejected at submission.
Worker events report `duration_ms` and accepted charges, `infer stats`
reports queue depth, lag and expired leases, and Ctrl-C or SIGTERM lets a
continuous worker settle its current job before exiting.

Against disposable PostgreSQL 17.9, `bash scripts/check.sh` passed before
these changes (48 tests), confirming the revised settlement in the worker
update below. The new tests include a spawned worker that receives SIGTERM
mid-job and settles it. [Hosted CI](https://github.com/SadFrog31/durable-inference-service/actions/runs/49501564535)
passed on fcf19a7 with a PostgreSQL service. No live Ollama run was repeated.

# Current worker

Successful Ollama calls now consume one synthetic unit. The historical
balance below predates this change. Local checks covered the provider,
redacted JSON events, stale completions and reconnect delays using mocks.
The revised database settlement has since passed against disposable
PostgreSQL (see above). The live demo still needs local Ollama.

# Live Ollama validation

A clean local clone of cb8101d passed `bash scripts/check.sh` with a fresh
virtual environment, cached locked dependencies, Python 3.12.3, uv 0.11.29
and disposable PostgreSQL. Ruff formatting and lint passed, 37 tests passed
in 13.56 seconds and the fake CLI demo passed. The separate live check in
[README.md](README.md) also passed. The clone remained clean.

## Live observations

Windows curl from WSL reached 127.0.0.1:11434. The installed qwen3.5:9b
tag reported digest prefix 56671c2ab938. The CLI observed job 1 queued
with no attempts, then succeeded with one attempt. A separate CLI process
read the exact synthetic answer 42 and the following attempt metadata.

| Metric | Value |
| --- | ---: |
| prompt_eval_count | 21 |
| eval_count | 3 |
| load_duration (ns) | 6192100 |
| prompt_eval_duration (ns) | 519748000 |
| eval_duration (ns) | 231850000 |
| total_duration (ns) | 761490700 |
| done_reason | stop |

Identical submissions before and after generation returned ID 1. The next
poll claimed nothing and the saved record was unchanged. Capacity was 2,
spent 0 and held 0. The demo removed its temporary schema after inspection.

## Offline evidence and limits

Mocked curl with real PostgreSQL verified connection failure requeued at
zero cost, timeouts requeued at the full two units, and redirects, HTTP
errors, oversized replies, invalid metrics, model mismatch and invalid
database text failed at two units. All released the hold and saved neither
output nor metrics. A real PostgreSQL lock wait past expiry rolled back
the tentative metadata and charge. No daemon failures were induced.

Before upgrading, rerun init with the existing capacity as documented in
README.md. No network configuration or sibling project changed. The client
cannot prove daemon isolation or pin the model against swaps. Timeouts
cannot recall generation and retries may duplicate work. Accounting uses
synthetic units only. GitHub Actions runs offline checks without a live model.

## Native HTTP framing review

The native client now checks the declared length before and after the bounded read. Socket fixtures cover exact, oversized, short, chunked and close-delimited replies. A simulated short generation reaches error settlement with no cost override.

The restricted Codex review could not run the database and crash tests
because Docker socket access was denied and no disposable PostgreSQL
server was available.

### User verification of `7c32490`

The user later ran the checks in their Ubuntu/WSL terminal. All 45 tests
passed in 13.24 seconds against disposable PostgreSQL. Ruff lint and
formatting checks passed, as did the fake-provider database demo. The
user removed the separate Compose container, network and volume.

## Documentation review

The [operations guide](docs/operations.md) now holds the live demo,
database upgrade instructions and audit record. The README uses the
existing synthetic demo and accounting examples. Ruff and eight local
transport tests passed. No new PostgreSQL, Docker or model run.

## Audit batch 1 (2026-12-19)

Pinned both CI actions to commit SHAs and added a weekly github-actions dependabot.yml. Added tests/test_invariants.py: three fixed seeds (1, 7, 2026) of 60 random steps each (submit, duplicate and changed-input submit, claim, threaded claims, finish, cancel, lease expiry and late completion) against real PostgreSQL with synthetic prompts. Outcomes are injected directly; only claims run concurrently. The seed fixes the test's random choices, not the database's scheduling, so the trajectory can vary while the invariants must hold. After every step it checks spent + held <= capacity, held == holds of running jobs, reservations == ceilings, charged <= reserved, and terminal states never change. On `late` steps, and once more for every issued ticket at the end, a completion after lease expiry must be rejected. In scratch copies of the repo it failed for four injected faults: ignoring holds (seed 2026 only), reserving 0 on claim (all seeds), dropping the generation fence (seeds 1 and 2026) and dropping both lease-expiry guards (all seeds). Dropping only the check in finish() is not detected because the settlement SQL repeats it. bash scripts/check.sh passed against the Compose PostgreSQL: 117 tests. The test was written after reading src/, not red first. Not run: hosted CI, live Ollama, the OpenAI live check, the observability smoke and benchmark, load or database-loss testing, uv audit.
