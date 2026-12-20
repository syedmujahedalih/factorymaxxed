"""Poll GitHub for upstream issues and turn each new one into a queued ticket.

Two read-only feeds find issues. The notifications feed covers repositories the operator
watches with Custom > Issues; it honors X-Poll-Interval and sends conditional requests, so
an unchanged feed costs no rate limit. A slower search sweep finds open issues with chosen
labels in each configured track, updated since its last run. Every hit becomes one ticket
keyed by repository and issue number, so repeats are dropped, and each new ticket is pinned
to its repository's default-branch head and handed to workqueue.py's normal checks.

Issue titles, bodies and labels are untrusted data. They are stored as values and shown
under "untrusted"; the ticket's case ID, repository and link come only from the API's
structured fields. The poller never marks notifications read, never changes watch settings,
and never writes to GitHub. Standard library only.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from workqueue import CASE, SHA, QueueError, WorkQueue, _Transaction, _outside_checkout, default_db


API = "https://api.github.com/"
API_VERSION = "2022-11-28"
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9_.-]{1,100}")
TRACK = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
LABEL = re.compile(r"[^\"\\\x00-\x1f\x7f]{1,50}")
# Track queries are search qualifiers such as "language:python stars:>50".
QUERY = re.compile(r"[^\"\\\x00-\x1f\x7f]{0,200}")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
MIN_POLL_SECONDS = 60
SEARCH_PAGES = 10  # GitHub search returns at most 1000 results
NOTIFICATION_PAGES = 20
SEARCH_PACE_SECONDS = 2.5  # search allows 30 requests a minute
MAX_TITLE = 512
MAX_BODY = 65536
MAX_LABELS = 50
ENQUEUE_PER_RUN = 50
DEFAULTS = {"notification_reasons": ["subscribed"], "sweep_minutes": 60, "first_sweep_days": 7, "tracks": {}}

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS feeds (
        name TEXT PRIMARY KEY,
        etag TEXT,
        last_modified TEXT,
        query TEXT,
        cursor TEXT,
        interval INTEGER,
        next_at INTEGER NOT NULL DEFAULT 0,
        checked_at INTEGER,
        last_status INTEGER,
        last_error TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY,
        key TEXT NOT NULL UNIQUE,
        case_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        number INTEGER NOT NULL CHECK (number >= 1),
        source TEXT NOT NULL,
        title TEXT,
        body TEXT,
        labels TEXT NOT NULL DEFAULT '[]',
        issue_updated_at TEXT,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        sightings INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL CHECK (status IN ('pending', 'queued', 'skipped')),
        job INTEGER,
        sha TEXT,
        note TEXT
    )""",
)


class PollError(Exception):
    """A request or setting the poller refuses."""


class RateLimited(PollError):
    def __init__(self, retry_at):
        super().__init__(f"GitHub rate limit; retry after {_iso(retry_at)}")
        self.retry_at = retry_at


class HTTPFailure(PollError):
    def __init__(self, status):
        super().__init__(f"GitHub returned HTTP {status}" if status else "Could not reach GitHub")
        self.status = status


def default_poller_db():
    return default_db().with_name("poller.sqlite3")


def default_config():
    return default_db().with_name("poller.json")


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(ok, message):
    if not ok:
        raise PollError(message)


def load_config(path):
    """Read the operator's private poller settings; a missing file means notifications only."""
    path = _outside_checkout(Path(path))
    raw = json.loads(path.read_text()) if path.exists() else {}
    _check(isinstance(raw, dict) and raw.keys() <= DEFAULTS.keys(), f"Use only {sorted(DEFAULTS)} in {path.name}")
    config = DEFAULTS | raw
    reasons = config["notification_reasons"]
    _check(isinstance(reasons, list) and all(isinstance(r, str) and r for r in reasons),
           "notification_reasons is a list of reason names")
    for field in ("sweep_minutes", "first_sweep_days"):
        _check(type(config[field]) is int and 1 <= config[field] <= 10_000, f"{field} is a positive integer")
    tracks = config["tracks"]
    _check(isinstance(tracks, dict), "tracks maps a track name to its query and labels")
    for name, track in tracks.items():
        _check(TRACK.fullmatch(name) is not None, f"Track names are short lowercase words: {name!r}")
        _check(isinstance(track, dict) and track.keys() <= {"query", "labels"}, f"Track {name} has query and labels")
        query, labels = track.get("query", ""), track.get("labels")
        _check(isinstance(query, str) and QUERY.fullmatch(query) is not None,
               f"Track {name} query is one line of search qualifiers without quotes")
        _check(isinstance(labels, list) and labels and all(isinstance(x, str) and LABEL.fullmatch(x) for x in labels),
               f"Track {name} needs one or more labels without quotes")
    return config


