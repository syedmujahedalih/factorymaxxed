"""Verify an exact patch and publish one reviewed GitHub PR from the trusted host."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlencode

from tracker import STATE_DIR, append_event, read_ledger
from verification import Blocked, BUG_PRESENT, check_range, fingerprint, git, verify


NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}"
REPOSITORY = re.compile(fr"{NAME}/{NAME}")
BASE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,99}")
APPROVALS = {"policy_reviewed", "no_duplicate", "outgoing_content_reviewed"}
PLAN_FIELDS = {"upstream", "fork", "account", "issue", "base", "base_sha", "head_sha",
               "image", "timeout", "regressions", "title", "summary", "verification_summary",
               "approvals"}
OPTIONAL_PLAN_FIELDS = {"probe_runner"}
DISCLOSURE = "Prepared and verified with a Codex-assisted software factory."
PRIVATE_TEXT = re.compile(
    r"[\x00-\x1f\x7f]|https?://|@[\w-]|(?:^|\s)(?:/|~/|[A-Za-z]:\\)|"
    r"gh[pousr]_[a-zA-Z0-9]+|github_pat_|sk-[a-zA-Z0-9]|BEGIN .*PRIVATE KEY", re.I,
)


def validate_plan(plan):
    if not isinstance(plan, dict) or set(plan) - OPTIONAL_PLAN_FIELDS != PLAN_FIELDS:
        raise Blocked("Use exactly the documented release-plan fields")
    for key in ("upstream", "fork"):
        if not REPOSITORY.fullmatch(plan[key]) or plan[key].endswith((".", ".git")):
            raise Blocked(f"Expected a canonical GitHub repository for {key}")
    if (not re.fullmatch(NAME, plan["account"])
            or plan["fork"].split("/")[0] != plan["account"]
            or plan["upstream"].casefold() == plan["fork"].casefold()):
        raise Blocked("The fork must belong to the configured account")
    if type(plan["issue"]) is not int or not 1 <= plan["issue"] < 10**10:
        raise Blocked("Expected a public issue number")
    if not BASE.fullmatch(plan["base"]) or ".." in plan["base"] or "//" in plan["base"]:
        raise Blocked("Invalid base branch")
    for name, limit in (("title", 105), ("summary", 400), ("verification_summary", 220)):
        value = plan[name]
        if not 1 <= len(value) <= limit or not value.strip() or PRIVATE_TEXT.search(value):
            raise Blocked(f"Review the public {name} for length, links, mentions, or private text")
    if type(plan["timeout"]) is not int or not 1 <= plan["timeout"] <= 600:
        raise Blocked("Set a test timeout of 1–600 seconds")
    if not is_argv(plan["regressions"]):
        raise Blocked("Set the reviewed regression command as an argv array")
    if "probe_runner" in plan and not is_argv(plan["probe_runner"]):
        raise Blocked("Set the reviewed probe runner as an argv array, such as [\"sh\"]")
    approvals = plan["approvals"]
    if not isinstance(approvals, dict) or set(approvals) != APPROVALS or any(
        value is not True for value in approvals.values()
    ):
        raise Blocked("Complete policy, duplication, and outgoing-content review first")
    return plan


def is_argv(args):
    return isinstance(args, list) and bool(args) and all(
        isinstance(arg, str) and arg and "\0" not in arg for arg in args
    )


def case_id(plan):
    return f'{plan["upstream"]}#{plan["issue"]}'


def branch(plan):
    return f'factorymaxxed/issue-{plan["issue"]}'


@contextmanager
def locked_state(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise Blocked("Workflow state must be in a private directory owned by the trusted host user")
    with (directory / "workflow.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def read_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


class GitHub:
    def call(self, path, payload=None, *, missing=False):
        args = ["gh", "api", "--hostname", "github.com", path]
        if payload is not None:
            args.extend(["--method", "POST", "--input", "-"])
        result = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                                capture_output=True, text=True, timeout=35,
                                env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        if result.returncode:
            if missing and "HTTP 404" in result.stderr:
                return None
            raise Blocked("GitHub API request failed")
        return json.loads(result.stdout)

    def pull(self, plan):
        query = urlencode({"state": "all", "head": f'{plan["account"]}:{branch(plan)}', "per_page": 2})
        rows = self.call(f'repos/{plan["upstream"]}/pulls?{query}')
        if len(rows) > 1:
            raise Blocked("Multiple historical PRs use this branch; investigate before publishing")
        return rows[0] if rows else None

    def ref(self, repository, name, *, missing=False):
        row = self.call(f"repos/{repository}/git/ref/heads/{name}", missing=missing)
        return row["object"]["sha"] if row else None

    def create(self, plan):
        return self.call(f'repos/{plan["upstream"]}/pulls', {
            "title": plan["title"],
            "head": f'{plan["account"]}:{branch(plan)}',
            "base": plan["base"],
            "body": (f'{plan["summary"]}\n\nFixes #{plan["issue"]}.\n\n'
                     f'Tested: {plan["verification_summary"]}\n\n{DISCLOSURE}'),
            "maintainer_can_modify": False,
        })

    def push(self, repo, plan):
        git(repo, "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "push",
            "--porcelain", "--no-follow-tags", f'https://github.com/{plan["fork"]}.git',
            f'{plan["head_sha"]}:refs/heads/{branch(plan)}',
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})


def check_pr(row, plan):
    if (row["user"]["login"] != plan["account"]
            or row["head"]["repo"]["full_name"] != plan["fork"]
            or row["head"]["ref"] != branch(plan)
            or row["base"]["repo"]["full_name"] != plan["upstream"]
            or row["base"]["ref"] != plan["base"]):
        raise Blocked("Existing PR points to a different author, fork, or target")
    number = row["number"]
    if type(number) is not int or number < 1:
        raise Blocked("GitHub returned an invalid pull request number")
    return f'https://github.com/{plan["upstream"]}/pull/{number}'


def publish(plan, repo, directory, github):
    statefile = directory / "publications.json"
    state = read_json(statefile, {})
    proof = read_json(directory / f"{fingerprint(plan)}.json", {})
    if (proof.get("plan_sha256") != fingerprint(plan)
            or proof.get("checks") != {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}):
        raise Blocked("No passing verification for this exact release plan and Git SHAs")
    check_range(repo, plan["base_sha"], plan["head_sha"])
    account, upstream, fork = (plan[key] for key in ("account", "upstream", "fork"))
    identity = github.call("user")
    if identity["login"] != account:
        raise Blocked("GitHub authenticated as a different account")
    outgoing = f'{plan["base_sha"]}..{plan["head_sha"]}'
    emails = git(repo, "log", "--format=%ae%n%ce", outgoing).decode().splitlines()
    allowed = {f"{identity['id']}+{account}@users.noreply.github.com",
               f"{account}@users.noreply.github.com"}
    if not emails or any(email not in allowed for email in emails):
        raise Blocked("Outgoing commits must use the authenticated account's GitHub noreply address")
    target, owned_fork = (github.call(f"repos/{name}") for name in (upstream, fork))
    if (target["full_name"] != upstream or target["private"] or target["fork"] or target["archived"]
            or target["default_branch"] != plan["base"]
            or owned_fork["full_name"] != fork or owned_fork["private"] or not owned_fork["fork"]
            or owned_fork["parent"]["full_name"] != upstream):
        raise Blocked("Target is not the canonical public default branch and its verified public fork")
    case = case_id(plan)
    previous = state.get(case, {})
    for other, publication in state.items():
        if other == case:
            continue
        if publication["status"] == "pending":
            raise Blocked("Reconcile the earlier uncertain PR creation before opening another")
        if publication["status"] == "open":
            row = github.call(f'repos/{publication["upstream"]}/pulls/{publication["number"]}')
            if row["state"] == "open":
                raise Blocked("Another Factorymaxxed PR is still open")
            publication["status"] = "merged" if row["merged"] else "closed_unmerged"
            save_json(statefile, state)

    def record(row):
        url = check_pr(row, plan)
        if row["head"]["sha"] != plan["head_sha"]:
            raise Blocked("GitHub PR contains a different revision")
        status = "open" if row["state"] == "open" else (
            "merged" if row["merged_at"] else "closed_unmerged"
        )
        state[case] = {"status": status, "url": url, "upstream": upstream,
                       "number": row["number"], "head_sha": plan["head_sha"]}
        save_json(statefile, state)
        return state[case]

    row = github.pull(plan)
    if row:
        check_pr(row, plan)
        if row["head"]["sha"] == plan["head_sha"]:
            return record(row)
        if (row["state"] != "open" or previous.get("number") != row["number"]
                or previous.get("head_sha") != row["head"]["sha"]):
            raise Blocked("Existing PR does not match a known open Factorymaxxed PR")
    elif previous:
        # A timeout can leave GitHub having created a PR that is not visible yet.
        # A second POST here could create a duplicate, including after a close.
        raise Blocked("Earlier PR creation is unresolved; reconcile the same branch before retrying")

    issue = github.call(f'repos/{upstream}/issues/{plan["issue"]}')
    if issue["state"] != "open" or "pull_request" in issue or (issue["assignees"] and not row):
        raise Blocked("Issue is closed, assigned, or is a pull request")
    if github.ref(upstream, plan["base"]) != plan["base_sha"]:
        raise Blocked("Upstream moved; update the patch and repeat verification")
    remote = github.ref(fork, branch(plan), missing=True)
    if remote != plan["head_sha"]:
        if remote is not None and (not row or remote != row["head"]["sha"]):
            raise Blocked("Unexpected fork branch revision")
        if remote is not None:
            git(repo, "merge-base", "--is-ancestor", remote, plan["head_sha"])
        github.push(repo, plan)
    if (github.ref(fork, branch(plan)) != plan["head_sha"]
            or github.ref(upstream, plan["base"]) != plan["base_sha"]):
        raise Blocked("Remote revisions changed before PR publication")
    if row:
        updated = github.pull(plan)
        if not updated:
            raise Blocked("Could not confirm the updated PR")
        return record(updated)
    state[case] = {"status": "pending", "upstream": upstream, "head_sha": plan["head_sha"]}
    save_json(statefile, state)
    try:
        return record(github.create(plan))
    except (Blocked, OSError, KeyError, subprocess.TimeoutExpired):
        observed = github.pull(plan)
        if observed:
            return record(observed)
        raise Blocked("PR creation outcome unknown; rerun to reconcile without resubmitting")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    parser.add_argument("--ledger", default=STATE_DIR / "events.jsonl", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Read private publication state")
    for name in ("verify", "publish"):
        command = commands.add_parser(name)
        command.add_argument("plan", type=Path)
        command.add_argument("--repo", type=Path, required=True)
        if name == "verify":
            command.add_argument("--probe", type=Path, required=True)
            command.add_argument("--docker-context", required=True)
    args = parser.parse_args()
    try:
        with locked_state(args.state_dir) as directory:
            if args.command == "status":
                result = read_json(directory / "publications.json", {})
            else:
                plan = validate_plan(json.loads(args.plan.read_text()))
                if args.command == "verify":
                    receipt = directory / f"{fingerprint(plan)}.json"
                    receipt.unlink(missing_ok=True)
                    result = verify(plan, args.repo, args.probe.read_bytes(), args.docker_context)
                    save_json(receipt, result)
                else:
                    result = publish(plan, args.repo, directory, GitHub())
                    _, cases = read_ledger(args.ledger)
                    prior = cases.get(case_id(plan), {})
                    if prior.get("pr") != result["url"] or prior.get("status") != result["status"]:
                        append_event(args.ledger, {
                            "kind": "outcome", "case": case_id(plan), "status": result["status"],
                            "pr": result["url"],
                        })
        print(json.dumps(result, indent=2))
    except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError) as exc:
        # Git stderr may hold remote-controlled text. The caller can diagnose
        # with reviewed, read-only metadata and without consuming raw test output.
        message = "A Git or Docker command failed" if isinstance(exc, subprocess.SubprocessError) else str(exc)
        parser.exit(1, f"Blocked: {message}\n")


if __name__ == "__main__":
    main()
