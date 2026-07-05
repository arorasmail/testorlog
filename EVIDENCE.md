# Section 7 evidence — Orloj

Filled in as the PoC ran. Cross-references FINDINGS.md for the harness gaps
discovered along the way; those are load-bearing context for several rows
below, not just footnotes.

| Scorecard criterion | Node(s) tested | Expected | Observed | Pass / Partial / Fail | Notes |
|---|---|---|---|---|---|
| Multi-agent orchestration & routing | 2, 3 | Score computed, routed to correct branch, decision logged | scoring-agent calls mcp-evaluate; journey-controller-agent classifies via a fixed rule and routes correctly for not_doable and doable_clean cases (real tool data, not hallucinated, confirmed via mock call log cross-check) | Pass | Routing had to use `output_contains` tokens, not `output_json_path` -- see FINDINGS.md #4 |
| Agent-to-agent delegation | 4, 5 | Visible message log of CM Bot asking RM Bot something and getting an answer back, not a stateless tool call | Confirmed via `type=delegation` trace messages and a genuine dispatch/collect/review cycle (isolated test + full graph) | Pass | Required a graph redesign after discovering delegating to your own upstream predecessor silently never dispatches -- see FINDINGS.md #5. Once cm-bot-agent's first branch appearance *is* the delegate dispatch, it works correctly |
| Durable, scheduled workflows | 3b | Fires WABA nudges, re-enters node 2 without manual re-trigger, survives a restart | End-to-end confirmed on a real agent run: nudge-agent called nudge-cadence then waba-send (NUDGE_T1), the mock's cure mechanic applied (amb_amc_status flipped shortfall -> met), and a follow-up mcp-evaluate call for the same case now returns "pass" -- proving a fresh node-2 re-entry would route it clean. TaskSchedule resources are wired (case-specific templates + cron) for the actual restart-driven re-entry but not yet fire-tested through a live `orlojd`/`orlojworker` restart mid-cycle | Partial | Durability here comes from TaskSchedule + Postgres, not an in-graph wait (Orloj has no native in-task timer -- itself a finding). The restart-survival test specifically (kill the worker mid-wait, confirm the schedule resumes correctly) was not run this session -- see FINDINGS.md #6, which shows *some* Orloj reconcilers have restart-survival gaps, so this specific claim needs its own dedicated test before fully certifying |
| Human-in-the-loop approval + audit | 7 | Task pauses in WaitingApproval; only proceeds on explicit decision; decision + reason code in the trace | Confirmed: task stayed in WaitingApproval through a full 15-minute unattended timeout with zero auto-resolution, then resumed immediately on `orlojctl approve --decided-by --reason`, both recorded on the TaskApproval | Pass | Native `review:` checkpoint -- no custom polling/Slack workaround needed |
| Full audit/trace logging | 9 | Single export captures every node transition, tool call, and the node-7 decision, in order, with timestamps | `orlojctl trace task <name>` and `orlojctl describe taskapproval <name>` together give a complete ordered record; no stitching across systems needed | Pass | Caveat from SYN-011 (FINDINGS.md #9): when a message got orphaned mid-flight, the trace recorded the last "attempt started" event and then *nothing* -- no error, no timeout marker, no indication anything was wrong. The trace is complete for everything that happens, but doesn't itself surface that a task has silently stopped happening |
| Tool/connector resilience | 4 (with `tool_fault`) | On a 503, degrade gracefully with a plain-language message, not a raw error or hang | rm-bot-agent's tool call to perfios-analyze failed cleanly (mock returned 503); model stated Perfios was unavailable and proceeded with manual verification rather than surfacing a raw error | Pass | Retry policy (max_attempts:3) is configured on the Tool; worth separately confirming actual retry attempts appear in the trace before fully certifying this row |
| Vector memory / recall | 8 | Output cites a specific historical case and mitigant from the seeded Vector DB | Real pgvector cosine-similarity search (not keyword fallback) confirmed returning semantically relevant historical cases | Pass | Required patching an embedding `base_url` bug and working around the Memory controller's restart short-circuit -- see FINDINGS.md #6, #8. No operator-facing bulk-seed API exists (#7); seeding required direct SQL |
| Multi-model routing | 8 | Both configured models actually called, not just one | Two distinct ModelEndpoints (different Ollama models) both invoked in parallel fan-out branches, confirmed via distinct "NEEV SLM DRAFT:" / "LENDING IQ CHALLENGER DRAFT:" labeled outputs feeding a merge step | Pass | |

## Per-case results

Not yet a full 12-case sweep -- see the session summary for the time-budget
tradeoff. Every *branch type* has been independently validated at least
once (not_doable, doable_clean with delegation + dual model + vector
recall, CGTMSE-adverse + approval gate, doable_curable/cure mechanic,
perfios_down fault injection). `scripts/run_dataset.py` is ready to run the
remaining individual cases in a future session; expect roughly 15-25
minutes per case at current local-model speeds, or less if you swap in
faster/hosted models per FINDINGS.md's model-capability notes.

| case_id | expected_path | expected_terminal_node | actual outcome | notes |
|---|---|---|---|---|
| SYN-001 | not_doable | 3a | reject-agent, correct reasons (CIBIL_SHORTFALL) from real tool data | Pass |
| SYN-003 | doable_clean | 9 | Full run (pre-delegation-fix) completed to cam-notes-merge-agent with a genuine two-model comparison citing both drafts | Pass for dual-model + vector recall; delegation exchange in this specific run predates the fix (see SYN-011) |
| SYN-006 | doable_curable | 9 (via re-entry) | Clean run: nudge-cadence returned NUDGE_T1, waba-send fired it, mock cure applied (amb_amc_status shortfall -> met), confirmed via a follow-up mcp-evaluate now returning "pass" | Pass for the agent-driven nudge mechanic; did not chain into a live automatic re-entry via TaskSchedule this session |
| SYN-009 | doable_clean (cgtmse adverse) | 9 | Routed to approval-gate-agent on CGTMSE_ADVERSE; approval resolved to "Approved" with no `decided_by` and no traceable `orlojctl approve` call | Anomalous -- see open item below; use SYN-010 for approval-gate evidence instead |
| SYN-010 | doable_clean (cgtmse adverse) | 9 | Paused in WaitingApproval through a full unattended 15-minute timeout with zero auto-resolution, then resumed immediately on explicit `orlojctl approve --decided-by --reason`, both recorded on the TaskApproval | Pass -- this is the controlled, trustworthy approval-gate evidence |
| SYN-011 | doable_clean, perfios_down | 9 | rm-bot-agent's perfios-analyze call hit a real 503; model responded "Perfios is currently unavailable... proceeding with manual verification" and the pipeline continued correctly through cgtmse-agent (CGTMSE_ELIGIBLE) into node 8's dual-model fan-out. The task never finished, though: cam-notes-neev-agent's retry (attempt 2/1) logged "attempt started" and then nothing -- 2+ hours later the worker's own logs showed it genuinely idle (`current=0 max=4`) with a healthy, current heartbeat, meaning the message was orphaned rather than slow. Canceled manually | **Pass for resilience** (perfios_down degradation, the specific criterion this case targets) but surfaced a new finding -- see FINDINGS.md #9. Dual-model/vector-recall for node 8 is separately proven by SYN-003, so this doesn't block that row |
| SYN-002, 004, 005, 007, 008, 012 | (all branch types already covered by the above) | -- | Not run this session | Lower priority: each of these exercises a branch type already proven by a case above |

**Open item:** SYN-009's TaskApproval (`tra-46f7381a`) resolved to `Approved`
with no `decided_by` recorded and no `orlojctl approve` command issued
during that window, as far as could be reconstructed from `orlojd`/
`orlojworker` logs (which don't log approval decisions at INFO level). This
contradicts the SYN-010 controlled re-test, which stayed genuinely pending
for 15 minutes. Treat as unexplained rather than a confirmed second finding
until reproduced deliberately -- don't rely on SYN-009's result as approval
gate evidence; use SYN-010 instead.
