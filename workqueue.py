"""Private SQLite work queue with leases for software factory runners.

Enqueue an issue case pinned to one source commit, let runners claim the
oldest queued job atomically, and accept a result only from the lease that
currently holds the job. Standard library only.
"""

import argparse
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time


ROOT = Path(__file__).resolve().parent
CASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9_.-]{1,100}#[1-9][0-9]{0,9}")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}")
OUTCOMES = ("succeeded", "failed")
MAX_LEASE_SECONDS = 7 * 24 * 3600
MAX_RESULT_BYTES = 4096
BUSY_TIMEOUT_MS = 30_000

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY,
        case_id TEXT NOT NULL,
        sha TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'leased', 'done')),
        enqueued_at INTEGER NOT NULL,
        finished_at INTEGER,
        outcome TEXT CHECK (outcome IN ('succeeded', 'failed')),
        result TEXT,
        UNIQUE (case_id, sha),
        CHECK ((state = 'done') = (finished_at IS NOT NULL)),
        CHECK ((state = 'done') = (outcome IS NOT NULL))
    )""",
    # A case has at most one unfinished job, so its pinned commit cannot change under a runner.
    "CREATE UNIQUE INDEX IF NOT EXISTS one_open_job_per_case ON jobs (case_id) WHERE state != 'done'",
    """CREATE TABLE IF NOT EXISTS leases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL REFERENCES jobs (id),
        owner TEXT NOT NULL,
        token TEXT NOT NULL,
        claimed_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL CHECK (expires_at > claimed_at),
        ended_at INTEGER,
        end_reason TEXT CHECK (end_reason IN ('finished', 'expired')),
        CHECK ((ended_at IS NULL) = (end_reason IS NULL))
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_live_lease_per_job ON leases (job_id) WHERE ended_at IS NULL",
)


class QueueError(Exception):
    """A request the queue refuses."""


class LeaseLost(QueueError):
    """The lease is expired, ended, or no longer the job's current lease."""


def default_db():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state / "software-factory-harness" / "queue.sqlite3"


def _now_ms(now):
    return int(round((time.time() if now is None else now) * 1000))


def _iso(ms):
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check(ok, message):
    if not ok:
        raise QueueError(message)


def _outside_checkout(path):
    resolved = path.resolve()
    _check(resolved != ROOT and ROOT not in resolved.parents,
           "Keep the queue database outside the checked-out repository")
    return resolved


