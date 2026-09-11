# How this solution works — MEG AI Factory PoC on Orloj

One-page map of the moving parts, for anyone who doesn't want to read
README.md + FINDINGS.md + EVIDENCE.md + SESSION_REPORT.md end to end.
Those four remain the source of truth; this document just connects them.

---

## 1. What's being tested

`../loan.md` specifies a harness-agnostic 9-node workflow: a stalled GST
OD/DDOD loan case goes from LOS webhook → scoring → routing → RM/CM
triangulation → CGTMSE check → (maybe) human override → dual-model CAM
note drafting → audit export. The goal isn't to build a product — it's to
build this workflow once and run the same dataset through each candidate
agent harness (Orloj here; Google ADK and optionally LangGraph separately)
to score them on the Section 7 scorecard with real evidence instead of
desk research.

Everything external (Lentra/FinAgg, MCP/bureau, CG PAN, Perfios, WABA) is
mocked, so results reflect the harness, not bank integration timelines.

## 2. Infrastructure (docker-compose.yml)

```
                    ┌──────────────┐
   orlojctl  ─────► │    orlojd    │  API server, controllers, schedulers
   (CLI/webhook)    └──────┬───────┘
                            │
                     ┌──────┴───────┐        ┌──────────────┐
                     │     nats     │◄──────►│ orlojworker-a│  claims tasks,
                     │ (JetStream)  │        │              │  runs agents,
                     └──────────────┘        └──────┬───────┘  calls tools/models
                            │                        │
                     ┌──────┴───────┐         ┌──────┴───────┐
                     │  postgres +  │         │    mocks     │  FastAPI stand-ins:
                     │   pgvector   │         │  (port 9000) │  MCP/CG PAN/Perfios/
                     │ state+memory │         └──────────────┘  WABA/nudge-cadence
                     └──────────────┘
```

- **orlojd / orlojworker-a** run a locally **patched** image
  (`orloj-patch/`) — two env-gated flags that don't exist upstream yet:
  `ORLOJ_TOOL_ALLOW_PRIVATE_ENDPOINTS=true` (plain HTTP tools can't reach
  private/RFC1918 addresses by default — needed to hit the sibling
  `mocks` container) and `ORLOJ_MODEL_GATEWAY_TIMEOUT_SECONDS=240`
  (upstream hardcodes 30s, too short for local "thinking" models).
- Runs in **message-driven** mode (NATS JetStream), which Orloj requires
  for conditional routing and agent-to-agent delegation.
- Models are **local Ollama**, not paid APIs: `qwen3:4b` for almost every
  agent (`neev-slm-stub`), `qwen3.5:latest` as a second, genuinely
  different model for the node-8 challenger draft
  (`lendingiq-challenger-stub`), `nomic-embed-text` for embeddings behind
  pgvector.

## 3. Workflow → Orloj resources

The spec's 9 nodes map onto one Orloj `AgentSystem`
(`orloj-resources/agent-systems/meg-case-workflow.yaml`), 11 `Agent`
resources, and a handful of `Tool` resources wired to the mocks:

| Node | Spec step | Orloj resource(s) | Mechanism |
|---|---|---|---|
| 1 | LOS webhook | `task-webhooks/los-webhook.yaml` | External trigger |
| 2 | Scoring / MCP eval | `scoring-agent` | Tool call → `mcp-evaluate` |
| 3 | Journey Controller routing | `journey-controller-agent` | Conditional edges on `output_contains` token |
| 3a | Reject (terminal) | `reject-agent` | No outgoing edges |
| 3b | Nudge loop | `nudge-agent` + `task-schedules/*` | Terminal per-task; a `TaskSchedule` re-submits a fresh Task later (Orloj has no in-graph sleep/timer) |
| 4–5 | RM triangulation / CM↔RM bot-to-bot | `cm-bot-agent` **delegates to** `rm-bot-agent` | Orloj's native `delegates` construct (dispatch → collect → review → forward), not a plain edge |
| 6 | CGTMSE check | `cgtmse-agent` | Tool call → `cgtmse-check`, routes on eligible/adverse |
| 7 | Human approval | `approval-gate-agent` | Native `review:` checkpoint (`WaitingApproval`), only reachable on the adverse branch |
| 8 | Dual-model CAM notes | `cam-notes-neev-agent` + `cam-notes-challenger-agent` (parallel, two `ModelEndpoint`s) → `cam-notes-merge-agent` | Fan-out / `wait_for_all` join; both drafts use `memory.search` against pgvector |
| 9 | Audit export | *(not an agent)* | `orlojctl trace task <name>` — the task trace itself |

Two routing decisions worth knowing about because they shaped the graph:

- **Routing conditions use `output_contains` (plain-text tokens), not
  `output_json_path`.** Orloj's stored/forwarded agent output is literally
  `"step=N model_output=<content>"`, so even perfect JSON from the model
  fails a strict JSON-path parse. Every conditional edge in this graph
  routes on an exact literal token (`ROUTE_NOT_DOABLE`,
  `CGTMSE_ELIGIBLE`, etc.) for that reason.
- **`cm-bot-agent`'s delegate to `rm-bot-agent` is the RM Bot's *first*
  appearance in that branch**, not a preceding plain edge. Testing showed
  delegating to an agent that already appears earlier in the same
  message chain silently never dispatches — zero delegation messages,
  the delegator just forwards straight through.

