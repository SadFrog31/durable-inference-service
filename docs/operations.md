# Running and verifying the queue

## Run locally

Use Linux, Python 3.12, uv and Docker Compose v2. From the repository root
in Bash, start a development database and install the locked environment.

```bash
docker compose up -d --wait
export DATABASE_URL="postgresql://postgres:local-dev-only@$(docker compose port db 5432)/postgres"
uv sync --locked
source .venv/bin/activate
infer init --budget 10
printf 'hello' | infer submit example --ceiling 2 --max-attempts 2 --timeout-seconds 10
infer worker --once
infer show 1
infer balance
```

Use the returned numeric ID in place of 1 on an existing database.
Repeat the same submit command for the same ID. Changing any input, including
stdin whitespace, under that key is an error. Use a fresh key for a new job. Prompts may be up to 1 MiB of UTF-8; larger
input is rejected before anything is stored.
Run `infer worker` in one or more processes for continuous polling.
`--once` polls once and can return before a retry becomes eligible.
Use `infer cancel 1` for queued or running work. `infer stats` prints job counts
by state, ready jobs, the age of the oldest ready job, leases that expired
without recovery yet, and the balance. It never includes prompts or outputs.
Stop a continuous worker with Ctrl-C or SIGTERM: it finishes and settles the
current job, then exits. A second signal stops it at once, and the lease
expires and is recovered as usual. Terminal jobs stay terminal.
`infer init` accepts the same capacity on repeat. There is no reset or refill.
`docker compose stop` stops the database and preserves its named volume.
Refresh DATABASE_URL after port changes.

### Optional local Ollama

