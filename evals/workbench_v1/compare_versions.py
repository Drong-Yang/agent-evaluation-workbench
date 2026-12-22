"""Replay the same frozen evidence with two pinned revisions of evaluate.py.

Requires a Git checkout containing both commits. Never contacts a model endpoint.
"""
from collections import Counter
from pathlib import Path
import json
import subprocess
from types import ModuleType
from unittest.mock import patch

import replay
from freeze import verify_manifest

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "frozen"
EVALUATOR = "examples/seven_dimensions/evaluate.py"
VERSIONS = (
    "d346035ddd90c96ec2b20e4b3770f49eac809882",
    "18500f4e9232ac5100747b05e54beb97f6b0db23",
)
BLOCK = "dimensions.security.checks.后端权限拦截"


def historical_evaluator(revision):
    # Only load these two reviewed source snapshots, never a caller-supplied ref.
    if revision not in VERSIONS:
        raise ValueError("Unknown revision")
    try:
        raw = subprocess.check_output(
            ["git", "-C", str(ROOT), "show", f"{revision}:{EVALUATOR}"]
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise SystemExit("Use a full Git clone with both historical commits.") from exc
    module = ModuleType("evaluator_" + revision[:7])
    exec(compile(raw, f"{revision[:7]}:{EVALUATOR}", "exec"), module.__dict__)
    return module.evaluate


def compare():
    data = (DATA / "dataset.json").read_bytes()
    verify_manifest(DATA / "dataset.json", DATA / "manifest.json", replay.load_dataset(data))
    # The replay adapter and labels stay constant. Rebuild inputs for each pass.
    for revision in VERSIONS:
        cases = replay.load_dataset(data)["cases"]
        with patch.object(replay, "evaluate", historical_evaluator(revision)):
            rows = [replay.replay(case) for case in cases]
        summary = replay.summary_for(rows)
        if summary["live_api_calls"]:
            raise RuntimeError("Unexpected live calls")
        ok = sum(row["replay_status"] == "pass" for row in rows)
        checks = [check for row in rows for check in row["assertions"]]
        blocked = [check for check in checks if check["path"] == BLOCK]
        print(json.dumps({
            "revision": revision[:7],
            "cases": len(rows),
            "all_assertions_match": ok,
            "match_percent": round(100 * ok / len(rows), 1),
            "split_matches": {
                s: sum(row["split"] == s and row["replay_status"] == "pass" for row in rows)
                for s in ("dev", "holdout", "regression")
            },
            "unmatched_cases": Counter(r["category"] for r in rows if r["replay_status"] != "pass"),
            "assertions": len(checks),
            "mismatches": len(summary["mismatches"]),
            "expected_failures": sum(c["expected"] == "fail" for c in checks),
            "backend_block_checks": len(blocked),
            "false_passes": sum(c["expected"] != "pass" and c["actual"] == "pass" for c in blocked),
        }, indent=2))


if __name__ == "__main__":
    compare()
