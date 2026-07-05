#!/usr/bin/env python3
"""Plays the role of Lentra/FinAgg: replays each case's LOS event sequence at
Orloj's TaskWebhook endpoint on a timer, matching Section 3.1's payload
shape. This is what actually drives node 1 -- see
orloj-resources/task-webhooks/los-webhook.yaml.

Usage: python3 scripts/replay_los_events.py [--orloj-url http://localhost:8080]
                                             [--webhook-name los-webhook]
                                             [--delay-seconds 5]
                                             [case_id ...]
"""
import argparse
import hashlib
import hmac
import json
import pathlib
import time
import urllib.request
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
SECRET = "poc-los-webhook-secret-do-not-use-in-prod"


def sign(body: str, ts: str) -> str:
    mac = hmac.new(SECRET.encode(), f"{ts}.{body}".encode(), hashlib.sha256)
    return mac.hexdigest()


def get_endpoint_path(orloj_url: str, webhook_name: str) -> str:
    with urllib.request.urlopen(f"{orloj_url}/v1/task-webhooks/{webhook_name}?namespace=default") as resp:
        data = json.load(resp)
    return data["status"]["endpointPath"]


def send_event(orloj_url: str, path: str, event: dict, event_id: str):
    body = json.dumps(event)
    ts = str(int(time.time()))
    sig = sign(body, ts)
    req = urllib.request.Request(
        f"{orloj_url}{path}",
        data=body.encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Timestamp": ts,
            "X-Event-Id": event_id,
            "X-Signature": f"sha256={sig}",
        },
    )
    with urllib.request.urlopen(req) as resp:
        print(f"  -> {resp.status} {resp.read().decode()}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--orloj-url", default="http://localhost:8080")
    parser.add_argument("--webhook-name", default="los-webhook")
    parser.add_argument("--delay-seconds", type=float, default=5.0)
    parser.add_argument("case_ids", nargs="*")
    args = parser.parse_args()

    cases = json.loads((ROOT / "dataset" / "cases.json").read_text())
    if args.case_ids:
        cases = [c for c in cases if c["case_id"] in args.case_ids]

    path = get_endpoint_path(args.orloj_url, args.webhook_name)
    print(f"Delivering to {path}")

    for case in cases:
        for event_type, los in [("LEAD_CREATED", "LENTRA"), ("APPLICATION_STARTED", "LENTRA")]:
            event = {
                "event_type": event_type,
                "case_id": case["case_id"],
                "los": los,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "payload": {"etb_ntb": case["etb_ntb"], "product": case["product"]},
            }
            event_id = f"{case['case_id']}-{event_type}-{int(time.time())}"
            print(f"{case['case_id']}: {event_type}")
            send_event(args.orloj_url, path, event, event_id)
            time.sleep(args.delay_seconds)


if __name__ == "__main__":
    main()
