"""Create an authorized PR exactly once, through the worker harness's own GitHub publisher.

`workflow.py publish` is the one shared gate. It runs every check, pushes the branch,
records the pending PR and grants a short-lived authorization for that one exact action.
This runner, on the trusted host, picks the publisher adapter registered for the worker's
harness, checks the authorization, rechecks the verified head and base on GitHub, records
the attempt and then makes the single write. Rerun `workflow.py publish` afterwards to
reconcile the PR by its branch and record who published it.

Write credentials stay on the trusted host, in the environment or a private file, and
never reach the worker sandbox. They are never printed, logged or stored.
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
from workflow import (
    HARNESSES, REPOSITORY, check_authorization, disclosure, locked_state, read_json, read_workers,
    save_json,
)


API = "https://api.github.com"
REQUEST_FIELDS = {"repository", "title", "head", "base", "body", "maintainer_can_modify"}
PASSING = {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}


def read_token(variable, path=None):
    if path is None:
        token = os.environ.get(variable, "")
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
        raise Blocked(f"Set {variable} or pass a private --token-file")
    return token


class Rest:
    """Holds one credential. Errors carry the status code, never headers or bodies."""

    def __init__(self, token, opener=urlopen):
        self._token = token
        self._open = opener

    def __repr__(self):
        return f"{type(self).__name__}(token=<hidden>)"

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


class Publisher(Rest):
    """The interface every harness adapter implements: one identity, read calls and one create."""

    harness = None
    token_variable = None
    # True only once the harness's official GitHub integration is confirmed to accept a gated,
    # attributable write. Until then the adapter uses the GitHub REST API with the credential
    # of the identity the operator registered for the harness.
    official_route_verified = False

    def login(self):
        return self.call("GET", "user")["login"]

    def ref(self, repository, name):
        try:
            return self.call("GET", f"repos/{repository}/git/ref/heads/{name}")["object"]["sha"]
        except Blocked as error:
            if str(error) == "GitHub returned HTTP 404":
                return None
            raise

    def find_pull(self, repository, head):
        query = urlencode({"state": "all", "head": head, "per_page": 2})
        return self.call("GET", f"repos/{repository}/pulls?{query}")

    def create_pull(self, repository, payload):
        return self.call("POST", f"repos/{repository}/pulls", payload)


class CodexPublisher(Publisher):
    """Codex's adapter.

    UNVERIFIED: OpenAI's documented Codex GitHub integrations are PR review and the Codex
    GitHub Action, and neither documents creating a given PR on request or how such a write
    is attributed. Until that is confirmed, or a dedicated GitHub App fills the gap, this
    adapter creates the PR with the REST API as the GitHub identity registered for Codex.
    """

    harness = "codex"
    token_variable = "FACTORYMAXXED_CODEX_GITHUB_TOKEN"


# Claude Code, Hermes and OpenClaw stay pending until their adapters are configured.
ADAPTERS = {adapter.harness: adapter for adapter in (CodexPublisher,)}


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


def create(directory, case, adapters, now=None):
    now = now or datetime.now(timezone.utc)
    statefile = directory / "publications.json"
    state, record, request, grant = pending_handoff(directory, case, now)
    harness = grant["harness"]
    entry = read_workers(directory).get(harness)
    if entry is None or entry["github_login"].casefold() != grant["identity"].casefold():
        raise Blocked(f"No publisher is configured for {harness} yet")
    publisher = adapters.get(harness)
    if publisher is None:
        raise Blocked(f"The {harness} publisher is unavailable; nothing was submitted")
    if publisher.login().casefold() != grant["identity"].casefold():
        raise Blocked("The publisher is signed in as a different identity than the one registered")
    # Recheck the exact commits that passed verification before writing anything.
    if publisher.ref(grant["fork"], grant["branch"]) != grant["head_sha"]:
        raise Blocked("The fork branch no longer holds the verified head; rerun workflow.py publish")
    if publisher.ref(request["repository"], request["base"]) != grant["base_sha"]:
        raise Blocked("The upstream base moved since verification; update the patch and verify again")
    if publisher.find_pull(request["repository"], request["head"]):
        raise Blocked("A PR already exists for this branch; rerun workflow.py publish to reconcile it")
    # Record the attempt before the write, so a crash or timeout can never lead to a blind retry.
    attempt = {"nonce": grant["nonce"], "at": now.isoformat(), "harness": harness,
               "identity": grant["identity"]}
    record.setdefault("attempts", []).append(attempt)
    save_json(statefile, state)
    payload = {key: request[key] for key in ("title", "head", "base", "body", "maintainer_can_modify")}
    row = publisher.create_pull(request["repository"], payload)
    number = row.get("number") if isinstance(row, dict) else None
    if type(number) is not int or number < 1:
        raise Blocked("GitHub's reply did not confirm the PR; rerun workflow.py publish to reconcile it")
    attempt["number"] = number
    attempt["published_by"] = (row.get("user") or {}).get("login")
    save_json(statefile, state)
    return {"status": "created", "case": case, "number": number, "harness": harness,
            "published_by": attempt["published_by"],
            "url": f'https://github.com/{request["repository"]}/pull/{number}',
            "next": "Rerun workflow.py publish with the same plan to record the PR"}


def configured_adapters(directory, token_files=None):
    """Build an adapter for each registered harness that has one and a credential on this host."""
    adapters = {}
    for harness in read_workers(directory):
        adapter = ADAPTERS.get(harness)
        if adapter is None:
            continue
        try:
            adapters[harness] = adapter(read_token(adapter.token_variable, (token_files or {}).get(harness)))
        except Blocked:
            continue
    return adapters


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("create", help="Create the PR that workflow.py publish authorized")
    command.add_argument("case", help="The case from the handoff, for example owner/repo#123")
    command.add_argument("--token-file", type=Path, help="A 0600 file holding the harness's credential")
    args = parser.parse_args()
    try:
        with locked_state(args.state_dir) as directory:
            record = read_json(directory / "publications.json", {}).get(args.case) or {}
            files = {record.get("agent"): args.token_file} if args.token_file else None
            result = create(directory, args.case, configured_adapters(directory, files))
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        parser.exit(1, f"Blocked: {exc}\n")


if __name__ == "__main__":
    main()
