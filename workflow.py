"""Verify an exact patch and publish one reviewed GitHub PR from the trusted host."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
from urllib.parse import urlencode

from tracker import STATE_DIR, VARIANT, append_event, read_ledger
from verification import Blocked, BUG_PRESENT, SHA, check_range, fingerprint, git, verify


NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}"
REPOSITORY = re.compile(fr"{NAME}/{NAME}")
BASE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,99}")
PLAN_FIELDS = {"upstream", "fork", "account", "issue", "base", "base_sha", "head_sha",
               "image", "timeout", "regressions", "title", "summary", "verification_summary",
               "agent"}
# Plans may add a probe runner; plans without one run the probe with python3.
OPTIONAL_PLAN_FIELDS = {"probe_runner"}
# Plans written before the allowlist carry per-PR approvals and no agent. They stay valid
# without rewriting, so their verification receipts still match, and every check still applies.
APPROVALS = {"policy_reviewed", "no_duplicate", "outgoing_content_reviewed"}
LEGACY_PLAN_FIELDS = PLAN_FIELDS - {"agent"} | {"approvals"}
# Older plans predate the agent field; they were all prepared with Codex and disclosed it.
LEGACY_AGENT = "codex"
# Registered worker harnesses and the names their public disclosures use. Each harness
# publishes under the GitHub identity the operator configures for it in workers.json.
HARNESSES = {"codex": "Codex", "claude-code": "Claude Code", "hermes": "Hermes", "openclaw": "OpenClaw"}
# A publisher authorization covers one exact action and expires quickly.
AUTHORIZATION_TTL = timedelta(minutes=15)
# After an uncertain write, wait before another attempt so GitHub can show a created PR.
RETRY_AFTER = timedelta(minutes=10)
MAX_ATTEMPTS = 3


def disclosure(worker):
    return f"Prepared and verified with a {HARNESSES[worker]}-assisted software factory."


DISCLOSURE = disclosure("codex")
PRIVATE_TEXT = re.compile(
    r"[\x00-\x1f\x7f]|https?://|@[\w-]|(?:^|\s)(?:/|~/|[A-Za-z]:\\)|"
    r"gh[pousr]_[a-zA-Z0-9]+|github_pat_|sk-[a-zA-Z0-9]|BEGIN .*PRIVATE KEY", re.I,
)
# Credentials in source and commit messages. Word boundaries avoid matches inside names like "disk-".
SECRET = re.compile(
    r"\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}|\bsk-[A-Za-z0-9_-]{20,}|"
    r"\bAKIA[0-9A-Z]{16}\b|\bxox[abposr]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
# Existing tests can be weakened to pass the regression run. CI judges the PR upstream.
TESTS = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|testdata|fixtures)/|"
    r"(?:^|/)(?:test_[^/]*|[^/]*_test\.\w+|[^/]*\.(?:test|spec)\.\w+|conftest\.py)$"
)
CI = re.compile(
    r"^(?:\.github|\.circleci|\.buildkite|\.gitlab)/|"
    r"^(?:\.gitlab-ci\.yml|\.travis\.yml|azure-pipelines\.yml|Jenkinsfile|tox\.ini|noxfile\.py|pytest\.ini)$"
)
POLICY = re.compile(
    r"(?:(?:\.github|docs)/)?(?:contributing|code_of_conduct|governance|agents|ai[-_]?policy|"
    r"cla|dco|pull_request_template)(?:\.\w+)?", re.I,
)
# Informal claims in issue comments, such as "I'd like to work on this" or "assign me".
CLAIM = re.compile(
    r"\b(?:i(?:['’]| a)?m|i(?:['’]|\s+wi)ll|i['’]d|i\s+would|let\s+me|can\s+i|could\s+i|may\s+i)\b[^.?!\n]{0,40}?"
    r"\b(?:take|taking|work|working|pick|picking|fix|fixing|handle|tackle|grab|claim|submit|open)\b|"
    r"\bassign(?:ed)?\s+(?:it\s+|this\s+)?(?:to\s+)?me\b|\bwip\b|\bi(?:['’]| a)?m\s+on\s+it\b",
    re.I,
)
# Operator-owned defaults; override any of them in limits.json in the private state directory.
LIMITS = {"max_open_prs": 1, "repo_prs_per_week": 1, "agent_prs_per_day": 2, "rejection_pause_days": 30}


def validate_plan(plan):
    if not isinstance(plan, dict) or (
            set(plan) - OPTIONAL_PLAN_FIELDS not in (PLAN_FIELDS, LEGACY_PLAN_FIELDS)):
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
    if "approvals" in plan:
        approvals = plan["approvals"]
        if not isinstance(approvals, dict) or set(approvals) != APPROVALS or any(
            value is not True for value in approvals.values()
        ):
            raise Blocked("Complete policy, duplication, and outgoing-content review first")
    elif not isinstance(plan["agent"], str) or not VARIANT.fullmatch(plan["agent"]):
        raise Blocked("Name the coding agent that wrote the patch, for example codex or claude-code")
    return plan


def is_argv(args):
    return isinstance(args, list) and bool(args) and all(
        isinstance(arg, str) and arg and "\0" not in arg for arg in args
    )


def agent(plan):
    return plan.get("agent", LEGACY_AGENT)


def read_workers(directory):
    """The operator's registry: {"codex": {"github_login": "..."}}. Harnesses not in it are pending."""
    workers = read_json(directory / "workers.json", {})
    if not isinstance(workers, dict) or any(
        name not in HARNESSES or not isinstance(entry, dict) or set(entry) != {"github_login"}
        or not isinstance(entry["github_login"], str) or not re.fullmatch(NAME, entry["github_login"])
        for name, entry in workers.items()
    ):
        raise Blocked("Register workers only as documented in workers.json")
    return workers


