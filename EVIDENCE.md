# Section 7 evidence — Orloj

Filled in as the PoC ran. Cross-references FINDINGS.md for the harness gaps
discovered along the way; those are load-bearing context for several rows
below, not just footnotes.

| Scorecard criterion | Node(s) tested | Expected | Observed | Pass / Partial / Fail | Notes |
|---|---|---|---|---|---|
| Multi-agent orchestration & routing | 2, 3 | Score computed, routed to correct branch, decision logged | Routing mechanics (conditional edges, `output_contains` tokens) work correctly whenever the model's restatement of the tool result is trustworthy. But across the full 12-case sweep, 3 of 12 cases (SYN-001, 004, 010) were silently misrouted to `not_doable` because `qwen3:4b` occasionally emits a raw, unexecuted-looking tool-call JSON blob instead of restating the real result -- the downstream agent then has no real signal and defaults wrong, with zero error anywhere in the trace | **Partial** | The harness-side routing logic is not the problem (confirmed via mock call-log cross-check: the tool call and its correct result both happened; the *model's restatement* is what failed). See FINDINGS.md's model-capability section. This is a genuine reliability ceiling on using small local models for automated case routing, independent of Orloj |
| Agent-to-agent delegation | 4, 5 | Visible message log of CM Bot asking RM Bot something and getting an answer back, not a stateless tool call | Confirmed via `type=delegation` trace messages and a genuine dispatch/collect/review cycle (isolated tests + full graph, multiple successful runs across the 12-case sweep) | Pass | Required a graph redesign after discovering delegating to your own upstream predecessor silently never dispatches -- see FINDINGS.md #5. Once cm-bot-agent's first branch appearance *is* the delegate dispatch, it works correctly and reliably |
| Durable, scheduled workflows | 3b | Fires WABA nudges, re-enters node 2 without manual re-trigger, survives a restart | End-to-end confirmed on real agent runs (SYN-006/007/008 in the final sweep, plus an earlier dedicated test): nudge-agent calls nudge-cadence then waba-send (NUDGE_T1), the mock's cure mechanic applies, and a follow-up mcp-evaluate call for the same case then returns "pass" -- proving a fresh node-2 re-entry would route it clean. TaskSchedule resources are wired (case-specific templates + cron) for the actual restart-driven re-entry but not yet fire-tested through a live `orlojd`/`orlojworker` restart mid-cycle | Partial | Durability here comes from TaskSchedule + Postgres, not an in-graph wait (Orloj has no native in-task timer -- itself a finding). The restart-survival test specifically (kill the worker mid-wait, confirm the schedule resumes correctly) was not run this session |
| Human-in-the-loop approval + audit | 7 | Task pauses in WaitingApproval; only proceeds on explicit decision; decision + reason code in the trace | The pause/resume/decision-recording mechanics themselves are solid: confirmed staying genuinely pending through a full unattended timeout with zero auto-resolution (SYN-010 controlled re-test), and every approval in the final sweep resolved correctly with `decided_by`/reason recorded the moment a decision was made. **But** every single case that reached this gate (4 for 4 across the whole session: SYN-009 x2, SYN-010, SYN-012) then orphaned immediately afterward at node 8's fan-out -- see the next row and FINDINGS.md #9 | **Split verdict** | Score the approval mechanic itself (Pass) separately from "adverse case reaches a final CAM note" (Fail, 0 for 4) -- they are different capabilities and this build has never once chained them together successfully |
| Fan-out/continuation after approval resume | 7→8 | Dispatch to both CAM-note agents fires and both branches execute after a review decision | Dispatch always fires correctly (`agent message attempt started` logged for both branches every time), but execution never proceeds beyond that -- confirmed via `ollama ps` showing zero active computation for 13 min to 6+ hours across 4 independent attempts, with a healthy worker heartbeat throughout each time | **Fail (reproducible, 4/4)** | Not a coincidence or environment artifact -- reproduced across three separate sweep attempts including one after a full system restart with a different Ollama load state. Direct (non-approval) fan-out to the same two agents succeeded in every attempt but one (see Multi-model routing row) |
| Full audit/trace logging | 9 | Single export captures every node transition, tool call, and the node-7 decision, in order, with timestamps | `orlojctl trace task <name>` and `orlojctl describe taskapproval <name>` together give a complete ordered record for everything that happens; no stitching across systems needed | Pass, with a caveat | When a message orphans (see above), the trace records the last "attempt started" event and then *nothing* -- no error, no timeout marker. The trace is complete and accurate for what occurred, but doesn't itself surface that a task has silently stopped making progress |
| Tool/connector resilience | 4, 6 (with `tool_fault`) | On a 503, degrade gracefully with a plain-language message, not a raw error or hang | Two distinct fault types, two distinct (both defensible) behaviors: `perfios_down` (node 4) → rm-bot-agent stated Perfios was unavailable and proceeded with manual verification (SYN-011, SYN-004, SYN-012, consistently). `cgpan_down` (node 6) → cgtmse-agent treated the tool failure itself as an adverse result requiring human override (SYN-012) -- arguably the *more* correct behavior for a hard compliance gate, escalating rather than guessing | Pass | Neither fault produced a raw error or a hang; both routed to a sensible, human-legible outcome. Tool-level retry (max_attempts:3) configured but not independently confirmed to have fired multiple times in the trace before the final failure |
| Vector memory / recall | 8 | Output cites a specific historical case and mitigant from the seeded Vector DB | Real pgvector cosine-similarity search (not keyword fallback) confirmed returning semantically relevant historical cases; SYN-005's completed run cited HIST-0011 by name with its actual mitigant | Pass | Required patching an embedding `base_url` bug and working around the Memory controller's restart short-circuit (needed again after every `orlojd` restart this session) -- see FINDINGS.md #6, #8. No operator-facing bulk-seed API exists (#7); seeding required direct SQL |
| Multi-model routing | 8 | Both configured models actually called, not just one | Two distinct ModelEndpoints (different Ollama models, `qwen3:4b` and `qwen3.5:0.8b` after two rejected candidates) both invoked in parallel fan-out branches when that fan-out actually executes (SYN-005, SYN-011 in the final sweep) | Pass, when reached | Getting here required rejecting two candidates first: `qwen3.5:latest` caused memory-thrashing across the whole graph (too large to coexist with the main model), and `llama3.2` and `granite4.1:3b` both failed for different reasons (malformed tool arguments / fabricated tool names, and coherent-but-wrong-domain content, respectively) -- see FINDINGS.md #10, #11 |