## 4. Data flow for one case (happy path)

1. `los-webhook` (or `orlojctl run`) submits a Task on `meg-case-workflow`
   with `case_id` / `product` / `etb_ntb`.
2. `scoring-agent` calls the mock MCP service, restates the result in
   plain text.
3. `journey-controller-agent` applies the fixed rule in
   `dataset/RULES.md` (CIBIL shortfall → not doable; AMB/vintage issues →
   curable; else clean) and emits a route token.
4. **Clean** path: `cm-bot-agent` delegates to `rm-bot-agent` (calls
   Perfios mock) → `cgtmse-agent` (calls CG PAN mock) → if eligible, both
   CAM-note agents draft in parallel using vector memory recall over 18
   seeded historical cases → `cam-notes-merge-agent` compares and merges.
5. **Curable** path: `nudge-agent` sends the next due WABA template; a
   `TaskSchedule` re-submits the case into node 2 later, and the dataset's
   `cure` mechanic (`dataset/RULES.md`) flips the case to passing values
   after the right nudge stage so it can fall through to clean.
6. **Not doable** path: `reject-agent` ends the task with a rejection
   notice.
7. **Adverse CGTMSE** path: `approval-gate-agent` opens a `WaitingApproval`
   checkpoint; a human (or `orlojctl approve taskapproval`) resolves it
   with a reason code before node 8 fans out.

## 5. Current status — does it actually work?

Full detail in `EVIDENCE.md`; summary of the final 12-case sweep
(`scripts/run_dataset.py`, `dataset/cases.json`):

**6 / 12 fully correct end-to-end** (SYN-002, 005, 006, 007, 008, 011) —
covering every terminal path at least once: clean rejection, clean CAM
notes with real vector-memory citations, the nudge loop firing, and both
Perfios-down and CG-PAN-down fault handling degrading gracefully instead
of erroring.

**6 / 12 failed, in three distinct ways:**

| Failure mode | Count | Cause | Layer |
|---|---|---|---|
| Silent misroute to `not_doable` | 3 (SYN-001, 004, 010) | `qwen3:4b` occasionally emits raw tool-call-shaped JSON instead of restating the real tool result; the downstream agent has no real signal | **Model reliability**, not Orloj — mock call-log cross-check confirms the tool call and true result were correct |
| Post-approval fan-out orphan | 2 (SYN-009, 012) | After a `WaitingApproval` decision, node 8's dispatch always fires (logged) but execution never proceeds — confirmed via `ollama ps` showing zero compute for 13 min–6+ hrs, reproduced 4/4 across separate sweeps including a full restart | **Harness bug**, independent of model choice |
| Ordinary timeout | 1 (SYN-003) | Routed correctly, dead-lettered on the 300s agent timeout | Model latency variance |

Net read: the **orchestration mechanics that are Orloj's job** — routing,
delegation, human-in-the-loop pause/resume, tool fault handling, vector
memory, dual-model fan-out — all work when reached. The **approval →
fan-out continuation path never once completed** across the whole session
(0/4), which is the single most consequential open finding, since it's
exactly the human-override path the spec cares most about (node 7).
Roughly half the routing failures are a small-local-model ceiling
(`qwen3:4b`), not a harness defect, and would likely shrink with a
stronger model or a paid API.

## 6. Known harness gaps (see FINDINGS.md for all details)

Patched locally (both opt-in, off by default upstream):
1. No private-endpoint escape hatch for plain `http`/`external`/`grpc`
   tools (`ModelEndpoint` and `A2A` already have one).
2. Model gateway timeout hardcoded to 30s, no override field.

Documented, not patched (workarounds only):
3. `stop_on_first_tool` doesn't propagate the tool result to the next
   agent in message-driven mode — worked around with the default
   `run_llm_again` plus an explicit "restate plainly" instruction.
4. `output_json_path` conditions fail against Orloj's own trace-prefixed
   output string — worked around with `output_contains` literal tokens.
5. Delegating to an agent that already appears earlier in the same
   branch silently never dispatches — worked around by graph reordering.
6. Memory `search`/`list` silently return zero results after an `orlojd`
   restart until the Memory resource is force-reconciled.
7. No operator-facing bulk-seed API for vector memory — seeding required
   direct SQL.
8–12. Embedding `base_url` bug, no bulk memory API, `qwen3.5:latest`
   memory-thrashing, two rejected model candidates, a mocks-port
   conflict from a parallel Google ADK investigation that silently
   corrupted seeded data. All in `FINDINGS.md`.

Plus the reproducible **post-approval fan-out orphan** from Section 5
above, which is the highest-severity open item and doesn't yet have a
patch — see `EVIDENCE.md`'s "Fan-out/continuation after approval resume"
row for the reproduction details.

## 7. Where to look for more

| Question | File |
|---|---|
| How do I stand this up myself? | `README.md`, `RUNBOOK.md` |
| What exactly is broken and why? | `FINDINGS.md` |
| What's the scorecard evidence, row by row? | `EVIDENCE.md` |
| What actually happened, in narrative order? | `SESSION_REPORT.md` |
| What's the fixed routing rule / cure mechanic? | `dataset/RULES.md` |
| What are the two local patches? | `orloj-patch/README.md` |