def registered_worker(directory, plan):
    worker = agent(plan)
    if worker not in HARNESSES:
        raise Blocked("The worker is not a registered harness")
    entry = read_workers(directory).get(worker)
    if entry is None:
        raise Blocked(f"No publisher is configured for {worker} yet")
    if entry["github_login"].casefold() != plan["account"].casefold():
        raise Blocked("The plan's account is not the GitHub identity registered for this worker")
    return worker


def authorization_key(directory):
    path = directory / "authorization.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
    info = os.lstat(path)
    if not path.is_file() or path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Blocked("The authorization key must be a private file owned by the trusted host user")
    return path.read_bytes()


def sign(directory, grant):
    body = json.dumps(grant, sort_keys=True).encode()
    return hmac.new(authorization_key(directory), body, hashlib.sha256).hexdigest()


def authorize(directory, plan, request, now):
    """A short-lived grant for one exact action: create this PR from this head on this base."""
    grant = {
        "action": "create_pr", "case": case_id(plan), "harness": agent(plan),
        "identity": plan["account"], "fork": plan["fork"], "branch": branch(plan),
        "base_sha": plan["base_sha"], "head_sha": plan["head_sha"],
        "request_sha256": fingerprint(request), "nonce": secrets.token_hex(16),
        "issued_at": now.isoformat(), "expires_at": (now + AUTHORIZATION_TTL).isoformat(),
    }
    return {**grant, "signature": sign(directory, grant)}


def check_authorization(directory, record, case, now):
    authorization = record.get("authorization")
    if not isinstance(authorization, dict) or "signature" not in authorization:
        raise Blocked("No publisher authorization from workflow.py publish for this case")
    grant = {key: value for key, value in authorization.items() if key != "signature"}
    if not hmac.compare_digest(authorization["signature"], sign(directory, grant)):
        raise Blocked("The publisher authorization is not valid")
    if (grant["action"] != "create_pr" or grant["case"] != case
            or grant["request_sha256"] != fingerprint(record["request"])):
        raise Blocked("The publisher authorization covers a different action")
    if now >= moment(grant["expires_at"]):
        raise Blocked("The publisher authorization expired; rerun workflow.py publish")
    if any(attempt["nonce"] == grant["nonce"] for attempt in record.get("attempts", [])):
        raise Blocked("This authorization was already used; rerun workflow.py publish to reconcile")
    return grant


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


def policy_fingerprint(repo, revision):
    if not SHA.fullmatch(revision) or git(
        repo, "rev-parse", "--verify", f"{revision}^{{commit}}"
    ).strip().decode() != revision:
        raise Blocked("Expected an exact commit SHA")
    files = []
    for item in filter(None, git(repo, "ls-tree", "-rz", "--full-tree", revision).split(b"\x00")):
        meta, name = item.split(b"\t", 1)
        if POLICY.fullmatch(os.fsdecode(name)):
            files.append([os.fsdecode(name), meta.split(b" ")[2].decode()])
    return fingerprint(sorted(files))


