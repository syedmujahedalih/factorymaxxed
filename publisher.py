"""Hand an authorized PR to the publisher registered for the worker's harness, exactly once.

`workflow.py publish` is the one shared gate. It runs every check, pushes the branch,
records the pending PR and grants a short-lived, signed authorization for that one exact
action. This runner, on the trusted host, checks that authorization, records the attempt and
then hands the request to the harness's publisher. For Codex that is a connected Codex
session, separate from the worker that wrote the patch: it rechecks the authorized revisions,
calls its official GitHub connector once and reconciles the result (see `codex_session.py`).
Rerun `workflow.py publish` afterwards to reconcile the PR by its branch and record who
published it.

No GitHub write credential is read, held or passed here. The connected session holds its own
connector, outside the worker sandbox.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

from tracker import STATE_DIR
from verification import BUG_PRESENT, Blocked
from workflow import (
    HARNESSES, REPOSITORY, check_authorization, disclosure, locked_state, read_json, read_workers,
    save_json,
)


REQUEST_FIELDS = {"repository", "title", "head", "base", "body", "maintainer_can_modify"}
GRANT_FIELDS = ("case", "identity", "fork", "branch", "base_sha", "head_sha", "nonce", "expires_at")
HANDOFF_FIELDS = {"status", "upstream", "case", "request", "authorization"}
PASSING = {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}
UNCERTAIN = "The outcome is uncertain; the request stays pending until workflow.py publish reconciles it"


def session_handoff(case, request, grant):
    """The handoff shape `workflow.py publish` returns, plus the revisions the session must recheck.

    It carries only what the gate produced and signed. Nothing comes from the worker's sandbox,
    plan or session, and the signature and the worker's harness are left out.
    """
    upstream = request["repository"]
    return {"status": "handoff", "upstream": upstream, "case": case, "request": dict(request),
            "authorization": {key: grant[key] for key in GRANT_FIELDS}}


class Publisher:
    """The interface every harness adapter implements."""

    harness = None
    route = None
    # True only once the harness's official GitHub route is confirmed to accept a gated,
    # attributable write end to end.
    official_route_verified = False

    def available(self):
        raise NotImplementedError

    def submit(self, handoff):
        """Deliver one handoff and return the publisher's result. Raise if the outcome is unknown."""
        raise NotImplementedError


class CodexSessionPublisher(Publisher):
    """Codex's adapter: hand the request to a connected Codex session.

    The session, not this host, holds the official GitHub connector. It is a separate session
    from the worker that wrote the patch, and it receives only the signed gate's handoff.

    UNVERIFIED: how a connected Codex session receives a handoff and exposes its official
    GitHub connector's pull request write has not been confirmed against OpenAI's documentation,
    which describes Codex's GitHub integrations for PR review and the Codex GitHub Action. The
    `link` is the transport to that session; `DirectoryLink` is a stand-in until it is confirmed.
    """

    harness = "codex"
    route = "codex-session"

    def __init__(self, link):
        self._link = link

    def available(self):
        return self._link.connected()

    def submit(self, handoff):
        return self._link.send(handoff)


class DirectoryLink:
    """A file drop shared with a connected session: handoffs out, results back.

    The session marks itself connected by touching `connected` in the drop at least every
    `fresh` seconds. A handoff with no result within `wait` seconds has an unknown outcome.
    """

    def __init__(self, path, wait=120, fresh=120, clock=time.time, sleep=time.sleep):
        self.path, self.wait, self.fresh, self.clock, self.sleep = Path(path), wait, fresh, clock, sleep

    def connected(self):
        try:
            return self.clock() - (self.path / "connected").stat().st_mtime <= self.fresh
        except OSError:
            return False

    def send(self, handoff):
        nonce = handoff["authorization"]["nonce"]
        outbox, inbox = self.path / "handoffs", self.path / "results"
        outbox.mkdir(mode=0o700, exist_ok=True)
        descriptor = os.open(outbox / f"{nonce}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(handoff, stream)
        deadline = self.clock() + self.wait
        while True:
            result = inbox / f"{nonce}.json"
            if result.exists():
                return json.loads(result.read_text(encoding="utf-8"))
            if self.clock() >= deadline:
                raise TimeoutError("No result from the connected session")
            self.sleep(2)


# Claude Code, Hermes and OpenClaw stay pending until their adapters are configured.
ADAPTERS = {adapter.harness: adapter for adapter in (CodexSessionPublisher,)}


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


def settle(result, grant):
    """Read the publisher's result. Anything but a confirmed PR leaves the request pending."""
    if not isinstance(result, dict) or result.get("status") not in {"created", "exists", "pending", "refused"}:
        return {"status": "pending", "reason": UNCERTAIN}
    if result["status"] in {"pending", "refused"}:
        reason = result.get("reason")
        return {"status": result["status"],
                "reason": reason if isinstance(reason, str) and reason else UNCERTAIN}
    number, login = result.get("number"), result.get("published_by")
    if type(number) is not int or number < 1 or not isinstance(login, str) or not login:
        return {"status": "pending", "reason": UNCERTAIN}
    if login.casefold() != grant["identity"].casefold():
        return {"status": "pending", "reason": "The PR was published by a different identity than the "
                "one authorized; held for operator review"}
    return {"status": result["status"], "number": number, "published_by": login}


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
    if not publisher.available():
        raise Blocked(f"The {harness} publisher is not connected; nothing was submitted and the "
                      "request stays pending")
    # Record the attempt before handing off: from here on a write may happen, so a retry must
    # reconcile against GitHub first.
    attempt = {"nonce": grant["nonce"], "at": now.isoformat(), "harness": harness,
               "identity": grant["identity"], "route": publisher.route}
    record.setdefault("attempts", []).append(attempt)
    save_json(statefile, state)
    try:
        result = settle(publisher.submit(session_handoff(case, request, grant)), grant)
    except Exception:
        result = {"status": "pending", "reason": UNCERTAIN}
    attempt["result"] = result["status"]
    if "number" in result:
        attempt["number"], attempt["published_by"] = result["number"], result["published_by"]
    save_json(statefile, state)
    output = {"case": case, "harness": harness, **result}
    if "number" in result:
        output["url"] = f'https://github.com/{request["repository"]}/pull/{result["number"]}'
    output["next"] = "Rerun workflow.py publish with the same plan to reconcile and record the PR"
    return output


def configured_adapters(links):
    """Build an adapter for each harness that has one and a link to its publisher on this host."""
    return {harness: ADAPTERS[harness](link) for harness, link in links.items() if harness in ADAPTERS}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("create", help="Hand the PR that workflow.py publish authorized to its publisher")
    command.add_argument("case", help="The case from the handoff, for example owner/repo#123")
    command.add_argument("--codex-session", type=Path,
                         help="The file drop shared with the connected Codex session")
    args = parser.parse_args()
    try:
        links = {"codex": DirectoryLink(args.codex_session)} if args.codex_session else {}
        with locked_state(args.state_dir) as directory:
            result = create(directory, args.case, configured_adapters(links))
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        parser.exit(1, f"Blocked: {exc}\n")


if __name__ == "__main__":
    main()
