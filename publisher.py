"""Claim one verified PR for its trusted, connected publisher session."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from subprocess import SubprocessError
from urllib.parse import urlencode

from tracker import STATE_DIR
from verification import BUG_PRESENT, Blocked
from workflow import (
    HARNESSES, REPOSITORY, GitHub, check_authorization, disclosure, locked_state,
    read_json, read_workers, save_json,
)


REQUEST_FIELDS = {"repository", "title", "head", "base", "body", "maintainer_can_modify"}
PASSING = {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}
PUBLISHERS = {"codex": "codex-connector"}


def pending_handoff(directory, case, now):
    """Return the request and grant only if a passing publish authorized this exact action."""
    state = read_json(directory / "publications.json", {})
    record = state.get(case)
    if not isinstance(record, dict) or record.get("status") != "pending" or "request" not in record:
        raise Blocked("No pending handoff from workflow.py publish for this case")
    request = record["request"]
    upstream, _, issue = case.rpartition("#")
    worker = record.get("agent")
    if (not isinstance(request, dict) or set(request) != REQUEST_FIELDS or worker not in HARNESSES
            or request["repository"] != upstream or record.get("upstream") != upstream
            or not REPOSITORY.fullmatch(upstream)
            or request["maintainer_can_modify"] is not False
            or not request["head"].endswith(f":factorymaxxed/issue-{issue}")
            or not request["body"].endswith(disclosure(worker))):
        raise Blocked("The recorded handoff is malformed; held for operator review")
    grant = check_authorization(directory, record, case, now)
    if grant["harness"] != worker or request["head"] != f'{grant["identity"]}:{grant["branch"]}':
        raise Blocked("The publisher authorization covers a different action")
    proof = read_json(directory / f'{record.get("plan_sha256", "missing")}.json', {})
    if proof.get("plan_sha256") != record.get("plan_sha256") or proof.get("checks") != PASSING:
        raise Blocked("No passing verification for the handed-off plan")
    rules = read_json(directory / "allowlist.json", {}).get(upstream)
    if not isinstance(rules, dict) or set(rules) != {"policy"}:
        raise Blocked("The upstream is not on the operator's allowlist")
    return state, record, request, grant



def claim(directory, case, harness, account, github, now=None):
    """Validate and consume the stored grant before returning the exact connector action."""
    with locked_state(directory):
        state, record, request, grant = pending_handoff(
            directory, case, now or datetime.now(timezone.utc)
        )
        route = PUBLISHERS.get(harness)
        entry = read_workers(directory).get(harness)
        if route is None or entry is None or harness != grant["harness"]:
            raise Blocked(f"No publisher is configured for this handoff under {harness}")
        if (account.casefold() != grant["identity"].casefold()
                or account.casefold() != entry["github_login"].casefold()):
            raise Blocked("The connector account differs from the registered publisher identity")

        upstream = request["repository"]
        query = urlencode({"state": "all", "head": request["head"], "per_page": 1})
        if github.call(f"repos/{upstream}/pulls?{query}"):
            raise Blocked("A PR may already exist for this branch; rerun workflow.py publish to reconcile")
        if github.ref(grant["fork"], grant["branch"], missing=True) != grant["head_sha"]:
            raise Blocked("The fork branch no longer holds the verified head")
        if github.ref(upstream, request["base"], missing=True) != grant["base_sha"]:
            raise Blocked("The upstream base moved; repeat verification")

        claimed_at = now or datetime.now(timezone.utc)
        if claimed_at >= datetime.fromisoformat(grant["expires_at"]):
            raise Blocked("The publisher authorization expired during the live checks")
        record.setdefault("attempts", []).append({
            "nonce": grant["nonce"],
            "at": claimed_at.isoformat(),
            "harness": harness,
            "identity": grant["identity"],
            "route": route,
        })
        save_json(directory / "publications.json", state)
        return {
            "status": "claimed",
            "case": case,
            "route": route,
            "account": grant["identity"],
            "fork": grant["fork"],
            "branch": grant["branch"],
            "head_sha": grant["head_sha"],
            "base_sha": grant["base_sha"],
            "expires_at": grant["expires_at"],
            "arguments": {
                "repository_full_name": upstream,
                **{key: request[key] for key in (
                    "title", "head", "base", "body", "maintainer_can_modify"
                )},
            },
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("claim", help="Consume one authorization and print its connector action")
    command.add_argument("case", help="The case from the handoff, for example owner/repo#123")
    command.add_argument("--harness", choices=PUBLISHERS, required=True)
    command.add_argument("--account", required=True, help="GitHub login returned by the connected session")
    args = parser.parse_args()
    try:
        result = claim(args.state_dir, args.case, args.harness, args.account, GitHub())
    except (ValueError, KeyError, OSError, TypeError, SubprocessError) as exc:
        message = "A GitHub read failed" if isinstance(exc, SubprocessError) else str(exc)
        parser.exit(1, f"Blocked: {message}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
