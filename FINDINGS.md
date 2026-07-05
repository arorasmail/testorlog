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
   automatic recovery.** SYN-011's run reached node 8's fan-out, logged
   `agent message attempt started` for cam-notes-neev-agent's retry
   (attempt 2/1) at 16:08:35, then produced zero further activity. Over two
   hours later, `orlojworker-a`'s own logs showed `at capacity current=0
   max=4` (genuinely idle) and the worker's heartbeat was current and
   healthy -- so this wasn't a dead worker, a network partition, or a slow
   model call still in flight. The task simply stayed `Running` forever
   with an in-flight message that nothing ever resumed, retried past, or
   dead-lettered. Orloj's docs describe leases, heartbeats, and dead-letter
   states as exactly the mechanism meant to make this kind of failure
   visible ("Workers claim tasks with leases and heartbeats... dead-letter
   states make failure visible") -- here it silently didn't. No workaround
   attempted beyond `orlojctl cancel task`; worth a dedicated reproduction
   (e.g. deliberately killing/restarting a worker mid-tool-call) before
   concluding whether this is lease-expiry-specific or broader.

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
