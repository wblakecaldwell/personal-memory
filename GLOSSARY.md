# Personal Memory

A local-first personal memory system that distills durable knowledge from AI agent sessions into a private Markdown vault and searchable local index.

## Language

**Transcript Source**:
An AI tool whose local interaction logs are ingested into personal memory (such as Antigravity, Claude Code, or Codex).
_Avoid_: Provider, client, backend, source

**Session**:
A single top-level, user-initiated interaction log recorded by a **Transcript Source**.
_Avoid_: Conversation, chat, thread, rollout

**Session Key**:
A globally unique, source-namespaced identifier for a **Session** across all **Transcript Sources**.
_Avoid_: Conversation ID, conv_id, thread ID

**Session Checkpoint**:
The persisted high-water progress marker for a **Session**, recording the furthest point already processed by consolidation.
_Avoid_: Watermark, offset, cursor

**History Lookback**:
An optional window in days that caps how far back past **Sessions** are ingested when a **Transcript Source** is first initialized; when unset, all available history is eligible.
_Avoid_: Backfill window, seed days, watermark days

**Consolidation Runner**:
A non-interactive AI agent CLI invoked to distill new **Session** deltas into the private Markdown vault (such as Antigravity, Claude Code, or Codex).
_Avoid_: Dispatcher, LLM backend, sidecar
