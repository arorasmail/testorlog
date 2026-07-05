# MEG AI Factory PoC — Orloj implementation

Implements `../MEG_AI_Factory_PoC_Spec.md` on [Orloj](https://github.com/OrlojHQ/orloj).
See `FINDINGS.md` for what this build revealed about Orloj itself, and
`EVIDENCE.md` for the Section 7 scorecard evidence table.

## Layout

| Path | What |
|---|---|
| `docker-compose.yml` | Orloj (patched images, see below) + Postgres/pgvector + NATS + the mock services |
| `orloj-patch/` | Two small local patches to Orloj's runtime, and the pre-built image tags they produce |
| `mocks/` | FastAPI stand-ins for MCP, CG PAN, Perfios, WABA (Section 3) |
| `dataset/` | 12 synthetic cases, 18 seeded historical cases, and the Journey Controller routing rule |
| `orloj-resources/` | Every Orloj manifest: agents, the AgentSystem graph, tools, model endpoints, memory, secrets, task templates, task schedules, the task webhook |
| `scripts/` | Seeding and orchestration helpers (see below) |

## One-time setup

```bash
# 1. Build the patched Orloj images (see orloj-patch/README.md for why)
git clone https://github.com/OrlojHQ/orloj.git /tmp/orloj
cd /tmp/orloj && git apply /path/to/poc/orloj-patch/orloj-local-dev-patches.patch
docker build --target orlojd -t poc-orlojd:patched .
docker build --target orlojworker -t poc-orlojworker:patched .

# 2. Pull the Ollama models used as ModelEndpoint stand-ins
ollama pull qwen3:4b        # neev-slm-stub
ollama pull qwen3.5:latest  # lendingiq-challenger-stub
ollama pull nomic-embed-text  # nomic-embed-stub (embeddings)

# 3. Bring up the stack
cd poc/
docker compose up -d
orlojctl apply -f orloj-resources/  # order matters less than it looks; apply picks up dependencies fine on a second pass if anything errors

# 4. Seed mocks and vector memory
python3 scripts/seed_mocks.py
python3 scripts/seed_vector_memory.py
```

**After any `orlojd` restart**, re-apply the Memory resource with a trivial
spec change to force a re-reconcile — see FINDINGS.md #6. Without this,
`memory.search`/`memory.list` silently return zero results.

## Running cases

```bash
# One case, watched live:
orlojctl run --system meg-case-workflow case_id=SYN-001 product=DDOD etb_ntb=NTB --timeout 10m

# The full dataset (slow -- 15-25 min/case at current local-model speeds):
python3 scripts/run_dataset.py

# Drive node 1 via the actual webhook (a few cases, event-driven):
python3 scripts/replay_los_events.py SYN-001 SYN-003
```

For CGTMSE-adverse cases, watch for `WaitingApproval` and approve manually:

```bash
orlojctl get taskapprovals
orlojctl approve taskapproval <name> --decided-by you@example.com --reason "..."
```

## Known rough edges (see FINDINGS.md for full detail)

- Local Ollama models are slow (15-70s/call with `qwen3:4b`'s thinking mode)
  and a full doable_clean case can take 15-25 minutes end to end. Swap in
  faster local models or real API keys if you need faster iteration.
- Running many cases concurrently contends for the same local Ollama
  instance and slows everything down further; a `max-concurrent-tasks`
  bump on `orlojworker-a` doesn't help since the bottleneck is the shared
  model server, not Orloj.
- Rebuilding `mocks/` after editing `mocks/main.py` requires
  `docker compose up -d --build mocks` -- easy to forget, and the container
  will otherwise silently keep serving the old routes.
# testorlog
