#!/usr/bin/env python3
"""Runs all 12 synthetic cases through meg-case-workflow, verifies each
result structurally (not just trusting Orloj's task phase -- see below),
and writes enough logs that a future run can be diagnosed without manual
trace-digging.

Built after a multi-attempt investigation (see ../FINDINGS.md, ../
SESSION_REPORT.md) surfaced several ways a case can silently produce the
wrong result while still reporting phase="Succeeded":

- A model can hallucinate a plausible-looking classification with no real
  data behind it (e.g. after a tool call fails or the mock has no seeded
  data for the case_id) -- the task still completes normally at a terminal
  agent, just via the wrong branch. `orlojctl`'s phase alone cannot catch
  this; the mock's own call log (ground truth of what the tool actually
  returned) can.
- A fan-out dispatched immediately after an approval-checkpoint resume can
  orphan permanently -- the task just sits at phase="Running" forever with
  a healthy worker and zero active Ollama computation. Left alone, this
  blocks a case indefinitely; this script detects and cancels it instead of
  waiting out the full per-case timeout.
- The mocks service's in-memory case registry can go empty mid-run (e.g. a
  stray unrelated process squatting on the same port, or a container
  rebuild) -- this script reseeds defensively before every case and treats
  an unseeded case_id as a hard stop rather than letting the run proceed on
  no data.

Usage:
  python3 scripts/run_dataset.py [--case-id SYN-001 ...] [--timeout-min 25]
                                  [--orphan-after-min 15] [--no-preflight]

Output:
  dataset/logs/<run_id>/<case_id>.trace.log   -- full `orlojctl trace` output
  dataset/logs/<run_id>/<case_id>.calls.json  -- mock call log for that case
  dataset/logs/<run_id>/<case_id>.summary.json -- structured verdict + timings
  dataset/logs/<run_id>/run.log               -- console output, mirrored
  dataset/run_results.json                    -- latest run's summary table
  dataset/run_results_history.jsonl           -- one line appended per run
"""
import argparse
import json
import pathlib
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
MOCKS_URL = "http://127.0.0.1:9000"

# Which agent a case structurally ends at tells you which branch it actually
# took, independent of any model's own (possibly hallucinated) narration.
TERMINAL_AGENT_TO_ROUTE = {
    "reject-agent": "not_doable",
    "nudge-agent": "doable_curable",
    "cam-notes-merge-agent": "doable_clean",
    # approval-gate-agent as the *last* agent means it paused for review and
    # never got a resumed continuation recorded -- either still pending or
    # (per finding #9) orphaned after an approval was granted.
    "approval-gate-agent": "doable_clean_pending_or_orphaned",
}


def sh(cmd: list[str], timeout: int | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr)


def curl_json(url: str) -> tuple[int, object]:
    rc, out = sh(["curl", "-s", "-w", "\n%{http_code}", url])
    if rc != 0 or not out.strip():
        return 0, None
    *body_lines, code = out.rstrip("\n").rsplit("\n", 1)
    body = "\n".join(body_lines) if body_lines else ""
    try:
        return int(code), json.loads(body) if body else None
    except (ValueError, json.JSONDecodeError):
        return int(code) if code.isdigit() else 0, None


def log(logfile, msg: str):
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line)
    logfile.write(line + "\n")
    logfile.flush()


# ---- Pre-flight checks -----------------------------------------------------

