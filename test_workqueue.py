import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import workqueue
from workqueue import LeaseLost, QueueError, WorkQueue


SHA_A = "a" * 40
SHA_B = "b" * 40
T0 = 1_800_000_000.0


def claim_loop(db, owner, barrier, results):
    """Claim jobs until the queue is empty; runs in a separate process."""
    try:
        queue = WorkQueue(db)
        barrier.wait()
        claimed = []
        while True:
            lease = queue.claim(owner, 600)
            if lease is None:
                break
            claimed.append(lease["job"])
        queue.close()
        results.put((owner, claimed))
    except Exception as error:  # report instead of leaving the parent waiting
        results.put((owner, repr(error)))


def claim_once(db, owner, barrier, results):
    try:
        queue = WorkQueue(db)
        barrier.wait()
        lease = queue.claim(owner, 600)
        queue.close()
        results.put((owner, lease and lease["job"]))
    except Exception as error:
        results.put((owner, repr(error)))


class WorkQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "state" / "queue.sqlite3"
        self.queue = WorkQueue(self.db)
        self.addCleanup(self.queue.close)

    def test_enqueue_pins_one_commit_per_open_case(self):
        job = self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        self.assertTrue(job["created"])
        self.assertEqual((job["state"], job["sha"]), ("queued", SHA_A))
        again = self.queue.enqueue("owner/repo#1", SHA_A, now=T0 + 1)
        self.assertEqual((again["job"], again["created"]), (job["job"], False))
        with self.assertRaisesRegex(QueueError, "already queued"):
            self.queue.enqueue("owner/repo#1", SHA_B, now=T0)
        self.assertEqual(len(self.queue.jobs()), 1)

    def test_enqueue_rejects_bad_case_or_sha(self):
        for case, sha in [
            ("overhead", SHA_A), ("owner/repo", SHA_A), ("owner/repo#0", SHA_A), ("../x#1", SHA_A),
            ("owner/repo#1", "main"), ("owner/repo#1", "A" * 40), ("owner/repo#1", "a" * 39),
            ("owner/repo#1\n", SHA_A),
        ]:
            with self.subTest(case=case, sha=sha), self.assertRaises(QueueError):
                self.queue.enqueue(case, sha)
        self.queue.enqueue("owner/repo#2", "c" * 64)

    def test_new_commit_after_finish_is_a_new_job(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        lease = self.queue.claim("r1", 60, now=T0)
        self.queue.finish(lease["lease"], lease["token"], "failed", "flaky", now=T0 + 1)
        job = self.queue.enqueue("owner/repo#1", SHA_B, now=T0 + 2)
        self.assertTrue(job["created"])
        self.assertEqual(self.queue.claim("r1", 60, now=T0 + 3)["sha"], SHA_B)

    def test_claim_takes_oldest_and_returns_none_when_empty(self):
        self.assertIsNone(self.queue.claim("r1", 60, now=T0))
        first = self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        self.queue.enqueue("owner/repo#2", SHA_A, now=T0)
        lease = self.queue.claim("r1", 60, now=T0)
        self.assertEqual((lease["job"], lease["case"], lease["sha"]), (first["job"], "owner/repo#1", SHA_A))
        self.assertEqual(len(lease["token"]), 32)
        self.assertEqual(lease["expires_at"], "2027-01-15T08:01:00.000Z")
        self.assertEqual(self.queue.claim("r2", 60, now=T0)["case"], "owner/repo#2")
        self.assertIsNone(self.queue.claim("r3", 60, now=T0))

    def test_claim_validates_owner_and_duration(self):
        self.queue.enqueue("owner/repo#1", SHA_A)
        for owner, seconds in [("", 60), ("bad owner", 60), ("r1", 0), ("r1", 8 * 24 * 3600), ("r1", 1.5)]:
            with self.subTest(owner=owner, seconds=seconds), self.assertRaises(QueueError):
                self.queue.claim(owner, seconds)

    def test_finish_only_from_current_lease(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        lease = self.queue.claim("r1", 60, now=T0)
        with self.assertRaises(LeaseLost):
            self.queue.finish(lease["lease"], "0" * 32, "succeeded", now=T0 + 1)
        with self.assertRaises(LeaseLost):
            self.queue.finish(lease["lease"] + 1, lease["token"], "succeeded", now=T0 + 1)
        with self.assertRaises(QueueError):
            self.queue.finish(lease["lease"], lease["token"], "merged", now=T0 + 1)
        done = self.queue.finish(lease["lease"], lease["token"], "succeeded", "receipt-1", now=T0 + 1)
        self.assertEqual((done["state"], done["outcome"], done["result"]), ("done", "succeeded", "receipt-1"))
        with self.assertRaisesRegex(LeaseLost, "already ended"):
            self.queue.finish(lease["lease"], lease["token"], "failed", now=T0 + 2)
        self.assertIsNone(self.queue.claim("r2", 60, now=T0 + 2))

    def test_expired_owner_cannot_finish_after_reclaim(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        old = self.queue.claim("runner-a", 60, now=T0)
        self.assertIsNone(self.queue.claim("runner-b", 60, now=T0 + 59), "lease is still live")
        new = self.queue.claim("runner-b", 60, now=T0 + 61)
        self.assertEqual(new["job"], old["job"])
        self.assertGreater(new["lease"], old["lease"])

        for at in (T0 + 62, T0 + 30):  # even with a clock that claims the old lease is unexpired
            with self.subTest(at=at), self.assertRaisesRegex(LeaseLost, "already ended \\(expired\\)"):
                self.queue.finish(old["lease"], old["token"], "succeeded", "stale", now=at)
            with self.assertRaises(LeaseLost):
                self.queue.renew(old["lease"], old["token"], 60, now=at)
        [job] = self.queue.jobs()
        self.assertEqual((job["state"], job["lease"]["owner"], job["outcome"]), ("leased", "runner-b", None))

        done = self.queue.finish(new["lease"], new["token"], "failed", "fresh", now=T0 + 63)
        self.assertEqual((done["owner"], done["result"]), ("runner-b", "fresh"))
        rows = self.queue.conn.execute("SELECT owner, end_reason FROM leases ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("runner-a", "expired"), ("runner-b", "finished")])

    def test_expired_lease_cannot_finish_before_reclaim(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        lease = self.queue.claim("runner-a", 60, now=T0)
        with self.assertRaisesRegex(LeaseLost, "expired at"):
            self.queue.finish(lease["lease"], lease["token"], "succeeded", now=T0 + 60)
        self.assertEqual(self.queue.claim("runner-b", 60, now=T0 + 61)["job"], lease["job"])

    def test_renew_extends_live_lease(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        lease = self.queue.claim("r1", 60, now=T0)
        renewed = self.queue.renew(lease["lease"], lease["token"], 120, now=T0 + 50)
        self.assertEqual(renewed["expires_at"], "2027-01-15T08:02:50.000Z")
        self.assertIsNone(self.queue.claim("r2", 60, now=T0 + 100))
        self.queue.finish(lease["lease"], lease["token"], "succeeded", now=T0 + 160)

    def test_result_is_bounded_text(self):
        self.queue.enqueue("owner/repo#1", SHA_A, now=T0)
        lease = self.queue.claim("r1", 60, now=T0)
        with self.assertRaises(QueueError):
            self.queue.finish(lease["lease"], lease["token"], "succeeded", "x" * 5000, now=T0 + 1)
        with self.assertRaises(QueueError):
            self.queue.finish(lease["lease"], lease["token"], "succeeded", {"a": 1}, now=T0 + 1)

    def test_database_stays_outside_checkout(self):
        for path in (workqueue.ROOT / "queue.sqlite3", workqueue.ROOT / "state" / "q.db", workqueue.ROOT):
            with self.subTest(path=path), self.assertRaisesRegex(QueueError, "outside"):
                WorkQueue(path)
        self.assertFalse((workqueue.ROOT / "queue.sqlite3").exists())
        with tempfile.TemporaryDirectory() as home:
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": home}):
                expected = Path(home) / "software-factory-harness" / "queue.sqlite3"
                self.assertEqual(workqueue.default_db(), expected)
                WorkQueue().close()
                self.assertTrue(expected.exists())
                self.assertEqual(expected.stat().st_mode & 0o777, 0o600)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "", "HOME": home}):
                self.assertEqual(workqueue.default_db(),
                                 Path(home) / ".local" / "state" / "software-factory-harness" / "queue.sqlite3")

    def test_symlink_into_checkout_is_refused(self):
        link = self.db.parent / "link"
        link.symlink_to(workqueue.ROOT, target_is_directory=True)
        with self.assertRaisesRegex(QueueError, "outside"):
            WorkQueue(link / "queue.sqlite3")


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "queue.sqlite3"
        self.ctx = multiprocessing.get_context("spawn")

    def run_processes(self, target, owners):
        barrier = self.ctx.Barrier(len(owners))
        results = self.ctx.Queue()
        procs = [self.ctx.Process(target=target, args=(str(self.db), owner, barrier, results)) for owner in owners]
        for p in procs:
            p.start()
        out = dict(results.get(timeout=60) for _ in procs)
        errors = {owner: got for owner, got in out.items() if isinstance(got, str)}
        self.assertEqual(errors, {}, "a runner raised")
        for p in procs:
            p.join(timeout=60)
            self.assertEqual(p.exitcode, 0)
        return out

    def test_processes_racing_for_one_job_get_one_lease(self):
        with WorkQueue(self.db) as queue:
            job = queue.enqueue("owner/repo#1", SHA_A)
        out = self.run_processes(claim_once, [f"runner-{i}" for i in range(8)])
        winners = [owner for owner, got in out.items() if got is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(out[winners[0]], job["job"])
        with WorkQueue(self.db) as queue:
            live = queue.conn.execute("SELECT owner FROM leases WHERE ended_at IS NULL").fetchall()
        self.assertEqual([r["owner"] for r in live], winners)

    def test_processes_draining_queue_claim_each_job_once(self):
        with WorkQueue(self.db) as queue:
            jobs = {queue.enqueue(f"owner/repo#{n}", SHA_A)["job"] for n in range(1, 61)}
        out = self.run_processes(claim_loop, [f"runner-{i}" for i in range(6)])
        claimed = [job for got in out.values() for job in got]
        self.assertEqual(len(claimed), len(set(claimed)), "a job was claimed twice")
        self.assertEqual(set(claimed), jobs)
        with WorkQueue(self.db) as queue:
            counts = queue.conn.execute("SELECT state, count(*) FROM jobs GROUP BY state").fetchall()
            leases = queue.conn.execute("SELECT count(*) FROM leases").fetchone()[0]
        self.assertEqual([tuple(r) for r in counts], [("leased", 60)])
        self.assertEqual(leases, 60)

    def test_threads_finishing_one_lease_record_one_result(self):
        with WorkQueue(self.db) as queue:
            queue.enqueue("owner/repo#1", SHA_A)
            lease = queue.claim("r1", 600)
        barrier = threading.Barrier(8)
        outcomes = []

        def finish(i):
            with WorkQueue(self.db) as q:
                barrier.wait()
                try:
                    q.finish(lease["lease"], lease["token"], "succeeded", f"attempt-{i}")
                    outcomes.append("ok")
                except LeaseLost:
                    outcomes.append("lost")

        threads = [threading.Thread(target=finish, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(outcomes), ["lost"] * 7 + ["ok"])


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / "queue.sqlite3")

    def cli(self, *args, token=None):
        env = {k: v for k, v in os.environ.items() if k != "WORKQUEUE_LEASE_TOKEN"}
        if token is not None:
            env["WORKQUEUE_LEASE_TOKEN"] = token
        return subprocess.run([sys.executable, str(workqueue.ROOT / "workqueue.py"), "--db", self.db, *args],
                              capture_output=True, text=True, env=env, timeout=60)

    def test_enqueue_claim_finish_round_trip(self):
        out = self.cli("enqueue", "owner/repo#7", SHA_A)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["created"])
        lease = json.loads(self.cli("claim", "--owner", "runner-a", "--seconds", "60").stdout)
        self.assertEqual((lease["case"], lease["sha"]), ("owner/repo#7", SHA_A))
        self.assertEqual(json.loads(self.cli("claim", "--owner", "runner-b").stdout), None)

        missing = self.cli("finish", str(lease["lease"]), "succeeded")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("WORKQUEUE_LEASE_TOKEN", missing.stderr)
        wrong = self.cli("finish", str(lease["lease"]), "succeeded", token="0" * 32)
        self.assertEqual(wrong.returncode, 3)

        done = self.cli("finish", str(lease["lease"]), "succeeded", "--result", "ok", token=lease["token"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["state"], "done")
        listed = json.loads(self.cli("list").stdout)
        self.assertEqual([(j["case"], j["outcome"]) for j in listed], [("owner/repo#7", "succeeded")])
        self.assertNotIn(lease["token"], self.cli("list").stdout)

    def test_bad_input_exits_nonzero(self):
        out = self.cli("enqueue", "owner/repo#7", "HEAD")
        self.assertEqual(out.returncode, 2)
        self.assertIn("SHA", out.stderr)
        inside = subprocess.run([sys.executable, str(workqueue.ROOT / "workqueue.py"),
                                 "--db", str(workqueue.ROOT / "q.sqlite3"), "list"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(inside.returncode, 2)
        self.assertFalse((workqueue.ROOT / "q.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
