"""Run a reviewed, independent reproducer against two exact Git revisions."""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import uuid


SHA = re.compile(r"[0-9a-f]{40}")
IMAGE = re.compile(r"(?:[a-z0-9./:-]+@)?sha256:[0-9a-f]{64}")
# Plans without a probe_runner keep the original Python file name, which
# existing regression commands may reference. Custom runners use a neutral name.
PROBE_PATH = ".factorymaxxed-probe.py"
RUNNER_PROBE_PATH = ".factorymaxxed-probe"
DEFAULT_PROBE_RUNNER = ("python3",)
BUG_PRESENT = 10


class Blocked(ValueError):
    """A required check could not be established."""


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def git(repo, *args, **kwargs):
    # Disable replacement objects and hooks when inspecting or pushing a trusted checkout.
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90, **kwargs,
    ).stdout


def check_range(repo, base, head):
    if base == head or not all(SHA.fullmatch(sha) for sha in (base, head)):
        raise Blocked("Specify two distinct, full Git commit SHAs")
    for revision in (base, head):
        if git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").strip().decode() != revision:
            raise Blocked("Expected an exact commit SHA")
    git(repo, "merge-base", "--is-ancestor", base, head)
    if not git(repo, "diff", "--name-only", base, head).strip():
        raise Blocked("The tested commits have no file changes")


def bundle(repo, revision, probe, probe_path=PROBE_PATH):
    # Refuse repository-supplied Git archive transforms and gitlinks so the
    # sandbox receives the source at this SHA. Check the archive before using it.
    entries = git(repo, "ls-tree", "-rz", revision).split(b"\x00")
    files = {}
    for item in filter(None, entries):
        meta, name = item.split(b"\t", 1)
        mode, kind, object_id = meta.split(b" ")
        if kind != b"blob" or name == probe_path.encode():
            raise Blocked("Gitlinks and the reserved verifier path are unsupported")
        files[name] = (mode, object_id)
    archive = git(repo, "archive", "--format=tar", revision)
    if len(archive) > 96 * 1024 * 1024:
        raise Blocked("Source archive exceeds the verifier's size limit")
    result = io.BytesIO()
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        with tarfile.open(fileobj=result, mode="w:") as output:
            for member in source:
                if member.isdir():
                    continue
                name = os.fsencode(member.name)
                if member.isfile():
                    data = source.extractfile(member).read()
                    mode = b"100755" if member.mode & 0o100 else b"100644"
                elif member.issym():
                    data, mode = os.fsencode(member.linkname), b"120000"
                else:
                    raise Blocked("Unexpected archive entry type")
                blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest().encode()
                if name in seen or files.get(name) != (mode, blob):
                    raise Blocked("Git archive content differs from the exact commit tree")
                seen.add(name)
                output.addfile(member, io.BytesIO(data) if member.isfile() else None)
            if seen != files.keys():
                raise Blocked("Git archive omitted files from the exact commit tree")
            test = tarfile.TarInfo(probe_path)
            test.size = len(probe)
            output.addfile(test, io.BytesIO(probe))
    return result.getvalue()


def isolated_test(context, image, payload, argv, timeout):
    name = f"factorymaxxed-{uuid.uuid4().hex}"
    docker = ["docker", "--context", context]
    # Never inherit Docker host overrides, GitHub credentials or other user env.
    environment = docker_environment()
    try:
        return subprocess.run(
            [*docker, "run", "--name", name, "--rm", "-i", "--pull=never",
             "--network=none", "--read-only", "--cap-drop=ALL",
             "--security-opt=no-new-privileges", "--user=65534:65534",
             "--pids-limit=128", "--memory=512m", "--cpus=2", "--log-driver=none",
             "--tmpfs=/work:rw,nosuid,nodev,size=192m,mode=1777",
             "--tmpfs=/tmp:rw,nosuid,nodev,size=64m,mode=1777",
             "--env=HOME=/tmp", "--env=PYTHONDONTWRITEBYTECODE=1",
             "--entrypoint=/bin/sh", image, "-ec",
             'tar -xf - -C /work; cd /work; exec "$@"', "factory-verifier", *argv],
            input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=timeout, env=environment,
        ).returncode
    except subprocess.TimeoutExpired as exc:
        raise Blocked("Isolated test timed out") from exc
    finally:
        subprocess.run([*docker, "rm", "-f", name], env=environment, timeout=15,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def docker_environment():
    return {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}


def check_docker(context, image):
    docker = ["docker", "--context", context]
    options = {"env": docker_environment(), "stderr": subprocess.DEVNULL, "timeout": 20}
    details = json.loads(subprocess.check_output([*docker, "context", "inspect", context], **options))[0]
    if not details["Endpoints"]["docker"]["Host"].startswith("unix:///"):
        raise Blocked("The verifier requires a local Docker Unix socket")
    config = json.loads(subprocess.check_output([*docker, "image", "inspect", image], **options))[0]
    if config["Config"].get("Volumes") or config["Os"] != "linux":
        raise Blocked("Use a reviewed Linux image with no declared volumes")


def probe_command(plan):
    if "probe_runner" not in plan:
        return PROBE_PATH, [*DEFAULT_PROBE_RUNNER, PROBE_PATH]
    return RUNNER_PROBE_PATH, [*plan["probe_runner"], RUNNER_PROBE_PATH]


def verify(plan, repo: Path, probe: bytes, context: str, run=isolated_test):
    base, head, image = (plan[key] for key in ("base_sha", "head_sha", "image"))
    if not IMAGE.fullmatch(image):
        raise Blocked("Use an immutable verifier image digest or local image ID")
    if not 1 <= len(probe) <= 65536:
        raise Blocked("The reviewed reproducer must be 1–65536 bytes")
    if run is isolated_test:
        check_docker(context, image)
    check_range(repo, base, head)
    probe_path, command = probe_command(plan)
    base_source = bundle(repo, base, probe, probe_path)
    head_source = bundle(repo, head, probe, probe_path)
    checks = {}
    for name, source, argv, expected in (
        ("base_reproduces", base_source, command, BUG_PRESENT),
        ("head_fixes", head_source, command, 0),
        ("head_regressions", head_source, plan["regressions"], 0),
    ):
        checks[name] = run(context, image, source, argv, plan["timeout"])
        if checks[name] != expected:
            raise Blocked(f"{name} returned {checks[name]}, expected {expected}")
    return {"plan_sha256": fingerprint(plan), "probe_sha256": hashlib.sha256(probe).hexdigest(),
            "checks": checks}
