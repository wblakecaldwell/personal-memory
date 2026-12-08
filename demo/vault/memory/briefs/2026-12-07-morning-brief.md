# Morning Brief — 2026-12-07

## Highlights
- **beacon-cli**: WAL mode migration cut p99 write latency by 7x; next logical step is the `/metrics` Prometheus exporter for v0.5.
- **papertrail**: RSS/Atom generation is complete; incremental mtime caching is the last open loop before publishing the Q4 essays.
- **homelab-net**: Borg backup checks are green; WireGuard key rotation is still queued in `open-loops.md`.

## Suggested Focus Today
1. Prototype the `beacon-cli --prometheus` flag and add unit tests for counter/histogram formatting.
2. Run the FTS5 tokenizer benchmark against 50k chunks to confirm whether `porter` improves recall on pluralized terms.
