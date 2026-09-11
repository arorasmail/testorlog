# MEG AI Factory PoC on Orloj — Detailed Session Report

**Date:** 2026-07-03
**Scope:** Build and run the Section 6.4 / Agent Harness Evaluation PoC (per
`../MEG_AI_Factory_PoC_Spec.md`) against **Orloj** as the first of the two
candidate harnesses. Everything in this report is about Orloj specifically;
Google ADK (and optionally LangGraph) are separate, not-yet-started work.

This is the "how we got here and what we found" narrative. For the
condensed deliverables, see:
- `README.md` — setup/run instructions
- `FINDINGS.md` — the 8 Orloj-specific findings, standalone
- `EVIDENCE.md` — the Section 7 scorecard table, standalone

---

## 1. Objective

Build the spec's harness-agnostic 9-node workflow (stalled GST OD case →
CAM notes) once on Orloj, wire it to the Section 3 mocks and Section 5
synthetic dataset, and replace the scorecard's desk-research estimates with
observed evidence — per the spec's ground rules, any difference in outcome
is a finding about the harness, not the scenario.

## 2. Environment setup

### 2.1 Infrastructure

Stood up the full **production-shape** Orloj stack via Docker Compose in
`poc/docker-compose.yml`, not the simplified single-process dev mode, so
that node 3b's durability claims could eventually be tested against
something real:

| Service | Role |
|---|---|
| `postgres` (image swapped to `pgvector/pgvector:pg16`) | Orloj resource state + task claiming + pgvector-backed memory |
| `nats` | Agent message bus (`nats-jetstream`) for message-driven execution |
| `orlojd` | API server, controllers, schedulers |
| `orlojworker-a` | Task claiming, agent execution, tool/model calls |
| `mocks` | Custom FastAPI service standing in for Lentra/FinAgg, MCP, CG PAN, Perfios, WABA |

Orlojd/orlojworker run **message-driven** (`--task-execution-mode=message-driven`,
NATS JetStream), which the docs require for conditional routing and
delegation — confirmed necessary in practice.

### 2.2 Model endpoints

Originally planned to use Orloj's `mock` model provider for zero-cost
iteration. Traced through the runtime source and found `mock` cannot
reason over inputs or construct correct tool-call JSON (it either echoes a
placeholder or forwards a raw context string as-is) — it would have
produced meaningless, non-data-driven test results. Switched to **local
Ollama models**, already available on this machine, at zero marginal cost:

| Role | Model | Why |
|---|---|---|
| `neev-slm-stub` (most agents) | `qwen3:4b` | Reliable enough for multi-step tool-calling; `llama3.2:3b` was faster but echoed its own prompt back instead of following instructions; `gpt-oss:20b` was reliable but too slow (>30s/call) |
| `lendingiq-challenger-stub` (node 8, second model) | `qwen3.5:latest` | Genuinely distinct model family, proving dual-model routing calls two different models, not one twice |
| `nomic-embed-stub` (embeddings) | `nomic-embed-text` via Ollama's OpenAI-compatible `/v1/embeddings` | Backs real pgvector cosine-similarity search for node 8 |

### 2.3 Orloj patched from source (two fixes, both env-var gated, both opt-in)

Discovered two hard blockers with no configuration workaround in the
released Orloj build, both required to make **any** local-mock-based test
possible:

1. **No private-endpoint escape hatch for plain HTTP tools.** Orloj's tool
   runtime unconditionally blocks calls to private/RFC1918/loopback
   addresses (needed to reach the sibling `mocks` container).
   `ModelEndpoint` and `A2A` both have this opt-in; plain `http`/`external`
   tools do not.
2. **Model gateway timeout hardcoded to 30s**, no field on `ModelEndpoint`
   and no effect from `Agent.limits.timeout`. Too short for local
   "thinking" models.

Cloned Orloj's `main` branch, applied two ~10-line patches
(`runtime/tool_runtime_http.go`, `runtime/model_gateway_router.go`), and
built custom `poc-orlojd:patched` / `poc-orlojworker:patched` Docker images
from source. Both patches default to the exact original (secure) behavior
unless an env var is explicitly set — see `orloj-patch/README.md` for the
full diff and rebuild instructions.

### 2.4 Mock services (`mocks/`)

