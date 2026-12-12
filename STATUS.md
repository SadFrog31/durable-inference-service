# Handoff

All four milestones implemented. A fresh checkout passed Ruff, 17 PostgreSQL
and provider tests, and the CLI demo with cached dependencies offline.
See README.md for commands and measurements. Docker and loopback checks
needed access outside the restricted sandbox.

Use the fake provider for a zero-cost demonstration. Ollama is opt-in and
tested with mocked HTTP only. Confirm a trusted isolated daemon before use.
The development database persists in a Compose volume. Run continuous workers
for recovery. One attempt is the default, so request two or more for retries.

The budget is synthetic. Unknown outcomes consume the reservation and may
duplicate execution on retry. For larger workloads, measure claim contention
and ledger growth. Before handling sensitive production traffic, address
access control, storage protection and retention.
