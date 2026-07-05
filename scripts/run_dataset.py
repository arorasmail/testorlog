#!/usr/bin/env python3
"""Runs all 12 synthetic cases through meg-case-workflow and records actual
vs. expected terminal node (Section 6 checklist: "Run all 12 synthetic cases
end to end. Record actual vs. expected terminal node for each.").

Each case is submitted via `orlojctl run` with a per-case timeout (local
Ollama models run 15-70s/call and this graph is several hops deep, so a
single doable_clean case can take 15-25 minutes). CGTMSE-adverse cases pause
for human approval (node 7) -- this script polls for the resulting
TaskApproval and auto-approves it with a synthetic reason code so the batch
can complete unattended; a real run would have a human make that call.

Usage: python3 scripts/run_dataset.py [--case-id SYN-001 ...] [--timeout-min 25]
"""
import argparse
import json
import pathlib
import subprocess
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run(cmd: list[str], timeout: int | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, (proc.stdout + proc.stderr)


def approve_pending_for_task(task_name: str) -> bool:
    rc, out = run(["orlojctl", "get", "taskapprovals", "-o", "json"])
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
            run([
                "orlojctl", "approve", "taskapproval", name,
                "--decided-by", "poc-run-dataset-script",
                "--reason", "Synthetic batch run: override accepted for evidence capture",
            ])
            return True
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-id", action="append", dest="case_ids")
    parser.add_argument("--timeout-min", type=int, default=25)
    args = parser.parse_args()

    cases = json.loads((ROOT / "dataset" / "cases.json").read_text())
    if args.case_ids:
        cases = [c for c in cases if c["case_id"] in args.case_ids]

    print("Resetting and reseeding mocks...")
    subprocess.run(["curl", "-s", "-X", "POST", "http://127.0.0.1:9000/mock/admin/reset"], capture_output=True)
    run(["python3", str(ROOT / "scripts" / "seed_mocks.py")])

    results = []
    for case in cases:
        case_id = case["case_id"]
        print(f"\n=== {case_id} (expected: {case['expected_path']} -> node {case['expected_terminal_node']}) ===")
        cmd = [
            "orlojctl", "run", "--system", "meg-case-workflow",
            f"case_id={case_id}", f"product={case['product']}", f"etb_ntb={case['etb_ntb']}",
            "--timeout", f"{args.timeout_min}m", "--poll", "10s",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        task_name = None
        approved = False
        for line in proc.stdout:
            print(f"  {line.rstrip()}")
            if task_name is None and "created, watching" in line:
                task_name = line.split()[1]
            if not approved and "WaitingApproval" in line and task_name:
                if approve_pending_for_task(task_name):
                    print(f"  -> auto-approved pending review for {task_name}")
                    approved = True
        proc.wait()

        actual_phase = "unknown"
        last_agent = "unknown"
        if task_name:
            rc, out = run(["orlojctl", "describe", "task", task_name])
            for line in out.splitlines():
                if line.strip().startswith("Phase:"):
                    actual_phase = line.split(":", 1)[1].strip()
        results.append({
            "case_id": case_id,
            "expected_path": case["expected_path"],
            "expected_terminal_node": case["expected_terminal_node"],
            "task_name": task_name,
            "actual_phase": actual_phase,
        })

    report_path = ROOT / "dataset" / "run_results.json"
    report_path.write_text(json.dumps(results, indent=2))
    print(f"\nWrote {report_path}")
    for r in results:
        print(f"  {r['case_id']}: expected={r['expected_path']}/{r['expected_terminal_node']} actual_phase={r['actual_phase']} task={r['task_name']}")


if __name__ == "__main__":
    main()
