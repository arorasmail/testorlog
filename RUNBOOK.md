# Runbook — rebuild and re-run this PoC from scratch

Every command needed to reproduce this session, in order. Copy-pasteable
from `poc/` unless noted. See `README.md` for a short version, `FINDINGS.md`
for *why* several of these steps exist, and `SESSION_REPORT.md` for the
full narrative.

Assumes macOS with Homebrew, Docker Desktop, and Ollama already installed.

---

## 0. Prerequisites

```bash
# Tools this runbook assumes are already on PATH
docker --version
brew --version
ollama --version
python3 --version
git --version
```

Install `orlojctl` if you don't have it:

```bash
brew tap OrlojHQ/orloj
brew install orlojctl
```

---

## 1. Pull the Ollama models

```bash
ollama pull qwen3:4b          # neev-slm-stub -- most agents
ollama pull qwen3.5:latest    # lendingiq-challenger-stub -- node 8's second model
ollama pull nomic-embed-text  # nomic-embed-stub -- embeddings for vector memory

# Make sure the Ollama server is actually running
curl -s http://127.0.0.1:11434/api/tags >/dev/null && echo "ollama: running" \
  || (ollama serve > /tmp/ollama.log 2>&1 & sleep 2 && echo "ollama: started")
```

---

## 2. Patch and build the Orloj images