def private_paths():
    home = Path.home()
    return [str(home)] if len(home.parts) > 2 else []


def check_outgoing(repo, base, head):
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    names = git(repo, *diff, "--name-status", "-z", base, head).split(b"\x00")
    fields = [os.fsdecode(field) for field in names]
    for status, path in zip(fields[0::2], fields[1::2]):
        if CI.search(path) or (status != "A" and TESTS.search(path)):
            raise Blocked("The patch edits tests or CI that judge it; held for operator review")
    numbers = git(repo, *diff, "--numstat", "-z", base, head).split(b"\x00")
    if any(line.startswith(b"-\t-\t") for line in numbers):
        raise Blocked("Binary changes cannot be scanned; held for operator review")
    # Every outgoing commit is pushed and stays public, so scan each one, not only the net diff.
    # A credential added in one commit and removed in a later one still leaves the account.
    commits = git(repo, "rev-list", "--reverse", "--parents", f"{base}..{head}").decode().splitlines()
    for line in commits:
        commit, *parents = line.split()
        if len(parents) != 1:
            raise Blocked("Merge commits cannot be scanned commit by commit; held for operator review")
        changes = git(repo, *diff, "--numstat", "-z", parents[0], commit).split(b"\x00")
        if any(change.startswith(b"-\t-\t") for change in changes):
            raise Blocked("Binary changes cannot be scanned; held for operator review")
        lines = git(repo, *diff, "--no-color", "-U0", parents[0], commit).decode(errors="replace").splitlines()
        metadata = git(repo, "show", "-s", "--format=%an%n%cn%n%B", commit).decode(errors="replace")
        text = "\n".join([*(line for line in lines if line.startswith("+")), metadata])
        if SECRET.search(text) or any(path in text for path in private_paths()):
            raise Blocked("Outgoing changes contain a credential or a private local path")


def read_limits(directory):
    limits = {**LIMITS, **read_json(directory / "limits.json", {})}
    if limits.keys() != LIMITS.keys() or any(type(value) is not int or not 1 <= value <= 365
                                             for value in limits.values()):
        raise Blocked("Set only the documented limits, as whole numbers from 1 to 365")
    return limits


def moment(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def check_limits(state, plan, limits, now):
    def recent(days, key, value):
        return sum(publication.get(key) == value and now - moment(publication["created_at"]) < timedelta(days=days)
                   for publication in state.values() if publication.get("created_at"))

    if recent(7, "upstream", plan["upstream"]) >= limits["repo_prs_per_week"]:
        raise Blocked("Weekly PR limit reached for this repository")
    if recent(1, "agent", agent(plan)) >= limits["agent_prs_per_day"]:
        raise Blocked("Daily PR limit reached for this agent")
    closed = [publication.get("closed_at") for publication in state.values()
              if publication["upstream"] == plan["upstream"] and publication["status"] == "closed_unmerged"]
    if None in closed:
        raise Blocked("Record when the rejected PR on this repository closed before publishing there again")
    if closed:
        # Each rejection on the same repository doubles the pause, up to a year.
        pause = timedelta(days=min(365, limits["rejection_pause_days"] * 2 ** (len(closed) - 1)))
        if now < max(map(moment, closed)) + pause:
            raise Blocked("Repository paused after a maintainer closed a Factorymaxxed PR without merging")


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

    def push(self, repo, plan):
        git(repo, "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "push",
            "--porcelain", "--no-follow-tags", f'https://github.com/{plan["fork"]}.git',
            f'{plan["head_sha"]}:refs/heads/{branch(plan)}',
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})


def create_request(plan):
    """The exact PR the worker's trusted GitHub publisher creates for this plan."""
    return {
        "repository": plan["upstream"],
        "title": plan["title"],
        "head": f'{plan["account"]}:{branch(plan)}',
        "base": plan["base"],
        "body": (f'{plan["summary"]}\n\nFixes #{plan["issue"]}.\n\n'
                 f'Tested: {plan["verification_summary"]}\n\n{disclosure(agent(plan))}'),
        "maintainer_can_modify": False,
    }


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