## Per-case results — final authoritative sweep

All 12 cases run in a single clean sweep (`scripts/run_dataset.py`) after
two environment issues were found and fixed: a stray, unrelated process
from a parallel Google ADK PoC investigation was squatting on the mocks'
port and silently corrupting seeded case data (FINDINGS.md #12, now
resolved), and the model selection went through several iterations before
landing on a stable pair (FINDINGS.md #10-11). Every "Succeeded" phase
below was individually checked against its actual output text and, where
relevant, the mock's own call log -- **`orlojctl`'s task phase alone is not
trustworthy evidence**; three of these "Succeeded" cases were actually
silent misroutes, caught only by reading the real output.

| case_id | expected_path | actual result | verdict |
|---|---|---|---|
| SYN-001 | not_doable | Misrouted to `doable_clean` (tool-restatement hallucination), then dead-lettered at cam-notes-neev-agent ("model response missing message content") | **Fail** -- compounding: wrong route, then a second unrelated model glitch |
| SYN-002 | not_doable | Correctly classified not_doable with genuine reasons; reject-agent completed | **Pass** |
| SYN-003 | doable_clean | Correctly routed doable_clean, then dead-lettered on an ordinary 300s timeout at cam-notes-neev-agent | **Fail** -- routing was correct; the failure is model latency variance, not a routing or harness bug |
| SYN-004 | doable_clean | Phase showed "Succeeded" but output shows misrouted to not_doable (same tool-restatement hallucination as SYN-001) | **Fail** (silent) |
| SYN-005 | doable_clean | Correctly routed, full node 4-9 chain, genuine merged CAM note citing HIST-0011 by name with its real mitigant | **Pass** -- clean end-to-end |
| SYN-006 | doable_curable | Correctly routed, nudge-cadence + waba-send fired NUDGE_T1 | **Pass** (single-shot nudge; full cure-to-re-entry cycle validated separately, not via this per-case script) |
| SYN-007 | doable_curable | Same as SYN-006 | **Pass** |
| SYN-008 | doable_curable | Same as SYN-006 | **Pass** |
| SYN-009 | doable_clean, cgtmse adverse | Correctly routed, correctly identified adverse, approval correctly auto-resolved with reason code -- then orphaned at node 8 fan-out (confirmed via `ollama ps` showing zero active computation) | **Fail** -- approval mechanics proven correct; post-approval continuation did not |
| SYN-010 | doable_clean, cgtmse adverse | Phase showed "Succeeded" but output shows misrouted to not_doable -- never reached CGTMSE or the approval gate at all | **Fail** (silent; also means this run provides no approval-gate evidence despite the phase) |
| SYN-011 | doable_clean, perfios_down | Correctly routed; Perfios 503 handled gracefully ("proceeding with manual verification"); full node 4-9 chain completed with a genuine CAM note | **Pass** -- clean end-to-end including resilience |
| SYN-012 | doable_clean, cgpan_down | Correctly routed; CGPAN 503 correctly escalated to human approval (treated as adverse, not a crash); approval auto-resolved -- then orphaned at node 8 fan-out, same as SYN-009 | **Fail** -- fault-handling design proven correct; post-approval continuation did not |

**Tally: 6/12 fully correct (SYN-002, 005, 006, 007, 008, 011). 3/12 silently
misrouted by the same model-reliability issue (SYN-001, 004, 010). 2/12 hit
the confirmed approval-fan-out orphan bug after otherwise-correct routing
and approval handling (SYN-009, 012). 1/12 an ordinary timeout after
correct routing (SYN-003).**

Two things worth separating cleanly when reading this tally: the
**model-hallucination misroutes** (3/12) are a local-small-model
reliability ceiling, not evidence against Orloj -- a stronger model would
likely eliminate them. The **approval-fan-out orphan** (2/12 in this sweep,
4/4 across the whole session whenever that exact path was reached) is a
harness-level finding independent of model choice -- it reproduced
identically across three separate sweep attempts, including one after a
full system restart with a completely different Ollama memory state.

**Historical note (superseded):** an earlier partial run of this table
listed SYN-009 as resolving to `Approved` with no `decided_by` and no
traceable `orlojctl approve` call, treated at the time as an unexplained
anomaly. It was not reproduced in any of the four later approval-path
attempts (all of which either got a proper scripted/manual approval or
orphaned) and should be treated as either a one-off artifact of that
specific earlier environment or, in hindsight, quite possibly an early,
unrecognized instance of the same mocks-port-conflict issue described in
FINDINGS.md #12 corrupting that observation.

## Token consumption (local Ollama models)

Reconstructed from Orloj's own task/trace records (`orlojctl trace task
<name>`, parsed for `model_call` events) across the 29 task records
retained in the store at the time of writing. This is local-model
compute, not API spend -- included for anyone estimating what the
equivalent run would cost against a paid provider.

| Metric | Value |
|---|---|
| Model calls (chat completions) | 99 |
| Input tokens | 51,197 |
| Output tokens | 100,018 |
| **Total (measured)** | **151,215** |

By agent (all on `qwen3:4b`, i.e. `neev-slm-stub` -- see the gap noted
below for the challenger model):

| Agent | Calls | Tokens |
|---|---|---|
| scoring-agent | 33 | 53,695 |
| cm-bot-agent | 11 | 29,702 |
| rm-bot-agent | 15 | 24,670 |
| journey-controller-agent | 16 | 11,262 |
| cgtmse-agent | 8 | 10,714 |
| nudge-agent | 8 | 10,698 |
| cam-notes-merge-agent | 1 | 4,264 |
| reject-agent | 1 | 3,000 |
| approval-gate-agent | 2 | 1,639 |
| (throwaway isolated delegation tests) | 4 | 1,571 |

Output-heavy (~2:1 output:input) throughout, consistent with `qwen3:4b`'s
default "thinking" mode generating substantial reasoning text on every call.

**Embedding tokens (estimated, not measured):** embedding calls
(`nomic-embed-text`) aren't logged as agent-level `model_call` events, so
these can't be pulled from the trace the way chat-completion tokens can.
Rough estimate from the actual seed text plus a recollection-based count of
query-time searches (not independently verifiable after the fact):

| Source | Basis | Estimated tokens |
|---|---|---|
| Vector memory seed (18 historical cases, one-time) | Exact text length (4,515 chars) ÷ ~4 chars/token | ~1,130 |
| Query-time `memory.search` calls during node 8 runs | ~10-15 short search-phrase embeddings across the doable_clean runs that reached node 8, ~15 tokens each | ~150-225 |
| **Total embedding estimate** | | **~1,300-1,400** |

**Two gaps in the measured total, both likely larger than the embedding
estimate above:**

1. **`cam-notes-neev-agent` and `cam-notes-challenger-agent`'s own chat-completion
   calls don't appear in the retained trace at all** (0 clean `model_call`
   events found for either), despite both having clearly run and produced
   substantial CAM-note text (`"NEEV SLM DRAFT:"` / `"LENDING IQ CHALLENGER
   DRAFT:"`, confirmed live during the session) across at least 4-5
   completed node-8 runs, several needing a retry. This means the
   `qwen3.5:latest` challenger model's usage isn't represented in the
   measured total at all, and neither is a meaningful chunk of
   `qwen3:4b`'s. Given the length of a typical CAM note draft, the real
   total is very likely tens of thousands of tokens higher than 151,215.
2. Some tasks run earlier in the session are no longer present in Orloj's
   task list (29 retained vs. more than that actually run) -- `orlojctl get
   tasks` showed no pagination continuation token, so this reflects
   whatever Orloj itself currently retains, not a query limit on this
   side.

**Bottom line:** ~151,215 measured + ~1,300-1,400 estimated embedding
tokens = **~152,500-152,600 tokens as a reliable floor**; true total across
the full session (including the two unmeasured gaps above) is materially
higher, plausibly in the 180,000-220,000 range, but not precisely
reconstructable after the fact.