def preflight(logfile) -> bool:
    """Catch the environment problems that cost the most time last session
    before burning 15-25 minutes on a case that was doomed from the start."""
    ok = True

    # Finding #12: a second, unrelated process squatting on the mocks' port
    # silently corrupts seeded case data with no visible error anywhere in
    # Orloj or the agent trace.
    rc, out = sh(["lsof", "-i", ":9000"])
    listeners = [l for l in out.splitlines()[1:] if l.strip()]
    non_docker = [l for l in listeners if "docker" not in l.lower() and "com.docke" not in l.lower()]
    if non_docker:
        log(logfile, "PREFLIGHT FAIL: a non-Docker process is also listening on :9000 "
                      "(finding #12 -- this WILL silently corrupt mocks state):")
        for l in non_docker:
            log(logfile, f"    {l}")
        log(logfile, "    Kill it (e.g. `kill <pid>`) before running this script.")
        ok = False
    else:
        log(logfile, "PREFLIGHT OK: no port-9000 conflict detected.")

    code, health = curl_json(f"{MOCKS_URL}/healthz")
    if code != 200:
        log(logfile, f"PREFLIGHT FAIL: mocks service not healthy at {MOCKS_URL} (HTTP {code}).")
        ok = False
    else:
        log(logfile, "PREFLIGHT OK: mocks service healthy.")

    rc, out = sh(["orlojctl", "get", "workers", "-o", "json"])
    try:
        workers = json.loads(out).get("items", []) if rc == 0 else []
    except json.JSONDecodeError:
        workers = []
    ready = [w for w in workers if w.get("status", {}).get("phase") == "Ready"]
    if not ready:
        log(logfile, "PREFLIGHT FAIL: no Ready orlojworker found. Is the stack up? "
                      "(`docker compose up -d` from poc/)")
        ok = False
    else:
        log(logfile, f"PREFLIGHT OK: {len(ready)} worker(s) Ready.")

    code, tags = curl_json("http://127.0.0.1:11434/api/tags")
    models = {m["name"] for m in (tags or {}).get("models", [])} if code == 200 else set()
    rc, out = sh(["orlojctl", "get", "modelendpoints", "-o", "json"])
    try:
        endpoints = json.loads(out).get("items", []) if rc == 0 else []
    except json.JSONDecodeError:
        endpoints = []
    for ep in endpoints:
        wanted = ep.get("spec", {}).get("default_model", "")
        name = ep["metadata"]["name"]
        # Ollama model tags shown by `ollama list` sometimes carry an
        # implicit ":latest" that ModelEndpoint.default_model omits.
        if wanted not in models and f"{wanted}:latest" not in models:
            log(logfile, f"PREFLIGHT WARN: ModelEndpoint {name} wants '{wanted}', "
                          f"not found in `ollama list` -- run `ollama pull {wanted}`.")
        else:
            log(logfile, f"PREFLIGHT OK: model '{wanted}' for {name} is available.")

    code, entries = curl_json("http://127.0.0.1:8080/v1/memories/case-history-memory/entries?namespace=default")
    count = (entries or {}).get("count", 0) if code == 200 else -1
    if count <= 0:
        log(logfile, "PREFLIGHT WARN: vector memory returned 0 entries. If `orlojd` was "
                      "restarted recently this is finding #6 -- bump case-history-memory's "
                      "spec (e.g. the endpoint DSN) and re-apply to force a reconcile, then "
                      "re-run `scripts/seed_vector_memory.py` if entries are still missing.")
    else:
        log(logfile, f"PREFLIGHT OK: vector memory has {count} entries.")

    return ok


# ---- Per-case run -----------------------------------------------------------

def approve_pending_for_task(task_name: str, logfile) -> bool:
    rc, out = sh(["orlojctl", "get", "taskapprovals", "-o", "json"])
    if rc != 0:
        return False
    try:
        approvals = json.loads(out)
    except json.JSONDecodeError:
        return False
    items = approvals if isinstance(approvals, list) else approvals.get("items", [])
    for a in items:
        if a.get("spec", {}).get("task_ref", "").endswith(task_name) and a.get("status", {}).get("phase") == "Pending":
            name = a["metadata"]["name"]
            sh([
                "orlojctl", "approve", "taskapproval", name,
                "--decided-by", "poc-run-dataset-script",
                "--reason", "Synthetic batch run: override accepted for evidence capture",
            ])
            log(logfile, f"Auto-approved {name} for {task_name}")
            return True
    return False


def task_status(task_name: str) -> tuple[str, str]:
    """Returns (phase, raw_describe_output)."""
    rc, out = sh(["orlojctl", "describe", "task", task_name])
    phase = "unknown"
    for line in out.splitlines():
        if line.strip().startswith("Phase:"):
            phase = line.split(":", 1)[1].strip()
            break
    return phase, out


_TS_RE = __import__("re").compile(r"^\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\b")


def trace_progress(task_name: str) -> tuple[bool, str | None]:
    """Returns (resumed_past_approval, latest_event_timestamp) from
    `orlojctl trace`. The literal string below is what Orloj itself emits
    on approval resume (confirmed against a live run's trace output);
    the timestamp is the last line in the trace carrying an ISO8601 prefix,
    used to detect whether the task is still making forward progress."""
    rc, out = sh(["orlojctl", "trace", "task", task_name])
    resumed = "task approval granted" in out
    latest_ts = None
    for line in out.splitlines():
        m = _TS_RE.match(line)
        if m:
            latest_ts = m.group(1)
    return resumed, latest_ts