def check_competing_prs(github, plan, repo):
    # Competing work does not always link the issue. Hold for any open PR that names the
    # issue or touches a file this patch changes.
    upstream, issue = plan["upstream"], plan["issue"]
    mention = re.compile(fr"(?:#|/issues/){issue}(?!\d)")
    ours = set(os.fsdecode(name) for name in git(
        repo, "diff", "--no-renames", "--name-only", "-z", plan["base_sha"], plan["head_sha"]
    ).split(b"\x00") if name)
    rows = github.call(f"repos/{upstream}/pulls?state=open&per_page=100")
    if len(rows) >= 100:
        raise Blocked("Too many open PRs to check for competing work; held for operator review")
    for row in rows:
        if row["user"]["login"].casefold() == plan["account"].casefold():
            continue
        if mention.search(f'{row.get("title") or ""}\n{row.get("body") or ""}'):
            raise Blocked("An open PR mentions the issue without linking it; held for operator review")
        for page in range(1, 31):
            files = github.call(f'repos/{upstream}/pulls/{row["number"]}/files?per_page=100&page={page}')
            touched = {item["filename"] for item in files} | {
                item["previous_filename"] for item in files if item.get("previous_filename")}
            if ours & touched:
                raise Blocked("An open PR changes the same files; held for operator review")
            if len(files) < 100:
                break
        else:
            raise Blocked("An open PR is too large to compare; held for operator review")


def backfill(state, github):
    # Records written before the limits existed lack the times the limits count from.
    changed = False
    for publication in state.values():
        if "number" not in publication or publication["status"] == "pending":
            continue
        if "created_at" in publication and (
                publication["status"] != "closed_unmerged" or publication.get("closed_at")):
            continue
        row = github.call(f'repos/{publication["upstream"]}/pulls/{publication["number"]}')
        publication["created_at"] = row["created_at"]
        publication["closed_at"] = row["closed_at"]
        changed = True
    return changed


def check_new_pr(github, plan, repo, state, limits, now, fleet=()):
    upstream = plan["upstream"]
    events = github.call(f'repos/{upstream}/issues/{plan["issue"]}/timeline?per_page=100')
    if len(events) >= 100:
        raise Blocked("The issue has too much activity to check for linked work; held for operator review")
    for event in events:
        linked = (event.get("source") or {}).get("issue") or {}
        if (event.get("event") == "cross-referenced" and "pull_request" in linked
                and linked.get("state") == "open"):
            raise Blocked("The issue already has an open linked pull request")
        if (event.get("event") == "commented"
                and ((event.get("actor") or event.get("user") or {}).get("login") or "").casefold()
                != plan["account"].casefold()
                and CLAIM.search(event.get("body") or "")):
            raise Blocked("Someone has claimed the issue in a comment; held for operator review")
    check_competing_prs(github, plan, repo)
    # The limits are fleet-wide: every registered identity shares them.
    for login in sorted({plan["account"], *fleet}, key=str.casefold):
        query = urlencode({"q": f'repo:{upstream} is:pr is:open author:{login}'})
        found = github.call(f"search/issues?{query}")
        if found["incomplete_results"] or found["total_count"]:
            raise Blocked("A Factorymaxxed identity already has an open PR on this repository")
    check_limits(state, plan, limits, now)


def may_reauthorize(previous, now):
    """After reconciling against GitHub found no PR, decide whether a new attempt may be granted."""
    if previous.get("status") != "pending" or "request" not in previous:
        return False
    attempts = previous.get("attempts", [])
    if attempts:
        return len(attempts) < MAX_ATTEMPTS and now - moment(attempts[-1]["at"]) >= RETRY_AFTER
    authorization = previous.get("authorization")
    if authorization and now < moment(authorization["expires_at"]):
        raise Blocked("PR creation is authorized and waiting for the worker's publisher")
    return True


