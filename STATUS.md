# Audit handoff

Audited 936816a against SPEC.md and README.md. Fixed lease expiry during
blocked settlement, duplicate submission failures and budget overbooking
under nondefault isolation, and malformed Ollama metadata acceptance.
No schema migration is required. Restart workers to load fixes.

The clean staged checkout passed Ruff, 27 tests in 12.22 seconds and the
CLI demo with cached dependencies offline. New PostgreSQL tests verify
overlapping transactions by observing lock waits. See README.md for
reproduction and findings.

The existing 127.0.0.1:11434 endpoint refused the probe. Live Ollama remains
unverified. No networking changes or paid calls were made. Client routing
tests cannot establish daemon isolation. Accounting covers synthetic units
only. Retries restart generation and can duplicate execution.
