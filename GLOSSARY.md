# Personal Memory

A local-first memory system that distills conversations into durable notes, tracks unfinished commitments, and verifies when those commitments are complete.

## Language

**Memory Vault**:
The private, human-readable collection of durable notes, logs, and **Open Loops** that serves as the source of truth.
_Avoid_: Memory repo, knowledge base, notes folder

**Runtime State**:
Machine-local, unversioned operational data derived from the **Memory Vault**, including search indexes, evaluation history, and **Deterministic Probe** results.
_Avoid_: Cache, scratch DB, metadata store

### Open-Loop Evaluation

**Open Loop**:
An unfinished task, commitment, or follow-up tracked in the **Memory Vault** until it is resolved.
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