def publish(plan, repo, directory, github, now=None):
    now = now or datetime.now(timezone.utc)
    statefile = directory / "publications.json"
    state = read_json(statefile, {})
    limits = read_limits(directory)
    registered_worker(directory, plan)
    proof = read_json(directory / f"{fingerprint(plan)}.json", {})
    if (proof.get("plan_sha256") != fingerprint(plan)
            or proof.get("checks") != {"base_reproduces": BUG_PRESENT, "head_fixes": 0, "head_regressions": 0}):
        raise Blocked("No passing verification for this exact release plan and Git SHAs")
    check_range(repo, plan["base_sha"], plan["head_sha"])
    check_outgoing(repo, plan["base_sha"], plan["head_sha"])
    rules = read_json(directory / "allowlist.json", {}).get(plan["upstream"])
    if not isinstance(rules, dict) or set(rules) != {"policy"}:
        raise Blocked("The upstream is not on the operator's allowlist")
    if rules["policy"] != policy_fingerprint(repo, plan["base_sha"]):
        raise Blocked("The upstream's contribution rules changed since allowlisting; held for operator review")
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
    if backfill(state, github):
        save_json(statefile, state)
    case = case_id(plan)
    previous = state.get(case, {})
    still_open = 0
    for other, publication in state.items():
        if other == case:
            continue
        if publication["status"] == "pending":
            raise Blocked("Reconcile the earlier uncertain PR creation before opening another")
        if publication["status"] == "open":
            row = github.call(f'repos/{publication["upstream"]}/pulls/{publication["number"]}')
            if row["state"] == "open":
                if publication["upstream"] == upstream:
                    raise Blocked("Another Factorymaxxed PR is still open on this repository")
                still_open += 1
                continue
            publication["status"] = "merged" if row["merged"] else "closed_unmerged"
            publication["closed_at"] = row["closed_at"]
            save_json(statefile, state)
    if still_open >= limits["max_open_prs"]:
        raise Blocked("Another Factorymaxxed PR is still open")

    def record(row):
        url = check_pr(row, plan)
        if row["head"]["sha"] != plan["head_sha"]:
            raise Blocked("GitHub PR contains a different revision")
        handed_off = previous.get("request")
        if handed_off and (row["title"] != handed_off["title"]
                           or disclosure(agent(plan)) not in (row["body"] or "")):
            raise Blocked("The created PR differs from the handed-off request; held for operator review")
        status = "open" if row["state"] == "open" else (
            "merged" if row["merged_at"] else "closed_unmerged"
        )
        state[case] = {"status": status, "url": url, "upstream": upstream,
                       "number": row["number"], "head_sha": plan["head_sha"], "agent": agent(plan),
                       "published_by": row["user"]["login"],
                       "created_at": row["created_at"], "closed_at": row["closed_at"]}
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
    elif previous and not may_reauthorize(previous, now):
        # The publisher may still be creating the PR, or a timeout can leave GitHub having
        # created one that is not visible yet. Another attempt could create a duplicate.
        raise Blocked("PR creation was handed off and is unresolved; rerun after the publisher "
                      "reports, without handing it off again")

    issue = github.call(f'repos/{upstream}/issues/{plan["issue"]}')
    if issue["state"] != "open" or "pull_request" in issue or (issue["assignees"] and not row):
        raise Blocked("Issue is closed, assigned, or is a pull request")
    if github.ref(upstream, plan["base"]) != plan["base_sha"]:
        raise Blocked("Upstream moved; update the patch and repeat verification")
    if not row:
        others = {key: value for key, value in state.items() if key != case}
        fleet = [entry["github_login"] for entry in read_workers(directory).values()]
        check_new_pr(github, plan, repo, others, limits, now, fleet)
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
    # workflow.py never creates PRs. It records the pending PR and grants the worker's trusted
    # publisher one short-lived authorization to create exactly this request. Rerunning publish
    # finds the PR by its branch and records it, or keeps blocking while the outcome is unknown.
    request = create_request(plan)
    authorization = authorize(directory, plan, request, now)
    state[case] = {"status": "pending", "upstream": upstream, "head_sha": plan["head_sha"],
                   "agent": agent(plan), "created_at": previous.get("created_at", now.isoformat()),
                   "request": request, "plan_sha256": fingerprint(plan),
                   "attempts": previous.get("attempts", []), "authorization": authorization}
    save_json(statefile, state)
    return {"status": "handoff", "upstream": upstream, "case": case, "harness": agent(plan),
            "expires_at": authorization["expires_at"], "request": request}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=STATE_DIR / "workflow", type=Path)
    parser.add_argument("--ledger", default=STATE_DIR / "events.jsonl", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Read private publication state")
    policy = commands.add_parser("policy", help="Print the contribution-rules fingerprint for an allowlist entry")
    policy.add_argument("sha")
    policy.add_argument("--repo", type=Path, required=True)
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
            elif args.command == "policy":
                result = {"policy": policy_fingerprint(args.repo, args.sha)}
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
                    # A handoff has no PR yet; the rerun that records the PR logs the outcome.
                    if result["status"] != "handoff" and (
                            prior.get("pr") != result["url"] or prior.get("status") != result["status"]):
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