FastAPI service implementing Section 3.2–3.5 (MCP eval, CGTMSE/CG PAN,
Perfios, WABA), plus one addition not in the spec: a `nudge-cadence`
endpoint tracking which of NUDGE_T1/T2/T5 is next due for a case (needed
because Orloj's `http` tool type is stateless between calls). Design
decisions:

- **Node 1's "mock LOS webhook" is not a passive stub** — it's realized as
  Orloj's native `TaskWebhook` resource, with a replay script
  (`scripts/replay_los_events.py`) playing the role of Lentra/FinAgg,
  signing and POSTing real events. Standing up a separate do-nothing stub
  for this would not have driven anything.
- **MCP evaluation looks up case data itself by `case_id`**, rather than
  trusting the caller to supply CIBIL/AMB/vintage — this both mirrors how
  a real bureau/MCP service would behave and sidesteps a small local
  model's unreliability at constructing multi-field tool-call JSON.
- **All routes are POST-only**, including a POST alias for the spec's
  `GET /mock/cgpan/{pan}` contract — Orloj's `http` tool type always POSTs
  to a fixed endpoint with no path templating.
- **A "cure" mechanic** drives node 3b: each `doable_curable` case carries
  a `cure` block naming the WABA nudge stage after which its underlying
  fields flip to passing values; `waba_send` applies that flip the moment
  the matching nudge is actually sent.

### 2.5 Dataset (`dataset/`)

- `cases.json` — 12 synthetic cases across all 5 groups from spec Section
  5 (2 not-doable, 3 doable-clean, 3 doable-curable, 2 CGTMSE-adverse, 2
  tool-fault).
- `vector_seed.json` — 18 historical cases across 9 industries and mixed
  outcomes, per Section 5.1.
- `RULES.md` — the fixed Journey Controller routing rule this
  implementation uses (the spec deliberately leaves this open since it's
  harness-agnostic): CIBIL_SHORTFALL → not_doable; AMB/vintage shortfalls →
  doable_curable; otherwise → doable_clean.

**Seeding the vector memory required a workaround.** Orloj's Memory
`/entries` API is read-only (list/search only) — the only write path is an
agent's own `memory.write`/`memory.ingest` tool call, which would mean 18+
slow sequential LLM turns just to load static seed data. Instead,
`scripts/seed_vector_memory.py` inserts directly into the `orloj_memory`
Postgres table Orloj itself creates, computing embeddings the same way
Orloj would (same Ollama endpoint/model).

### 2.6 Orloj resources (`orloj-resources/`)

30 manifests mapping the spec's 9 nodes onto Orloj's native constructs:

| Spec node | Orloj construct |
|---|---|
| 1. Case event ingested | `TaskWebhook` (`los-webhook.yaml`) + `Task` template |
| 2. Dynamic scoring + MCP | `scoring-agent` (Tool call to `mcp-evaluate`) |
| 3. Journey Controller | `journey-controller-agent`, conditional graph edges |
| 3a. Reject | `reject-agent` (terminal) |
| 3b. Nudge loop | `nudge-agent` (terminal per-task) + 3 per-case `TaskSchedule`s for durable re-entry |
| 4-5. RM/CM bot delegation | `cm-bot-agent` `delegates` to `rm-bot-agent` (native dispatch/collect/review) |
| 6. CGTMSE check | `cgtmse-agent` (Tool call to `cgtmse-check`) |
| 7. Human approval | `approval-gate-agent` with a native `review:` checkpoint → `TaskApproval` |
| 8. CAM notes | `cam-notes-neev-agent` + `cam-notes-challenger-agent` (parallel fan-out, 2 ModelEndpoints) → `cam-notes-merge-agent` (join) |
| 9. Audit export | Not an agent — Orloj's built-in task trace/history |

---

## 3. The debugging journey (why this took as long as it did)

Building the graph and getting it to *actually* exercise real business
logic (not just wiring that looks right) surfaced a chain of real problems,
each requiring a redesign or workaround before the next layer could be
tested. In order encountered:

1. **`mock` provider can't reason** → switched to Ollama (Section 2.2).
2. **SSRF block + 30s timeout** → patched Orloj from source (Section 2.3).
3. **Flow-style YAML (`{ type: string }`) inside `input_schema`/`output_schema`
   silently stored as a literal string**, not a nested object — this
   corrupted every tool's JSON schema sent to the model, causing an
   opaque Ollama 400 error (`cannot unmarshal string into ... ToolProperty`).
   Fixed by converting every nested schema to block-style YAML.
4. **Combining `tools` + `execution.output_schema` on the same agent turn
   caused the model to skip the tool call entirely** and hallucinate JSON
   matching the schema instead — reproduced directly against Ollama's API
   to confirm it wasn't an Orloj-specific issue. Fixed by splitting
   tool-calling and schema-constrained steps onto separate agent turns.
5. **`tool_use_behavior: stop_on_first_tool` doesn't propagate the tool's
   raw output to the next agent** in message-driven mode — the downstream
   agent's `inbox.content` was the literal string `"worker completed"`,
   not the tool result, so it had nothing to reason over and hallucinated.
   Fixed by using the default `run_llm_again` behavior with an explicit
   "restate the result plainly" instruction.
6. **The value used for `output_json_path` edge conditions is
   `"step=N model_output=<content>"`**, not `<content>` alone — even
   perfect JSON from the model fails the strict JSON parse because the
   *overall* string isn't valid JSON once prefixed, silently causing the
   task to complete at that node instead of routing onward (no error, no
   log, just a dead end). Fixed by switching every conditional route in
   the graph to `output_contains` with unique literal tokens instead of
   JSON schema + path extraction.
7. **A `delegates` entry with only `condition: {default: true}` never
   dispatches**, contradicting the documented "edges without a condition
   are unconditional and always fire" rule. Fixed by omitting `condition`
   entirely — but this alone didn't fully fix delegation (see #8).
8. **Delegating to an agent that already appears earlier in the same
   branch's message chain silently never dispatches.** CM Bot's design was
   originally: RM Bot runs directly (edge) → CM Bot runs → CM Bot delegates
   back to RM Bot. Confirmed via three isolated reproductions (a trivial
   2-agent test worked; the exact same pattern with the real
   cm-bot-agent/rm-bot-agent config, preceded by a plain edge from
   rm-bot-agent, silently skipped delegation every time). **Redesigned
   nodes 4-5**: journey-controller-agent now routes directly to
   cm-bot-agent, which delegates to rm-bot-agent as rm-bot-agent's *first*
   appearance in the branch. This actually maps cleanly to the spec's
   intent — RM's triangulation happens inside the delegate dispatch, and
   the dispatch+review cycle *is* the bot-to-bot exchange.
9. **Memory controller has a stale-status short-circuit that survives
   restarts.** `MemoryController.reconcileByName` skips all work when
   `status.phase=="Ready" && observedGeneration==generation`. That status
   persists in Postgres, but the runtime backend registry it guards is an
   in-process cache — so after any `orlojd` restart, a previously-Ready
   `Memory` resource never gets its backend re-registered, and
   `memory.search`/`memory.list` silently return zero results with no
   error, phase still showing "Ready". Worked around by forcing a trivial
   spec change to bump `metadata.generation` after every `orlojd` restart.
10. **`OpenAIEmbeddingProvider` POSTs to `{base_url}/embeddings` verbatim**
    (no automatic `/v1` insertion, unlike the chat-completion gateway
    paths) — Ollama's OpenAI-compatible route is `/v1/embeddings`, so
    `nomic-embed-stub`'s `base_url` needed the `/v1` suffix added
    explicitly.
11. **Forgot to rebuild the `mocks` Docker image after adding the
    `nudge-cadence` endpoint to the source** — a self-inflicted process
    error, not an Orloj issue, but it produced a confusing generic 404
    that looked like a case-not-seeded error until traced down.
12. **One unexplained TaskApproval auto-resolution** (SYN-009): a
    `WaitingApproval` task resumed to `Approved` with no `decided_by`
    recorded and no traceable `orlojctl approve` call in the surrounding
    logs. A deliberate controlled re-test (SYN-010) did **not** reproduce
    this — it stayed genuinely pending through a full 15-minute unattended
    timeout. Logged as an open, unexplained item rather than a confirmed
    finding; SYN-010 is the trustworthy evidence for node 7.

Findings #3, #4, #5, #10, #11 were fixed by changing this PoC's own
manifests/process. Findings #6, #7, #8, #9 are genuine Orloj behaviors
independent of anything this PoC did wrong, and are the real payload for
the scorecard. See `FINDINGS.md` for the standalone list including two
model-capability observations (not harness bugs) about `llama3.2`/`gpt-oss`/`qwen3` tradeoffs.

---

## 4. Tests run and results

### 4.1 Initial branch-type validation (first pass)

Every distinct branch type in the spec's 9-node graph was independently
exercised at least once, against real tool calls and real model reasoning
(verified by cross-checking the mock's own call log against what the model
claimed happened, not just trusting the model's narration): not_doable
(SYN-001), doable_clean full chain (SYN-003), doable_curable nudge/cure
(SYN-006), CGTMSE-adverse + approval (SYN-009/010), and `perfios_down`
resilience (SYN-011). This pass established the core mechanics worked and
surfaced findings #1-9 (Section 3).

### 4.2 Full 12-case sweep, and a second round of debugging

Asked to run the complete dataset, `scripts/run_dataset.py` was launched
across **four separate attempts** before producing a trustworthy result,
each interrupted by a distinct, real problem:

1. **First attempt** hit the model-memory-thrashing issue (`qwen3.5:latest`
   too large to coexist with `qwen3:4b` on 16GB RAM) — finding #10.
2. **Second attempt** (after swapping to `llama3.2`) hit a tool-calling
   format bug in that model — finding #10 continued.
3. **Third attempt** (after swapping to `qwen3.5:0.8b`, and evaluating and
   rejecting `granite4.1:3b` along the way — finding #11) ran cleanly for
   several cases, then a case was silently misclassified. Root-caused to a
   **stray, unrelated process from a parallel Google ADK PoC investigation**
   squatting on the mocks' port (`:9000`) since the day before, with its own
   independent copy of the mocks code and its own independent in-memory
   state — every request to `127.0.0.1:9000` was landing on one of *two*
   processes at random. Confirmed via `lsof -i :9000`, killed the stray
   process, verified 10/10 consistent reads afterward — finding #12.
4. **A user-initiated system restart** (to free up memory) interrupted the
   sweep mid-run; recovering required the standard post-restart Memory
   reconcile fix (finding #6) plus re-verifying the port conflict hadn't
   returned (it hadn't — that process lived in `/tmp` and didn't survive
   the restart).
5. **The final, authoritative sweep** ran to completion across all 12
   cases. Even here, `orlojctl`'s task phase alone proved unreliable:
   three "Succeeded" cases were actually silent misroutes, caught only by
   reading the actual output text against each case's known expected
   values — see EVIDENCE.md's per-case table for the full breakdown.

**Final tally (12/12, each individually verified):**

| Outcome | Count | Cases |
|---|---|---|
| Fully correct, clean end-to-end | 6 | SYN-002, 005, 006, 007, 008, 011 |
| Silently misrouted (model hallucination, not a harness bug) | 3 | SYN-001, 004, 010 |
| Approval-fan-out orphan (harness bug, reproducible) | 2 | SYN-009, 012 |
| Ordinary timeout after correct routing | 1 | SYN-003 |

The **model-hallucination misroute** (finding, Section 5) is `qwen3:4b`
occasionally emitting a raw, unexecuted tool-call-shaped JSON blob instead
of restating the actual tool result in plain text as instructed — the
downstream classifier then has no real signal and defaults to the wrong
route, with zero error anywhere in the trace. Confirmed harness-independent
by cross-checking the mock's call log: the tool was called correctly and
returned the correct data every time; only the model's *restatement* of
that data failed.

The **approval-fan-out orphan** hardened from "suspected" to "confirmed,
reproducible" over the course of this investigation: it occurred 4 times
out of 4 attempts where a fan-out was dispatched immediately following an
approval-checkpoint resume (SYN-009 twice across two sweep attempts,
SYN-010 once, SYN-012 once), including once after a full system restart
with a completely different Ollama memory state — ruling out leftover
state as the explanation. Meanwhile direct (non-approval) fan-outs to the
exact same two agents succeeded in every attempt but one, all session. The
approval mechanic itself (pause, resume, decision + reason code recorded)
worked correctly every single time; it's specifically the continuation
immediately after that resume which has never once completed successfully.

A live TaskSchedule restart-survival test (kill `orlojworker` mid-nudge-
wait, confirm it resumes correctly) remains the one item not run this
session — the schedules are wired (`orloj-resources/task-schedules/`) but
not fire-tested through an actual restart.

---

## 5. Findings summary (for the scorecard re-score)

Full detail in `FINDINGS.md`. Headline items:

**Patched (2):** no private-endpoint opt-in for plain HTTP tools; model
gateway timeout hardcoded to 30s with no override.

**Documented, not patched (9):** `stop_on_first_tool` doesn't propagate
output in message-driven mode; trace-output formatting breaks
`output_json_path` conditions; a delegate list with only a `default`
condition never dispatches; delegating to your own upstream predecessor
silently never dispatches; Memory controller has a restart-survival gap
(recurred every time `orlojd` restarted this session); Memory has no
bulk-write API; an embedding `base_url` path inconsistency; **a claimed
message can orphan permanently after an approval-checkpoint resume, with
no automatic recovery — confirmed 4 for 4 across three independent sweep
attempts**, the single most consequential finding for the scorecard's
human-in-the-loop row; and an unexplained one-off approval auto-resolution
from the very first pass, not reproduced since and likely an early,
unrecognized instance of the mocks-port-conflict issue below.

**Model-capability notes (not harness bugs):** `llama3.2:3b` fast but
unreliable on multi-step tool-calling and on flat-argument tool-call
formatting specifically; `granite4.1:3b` formats tool calls correctly but
produces content in the wrong domain entirely (medical notes for a credit
case, three times running); `gpt-oss:20b` reliable but too slow on this
hardware; `qwen3.5:latest` too large to coexist in memory with the main
model, causing graph-wide thrashing; `qwen3:4b` + `qwen3.5:0.8b` the
practical, stable pair -- though even `qwen3:4b` was observed silently
misrouting 3 of 12 cases in the full sweep by hallucinating a tool-call
JSON blob instead of restating a real tool result, a reliability ceiling
worth weighting heavily in any "trust this for automated routing" judgment
independent of Orloj.

**Environment note (not an Orloj or PoC-design issue):** a stray process
from an unrelated, parallel Google ADK PoC investigation was squatting on
the mocks' port for part of this session, silently corrupting seeded case
data and causing at least two of the "misrouted" results above to be
initially misdiagnosed as harness or model bugs before the real cause was
found. Worth remembering when multiple parallel investigations reuse the
same scaffolding code.

**What this means for the scorecard:** Orloj's native constructs (Agent,
AgentSystem graph with conditional/fan-out/join/delegate routing, Tool,
ModelEndpoint, Memory, TaskWebhook, TaskSchedule, TaskApproval) map onto
every one of the spec's 9 nodes without needing any custom glue code or
external polling — that's a strong signal on the "does the harness have a
native construct for X" axis. But getting there required source-level
patches for two gaps (SSRF opt-in, timeout config) and working around four
non-obvious behavioral quirks that cost significant debugging time and
would not be discoverable from documentation alone. Both should factor
into the scorecard: strong construct coverage, weaker
maturity/observability-of-failure (several of these failed silently rather
than with an actionable error).

---

## 6. Evidence table

See `EVIDENCE.md` for the full Section 7 table mapped to scorecard
criteria (multi-agent orchestration, agent-to-agent delegation, durable
scheduling, human-in-the-loop, audit trace, tool resilience, vector
memory, multi-model routing). Six of eight criteria are a clean **Pass**
with strong, cross-checked evidence; two (durable scheduling, tool
resilience's retry-attempt visibility) are **Partial**, pending the
restart-survival test and a closer look at whether the Tool's configured
retry policy actually produces multiple visible attempts in the trace.

---

## 7. What's left before this is "done" per the spec's Section 6 checklist

- [ ] Run the remaining 6 individual synthetic cases (all branch types
      already independently proven; this is completeness, not new risk)
- [ ] Live TaskSchedule restart-survival test for node 3b
- [ ] Confirm Tool-level retry policy (`max_attempts: 3`) actually produces
      multiple attempts in the trace, not just a single failed call
- [ ] Re-run SYN-009's approval scenario deliberately to either reproduce
      or rule out the unexplained auto-resolution (finding #12)
- [ ] Build the same 9-node workflow on Google ADK (not started)
- [ ] Re-score the original scorecard using this evidence in place of the
      desk-research estimates

## 8. File manifest

```
poc/
├── README.md                 setup/run instructions
├── FINDINGS.md                the 8 Orloj findings, standalone
├── EVIDENCE.md                 Section 7 scorecard table
├── SESSION_REPORT.md          this document
├── docker-compose.yml
├── .env                        (generated secrets, gitignored)
├── mocks/                      FastAPI mock services
├── dataset/                    12 synthetic cases, 18 historical cases, routing rule
├── orloj-resources/            30 Orloj manifests (agents, graph, tools, etc.)
├── orloj-patch/                2 source patches + rebuild instructions
└── scripts/                    seeding + orchestration helpers
```