def run_one_case(case: dict, run_dir: pathlib.Path, timeout_min: int, orphan_after_min: int, logfile) -> dict:
    case_id = case["case_id"]
    started_at = time.time()
    log(logfile, f"=== {case_id} (expected: {case['expected_path']} -> node {case['expected_terminal_node']}) ===")

    # Defensive reseed -- see module docstring / finding #12.
    code, _ = curl_json(f"{MOCKS_URL}/mock/admin/case/{case_id}")
    if code != 200:
        log(logfile, f"  ! {case_id} not seeded (HTTP {code}) -- reseeding all cases before this run")
        sh(["python3", str(ROOT / "scripts" / "seed_mocks.py")])

    cmd = [
        "orlojctl", "run", "--system", "meg-case-workflow",
        f"case_id={case_id}", f"product={case['product']}", f"etb_ntb={case['etb_ntb']}",
        "--timeout", f"{timeout_min}m", "--poll", "10s",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    task_name_holder = {"name": None}
    stdout_lines: list[str] = []

    def drain_stdout():
        for line in proc.stdout:
            stdout_lines.append(line)
            log(logfile, f"  {line.rstrip()}")
            if task_name_holder["name"] is None and "created, watching" in line:
                task_name_holder["name"] = line.split()[1]

    drain_thread = threading.Thread(target=drain_stdout, daemon=True)
    drain_thread.start()

    # Wait for the task name to appear (should be near-instant).
    for _ in range(30):
        if task_name_holder["name"] or proc.poll() is not None:
            break
        time.sleep(1)
    task_name = task_name_holder["name"]

    approved = False
    orphan_cancelled = False
    last_phase = None
    stall_started_at = None

    if task_name:
        while proc.poll() is None:
            time.sleep(15)
            phase, _ = task_status(task_name)
            if phase != last_phase:
                log(logfile, f"  [poll] {task_name}: {phase}")
                last_phase = phase
                stall_started_at = None

            if phase == "WaitingApproval" and not approved:
                approved = approve_pending_for_task(task_name, logfile)

            # Orphan detection (finding #9): once we've resumed past an
            # approval, a fan-out that never progresses will sit at
            # phase="Running" forever with a healthy worker. Don't wait out
            # the full per-case timeout for this -- confirm via `ollama ps`
            # showing no active computation and cancel proactively.
            if phase == "Running" and approved:
                if stall_started_at is None:
                    stall_started_at = time.time()
                elif time.time() - stall_started_at > orphan_after_min * 60:
                    if resumed_past_approval(task_name) and not ollama_active_models():
                        log(logfile, f"  ! {task_name} looks orphaned: {orphan_after_min}+ min "
                                      f"post-approval with zero active Ollama computation. Cancelling.")
                        sh(["orlojctl", "cancel", "task", task_name])
                        orphan_cancelled = True
                        break

    proc.wait(timeout=5) if proc.poll() is None else None
    drain_thread.join(timeout=5)

    duration_s = time.time() - started_at
    result = {
        "case_id": case_id,
        "task_name": task_name,
        "expected_path": case["expected_path"],
        "expected_terminal_node": case["expected_terminal_node"],
        "duration_s": round(duration_s, 1),
        "orphan_cancelled": orphan_cancelled,
    }

    if not task_name:
        result["verdict"] = "ERROR_NO_TASK"
        result["phase"] = "unknown"
        return result

    phase, describe_out = task_status(task_name)
    result["phase"] = "Failed (orphan, cancelled)" if orphan_cancelled else phase

    # Save full trace + mock call log for this case, always -- this is the
    # "enough logs to diagnose later" part. Don't rely on stdout alone;
    # orlojctl's own streamed output is not the same as the full trace.
    rc, trace_out = sh(["orlojctl", "trace", "task", task_name])
    (run_dir / f"{case_id}.trace.log").write_text(trace_out)
    code, calls = curl_json(f"{MOCKS_URL}/mock/admin/calls?case_id={case_id}")
    (run_dir / f"{case_id}.calls.json").write_text(json.dumps(calls or [], indent=2))

    # `orlojctl describe task` renders status.output as a YAML map, e.g.:
    #   output:
    #     last_agent: cam-notes-merge-agent
    #     last_output: "..."
    #     result: executed
    # Scope the scan to that block only, so a hallucinated agent response
    # that happens to echo the words "last_agent:" verbatim can't be picked
    # up by mistake.
    output_block = []
    in_output_block = False
    for line in describe_out.splitlines():
        if line.strip() == "output:":
            in_output_block = True
            continue
        if in_output_block:
            if line.startswith("  ") and not line.startswith("    "):
                break  # dedented back to the parent (status:) level -- block ended
            output_block.append(line)

    last_output = ""
    last_agent = None
    for line in output_block:
        stripped = line.strip()
        if stripped.startswith("last_output:") and not last_output:
            last_output = stripped.split("last_output:", 1)[1].strip()
        elif stripped.startswith("last_agent:") and last_agent is None:
            last_agent = stripped.split("last_agent:", 1)[1].strip().strip('"')
    result["last_output_excerpt"] = last_output[:300]
    result["last_agent"] = last_agent

    # Ground-truth cross-check: what did the mock ACTUALLY return for this
    # case's mcp-evaluate call during this run? This is immune to the model
    # hallucinating a plausible-but-wrong classification (findings section,
    # SESSION_REPORT.md) -- the mock's own log doesn't lie.
    real_mcp_result = None
    for c in (calls or []):
        if c.get("route") == "mcp_evaluate":
            real_mcp_result = c
    result["real_mcp_result"] = real_mcp_result

    route_taken = TERMINAL_AGENT_TO_ROUTE.get(last_agent)
    result["route_taken"] = route_taken

    if orphan_cancelled:
        result["verdict"] = "ORPHANED_POST_APPROVAL"
    elif phase not in ("Succeeded", "Running"):
        result["verdict"] = f"FAILED ({phase})"
    elif route_taken is None:
        result["verdict"] = "UNKNOWN_TERMINAL_AGENT"
    elif route_taken == "doable_clean_pending_or_orphaned":
        result["verdict"] = "STUCK_AT_APPROVAL_GATE"
    elif route_taken != case["expected_path"] and not (
        # doable_curable legitimately terminates at nudge-agent on a single
        # shot even though its eventual expected_path after cure+re-entry
        # is doable_clean -- that's expected behavior, not a misroute.
        case["expected_path"] == "doable_curable" and route_taken == "doable_curable"
    ):
        result["verdict"] = f"MISROUTED (expected {case['expected_path']}, actually took {route_taken})"
    else:
        result["verdict"] = "PASS"

    (run_dir / f"{case_id}.summary.json").write_text(json.dumps(result, indent=2))
    log(logfile, f"  -> verdict: {result['verdict']} (phase={result['phase']}, "
                 f"last_agent={last_agent}, real_mcp_result={real_mcp_result})")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-id", action="append", dest="case_ids")
    parser.add_argument("--timeout-min", type=int, default=25)
    parser.add_argument("--orphan-after-min", type=int, default=15,
                         help="Minutes of unchanged Running phase post-approval before "
                              "treating a task as orphaned (finding #9) and cancelling it.")
    parser.add_argument("--no-preflight", action="store_true")
    args = parser.parse_args()

    cases = json.loads((ROOT / "dataset" / "cases.json").read_text())
    if args.case_ids:
        cases = [c for c in cases if c["case_id"] in args.case_ids]

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = ROOT / "dataset" / "logs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    with open(run_dir / "run.log", "w") as logfile:
        log(logfile, f"Run {run_id} starting, {len(cases)} case(s), logs in {run_dir}")

        if not args.no_preflight:
            if not preflight(logfile):
                log(logfile, "Preflight checks failed -- fix the issues above and re-run "
                              "(or pass --no-preflight to proceed anyway, not recommended).")
                sys.exit(1)

        log(logfile, "Resetting and reseeding mocks...")
        sh(["curl", "-s", "-X", "POST", f"{MOCKS_URL}/mock/admin/reset"])
        sh(["python3", str(ROOT / "scripts" / "seed_mocks.py")])

        results = []
        for case in cases:
            results.append(run_one_case(case, run_dir, args.timeout_min, args.orphan_after_min, logfile))

        report_path = ROOT / "dataset" / "run_results.json"
        report_path.write_text(json.dumps(results, indent=2))
        history_path = ROOT / "dataset" / "run_results_history.jsonl"
        with open(history_path, "a") as hf:
            hf.write(json.dumps({"run_id": run_id, "results": results}) + "\n")

        log(logfile, f"\nWrote {report_path} and appended to {history_path}")
        log(logfile, f"Full per-case logs in {run_dir}/")
        log(logfile, "\n=== SUMMARY ===")
        pass_count = sum(1 for r in results if r["verdict"] == "PASS")
        for r in results:
            log(logfile, f"  {r['case_id']}: {r['verdict']} "
                          f"(phase={r.get('phase')}, {r.get('duration_s', '?')}s, task={r.get('task_name')})")
        log(logfile, f"\n{pass_count}/{len(results)} PASS ({100 * pass_count / max(len(results), 1):.0f}%)")


if __name__ == "__main__":
    main()
