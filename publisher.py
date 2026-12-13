"""Create a handed-off PR exactly once with the GitHub REST API, from the trusted host.

`workflow.py publish` runs every check, pushes the branch and records a pending handoff in
the private state directory. This publisher reads that record, never a request from the
command line, posts it once, and reports the PR. Rerun `workflow.py publish` afterwards to
reconcile the PR by its branch. The token comes from the environment or a private file on
the trusted host and is never printed, logged or stored.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tracker import STATE_DIR
from verification import BUG_PRESENT, Blocked
from workflow import DISCLOSURE, REPOSITORY, locked_state, read_json, save_json


API = "https://api.github.com"
TOKEN_VARIABLE = "FACTORYMAXXED_GITHUB_TOKEN"
REQUEST_FIELDS = {"repository", "title", "head", "base", "body", "maintainer_can_modify"}
PASSING = {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}


def read_token(path=None):
    if path is None:
        token = os.environ.get(TOKEN_VARIABLE, "")
    else:
        try:
            info = os.lstat(path)
        except OSError:
            raise Blocked("The token file is missing") from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise Blocked("The token file must be a regular file owned by this user with mode 0600")
        token = Path(path).read_text(encoding="utf-8")
    token = token.strip()
    if not token or any(character.isspace() for character in token):
        raise Blocked(f"Set {TOKEN_VARIABLE} or pass a private --token-file")
    return token


class Rest:
    """The only code that holds the token. Errors carry the status code, never headers or bodies."""

    def __init__(self, token, opener=urlopen):
        self._token = token
        self._open = opener

    def __repr__(self):
        return "Rest(token=<hidden>)"

    def call(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(f"{API}/{path}", data=data, method=method, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "factorymaxxed-publisher",
            **({"Content-Type": "application/json"} if data is not None else {}),
        })
        try:
            with self._open(request, timeout=30) as response:
                return json.loads(response.read().decode())
        except HTTPError as error:
            raise Blocked(f"GitHub returned HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError):
            raise Blocked("GitHub could not be reached; the outcome is unknown") from None


def pending_handoff(directory, case):
    """Return the request only if a passing publish recorded it and it was never submitted."""
    state = read_json(directory / "publications.json", {})
    record = state.get(case)
    if not isinstance(record, dict) or record.get("status") != "pending" or "request" not in record:
        raise Blocked("No pending handoff from workflow.py publish for this case")
    if "submitted_at" in record:
        raise Blocked("This handoff was already submitted; rerun workflow.py publish to reconcile it")
    request = record["request"]
    upstream, _, issue = case.rpartition("#")
    if (not isinstance(request, dict) or set(request) != REQUEST_FIELDS
            or request["repository"] != upstream or record.get("upstream") != upstream
            or not REPOSITORY.fullmatch(upstream)
            or request["maintainer_can_modify"] is not False
            or not request["head"].endswith(f":factorymaxxed/issue-{issue}")
            or not request["body"].endswith(DISCLOSURE)):
        raise Blocked("The recorded handoff is malformed; held for operator review")
    proof = read_json(directory / f'{record.get("plan_sha256", "missing")}.json', {})
    if proof.get("plan_sha256") != record.get("plan_sha256") or proof.get("checks") != PASSING:
        raise Blocked("No passing verification for the handed-off plan")
    rules = read_json(directory / "allowlist.json", {}).get(upstream)
    if not isinstance(rules, dict) or set(rules) != {"policy"}:
        raise Blocked("The upstream is not on the operator's allowlist")
    return state, record, request


def create(directory, case, rest, now=None):
    now = now or datetime.now(timezone.utc)
    statefile = directory / "publications.json"
    state, record, request = pending_handoff(directory, case)
    account, branch = request["head"].split(":", 1)
    if rest.call("GET", "user")["login"] != account:
        raise Blocked("The publisher token belongs to a different account")
    query = urlencode({"state": "all", "head": request["head"], "per_page": 2})
    if rest.call("GET", f'repos/{request["repository"]}/pulls?{query}'):
        # GitHub already has a PR on this branch. Creating another could duplicate it.
        raise Blocked("A PR already exists for this branch; rerun workflow.py publish to reconcile it")
    # Mark the handoff submitted before the request leaves, so no crash, timeout or rerun
    # can post it a second time. workflow.py publish reconciles whatever GitHub ends up with.
    record["submitted_at"] = now.isoformat()
    save_json(statefile, state)
    payload = {key: request[key] for key in ("title", "head", "base", "body", "maintainer_can_modify")}
    row = rest.call("POST", f'repos/{request["repository"]}/pulls', payload)
    number = row.get("number") if isinstance(row, dict) else None
    if type(number) is not int or number < 1:
        raise Blocked("GitHub's reply did not confirm the PR; rerun workflow.py publish to reconcile it")
    record["submitted_number"] = number
    save_json(statefile, state)
    return {"status": "created", "case": case, "number": number,
            "url": f'https://github.com/{request["repository"]}/pull/{number}',
            "next": "Rerun workflow.py publish with the same plan to record the PR"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("create", help="Create the PR that workflow.py publish handed off")
    command.add_argument("case", help="The case from the handoff, for example owner/repo#123")
    command.add_argument("--token-file", type=Path)
    args = parser.parse_args()
    try:
        with locked_state(args.state_dir) as directory:
            result = create(directory, args.case, Rest(read_token(args.token_file)))
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        parser.exit(1, f"Blocked: {exc}\n")


if __name__ == "__main__":
    main()
