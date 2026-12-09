# Personal Memory

A local-first personal memory system that distills durable knowledge from AI agent sessions into a private Markdown vault, tracks unfinished commitments, and verifies when those commitments are complete.

## Language

### Core Storage

**Memory Vault**:
The private, human-readable collection of durable notes, logs, and **Open Loops** (`~/.local/share/private-memory-vault/`) that serves as the source of truth.
_Avoid_: Memory repo, knowledge base, notes folder

**Runtime State**:
Machine-local, unversioned operational data derived from the **Memory Vault** (`~/.local/state/private-memory-vault/`), including search indexes (`vectors.db`), **Session Checkpoints** (`watermark.json`), evaluation history, and **Deterministic Probe** results.
_Avoid_: Cache, scratch DB, metadata store

### Transcript Ingestion & Consolidation

**Transcript Source**:
An AI tool whose local interaction logs are ingested into personal memory (Antigravity, Claude Code, or Codex).
_Avoid_: Provider, client, backend, source

**Session**:
A single top-level, user-initiated interaction log recorded by a **Transcript Source**.
_Avoid_: Conversation, chat, thread, rollout

**Session Key**:
A globally unique, source-namespaced identifier (`<source>:<id>`) for a **Session** across all **Transcript Sources**.
_Avoid_: Conversation ID, conv_id, thread ID

**Session Checkpoint**:
The persisted high-water progress marker for a **Session** in `watermark.json`, recording the furthest point already processed by consolidation.
_Avoid_: Watermark, offset, cursor

**History Lookback**:
An optional window in days (`MEMORY_HISTORY_LOOKBACK_DAYS`) that caps how far back past **Sessions** are ingested when a **Transcript Source** is first initialized; when unset, all available history is eligible.
_Avoid_: Backfill window, seed days, watermark days

**Consolidation Runner**:
A non-interactive AI agent CLI invoked to distill new **Session** deltas into the **Memory Vault** (`agentapi`, `claude`, or `codex`).
_Avoid_: Dispatcher, LLM backend, sidecar

### Open-Loop Evaluation

**Open Loop**:
An unfinished task, commitment, or follow-up tracked in `memory/open-loops.md` inside the **Memory Vault** until it is resolved.
_Avoid_: Todo, ticket, action item, task

**Sweep**:
A scheduled or on-demand evaluation pass that inspects every active **Open Loop** against objective checks and recent activity.
_Avoid_: Sync, scan, cron run, check

**Deterministic Probe**:
A read-only, objective check attached to an **Open Loop** that can verify completion with certainty without asking the user.
_Avoid_: Verifier script, rule, validator, hook

**Baseline Snapshot**:
The initial state recorded in **Runtime State** when a **Deterministic Probe** is first bound to an **Open Loop**, used to confirm a real change occurred before allowing **Auto-Closed**.
_Avoid_: Initial state, checkpoint, precondition

**Auto-Closed**:
An **Open Loop** that a **Sweep** closed automatically because its **Deterministic Probe** passed with certainty against its **Baseline Snapshot**.
_Avoid_: Verified done, silently closed, machine-closed

**Suggested Closure**:
An **Open Loop** that a **Sweep** believes is complete based on indirect evidence, held in a pending state until the user confirms or rejects it.
_Avoid_: Pending loop, heuristic match, maybe-done, candidate closure

**Snoozed**:
A **Suggested Closure** temporarily hidden from review until a future date or until new evidence arrives.
_Avoid_: Muted, deferred, ignored

**Review Session**:
An interactive conversation where the user and AI walk through recent **Auto-Closed** items and **Suggested Closures**, resolving or updating **Open Loops** together.
_Avoid_: Triage chat, loop standup, audit session
