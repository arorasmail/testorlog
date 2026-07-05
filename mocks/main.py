"""Mock services for the MEG AI Factory PoC (Section 3 of the spec).

Covers the four outward tool calls the harness makes mid-workflow: MCP eval,
CG PAN, Perfios/AA, and WABA. Node 1's "mock LOS webhook" (Section 3.1) is not
a passive stub here -- it's the inbound trigger into the harness, so it is
realized as Orloj's native TaskWebhook resource. The replay script plays the
role of Lentra/FinAgg and POSTs Section 3.1's event payload shape directly at
that TaskWebhook endpoint (see scripts/replay_los_events.py).

Orloj's `http` tool type always POSTs the agent's tool input as JSON to a
fixed `spec.endpoint` (no per-call query params, no path templating), so every
route here is POST-only. Fault injection and MCP inputs are data-driven: seed
each case's live attributes via /mock/admin/seed before a run (see
scripts/seed_mocks.py) and the mock looks them up by case_id -- this also
mirrors a real MCP/CGTMSE service, which would pull bureau/AMB data itself
rather than trust the calling agent to supply a CIBIL score. A `?fault=` query
override is also accepted on each route for quick manual curl testing.

The 3b "cure" mechanic: a doable_curable case carries a `cure` block naming
the WABA nudge stage after which its underlying fields flip to passing values
(see dataset/RULES.md). waba_send applies that flip the moment the matching
nudge is sent, so the next scheduled re-entry into node 2 sees updated data.
"""

from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(title="MEG AI Factory PoC Mocks")

call_log: list[dict] = []
case_registry: dict[str, dict] = {}

NUDGE_STAGE = {"NUDGE_T1": "T+1", "NUDGE_T2": "T+2", "NUDGE_T5": "T+5"}


def log_call(route: str, **fields):
    call_log.append({"route": route, "ts": datetime.now(timezone.utc).isoformat(), **fields})


def seeded_fault(case_id: str) -> str:
    return case_registry.get(case_id, {}).get("tool_fault", "none")


# ---- 3.2 MCP evaluation -----------------------------------------------------

class McpEvaluate(BaseModel):
    case_id: str


@app.post("/mock/mcp/evaluate")
def mcp_evaluate(req: McpEvaluate, fault: str | None = Query(default=None)):
    if fault == "mcp_down" or seeded_fault(req.case_id) == "mcp_down":
        raise HTTPException(status_code=503)
    case = case_registry.get(req.case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"case {req.case_id} not seeded")
    reasons = []
    if case["cibil"] < 700:
        reasons.append("CIBIL_SHORTFALL")
    if case["amb_amc_status"] == "shortfall":
        reasons.append("AMB_AMC_SHORTFALL")
    if case["vintage_months"] < 12:
        reasons.append("VINTAGE_INSUFFICIENT")
    result = {"mcp_result": "fail" if reasons else "pass", "reasons": reasons}
    log_call("mcp_evaluate", case_id=req.case_id, **result)
    return result


# ---- 3.3 CGTMSE / CG PAN ----------------------------------------------------
# Spec's contract is GET /mock/cgpan/{pan}; kept below for manual inspection.
# The Orloj Tool targets the POST alias since the `http` tool type always
# POSTs a fixed endpoint. This PoC maps pan == case_id.

class CgPanLookup(BaseModel):
    pan: str


def _cgpan_result(pan: str, fault: str | None):
    if fault == "cgpan_down" or seeded_fault(pan) == "cgpan_down":
        raise HTTPException(status_code=503)
    case = case_registry.get(pan, {})
    adverse = case.get("cgtmse_result") == "adverse"
    result = {"eligible": not adverse, "reason_code": "CGTMSE_ADVERSE" if adverse else None}
    log_call("cgpan", pan=pan, **result)
    return result


@app.post("/mock/cgpan")
def cgpan_post(req: CgPanLookup, fault: str | None = Query(default=None)):
    return _cgpan_result(req.pan, fault)


@app.get("/mock/cgpan/{pan}")
def cgpan_get(pan: str, fault: str | None = Query(default=None)):
    return _cgpan_result(pan, fault)


# ---- 3.4 Perfios / Account Aggregator --------------------------------------

class PerfiosAnalyze(BaseModel):
    case_id: str
    doc_ref: str


@app.post("/mock/perfios/analyze")
def perfios_analyze(req: PerfiosAnalyze, fault: str | None = Query(default=None)):
    if fault == "perfios_down" or seeded_fault(req.case_id) == "perfios_down":
        log_call("perfios_analyze", case_id=req.case_id, status=503)
        raise HTTPException(status_code=503)
    result = {"status": "ok", "extracted": {"doc_ref": req.doc_ref, "verified": True}}
    log_call("perfios_analyze", case_id=req.case_id, status=200)
    return result


# ---- 3.5 WABA notification --------------------------------------------------

class WabaSend(BaseModel):
    case_id: str
    template: Literal["NUDGE_T1", "NUDGE_T2", "NUDGE_T5"]
    channel: Literal["WHATSAPP"]


@app.post("/mock/waba/send")
def waba_send(req: WabaSend):
    log_call("waba_send", **req.model_dump())
    case = case_registry.get(req.case_id)
    if case is not None:
        cure = case.get("cure")
        if cure and cure.get("cures_at") == NUDGE_STAGE[req.template]:
            case.update(cure["cured_fields"])
            case["cure"] = None
            log_call("cure_applied", case_id=req.case_id, cured_fields=cure["cured_fields"])
    return {"sent": True}


# ---- Node 3b nudge cadence tracking (not in Section 3, but needed so the
# nudge agent knows which of NUDGE_T1/T2/T5 is next due for a case; the case
# system of record would own this in production) --------------------------

class NextNudgeReq(BaseModel):
    case_id: str


NUDGE_SEQUENCE = ["NUDGE_T1", "NUDGE_T2", "NUDGE_T5"]


@app.post("/mock/admin/next-nudge")
def next_nudge(req: NextNudgeReq):
    case = case_registry.get(req.case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"case {req.case_id} not seeded")
    count = case.get("nudge_count", 0)
    if count >= len(NUDGE_SEQUENCE):
        return {"template": "EXHAUSTED"}
    template = NUDGE_SEQUENCE[count]
    case["nudge_count"] = count + 1
    log_call("next_nudge", case_id=req.case_id, template=template)
    return {"template": template}


# ---- Admin: seed case config + inspect call log (test harness only) -------

class CaseSeed(BaseModel):
    case_id: str
    cibil: int
    amb_amc_status: Literal["met", "shortfall"]
    vintage_months: int
    cgtmse_result: Literal["eligible", "adverse"] = "eligible"
    tool_fault: str = "none"
    cure: dict | None = None


@app.post("/mock/admin/seed")
def seed_cases(cases: list[CaseSeed]):
    for c in cases:
        case_registry[c.case_id] = c.model_dump()
    return {"seeded": len(cases)}


@app.get("/mock/admin/case/{case_id}")
def get_case(case_id: str):
    case = case_registry.get(case_id)
    if case is None:
        raise HTTPException(status_code=404)
    return case


@app.get("/mock/admin/calls")
def get_calls(route: str | None = None, case_id: str | None = None):
    results = call_log
    if route:
        results = [c for c in results if c["route"] == route]
    if case_id:
        results = [c for c in results if c.get("case_id") == case_id or c.get("pan") == case_id]
    return results


@app.post("/mock/admin/reset")
def reset():
    call_log.clear()
    case_registry.clear()
    return {"reset": True}


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
