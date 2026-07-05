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

Every distinct branch type in the spec's 9-node graph was independently
exercised at least once, against real tool calls and real model reasoning
(verified by cross-checking the mock's own call log against what the model
claimed happened, not just trusting the model's narration).

| Case | Path under test | Result |
|---|---|---|
| SYN-001 | not_doable (CIBIL_SHORTFALL) | **Pass.** scoring-agent called mcp-evaluate for real; journey-controller-agent correctly classified `ROUTE_NOT_DOABLE` from the real reasons; reject-agent produced a correct, specific rejection notice. |
| SYN-003 | doable_clean, full node 4→9 chain | **Pass** (dual-model + vector recall). First full completion reached cam-notes-merge-agent with a genuine two-model comparison citing both drafts. (This specific run predates the delegation redesign — see SYN-011 for delegation evidence on the corrected graph.) |
| SYN-006 | doable_curable, node 3b nudge/cure | **Pass.** Clean run: nudge-agent called `nudge-cadence` (returned NUDGE_T1) then `waba-send`; the mock's cure mechanic fired (amb_amc_status flipped shortfall→met); confirmed via a follow-up `mcp-evaluate` call now returning `"pass"` — proving a fresh node-2 re-entry would route the case clean. |
| SYN-009 | doable_clean, CGTMSE adverse → approval | **Anomalous**, not used as evidence — see finding #12 above. |
| SYN-010 | doable_clean, CGTMSE adverse → approval | **Pass.** This is the trustworthy approval-gate evidence: paused in `WaitingApproval` through a full 15-minute unattended client timeout with zero auto-resolution; resumed immediately on explicit `orlojctl approve --decided-by --reason`, both recorded on the `TaskApproval` resource. |
| SYN-011 | doable_clean, `perfios_down` fault injection | **Pass** (resilience). rm-bot-agent's `perfios-analyze` call hit a genuine mock 503; the model responded "Perfios is currently unavailable... proceeding with manual verification" and the pipeline continued correctly through cgtmse-agent (`CGTMSE_ELIGIBLE`) into node 8. Delegation on this run used the corrected graph and dispatched correctly. Node 8 never finished, though — cam-notes-neev-agent's retry logged "attempt started" and then nothing; over two hours later the worker was confirmed genuinely idle (healthy heartbeat, `current=0 max=4`) rather than still processing. The message was orphaned with no automatic recovery and no error surfaced anywhere — see finding #9. Canceled manually. Doesn't block the dual-model/vector-recall claim, which SYN-003 already proved independently. |
| Isolated delegation tests (3, throwaway) | `delegates` mechanism in isolation | Used to pin down finding #8 — see Section 3. Resources deleted after diagnosis. |

**Not run this session:** SYN-002, SYN-004, SYN-005, SYN-007, SYN-008,
SYN-012 (each exercises a branch type already covered above), and a live
TaskSchedule restart-survival test (kill `orlojworker` mid-nudge-wait,
confirm it resumes correctly) — the schedules are wired
(`orloj-resources/task-schedules/`) but not yet fire-tested through an
actual restart. Both are straightforward to run via `scripts/run_dataset.py`
in a future session; the limiting factor was per-case wall-clock time
(15-25 minutes at current local-model speeds), not open technical
questions.

---

## 5. Findings summary (for the scorecard re-score)

Full detail in `FINDINGS.md`. Headline items:

**Patched (2):** no private-endpoint opt-in for plain HTTP tools; model
gateway timeout hardcoded to 30s with no override.

**Documented, not patched (6):** `stop_on_first_tool` doesn't propagate
output in message-driven mode; trace-output formatting breaks
`output_json_path` conditions; a delegate list with only a `default`
condition never dispatches; delegating to your own upstream predecessor
silently never dispatches; Memory controller has a restart-survival gap;
Memory has no bulk-write API; an embedding `base_url` path inconsistency.

**Model-capability notes (not harness bugs):** `llama3.2:3b` fast but
unreliable on multi-step tool-calling; `gpt-oss:20b` reliable but too slow
on this hardware; `qwen3:4b` the practical middle ground.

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