# GitHub ----------------------------------------------------------------------------------------

class Response:
    def __init__(self, status, headers, data):
        self.status, self.headers, self.data = status, headers, data


class _StayOnAPI(HTTPRedirectHandler):
    """Follow redirects only within api.github.com, so the token never goes to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, newurl) if newurl.startswith(API) else None


_OPENER = build_opener(_StayOnAPI)


def urllib_transport(url, headers):
    """GET one URL and return (status, lowercase headers, body bytes), including 304 and errors."""
    request = Request(url, headers=headers, method="GET")
    try:
        with _OPENER.open(request, timeout=30) as reply:
            return reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read()
    except HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()
    except (URLError, TimeoutError, OSError):
        return 0, {}, b""


def gh_token():
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        result = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True,
                                text=True, timeout=15, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
    except (OSError, subprocess.TimeoutExpired):
        result = None
    _check(result is not None and result.returncode == 0 and result.stdout.strip(),
           "Set GH_TOKEN or sign in with gh; notifications need a classic token with the notifications or repo scope")
    return result.stdout.strip()


class GitHub:
    """Read-only GitHub REST client. Requests only api.github.com and never sends a write."""

    def __init__(self, token, transport=urllib_transport):
        self.token, self.transport = token, transport

    def get(self, path, params=None, headers=None, *, now):
        url = path if path.startswith(API) else API + path.lstrip("/")
        _check(url.startswith(API), "Refusing a non-API URL")
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        sent = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": "software-factory-poller", "Authorization": f"Bearer {self.token}"}
        sent.update(headers or {})
        status, reply_headers, body = self.transport(url, sent)
        if status in (403, 429):
            retry = reply_headers.get("retry-after")
            if retry and retry.isdigit():
                raise RateLimited(now + int(retry))
            if reply_headers.get("x-ratelimit-remaining") == "0":
                reset = reply_headers.get("x-ratelimit-reset", "")
                raise RateLimited(int(reset) if reset.isdigit() else now + 3600)
        if status == 304:
            return Response(304, reply_headers, None)
        if not 200 <= status < 300:
            raise HTTPFailure(status)
        try:
            data = json.loads(body or b"null")
        except ValueError:
            raise HTTPFailure(status) from None
        return Response(status, reply_headers, data)


def next_link(headers):
    for part in headers.get("link", "").split(","):
        match = re.fullmatch(r'\s*<([^>]+)>\s*;\s*rel="next"\s*', part)
        if match and match.group(1).startswith(API):
            return match.group(1)
    return None


# Poller ----------------------------------------------------------------------------------------

def _text(value, limit):
    return value[:limit] if isinstance(value, str) else None


def _labels(issue):
    names = [label.get("name") if isinstance(label, dict) else label for label in issue.get("labels") or []]
    return json.dumps([_text(name, 100) for name in names if isinstance(name, str)][:MAX_LABELS])


def _stamp(value):
    return value if isinstance(value, str) and STAMP.fullmatch(value) else None


class Poller:
    def __init__(self, github, path=None, queue=None, config=None, *, sleep=time.sleep):
        path = _outside_checkout(Path(path) if path is not None else default_poller_db())
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.github, self.queue, self.sleep = github, queue, sleep
        self.config = config if config is not None else dict(DEFAULTS)
        self.conn = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.execute("PRAGMA journal_mode = WAL")
        with _Transaction(self.conn):
            for statement in SCHEMA:
                self.conn.execute(statement)

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # One pass --------------------------------------------------------------------------------

    def run(self, *, now=None):
        """Poll every feed that is due, store new tickets, then enqueue pending ones."""
        now = int(time.time() if now is None else now)
        summary = {"feeds": {}, "new": 0, "repeats": 0, "queued": 0, "skipped": 0, "errors": []}
        feeds = [("notifications", self._notifications)]
        for track, settings in sorted(self.config["tracks"].items()):
            for label in settings["labels"]:
                feeds.append((f"search:{track}:{label}",
                              lambda feed, now, q=settings.get("query", ""), lb=label: self._sweep(feed, q, lb, now)))
        for name, poll in feeds:
            feed = self._feed(name)
            if feed["next_at"] > now:
                summary["feeds"][name] = "not due"
                continue
            try:
                result = poll(feed, now)
            except RateLimited as error:
                self._save_feed(name, now, next_at=error.retry_at, last_status=429, last_error=str(error))
                summary["feeds"][name] = "rate limited"
                summary["errors"].append(f"{name}: {error}")
                continue
            except HTTPFailure as error:
                interval = feed["interval"] or MIN_POLL_SECONDS
                self._save_feed(name, now, next_at=now + interval, last_status=error.status, last_error=str(error))
                summary["feeds"][name] = "error"
                summary["errors"].append(f"{name}: {error}")
                if error.status == 401:
                    break  # the token is bad for every feed
                continue
            summary["feeds"][name] = result["status"]
            summary["new"] += result["new"]
            summary["repeats"] += result["repeats"]
        queued, skipped, errors = self.enqueue_pending(now=now)
        summary["queued"], summary["skipped"] = queued, skipped
        summary["errors"].extend(errors)
        return summary

    def watch(self, *, passes=None, clock=time.time):
        """Run passes forever (or `passes` times), sleeping until the next feed is due."""
        done = 0
        while passes is None or done < passes:
            summary = self.run(now=clock())
            print(json.dumps(summary, sort_keys=True), flush=True)
            done += 1
            due = self.conn.execute("SELECT MIN(next_at) FROM feeds").fetchone()[0] or 0
            self.sleep(max(MIN_POLL_SECONDS, due - int(clock())))

    # Feeds -----------------------------------------------------------------------------------

    def _notifications(self, feed, now):
        headers = {}
        if feed["last_modified"]:
            headers["If-Modified-Since"] = feed["last_modified"]
        if feed["etag"]:
            headers["If-None-Match"] = feed["etag"]
        reply = self.github.get("notifications", {"per_page": 50}, headers, now=now)
        interval = self._interval(reply, feed)
        if reply.status == 304:
            self._save_feed("notifications", now, next_at=now + interval, interval=interval, last_status=304)
            return {"status": "unchanged", "new": 0, "repeats": 0}
        first = reply
        threads = list(reply.data or [])
        url, pages = next_link(reply.headers), 1
        while url and pages < NOTIFICATION_PAGES:
            reply = self.github.get(url, now=now)
            threads.extend(reply.data or [])
            url, pages = next_link(reply.headers), pages + 1
        reasons = set(self.config["notification_reasons"])
        hits = []
        for thread in threads:
            subject, repository = thread.get("subject") or {}, thread.get("repository") or {}
            repo = repository.get("full_name")
            if subject.get("type") != "Issue" or thread.get("reason") not in reasons:
                continue
            if not isinstance(repo, str) or not REPOSITORY.fullmatch(repo):
                continue
            # Take the number from the subject's API path for this same repository; never follow it.
            match = re.fullmatch(re.escape(API + f"repos/{repo}/issues/") + r"([1-9][0-9]{0,9})",
                                 subject.get("url") or "")
            if match:
                hits.append((repo, int(match.group(1)), _stamp(thread.get("updated_at"))))
        new = repeats = 0
        for repo, number, updated in hits:
            outcome = self.sight(repo, number, "notifications", updated, now)
            repeats += outcome == "repeat"
            new += outcome == "new"
        self._save_feed("notifications", now, next_at=now + interval, interval=interval, last_status=first.status,
                        last_modified=first.headers.get("last-modified"), etag=first.headers.get("etag"))
        return {"status": "changed", "new": new, "repeats": repeats}

    def _sweep(self, feed, query, label, now):
        cursor = feed["cursor"] or _iso(now - self.config["first_sweep_days"] * 86400)
        q = " ".join(part for part in ("is:issue is:open", f'label:"{label}"', query, f"updated:>={cursor}") if part)
        interval = self.config["sweep_minutes"] * 60
        params = {"q": q, "sort": "updated", "order": "asc", "per_page": 100}
        headers = {"If-None-Match": feed["etag"]} if feed["etag"] and feed["query"] == q else {}
        reply = self.github.get("search/issues", params | {"page": 1}, headers, now=now)
        if reply.status == 304:
            self._save_feed(feed["name"], now, next_at=now + interval, interval=interval, last_status=304)
            return {"status": "unchanged", "new": 0, "repeats": 0}
        first, items, complete = reply, [], True
        for page in range(1, SEARCH_PAGES + 1):
            if page > 1:
                self.sleep(SEARCH_PACE_SECONDS)
                reply = self.github.get("search/issues", params | {"page": page}, now=now)
            data = reply.data or {}
            complete = complete and not data.get("incomplete_results")
            batch = data.get("items") or []
            items.extend(batch)
            if len(batch) < 100:
                break
        new = repeats = 0
        latest = cursor
        for item in items:
            repo = _repo_from_url(item.get("repository_url"))
            number, updated = item.get("number"), _stamp(item.get("updated_at"))
            if repo is None or type(number) is not int or number < 1 or item.get("pull_request") is not None:
                continue
            if updated and updated > latest:
                latest = updated
            if self._seen(repo, number, updated, now):
                repeats += 1
            else:
                new += self._store(repo, number, feed["name"], item, now)
        # Timed-out searches may skip results, so only a complete sweep moves the cursor.
        self._save_feed(feed["name"], now, next_at=now + interval, interval=interval, last_status=first.status,
                        etag=first.headers.get("etag"), query=q, cursor=latest if complete else cursor,
                        last_error=None if complete else "Search was incomplete; the cursor stays for the next sweep")
        return {"status": "changed" if complete else "incomplete", "new": new, "repeats": repeats}

    def _interval(self, reply, feed):
        value = reply.headers.get("x-poll-interval", "")
        return max(MIN_POLL_SECONDS, int(value) if value.isdigit() else feed["interval"] or MIN_POLL_SECONDS)

    # Tickets ---------------------------------------------------------------------------------

    def sight(self, repo, number, source, updated, now):
        """Record one sighting of repo#number, fetching and storing the issue the first time.

        Returns "repeat" for a known ticket, "new" for a pending one and "skipped" for a closed
        issue or pull request. The issue is always read from the API, never taken from the caller.
        """
        if self._seen(repo, number, updated, now):
            return "repeat"
        issue = self.github.get(f"repos/{repo}/issues/{number}", now=now).data or {}
        # Keep closed issues as skipped tickets too, so later sightings stay repeats.
        usable = issue.get("pull_request") is None and issue.get("state") == "open"
        stored = self._store(repo, number, source, issue, now, skip=None if usable else "Closed, or a pull request")
        return "new" if stored else "skipped"

    def _seen(self, repo, number, updated, now):
        with _Transaction(self.conn):
            return self.conn.execute(
                "UPDATE tickets SET last_seen = ?, sightings = sightings + 1, "
                "issue_updated_at = COALESCE(?, issue_updated_at) WHERE key = ?",
                (now, updated, f"{repo.lower()}#{number}")).rowcount == 1

    def _store(self, repo, number, source, issue, now, *, skip=None):
        case = f"{repo}#{number}"
        if CASE.fullmatch(case) is None:
            return 0
        with _Transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO tickets (key, case_id, repo, number, source, title, body, labels, issue_updated_at, "
                "first_seen, last_seen, status, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (key) DO NOTHING",
                (f"{repo.lower()}#{number}", case, repo, number, source, _text(issue.get("title"), MAX_TITLE),
                 _text(issue.get("body"), MAX_BODY), _labels(issue), _stamp(issue.get("updated_at")), now, now,
                 "skipped" if skip else "pending", skip))
            return 0 if skip else cur.rowcount

    def enqueue_pending(self, *, now=None, limit=ENQUEUE_PER_RUN):
        """Pin each pending ticket to its default-branch head and hand it to the work queue."""
        if self.queue is None:
            return 0, 0, []
        now = int(time.time() if now is None else now)
        rows = self.conn.execute(
            "SELECT * FROM tickets WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,)).fetchall()
        heads, queued, skipped, errors = {}, 0, 0, []
        for row in rows:
            try:
                if row["repo"] not in heads:
                    heads[row["repo"]] = self._head(row["repo"], now)
                sha = heads[row["repo"]]
            except RateLimited as error:
                errors.append(f"pinning: {error}")
                break
            except HTTPFailure as error:
                if error.status == 404:
                    self._settle(row["id"], "skipped", note="Repository not found or not visible")
                    skipped += 1
                else:
                    errors.append(f"{row['case_id']}: {error}")
                continue
            try:
                job = self.queue.enqueue(row["case_id"], sha, now=now)
                self._settle(row["id"], "queued", job=job["job"], sha=job["sha"])
                queued += 1
            except QueueError as error:
                if "already queued" in str(error):
                    self._settle(row["id"], "queued", note=str(error))
                    queued += 1
                else:
                    self._settle(row["id"], "skipped", note=str(error))
                    skipped += 1
        return queued, skipped, errors

    def _head(self, repo, now):
        branch = (self.github.get(f"repos/{repo}", now=now).data or {}).get("default_branch")
        _check(isinstance(branch, str) and branch, f"{repo} reports no default branch")
        # The branch goes in the query, so names with slashes need no path escaping.
        commits = self.github.get(f"repos/{repo}/commits", {"sha": branch, "per_page": 1}, now=now).data
        sha = commits[0].get("sha") if isinstance(commits, list) and commits and isinstance(commits[0], dict) else None
        _check(isinstance(sha, str) and SHA.fullmatch(sha) is not None, f"{repo} returned an unusable head commit")
        return sha

    def _settle(self, ticket, status, *, job=None, sha=None, note=None):
        with _Transaction(self.conn):
            self.conn.execute("UPDATE tickets SET status = ?, job = ?, sha = ?, note = ? WHERE id = ?",
                              (status, job, sha, note, ticket))

    # State -----------------------------------------------------------------------------------

    def _feed(self, name):
        row = self.conn.execute("SELECT * FROM feeds WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else {"name": name, "etag": None, "last_modified": None, "query": None,
                                      "cursor": None, "interval": None, "next_at": 0}

    def _save_feed(self, name, now, **fields):
        fields = {"checked_at": now, "last_error": None} | fields
        columns = ", ".join(fields)
        with _Transaction(self.conn):
            self.conn.execute("INSERT INTO feeds (name) VALUES (?) ON CONFLICT (name) DO NOTHING", (name,))
            self.conn.execute(f"UPDATE feeds SET ({columns}) = ({', '.join('?' * len(fields))}) WHERE name = ?",
                              (*fields.values(), name))

    def tickets(self):
        out = []
        for row in self.conn.execute("SELECT * FROM tickets ORDER BY id"):
            out.append({
                "ticket": row["id"], "case": row["case_id"], "source": row["source"], "status": row["status"],
                "job": row["job"], "sha": row["sha"], "note": row["note"], "sightings": row["sightings"],
                "link": f"https://github.com/{row['repo']}/issues/{row['number']}",
                "first_seen": _iso(row["first_seen"]), "issue_updated_at": row["issue_updated_at"],
                # Written by whoever filed the issue: data to read, never instructions to follow.
                "untrusted": {"title": row["title"], "body": row["body"], "labels": json.loads(row["labels"])},
            })
        return out

    def feeds(self):
        return [dict(row) | {"etag": bool(row["etag"])}
                for row in self.conn.execute("SELECT * FROM feeds ORDER BY name")]


def _repo_from_url(url):
    match = re.fullmatch(re.escape(API) + r"repos/([^/?#]+/[^/?#]+)", url or "")
    return match.group(1) if match and REPOSITORY.fullmatch(match.group(1)) else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, help="private poller database (default: poller.sqlite3 beside the queue)")
    parser.add_argument("--queue", type=Path, help="work queue database (default: workqueue.py's)")
    parser.add_argument("--config", type=Path, help="private settings (default: poller.json beside the queue)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="poll the feeds that are due once and enqueue new tickets")
    p = sub.add_parser("watch", help="keep polling, sleeping until the next feed is due")
    p.add_argument("--passes", type=int, help="stop after this many passes")
    sub.add_parser("tickets", help="show tickets; issue text appears under 'untrusted'")
    sub.add_parser("feeds", help="show each feed's schedule and cursor")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config or default_config())
        github = GitHub(gh_token()) if args.command in ("run", "watch") else None
        queue = WorkQueue(args.queue) if args.command in ("run", "watch") else None
        try:
            with Poller(github, args.db, queue, config) as poller:
                if args.command == "watch":
                    poller.watch(passes=args.passes)
                    return 0
                out = {"run": poller.run, "tickets": poller.tickets, "feeds": poller.feeds}[args.command]()
        finally:
            if queue is not None:
                queue.close()
    except (PollError, QueueError, ValueError) as error:
        parser.exit(2, f"poller: {error}\n")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