The [Ollama local API can serve cloud models](https://docs.ollama.com/cloud).
Use a trusted, network-isolated daemon on 127.0.0.1:11434 with
[OLLAMA_NO_CLOUD=1 set on the server](https://docs.ollama.com/faq)
and an already installed local qwen2.5:0.5b (CLI default) or qwen3.5:9b model. Only then enable each
worker that consumes this queue.

```bash
printf 'Say hello' | infer submit local-example --provider ollama --model qwen2.5:0.5b --timeout-seconds 120
INFER_LOCAL_OLLAMA=1 infer worker --once
```

For Windows Ollama from WSL, set `INFER_OLLAMA_TRANSPORT=windows` on
the worker alongside `INFER_LOCAL_OLLAMA=1`. Use a trusted Windows
`curl.exe` on PATH. The worker disables curl configuration, passes JSON on
stdin and checks for HTTP 200. The default `direct` transport uses Linux
loopback. Neither transport tries the other. Both limit each response to
1 MiB and share one job deadline across model inspection and generation.

To reproduce the **live** synthetic check from the repository root with
the disposable DATABASE_URL above, run

```bash
INFER_LOCAL_OLLAMA=1 INFER_OLLAMA_TRANSPORT=windows uv run --locked python scripts/demo.py --live
```

This separate opt-in check uses qwen3.5:9b with thinking disabled and a
180-second timeout. It creates a temporary schema, checks the exact synthetic
answer, repeats submission before and after generation, checks the next poll
and balance, then drops the schema. It prints counts and timings only alongside
job ID, model and balance. Model output may vary. CI runs the fake demo only.

**Upgrade** existing databases by stopping workers and rerunning
`infer init --budget N` with the original capacity before restarting them.
This adds nullable `attempts.metadata` without backfilling past calls.
`infer show ID` includes available prompt and generation token counts,
load, prompt evaluation, generation and total durations in nanoseconds,
and recognized stop reasons on successful Ollama attempts. A generation
that stops because of a length limit (`done_reason` length) is truncated,
so it settles as an error, is charged its full reservation and is not
retried or stored. The worker
validates the returned model against the job and discards context arrays,
thinking text and raw provider errors.

The client ignores proxy and host overrides, rejects redirects, requires
a nonempty model_info object from /api/show and rejects remote markers before sending
the prompt to /api/generate. Missing opt-in or an unlisted model fails
closed. The flag is operator confirmation. The client cannot verify daemon
isolation, prevent a model swap or control what a compromised daemon does.
No automatic pulls. Keep PostgreSQL local too. Compose uses a public dev
password and loopback binding. Prompts and outputs persist in plaintext,
and show includes output that may repeat the prompt. No tenant isolation,
retention policy, encrypted storage or authentication layer is provided.

## Observability

Everything here is optional. Without the variables below, the worker and CLI
behave as before and never import the Prometheus or OpenTelemetry libraries.

```bash
uv sync --locked --extra observability
docker compose --profile observability up -d --wait   # Prometheus, Grafana, Jaeger
infer exporter --port 9101 &                          # queue and budget gauges
INFER_METRICS_PORT=9102 \
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 infer worker
python scripts/observability_smoke.py                 # end-to-end check, fake jobs
```

Open Grafana at http://127.0.0.1:3000 (dashboard *Durable Inference*,
anonymous read-only access) and Jaeger at http://127.0.0.1:16686. All services
bind to loopback. Prometheus and Grafana use host networking, so this profile
needs a Linux Docker Engine. Prometheus scrapes ports 9101 and 9102. Give each
additional worker its own port and add it to `observability/prometheus.yml`.

- Worker metrics: `infer_claims_total`, `infer_settled_total{outcome}`,
  `infer_stale_completions_total{outcome}`, `infer_attempt_duration_seconds`,
  `infer_charged_units_total`, `infer_database_unavailable_total`. They are
  derived from the stderr events, so logs and metrics match.
- Exporter gauges: `infer_jobs{state}`, `infer_ready_jobs`,
  `infer_oldest_ready_seconds` (0 when nothing is ready), `infer_expired_leases`,
  `infer_budget_{capacity,spent,held}_units`. It runs one read-only
  `infer stats` snapshot per scrape.
- Traces: one per claimed job; idle polls emit nothing. Spans carry job ID,
  generation, provider, model, outcome, acceptance and charge. Errors record the
  exception type only, because messages could contain prompt text. A test
  enforces this.

Grafana does not provision a Jaeger datasource: Grafana 13's Jaeger plugin
calls legacy `/api` routes that Jaeger 2.23 no longer serves.

## OpenAI-compatible provider

`--provider openai` sends one Chat Completions request per attempt to the
endpoint in worker configuration (see `.env.example`):

| Variable | Default | Notes |
| --- | --- | --- |
| `INFER_OPENAI_BASE_URL` | `http://127.0.0.1:11434/v1` | Remote URLs must be HTTPS; no credentials or query in the URL |
| `INFER_OPENAI_API_KEY` | unset | Required for remote URLs; sent only as a Bearer header |
| `INFER_OPENAI_TRANSPORT` | `direct` | `windows` uses curl.exe to reach Windows loopback from WSL; loopback and keyless only |
| `INFER_PRICES_FILE` | packaged `prices.json` | USD per million tokens, for estimates |

The job's `--ceiling` is its token limit. Submission rejects a ceiling that
can't cover a conservative prompt bound (one token per UTF-8 byte plus 32), and
the request's `max_tokens` is what remains. Settlement:

- Success charges `usage.total_tokens`. If usage is missing, the full ceiling
  is charged. Usage above the ceiling is capped and flagged in metadata.
- `finish_reason: length` is an error and is never stored. Models with hidden
  reasoning spend completion tokens on it, so leave headroom in the ceiling.
- 429 and connection refused requeue at zero cost. A timeout is charged in full
  and retried within the attempt cap. Other non-200 responses, including
  redirects (never followed), fail with the full charge.
- A configuration refusal (remote HTTP, missing key, bad transport, or a
  `*-cloud` model on a loopback endpoint, which Ollama would proxy remotely) happens
  before any request and costs nothing.

Attempt metadata records token counts, finish reason, served model, endpoint
kind (`loopback` or `remote`) and `estimated_cost_usd` for priced models. The
`infer_estimated_cost_usd_total` metric and its Grafana panel sum those
estimates. They are not billing data. Budget units are tokens for this
provider, so one installation should use one provider family.

Free live check (needs Ollama running and the model installed):

```bash
INFER_LOCAL_OLLAMA=1 INFER_OPENAI_TRANSPORT=windows \
  python scripts/openai_live.py --model qwen3.5:9b --jobs 10
```

## Execution and accounting

- Submission inserts a unique key and immutable request. A claim locks the
  singleton budget row, reaps up to 100 expired leases, selects eligible work
  with FOR UPDATE SKIP LOCKED, increments generation and inserts an attempt.
  The transaction commits before generation. The queue explicitly uses READ COMMITTED
  for writes so waiting claimants see committed holds and duplicate inserts
  see the winning request. Inspection uses a repeatable snapshot.
- Every unfinished attempt holds its ceiling. A claim requires spent + held +
  ceiling <= capacity. Temporary contention leaves work queued. If even
  releasing all holds cannot help, the job fails with reason budget.
  This failure is terminal and quiet. It creates no new attempt row (a job that
  never ran has none) and no worker event. More budget later does not revive the
  job, and resubmitting the identical request under its key returns the failed
  job, so use a new key to try again.
  Settlement atomically replaces a hold with a charge between zero and its
  ceiling. Fake success costs min(1, ceiling). Each successful Ollama
  attempt costs one synthetic unit. Ollama requires a ceiling of at least
  one. Previously queued zero-ceiling Ollama jobs fail before inference.
  Existing charges remain unchanged. These units do not measure tokens or currency.
- The worker uses a main-thread Unix alarm (1–3600 seconds, default 30).
  The fixed lease adds five seconds for settlement. No renewal. The database
  checks state, generation and server time under the job lock before accepting
  completion. If the attempt update blocks past expiry, the final job update
  rejects the completion and rolls back its charge. Cancellation takes the
  same lock and invalidates running work.
- Default one attempt. Opt into up to ten total attempts. Connection refusal
  costs zero. Refusal, timeout and expiry can retry after 1, 2, 4, … seconds
  capped at 60. Other handled provider errors fail immediately. Running
  cancellation, errors, timeouts and expired attempts consume the entire
  hold conservatively, even if execution never began. Queued cancellation
  incurs no new cost. Polling drives recovery. Continuous workers open fresh connections after
  operational or interface errors with exponential delays from 250 ms to
  15 seconds. They resume polling without resubmitting a result whose commit
  is uncertain. Single polls propagate database errors. Persistent configuration
  failures may require operator intervention. JSON events on stderr include
  claim and settlement IDs, stale completions, database retry delays, worker
  stop requests and, per attempt, `duration_ms` and the units `charged` when
  the settlement was accepted.
  Events omit prompts, responses, keys, connection strings and error text.
- A crash after execution but before commit leaves the outcome unknown.
  Cancellation and timeouts cannot recall work already sent. A retry restarts
  generation from the original input and may overlap or duplicate execution.
  Fencing protects database results only. A future billed adapter could incur
  duplicate charges and would need enforceable per-call bounds and usage
  reconciliation. No token continuation or exactly-once execution.
- One generation step needs only one database transaction boundary for
  reservations and claims. Temporal would add an orchestration service for
  this small workflow. A routing gateway alone would still require durable
  job state and atomic accounting. The tradeoffs are serialized claims,
  scanning attempt history for balances and no general workflow engine.

## Verification

With the development DATABASE_URL exported, run `bash scripts/check.sh`.
Use a disposable database with schema creation privileges. Tests and demo
create and drop uniquely named schemas. CI provisions PostgreSQL and installs
locked dependencies online first. Checks then run with uv offline and no
model downloads, external inference or provider credentials. This assumes a
warm uv cache and local PostgreSQL. There is no CI network firewall.

During the earlier audit on Python 3.12.3, uv 0.11.29 and
PostgreSQL 17.9, Ruff passed and pytest reported **27 passed in 12.22 s**.
The process test killed a worker during a blocked provider call, waited
through real expiry and backoff, then observed expired and succeeded
attempts costing three units together. Other tests advance database timestamps
for fencing and retry cases. Eight competing claims with four-unit ceilings
held eight of ten units. The installed CLI demo printed

```json
{"result": "fake: hello", "second": "budget", "capacity": 2, "spent": 1, "held": 0}
```

### Audit of 936816a

The original thread-pool tests used PostgreSQL but did not guarantee overlap.
The contention tests now hold specific row locks and observe blocked sessions
through pg_locks and pg_blocking_pids. The audit reproduced three issues.

- A worker that could finalize after its attempt update waited past expiry.
  The fixed transaction leaves the full hold for recovery.
- Duplicate submission serialization failures and 12 units reserved against
  a 10-unit cap with a nondefault REPEATABLE READ database setting. Under
  the same conditions only six units are now held.
- Non-object model metadata that allowed the client to send a prompt to the
  loopback daemon. Malformed strings and lists now stop before generation.

Additional races cover cancellation versus completion, uncommitted refunds,
competing recovery polls and stale failures after retry. HTTP and socket
tests cover routing, including refused connections. The live loopback
endpoint refused the version probe during this audit. The later Windows loopback check is recorded in
[STATUS.md](../STATUS.md). No networking changes or model downloads were made.
Database loss, sustained load and host power failure were not tested.
See [the specification](../SPEC.md) for milestones and acceptance criteria.

The direct transport rejects short Content-Length responses even when their JSON parses. Truncated transfers fail through the provider error path and retain the conservative synthetic charge. Run the transport checks without a server using `uv run pytest -q tests/test_worker.py -k 'native_framing or short_generation'`.
