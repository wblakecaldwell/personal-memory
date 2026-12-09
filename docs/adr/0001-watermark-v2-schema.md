# Structured v2 Session Checkpoint Schema with Namespaced Session Keys

To support multiple **Transcript Sources** (Antigravity, Claude Code, Codex) without re-processing hundreds of existing Antigravity sessions or risking ID collisions, `watermark.json` will store **Session Checkpoints** in a versioned v2 structure (`{"version": 2, "initialized_sources": [...], "sessions": {"<source>:<id>": <cursor>}}`) with automatic, lossless migration from legacy flat v1 `{ "<uuid>": <step> }` files on first read/write.

## Considered Options

- **Keep flat JSON with unprefixed Antigravity keys**: Simpler file shape, but cannot distinguish a newly enabled **Transcript Source** that has never been initialized from one that legitimately has zero **Sessions** yet, and leaves legacy unprefixed keys inconsistent with new namespaced **Session Keys**.

## Consequences

- Existing v1 flat files migrate in place to `antigravity:<uuid>` with `initialized_sources: ["antigravity"]`, preserving all prior Antigravity checkpoints across upgrades.
- `memory_web.py` must read both v2 and legacy v1/demo formats (fixing the existing mismatch where flat v1 files displayed as `0` sessions).
