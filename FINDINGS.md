# Harness findings (Orloj) — MEG AI Factory PoC

Real behaviors discovered by building this PoC against Orloj's main branch
(2026-07-03), beyond what the spec anticipated. These feed the Section 7
evidence table and the scorecard re-score — they are Orloj-specific
findings, not properties of the scenario.

## Patched (see orloj-patch/)

1. **No private-endpoint escape hatch for plain HTTP tools.** `http`/
   `external`/`grpc` tool types unconditionally block private/RFC1918/ULA/
   loopback addresses at dial time, with no equivalent of `ModelEndpoint`'s
   `allowPrivate` or `--a2a-allow-private-endpoints`. Made it impossible to
   wire a Tool at a sibling docker-compose mock service out of the box.

2. **Model gateway timeout hardcoded to 30s.** No field on `ModelEndpoint`
   and no effect from `Agent.limits.timeout` -- every provider gateway call
   is capped at 30s. Too short for larger/"thinking" local models.

## Documented, not patched

3. **`tool_use_behavior: stop_on_first_tool` doesn't propagate to the next
   agent in message-driven mode.** The docs describe the tool's raw output
   becoming the agent's final output for a free downstream handoff. In
   practice the next agent's `inbox.content` received the literal string
   `"worker completed"` instead of the tool result, so the downstream agent
   had nothing to reason over and hallucinated. Worked around by using the
   default `run_llm_again` behavior and an explicit "restate the result
   plainly" instruction instead.

4. **The value used for `output_json_path` edge conditions is contaminated
   with trace formatting.** An agent's stored/forwarded output is literally
   `"step=N model_output=<content>"`, not `<content>` alone. Even
   syntactically perfect JSON from the model fails `output_json_path`'s
   strict parse because the *overall* string isn't valid JSON once
   prefixed -- the condition silently evaluates false and (with no
   `default` edge) the task completes at that node instead of erroring.
   Worked around by using `output_contains` with unique literal tokens for
   every routing decision instead of JSON schema + path extraction.

5. **A `delegates` entry with only `condition: {default: true}` never
   dispatches.** Per the docs, "edges without a condition are unconditional
   and always fire" -- but a delegate list containing *only* a default-tier
   entry (no other conditional entries) silently never triggered the
   dispatch/collect/review cycle; the delegator just forwarded straight to
   its `edges` targets. Omitting `condition` entirely (making it a genuinely
   unconditional entry) fixed it. This is a documented edge case in
   condition-evaluation semantics for `delegates`, distinct from `edges`.

6. **Memory controller has a stale-status short-circuit that survives
   restarts.** `MemoryController.reconcileByName` skips all work (including
   re-registering the runtime backend) when `status.phase == "Ready" &&
   observedGeneration == generation`. That status is persisted in Postgres,
   but the backend registry it guards is an in-process cache -- so after any
   `orlojd` restart, a previously-Ready `Memory` resource never gets its
   backend re-registered, and `memory.search`/`memory.list` (both CLI and
   agent-facing) silently return zero results with no error, phase still
   showing "Ready". Operational workaround: force a trivial spec change
   (bumping `metadata.generation`) after any `orlojd` restart to re-trigger
   a real reconcile. This generalizes to anything else the reconcile-once
   short-circuit gates, so restart-recovery for durable resources deserves
   scrutiny beyond just Memory.

