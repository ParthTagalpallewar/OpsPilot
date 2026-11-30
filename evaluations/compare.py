"""Compare evaluation results from the same labeled fixture version."""

import argparse
import json
from decimal import Decimal
from pathlib import Path
from statistics import median


def compare(previous: dict, current: dict) -> dict:
    if previous["fixture_version"] != current["fixture_version"]:
        raise ValueError("Run both candidates on the same fixture version")
    before, after = (
        {row["case"]: row for row in run["results"]} for run in (previous, current)
    )
    if before.keys() != after.keys() or not before:
        raise ValueError("Both candidates must evaluate the same cases")
    summaries = []
    for run, rows in ((previous, before), (current, after)):
        costs = [
            Decimal(row["estimated_cost_usd"])
            for row in rows.values()
            if "estimated_cost_usd" in row
        ]
        summaries.append(
            {
                "candidate": run["candidate"],
                "cases": len(rows),
                "passed": sum(not row["errors"] for row in rows.values()),
                "median_seconds": median(row["seconds"] for row in rows.values()),
                "tool_calls": sum(row["tool_calls"] for row in rows.values()),
                "model_calls": sum(row["model_calls"] for row in rows.values()),
                "costed_cases": len(costs),
                "estimated_cost_usd": str(sum(costs)) if costs else None,
            }
        )
    return {
        "candidates": summaries,
        "regressions": {
            key: sorted(set(after[key]["errors"]) - set(row["errors"]))
            for key, row in before.items()
            if set(after[key]["errors"]) - set(row["errors"])
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    options = parser.parse_args()
    result = compare(
        json.loads(options.baseline.read_text()),
        json.loads(options.candidate.read_text()),
    )
    print(json.dumps(result, indent=2))
    return int(bool(result["regressions"]))


if __name__ == "__main__":
    raise SystemExit(main())
