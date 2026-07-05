#!/usr/bin/env python3
"""Seed the mock services' case registry (cgtmse_result, tool_fault) before a run.

Usage: python3 scripts/seed_mocks.py [--mocks-url http://localhost:9000]
"""
import argparse
import json
import pathlib
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mocks-url", default="http://localhost:9000")
    args = parser.parse_args()

    cases = json.loads((ROOT / "dataset" / "cases.json").read_text())
    payload = [
        {
            "case_id": c["case_id"],
            "cibil": c["cibil"],
            "amb_amc_status": c["amb_amc_status"],
            "vintage_months": c["vintage_months"],
            "cgtmse_result": c["cgtmse_result"],
            "tool_fault": c["tool_fault"],
            "cure": c.get("cure"),
        }
        for c in cases
    ]
    req = urllib.request.Request(
        f"{args.mocks_url}/mock/admin/seed",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        print(resp.read().decode())


if __name__ == "__main__":
    main()