Orloj's released images have two hard limitations that block this PoC
outright (see `FINDINGS.md` #1-2): no way to allow tool calls to a private
docker-compose network address, and a hardcoded 30s model-gateway timeout
too short for local models. `orloj-patch/orloj-local-dev-patches.patch`
fixes both, opt-in only.

```bash
git clone https://github.com/OrlojHQ/orloj.git /tmp/orloj-src
cd /tmp/orloj-src
git apply /path/to/poc/orloj-patch/orloj-local-dev-patches.patch

docker build --target orlojd -t poc-orlojd:patched .
docker build --target orlojworker -t poc-orlojworker:patched .

cd -   # back to poc/
```

Verify the images exist:

```bash
docker images | grep poc-orlojd
docker images | grep poc-orlojworker
```

`docker-compose.yml` already sets `ORLOJ_TOOL_ALLOW_PRIVATE_ENDPOINTS=true`
and `ORLOJ_MODEL_GATEWAY_TIMEOUT_SECONDS=240` on both `orlojd` and
`orlojworker-a` — nothing further to configure for the patches to take
effect.

---

## 3. Bring up the stack

```bash
cd poc/

# .env is git-ignored; generate it fresh if missing
cat > .env <<EOF
POSTGRES_USER=orloj
POSTGRES_PASSWORD=orloj
POSTGRES_DB=orloj
ORLOJ_PORT=8080
ORLOJ_AUTH_MODE=off
ORLOJ_SECRET_ENCRYPTION_KEY=$(openssl rand -base64 32)
MOCKS_PORT=9000
EOF

docker compose up -d

# Wait for health, then verify
sleep 5
docker ps --filter name=poc- --format '{{.Names}}: {{.Status}}'
curl -s http://127.0.0.1:8080/healthz
curl -s http://127.0.0.1:9000/healthz
orlojctl get workers
```

Expect all 5 containers `Up ... (healthy)` (nats has no healthcheck, that's
fine), both `healthz` calls returning `{"status":"ok"}`, and `worker-a`
showing `Ready`.

---

## 4. Apply all Orloj resources

Order matters a little (secrets/model-endpoints/tools before agents before
the agent-system before webhooks/schedules/tasks that reference it), but
`orlojctl apply -f <dir>` on each subdirectory in this order works cleanly:

```bash
orlojctl apply -f orloj-resources/secrets/
orlojctl apply -f orloj-resources/model-endpoints/
orlojctl apply -f orloj-resources/tools/
orlojctl apply -f orloj-resources/memories/
orlojctl apply -f orloj-resources/agents/
orlojctl apply -f orloj-resources/agent-systems/
orlojctl apply -f orloj-resources/tasks/
orlojctl apply -f orloj-resources/task-webhooks/
orlojctl apply -f orloj-resources/task-schedules/
```

Verify:

```bash
orlojctl get modelendpoints    # all Ready
orlojctl get tools             # all Ready
orlojctl get memories          # case-history-memory: Ready
orlojctl get agents            # all 11 Ready
orlojctl get agentsystems      # meg-case-workflow: Ready, 11 agents
orlojctl get taskwebhooks      # los-webhook: Ready, has an endpointPath
orlojctl get taskschedules     # 3 schedules, suspend=true
orlojctl graph agentsystem meg-case-workflow   # sanity-check the graph shape
```

---

## 5. Seed the mocks and vector memory

```bash
# Case data (cibil/AMB/vintage/cgtmse/fault/cure) into the mock service's
# in-memory registry -- this is wiped every time the mocks container
# restarts, so re-run this after any `docker compose up -d --build mocks`
# or `docker compose restart mocks`.
python3 scripts/seed_mocks.py

# 18 historical cases into Orloj's pgvector-backed memory (real embeddings
# via Ollama). This is wiped only if the underlying orloj_memory Postgres
# table is dropped -- normally a one-time step.
python3 scripts/seed_vector_memory.py

# Verify
curl -s "http://127.0.0.1:9000/mock/admin/case/SYN-001"
orlojctl memory-entries case-history-memory --limit 5
orlojctl memory-entries case-history-memory --query "GST OD NTB AMB shortfall cured" --limit 3
```

**If `memory-entries` returns `count=0` despite the seed script succeeding**,
`orlojd` restarted at some point since the Memory resource last reconciled
successfully (FINDINGS.md #6). Force a re-reconcile:

```bash
# Edit orloj-resources/memories/case-history-memory.yaml: change anything
# in `spec` (e.g. append &foo=bar to the endpoint DSN), then:
orlojctl apply -f orloj-resources/memories/case-history-memory.yaml
sleep 3
orlojctl describe memory case-history-memory   # phase should flip to Ready with a bumped observedGeneration
orlojctl memory-entries case-history-memory --limit 5   # should now return 18
```

---

## 6. Run individual cases

One case at a time, watched live (`--timeout` is the client's patience, not
a hard task timeout -- expect **15-25 minutes per doable_clean case** at
local-model speeds; not_doable/doable_curable cycles are faster, 3-6 min):

```bash
# Reset + reseed mocks before every run (fault/cure state can get consumed by prior runs)
curl -s -X POST http://127.0.0.1:9000/mock/admin/reset >/dev/null
python3 scripts/seed_mocks.py

# not_doable (fast, ~3-6 min): scoring -> journey-controller -> reject
orlojctl run --system meg-case-workflow case_id=SYN-001 product=DDOD etb_ntb=NTB --timeout 10m

# doable_clean (slow, ~15-25 min): full node 4-9 chain incl. delegation + dual-model + vector recall
orlojctl run --system meg-case-workflow case_id=SYN-003 product=GST_OD etb_ntb=NTB --timeout 25m

# doable_curable (moderate, ~5-10 min): nudge-agent sends the next due WABA template
orlojctl run --system meg-case-workflow case_id=SYN-006 product=GST_OD etb_ntb=NTB --timeout 10m

# doable_clean + perfios_down (tests resilience/graceful degradation)
orlojctl run --system meg-case-workflow case_id=SYN-011 product=GST_OD etb_ntb=NTB --timeout 25m

# doable_clean + CGTMSE adverse (pauses for human approval -- see step 7)
orlojctl run --system meg-case-workflow case_id=SYN-010 product=DDOD etb_ntb=ETB --timeout 25m
```

Inspect any run afterward:

```bash
orlojctl get tasks
orlojctl describe task <task-name>
orlojctl trace task <task-name>
orlojctl logs task/<task-name>
```

Cancel a task that's stuck or no longer needed:

```bash
orlojctl cancel task <task-name>
```

---

## 7. Handle the human approval gate (node 7)

When a case's CGTMSE check comes back adverse, the client watch will show
`WaitingApproval` and hang there until a decision is made. In a second
terminal:

```bash
orlojctl get taskapprovals

orlojctl approve taskapproval <name> \
  --decided-by "you@example.com" \
  --reason "Override: adverse CGTMSE flag accepted, additional collateral pledged"

# or to deny:
orlojctl deny taskapproval <name> --decided-by "you@example.com" --reason "..."

# Confirm the decision + reason code landed on the resource
orlojctl describe taskapproval <name>
```

The original `orlojctl run` in the first terminal resumes automatically
once the decision is recorded.

---

## 8. Verify the cure mechanic manually (optional, useful for debugging)

```bash
# Check current state of a curable case
curl -s http://127.0.0.1:9000/mock/admin/case/SYN-006

# Confirm the tool sequence a nudge-agent run should reproduce:
curl -s -X POST http://127.0.0.1:9000/mock/admin/next-nudge \
  -H 'Content-Type: application/json' -d '{"case_id":"SYN-006"}'
# -> {"template":"NUDGE_T1"}

curl -s -X POST http://127.0.0.1:9000/mock/waba/send \
  -H 'Content-Type: application/json' \
  -d '{"case_id":"SYN-006","template":"NUDGE_T1","channel":"WHATSAPP"}'

# Cure should now be applied
curl -s http://127.0.0.1:9000/mock/admin/case/SYN-006

# Re-evaluation should now pass
curl -s -X POST http://127.0.0.1:9000/mock/mcp/evaluate \
  -H 'Content-Type: application/json' -d '{"case_id":"SYN-006"}'
```

---

## 9. Drive node 1 via the actual webhook (event-driven trigger)

Instead of `orlojctl run`, prove the harness reacts to an inbound signed
event the way Lentra/FinAgg would send one:

```bash
python3 scripts/replay_los_events.py SYN-001 SYN-003
```

This signs and POSTs each case's `LEAD_CREATED`/`APPLICATION_STARTED`
events to the `TaskWebhook`'s live endpoint, creating real Tasks. Watch
them the normal way:

```bash
orlojctl get tasks
```

---

## 10. Run the full 12-case dataset

```bash
python3 scripts/run_dataset.py
# or a subset:
python3 scripts/run_dataset.py --case-id SYN-002 --case-id SYN-004

# Results land in dataset/run_results.json
cat dataset/run_results.json
```

This script auto-approves any pending review it encounters (labeled as a
synthetic batch decision) so a full unattended sweep can complete — for a
real evaluation run, approve manually per step 7 instead so the decision
reflects an actual reviewer judgment.

---

## 11. Test the node 3b durable nudge loop via TaskSchedule

The 3 per-case schedules ship suspended. To actually drive a case through
its nudge cadence on a timer instead of manual `orlojctl run` calls:

```bash
# Un-suspend the schedule for a specific case (edit suspend: false in the
# YAML, or patch directly):
orlojctl edit taskschedule syn-006-recheck   # set spec.suspend: false, save

# Watch it fire once a minute
orlojctl get taskschedules
orlojctl get tasks   # new syn-006-recheck-template-based tasks appear each cycle

# Once the case reaches a terminal outcome, suspend it again to stop the
# schedule re-running an already-resolved case:
orlojctl edit taskschedule syn-006-recheck   # set spec.suspend: true, save
```

**Restart-survival test** (not yet run this session — see
`SESSION_REPORT.md` §7): while a schedule is actively mid-cycle,

```bash
docker compose restart orlojworker-a
# then confirm the in-flight nudge task resumes/re-claims correctly rather
# than getting orphaned (see FINDINGS.md #9 for a related failure mode
# observed elsewhere in this session -- worth specifically checking here)
orlojctl get tasks
orlojctl trace task <task-name>
```

---

## 12. Rebuilding the mocks service after editing `mocks/main.py`

Easy to forget (bit us once this session — see `FINDINGS.md`'s process
notes): editing `mocks/main.py` does nothing to the running container
until you rebuild it.

```bash
docker compose up -d --build mocks
sleep 2
python3 scripts/seed_mocks.py   # container restart wipes in-memory state
```

---

## 13. Teardown

```bash
docker compose down          # stop and remove containers, keep the postgres volume
docker compose down -v       # also wipe the postgres volume (loses all Orloj resource state + seeded memory)
```

To fully reset and start over from step 3, run `docker compose down -v`
then repeat from step 3 onward (steps 1-2 don't need repeating unless the
Ollama models or patched images were also removed).

---

## Quick reference: full clean run, start to finish

```bash
cd poc/
docker compose down -v 2>/dev/null
docker compose up -d
sleep 8
orlojctl apply -f orloj-resources/secrets/
orlojctl apply -f orloj-resources/model-endpoints/
orlojctl apply -f orloj-resources/tools/
orlojctl apply -f orloj-resources/memories/
orlojctl apply -f orloj-resources/agents/
orlojctl apply -f orloj-resources/agent-systems/
orlojctl apply -f orloj-resources/tasks/
orlojctl apply -f orloj-resources/task-webhooks/
orlojctl apply -f orloj-resources/task-schedules/
python3 scripts/seed_mocks.py
python3 scripts/seed_vector_memory.py
orlojctl run --system meg-case-workflow case_id=SYN-001 product=DDOD etb_ntb=NTB --timeout 10m
```
