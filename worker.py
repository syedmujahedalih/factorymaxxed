"""Exchange a public task brief and a Git patch with any coding agent."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from verification import Blocked, SHA, git
from workflow import PRIVATE_TEXT, REPOSITORY


def brief(upstream, issue, base_sha, acceptance):
    if not REPOSITORY.fullmatch(upstream) or not SHA.fullmatch(base_sha):
        raise Blocked("Provide a vetted public repository and its full base commit SHA")
    if type(issue) is not int or issue < 1:
        raise Blocked("Provide the public issue number")
    if not acceptance or len(acceptance) > 10 or any(
        not isinstance(item, str) or not 1 <= len(item) <= 500 or PRIVATE_TEXT.search(item)
        for item in acceptance
    ):
        raise Blocked("Provide short acceptance criteria using public information")
    return {
        "protocol": "factorymaxxed.patch.v1",
        "repository": f"https://github.com/{upstream}",
        "issue": f"https://github.com/{upstream}/issues/{issue}",
        "base_sha": base_sha,
        "acceptance": acceptance,
        "output": "Return a Git unified patch against base_sha. Run only in the assigned workspace.",
    }


def parse_brief(value):
    prefix = "https://github.com/"
    if not value["repository"].startswith(prefix) or not value["issue"].startswith(value["repository"] + "/issues/"):
        raise Blocked("Malformed worker request")
    canonical = brief(value["repository"][len(prefix):], int(value["issue"].rsplit("/", 1)[1]),
                      value["base_sha"], value["acceptance"])
    if canonical != value:
        raise Blocked("Unexpected worker protocol or request fields")
    return canonical


def import_patch(repo, request, patch, title):
    if not 1 <= len(title) <= 105 or PRIVATE_TEXT.search(title) or not title.strip():
        raise Blocked("Review the public commit title")
    if not 1 <= len(patch) <= 2 * 1024 * 1024:
        raise Blocked("The worker patch is empty or exceeds the import limit")
    base = request["base_sha"]
    if git(repo, "rev-parse", "--verify", f"{base}^{{commit}}").strip().decode() != base:
        raise Blocked("Worker base must be a commit in the trusted checkout")
    with tempfile.TemporaryDirectory(prefix="factorymaxxed-index-") as directory:
        environment = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        git(repo, "read-tree", base, env=environment)
        git(repo, "apply", "--cached", "--whitespace=error", "-", env=environment, input=patch)
        tree = git(repo, "write-tree", env=environment).strip().decode()
    if tree == git(repo, "rev-parse", f"{base}^{{tree}}").strip().decode():
        raise Blocked("No file changes in the worker patch")
    head = git(repo, "commit-tree", "--no-gpg-sign", tree, "-p", base,
               input=(title + "\n").encode()).strip().decode()
    return {"base_sha": base, "head_sha": head, "patch_sha256": hashlib.sha256(patch).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    request = commands.add_parser("request")
    request.add_argument("--upstream", required=True)
    request.add_argument("--issue", type=int, required=True)
    request.add_argument("--base-sha", required=True)
    request.add_argument("--acceptance", action="append", required=True)
    receive = commands.add_parser("import")
    receive.add_argument("request", type=Path)
    receive.add_argument("patch", type=Path)
    receive.add_argument("--repo", type=Path, required=True)
    receive.add_argument("--title", required=True)
    args = parser.parse_args()
    try:
        if args.command == "request":
            result = brief(args.upstream, args.issue, args.base_sha, args.acceptance)
        else:
            request = parse_brief(json.loads(args.request.read_text()))
            with args.patch.open("rb") as stream:
                patch = stream.read(2 * 1024 * 1024 + 1)
            result = import_patch(args.repo, request, patch, args.title)
        print(json.dumps(result, indent=2))
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        message = "Patch could not be imported on the exact base" if isinstance(exc, subprocess.SubprocessError) else str(exc)
        parser.exit(1, f"Blocked: {message}\n")


if __name__ == "__main__":
    main()
