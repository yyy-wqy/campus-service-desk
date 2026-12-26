"""Recalculate acceptance metrics from the sanitized samples shipped with #70."""
import csv
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "docs" / "validation" / "issue70"


def read(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def p95(samples):
    return sorted(samples)[math.ceil(len(samples) * 0.95) - 1]


def main():
    if not __debug__:
        raise RuntimeError("Run without -O")
    summary = read("load-summary.json")
    with (ROOT / "load-raw.csv").open(encoding="utf-8", newline="") as stream:
        raw = list(csv.DictReader(stream))
    with (ROOT / "load-concurrency.csv").open(encoding="utf-8", newline="") as stream:
        curve = list(csv.DictReader(stream))
    assert len(raw) == summary["requests"]
    assert {int(r["user"]) for r in raw} == set(range(20))
    assert summary["virtual_users"] == 20 and summary["duration_seconds"] == 300
    assert all(int(r["virtual_users"]) == 20 for r in curve)
    assert float(curve[0]["second"]) < 1 and 298 <= float(curve[-1]["second"]) < 300
    assert all(0 <= float(r["start_s"]) < 300 for r in raw)
    failures = sum(r["success"] != "True" or r["status"] != "200" for r in raw)
    assert failures == summary["unexpected_responses"] and failures / len(raw) == summary["unexpected_ratio"]
    assert {r["operation"] for r in raw} == set(summary["operations"])
    for operation, item in summary["operations"].items():
        samples = [float(r["seconds"]) for r in raw if r["operation"] == operation]
        assert len(samples) == item["requests"] and len(samples) / len(raw) == item["share"]
        assert p95(samples) == item["p95_seconds"]
    all_requests = p95([float(r["seconds"]) for r in raw])
    ordinary = p95([float(r["seconds"]) for r in raw if r["operation"] != "chat_poll"])
    successful = p95([float(r["seconds"]) for r in raw if r["success"] == "True"])
    assert successful == summary["p95_seconds_success"] <= 2
    assert all_requests == summary["p95_seconds_all"] <= 2 and ordinary <= 2
    print(f"{len(raw)} requests, {failures} failures, p95 {all_requests}s, excluding polls {ordinary}s")

    chats = read("chat.json")
    assert set(chats) == {"Chrome159", "Chrome158", "Edge159", "Edge158"}
    for name in ("p1-browsers.json", "p2-browsers.json"):
        runs = read(name)
        assert len(runs) == len(chats) and {r["browser"] for r in runs} == set(chats)
        for run in runs:
            assert run["passed"] and run["version"] == chats[run["browser"]]["browser"]
    for label, result in chats.items():
        assert len(result["samples_ms"]) == 40
        assert p95(result["samples_ms"]) == result["p95_ms"] <= 3000
        print(f"{label} chat p95 {result['p95_ms']}ms")
    recovery = read("p2-recovery.json")
    assert recovery["source_database_unchanged"] and recovery["restore"]["exact_rows"]
    assert recovery["restore"]["completed_workflows"] == len(chats)
    assert recovery["rollback"]["exact_rows"] and recovery["rollback"]["upgraded_again"]


if __name__ == "__main__":
    main()
