# Implementation plan and acceptance criteria

1. Bootstrap a locked Python 3.12 environment, Compose database and schema.
   Apply schema twice and verify constraints in real PostgreSQL.
2. Implement submission, inspection, leasing and accounting. Race identical
   submissions and claims. Reject changed inputs for a key. Serialize budget
   holds and fence every completion against generation and database time.
3. Add a worker, fake and loopback Ollama providers and CLI. Exercise success,
   cancellation, process death, timeout, privacy and bounded retry offline.
4. Add offline CI and a reproducible demo. Run checks and demo from a clean
   checkout, record observations and limitations, review and push.

## Contract

One trusted installation shares one integer budget. A job goes from queued
to running to succeeded, failed or cancelled. An expired or explicitly
retryable attempt can return to queued within the immutable attempt cap.
Each claim reserves the maximum synthetic cost. Settlement releases the
hold and records actual cost, conservatively charging the maximum for
uncertain outcomes including running cancellations. Never exceed the cap.
A claim creates a numbered durable attempt. Only the current unexpired
claim can finish. Recovery is driven by polling and restarts generation.
A terminal result is durable. Keys identify the entire immutable request.

All requests are local-only. Support a deterministic fake and a fixed
loopback Ollama endpoint with local execution required. Never fail over.
No paid calls, token continuation or exactly-once execution guarantee.