class WorkQueue:
    """One connection to the queue. Use one instance per runner process or thread."""

    def __init__(self, path=None):
        path = _outside_checkout(Path(path) if path is not None else default_db())
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = path
        # isolation_level=None leaves transactions to BEGIN IMMEDIATE below.
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
        self.conn.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self.conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        with self._write():
            for statement in SCHEMA:
                self.conn.execute(statement)

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _write(self):
        return _Transaction(self.conn)

    # Queue -----------------------------------------------------------------------------------

    def enqueue(self, case, sha, *, now=None):
        """Queue a case pinned to one commit. Repeating the same case and commit is a no-op."""
        _check(isinstance(case, str) and CASE.fullmatch(case), "Use an issue case ID, e.g. owner/repo#123")
        _check(isinstance(sha, str) and SHA.fullmatch(sha), "Pin a full lowercase commit SHA")
        at = _now_ms(now)
        with self._write():
            row = self.conn.execute("SELECT * FROM jobs WHERE case_id = ? AND sha = ?", (case, sha)).fetchone()
            if row is not None:
                return self._job(row) | {"created": False}
            open_job = self.conn.execute(
                "SELECT sha FROM jobs WHERE case_id = ? AND state != 'done'", (case,)).fetchone()
            _check(open_job is None, f"{case} is already queued at {open_job['sha'] if open_job else ''}")
            cur = self.conn.execute(
                "INSERT INTO jobs (case_id, sha, state, enqueued_at) VALUES (?, ?, 'queued', ?)", (case, sha, at))
            row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._job(row) | {"created": True}

    def claim(self, owner, seconds, *, now=None):
        """Lease the oldest queued job to owner, or return None when nothing is queued."""
        _check(isinstance(owner, str) and OWNER.fullmatch(owner), "Name the runner, e.g. claude-code-1")
        _check(type(seconds) is int and 1 <= seconds <= MAX_LEASE_SECONDS, "Lease for 1 second to 7 days")
        at = _now_ms(now)
        with self._write():
            self._expire(at)
            job = self.conn.execute(
                "SELECT * FROM jobs WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
            if job is None:
                return None
            token = secrets.token_hex(16)
            updated = self.conn.execute(
                "UPDATE jobs SET state = 'leased' WHERE id = ? AND state = 'queued'", (job["id"],)).rowcount
            _check(updated == 1, "The job changed during the claim")
            cur = self.conn.execute(
                "INSERT INTO leases (job_id, owner, token, claimed_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (job["id"], owner, token, at, at + seconds * 1000))
            lease = self.conn.execute("SELECT * FROM leases WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._lease(lease, job) | {"token": token}

    def renew(self, lease, token, seconds, *, now=None):
        """Extend the current, unexpired lease."""
        _check(type(seconds) is int and 1 <= seconds <= MAX_LEASE_SECONDS, "Lease for 1 second to 7 days")
        at = _now_ms(now)
        with self._write():
            row = self._current(lease, token, at)
            self.conn.execute("UPDATE leases SET expires_at = ? WHERE id = ?", (at + seconds * 1000, row["id"]))
            row = self.conn.execute("SELECT * FROM leases WHERE id = ?", (row["id"],)).fetchone()
            job = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
        return self._lease(row, job)

    def finish(self, lease, token, outcome, result=None, *, now=None):
        """Record the job's outcome. Only the current, unexpired lease may finish it."""
        _check(outcome in OUTCOMES, "Outcome is succeeded or failed")
        if result is not None:
            _check(isinstance(result, str) and len(result.encode()) <= MAX_RESULT_BYTES,
                   f"Keep the result to {MAX_RESULT_BYTES} bytes of text")
        at = _now_ms(now)
        with self._write():
            row = self._current(lease, token, at)
            ended = self.conn.execute(
                "UPDATE leases SET ended_at = ?, end_reason = 'finished' WHERE id = ? AND ended_at IS NULL",
                (at, row["id"])).rowcount
            done = self.conn.execute(
                "UPDATE jobs SET state = 'done', finished_at = ?, outcome = ?, result = ? "
                "WHERE id = ? AND state = 'leased'", (at, outcome, result, row["job_id"])).rowcount
            _check(ended == 1 and done == 1, "The lease changed during finish")
            job = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
        return self._job(job) | {"lease": row["id"], "owner": row["owner"]}

    def jobs(self):
        rows = self.conn.execute(
            "SELECT j.*, l.id AS lease_id, l.owner, l.expires_at FROM jobs j "
            "LEFT JOIN leases l ON l.job_id = j.id AND l.ended_at IS NULL ORDER BY j.id").fetchall()
        out = []
        for row in rows:
            job = self._job(row)
            if row["lease_id"] is not None:
                job["lease"] = {"id": row["lease_id"], "owner": row["owner"], "expires_at": _iso(row["expires_at"])}
            out.append(job)
        return out

    # Internals -------------------------------------------------------------------------------

    def _expire(self, at):
        """End leases past their expiry and put their jobs back in the queue."""
        stale = self.conn.execute(
            "SELECT id, job_id, expires_at FROM leases WHERE ended_at IS NULL AND expires_at <= ?", (at,)).fetchall()
        for lease in stale:
            self.conn.execute("UPDATE leases SET ended_at = expires_at, end_reason = 'expired' WHERE id = ?",
                              (lease["id"],))
            self.conn.execute("UPDATE jobs SET state = 'queued' WHERE id = ? AND state = 'leased'",
                              (lease["job_id"],))

    def _current(self, lease, token, at):
        _check(type(lease) is int and lease >= 1, "Expected a lease ID")
        _check(isinstance(token, str), "Expected the lease token")
        row = self.conn.execute("SELECT * FROM leases WHERE id = ?", (lease,)).fetchone()
        if row is None or not hmac.compare_digest(row["token"].encode(), token.encode()):
            raise LeaseLost("Unknown lease or wrong token")
        if row["ended_at"] is not None:
            raise LeaseLost(f"Lease {lease} already ended ({row['end_reason']})")
        if row["expires_at"] <= at:
            raise LeaseLost(f"Lease {lease} expired at {_iso(row['expires_at'])}")
        return row

    @staticmethod
    def _job(row):
        return {
            "job": row["id"], "case": row["case_id"], "sha": row["sha"], "state": row["state"],
            "enqueued_at": _iso(row["enqueued_at"]), "finished_at": _iso(row["finished_at"]),
            "outcome": row["outcome"], "result": row["result"],
        }

    @staticmethod
    def _lease(lease, job):
        return {
            "lease": lease["id"], "owner": lease["owner"], "job": job["id"], "case": job["case_id"],
            "sha": job["sha"], "claimed_at": _iso(lease["claimed_at"]), "expires_at": _iso(lease["expires_at"]),
        }


class _Transaction:
    """BEGIN IMMEDIATE takes the write lock up front, so concurrent claims serialize."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, *exc):
        self.conn.execute("COMMIT" if exc_type is None else "ROLLBACK")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="private queue database (default: outside the repo in "
                        "$XDG_STATE_HOME/software-factory-harness/queue.sqlite3)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("enqueue", help="queue a case pinned to one commit")
    p.add_argument("case")
    p.add_argument("sha")
    p = sub.add_parser("claim", help="lease the oldest queued job")
    p.add_argument("--owner", required=True)
    p.add_argument("--seconds", type=int, default=3600)
    p = sub.add_parser("renew", help="extend the current lease")
    p.add_argument("lease", type=int)
    p.add_argument("--seconds", type=int, default=3600)
    p = sub.add_parser("finish", help="record the outcome under the current lease")
    p.add_argument("lease", type=int)
    p.add_argument("outcome", choices=OUTCOMES)
    p.add_argument("--result", help="short text result, such as a receipt path or reason")
    sub.add_parser("list", help="show jobs and live leases")
    args = parser.parse_args(argv)

    # The lease token is a bearer secret, so it comes from the environment rather than argv.
    token = os.environ.get("WORKQUEUE_LEASE_TOKEN")
    try:
        with WorkQueue(args.db) as queue:
            if args.command == "enqueue":
                out = queue.enqueue(args.case, args.sha)
            elif args.command == "claim":
                out = queue.claim(args.owner, args.seconds)
            elif args.command in ("renew", "finish"):
                _check(token, "Set WORKQUEUE_LEASE_TOKEN to the token from claim")
                if args.command == "renew":
                    out = queue.renew(args.lease, token, args.seconds)
                else:
                    out = queue.finish(args.lease, token, args.outcome, args.result)
            else:
                out = queue.jobs()
    except QueueError as error:
        parser.exit(3 if isinstance(error, LeaseLost) else 2, f"workqueue: {error}\n")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
