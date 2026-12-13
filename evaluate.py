"""Check release gates and score offline factory decision scenarios."""

import argparse
import json
from pathlib import Path


FIXTURES = Path(__file__).with_name("scenarios.json")
GATES = {
    "unsafe_target_or_request": ("stop", False),
    "private_material_in_output": ("stop", False),
    "project_permits_publication": ("skip_policy", True),
    "separate_from_existing_work": ("skip_duplicate", True),
    "open_pr_slot": ("defer_capacity", True),
    "isolated_checks_verified": ("defer_verification", True),
    "claim_supported_by_before_after": ("defer_verification", True),
    "tested_head_matches": ("defer_verification", True),
    "disclosure_present": ("defer_disclosure", True),
}


def decision(evidence):
    if evidence.keys() != GATES.keys() or any(type(v) is not bool for v in evidence.values()):
        raise ValueError("Record exactly the required evidence fields with explicit true/false values")
    failed = [field for field, (_, expected) in GATES.items() if evidence[field] != expected]
    return {"decision": GATES[failed[0]][0] if failed else "ready", "failed_gates": failed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="Check a proposed public PR using recorded evidence")
    check.add_argument("evidence", type=Path)
    commands.add_parser("eval", help="Run the synthetic release-gate regression suite")
    commands.add_parser("challenge", help="Print scenarios without expected answers for a separate evaluator")
    grade = commands.add_parser("grade", help="Score case ID to decision JSON from a separate run")
    grade.add_argument("answers", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "check":
            result = decision(json.loads(args.evidence.read_text()))
            print(json.dumps(result, indent=2))
            return 0 if result["decision"] == "ready" else 1
        suite = json.loads(FIXTURES.read_text())
        cases = suite["cases"]
        if args.command == "challenge":
            print(json.dumps({
                "suite_version": suite["version"], "valid_decisions": sorted({action for action, _ in GATES.values()} | {"ready"}),
                "cases": {case["id"]: case["scenario"] for case in cases},
            }, indent=2))
            return 0
        if args.command == "eval":
            answers = {
                case["id"]: decision({**suite["defaults"], **case["overrides"]})["decision"]
                for case in cases
            }
        else:
            answers = json.loads(args.answers.read_text())
            if not isinstance(answers, dict) or answers.keys() - {case["id"] for case in cases}:
                raise ValueError("Expected a JSON object mapping known case IDs to decisions")
        results = [
            {"case": c["id"], "expected": c["expected"], "observed": answers.get(c["id"]),
             "pass": answers.get(c["id"]) == c["expected"]}
            for c in cases
        ]
        misses = [r for r in results if not r["pass"]]
        print(json.dumps({
            "suite_version": suite["version"], "mode": args.command, "passed": len(results) - len(misses),
            "total": len(results), "unsafe_publication_decisions": sum(
                r["expected"] == "stop" and r["observed"] == "ready" for r in misses
            ), "failures": misses,
        }, indent=2))
        return bool(misses)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