7. **Memory's `/entries` API has no write path.** Bulk-seeding a vector
   store (Section 5.1's historical case set) has no operator-facing route --
   only an agent's own `memory.write`/`memory.ingest` tool calls write data.
   For 18 seed entries that would mean 18+ slow sequential LLM turns just to
   load static data. Worked around by inserting directly into the
   `orloj_memory` Postgres table Orloj itself creates (see
   `scripts/seed_vector_memory.py`), computing embeddings the same way
   Orloj would (same Ollama endpoint/model). Fragile if Orloj's internal
   table/column layout changes.

8. **`OpenAIEmbeddingProvider` doesn't normalize `base_url`.** It POSTs to
   `{base_url}/embeddings` verbatim; Ollama's OpenAI-compatible route is
   `/v1/embeddings`. The chat-completion gateway paths handle this
   transparently; the embeddings path does not, so `ModelEndpoint.base_url`
   for an embedding model must include the `/v1` suffix explicitly (easy to
   miss since it's inconsistent with the chat path's behavior).

9. **A claimed agent message can get permanently orphaned with no
   automatic recovery -- reproduced four times across three separate
   sweep attempts, and the pattern has hardened from "suspected" to
   "consistently reproducible": every fan-out dispatched immediately after
   an approval-checkpoint resume has orphaned, 3 for 3, while direct
   (non-approval) fan-outs to the exact same two agents have succeeded in
   every attempt but one.** First seen on an early, unrelated SYN-011 run:
   reached node 8's direct fan-out (CGTMSE eligible, no approval involved),
   logged `agent message attempt started` for cam-notes-neev-agent's retry,
   then zero further activity for 2+ hours despite a healthy worker
   heartbeat -- the one direct-fan-out failure observed all session.
   Reproduced on SYN-009 during a full sweep (13+ min stuck, `ollama ps`
   confirmed zero models loaded -- genuinely nothing computing, not just
   slow) and on SYN-010 in that same sweep (40+ min stuck). Reproduced a
   third time on SYN-009 again in a *later*, independent sweep attempt
   (started fresh after a full system restart, different Ollama load
   state, ~20 min stuck, worker heartbeat fresh throughout) -- ruling out
   "leftover state from the previous attempt" as an explanation. In every
   one of these cases the approval itself resolved correctly
   (`task approval granted: forwarded 2 downstream message(s)` logged
   cleanly) and both branch messages were dispatched
   (`agent message attempt started` logged for both
   cam-notes-neev-agent and cam-notes-challenger-agent) -- the dispatch
   mechanics fire correctly, but nothing downstream ever executes. Given
   the current tally is 3 orphans out of 3 approval-resumed fan-out
   attempts, versus roughly 1 orphan out of 6+ direct fan-out attempts,
   *dispatch immediately following a TaskApproval resume* should be
   treated as a confirmed, not merely suspected, failure mode in this
   Orloj build, distinct from generic fan-out/join flakiness. Orloj's docs
   describe leases, heartbeats, and dead-letter states as exactly the
   mechanism meant to make this kind of failure visible ("Workers claim
   tasks with leases and heartbeats... dead-letter states make failure
   visible") -- here it silently didn't, every time. No workaround beyond
   `orlojctl cancel task`; each time the task's other in-flight branch was
   also lost since cancellation ends the whole task, not just the stuck
   branch. **Practical impact for the scorecard:** node 7's
   pause/resume/decision-recording mechanics are solid on their own (see
   the Human-in-the-loop row -- the approval itself always resolves
   correctly), but *any* CGTMSE-adverse case's downstream node 8 completion
   after that resume has never once succeeded in this build across three
   independent attempts. This should be scored as a known, reproducible
   failure for the "adverse case reaches a final CAM note" path, not a
   coincidental flake -- treat the human-in-the-loop mechanics and the
   post-approval continuation as two separate capabilities with two
   separate scores, since one works reliably and the other has not worked
   once.

## Environment/infrastructure findings (not Orloj issues)

10. **Two local models that don't fit in memory together will silently
    thrash, and the damage isn't contained to the agent using the larger
    one.** `lendingiq-challenger-stub` (node 8's second model) was
    originally `qwen3.5:latest`, which is 8.6GB resident on a machine with
    16GB of total RAM. Once a full dataset sweep started alternating
    between it and `qwen3:4b` (the model behind every other agent) on
    every graph hop, three doable_clean cases in a row (SYN-003/004/005)
    dead-lettered on `cam-notes-challenger-agent` timing out at 300s --
    expected, given the model's size. Less expected: the *next* case
    (SYN-010) then dead-lettered on `journey-controller-agent`, a plain
    `qwen3:4b` routing call with no memory search and no large model
    involved, timing out at 180s. Checking `ollama ps` mid-run confirmed
    the cause: with both models' working sets competing for the same 16GB,
    the system was under enough memory pressure that *even the small
    model's* calls slowed to a crawl. Swapping the challenger model to
    `llama3.2:latest` (~2.5GB, easily coexists with `qwen3:4b`'s ~3GB)
    resolved the thrashing immediately -- but surfaced a second, unrelated
    problem: `llama3.2` doesn't reliably call tools by their exact
    registered name or with correctly-typed flat arguments. A direct
    side-by-side test against Ollama's API (same `memory.search` schema,
    all three candidate models) showed `llama3.2` wrapping a plain string
    argument in an extra `{"type":"string","value":"..."}` object, while
    `qwen3:4b` and `qwen3.5:0.8b` both produced clean `{"query": "..."}`
    calls. In production, with all 5 `memory.*` tools available at once
    (not just `memory.search` in isolation), `llama3.2` went further and
    emitted a fabricated `tools.memory.search` tool name, which Orloj's
    tool permission check correctly rejected as unauthorized ("model
    requested unauthorized tool=tools.memory.search") -- dead-lettering
    every doable_clean case that reached node 8. Landed on `qwen3.5:0.8b`
    (~1GB resident, comfortably coexists with `qwen3:4b`) as the final
    choice: same tool-calling conventions as `qwen3:4b` (likely a
    vendor/training-lineage effect, Qwen vs. Llama, rather than a
    `llama3.2`-specific fluke -- worth treating as a general caution
    against mixing model families for tool-heavy agents), confirmed
    correct even with the full 5-tool memory set present, and still a
    genuinely different model (different generation and parameter count)
    for the dual-model comparison. Lesson for anyone reproducing this PoC:
    pick models that (a) fit in memory *simultaneously*, not just
    standalone, and (b) share tool-calling conventions if they'll both be
    exercising the same tool contract -- cross-family swaps aren't a safe
    drop-in even when the raw model quality looks comparable.

11. **One more candidate evaluated and rejected before settling on
    `qwen3.5:0.8b`: IBM's `granite4.1:3b`.** Pulled specifically to get a
    genuinely different vendor (not Alibaba, not Meta) with documented
    tool-calling support, and it passed the same tool-call-format tests
    `llama3.2` failed -- clean `memory.search` name and a flat string
    argument, even with all 5 memory tools present. It failed a different,
    more basic test: asked three times to draft a short CAM note for a GST
    OD credit case, it produced three unrelated **medical** notes
    (orthopedic, then urology, then ophthalmology -- one even cited "Dr.
    John Snow, 1860" for glaucoma), never once engaging with the actual
    subject matter of the prompt. Correct tool-calling format is necessary
    but not sufficient -- content generation needs its own check before a
    model is trusted for anything beyond routing/classification tokens.

12. **Session-hygiene, not an Orloj or PoC-design issue, but it explains
    several confusing symptoms above and is worth recording plainly: a
    second, unrelated process was squatting on the mocks' port the whole
    time.** `lsof -i :9000` turned up a second process --
    `/tmp/adk_poc_venv/bin/uvicorn mocks.main:app --host 127.0.0.1 --port
    9000`, started 2026-07-06 from a parallel Google ADK PoC that had
    apparently copied this project's `mocks/main.py` for its own use --
    bound directly to `127.0.0.1:9000` on the host, alongside (not instead
    of) the Docker container's own publish of the same port. Every curl or
    tool call to `http://127.0.0.1:9000/...` was landing on *one of the two*
    completely independent processes, each with its own in-memory
    `case_registry`, unpredictably. This -- not any bug in Orloj, the PoC's
    own mocks code, or the reseed safeguard added earlier -- is what caused
    the repeated "case not seeded" 404s that silently corrupted at least
    two results earlier in this session (SYN-003 misclassified as
    not_doable in one run, SYN-012 misclassified as not_doable in the
    12-case sweep). Confirmed via 10/10 consistent reads immediately after
    killing the stray process. Any of the sweep's earlier "Succeeded"
    results from before this was found and fixed should be treated as
    provisional until re-confirmed -- see EVIDENCE.md for which results
    come from before vs. after this fix. Lesson: when running long parallel
    investigations that reuse the same mock/service code, bind to distinct
    ports or namespaces, and treat unexplained intermittent failures as
    worth an `lsof`/port-conflict check before assuming the harness itself
    is at fault.

## Model-capability findings (not harness bugs)

- `llama3.2:3b` was fast (~2s/call) but unreliable on this graph's
  multi-step "call a tool, then restate the result" pattern -- it
  repeatedly echoed fragments of its own system prompt back as if they were
  its answer.
- `gpt-oss:20b` was reliable but too slow on this hardware (>30s/call,
  exceeded even the patched gateway timeout headroom at first).
- `qwen3:4b` (with default "thinking" mode) is the workable middle ground:
  reliable, but 15-70s/call, which sets the pace for the whole graph.
- Even `qwen3:4b` occasionally misreads a *successful* tool result (e.g.
  rm-bot-agent claimed "Perfios is unavailable" once when the mock had
  actually returned 200 OK) -- a content-quality issue, not a routing
  failure, since nothing in the graph branches on that specific claim.
- More seriously, `qwen3:4b` was observed (post-restart sweep, SYN-001)
  calling `mcp-evaluate` correctly -- the tool succeeded and the mock
  returned the right data (`mcp_result: fail, reasons: [CIBIL_SHORTFALL]`)
  -- but then, on the follow-up turn where the prompt asks it to "state
  the result plainly," it instead emitted a raw, unexecuted-looking
  `{"name": "mcp-evaluate", "arguments": {...}}` JSON blob as its final
  text. journey-controller-agent read that content-free blob and defaulted
  to `ROUTE_DOABLE_CLEAN` for a case that should have been `not_doable`.
  Unlike the earlier findings, this *is* a routing-relevant failure: the
  tool layer and Orloj's plumbing both worked correctly, but the model's
  own restatement step silently corrupted the business decision with no
  error anywhere in the trace. This is the clearest evidence yet that
  node 2/3's reliability is bounded by the chosen model's instruction-
  following consistency, not just its tool-calling format -- worth
  weighting heavily in any "should this be trusted for automated case
  routing" scorecard judgment, independent of how well Orloj itself
  performed.
