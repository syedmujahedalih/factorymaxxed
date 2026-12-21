"""Collect GitHub webhook events from edge-relay and turn issue events into queued tickets.

The relay (harnessify/edge-relay) verifies each webhook's signature and holds a reduced event
until this client pulls it over an outbound HTTPS connection, so this machine never accepts
inbound connections. Each issue event is a hint that something happened at repo#number: the
issue itself is read again from GitHub's API and recorded through the poller's tickets, so
repeats from the relay, the notifications feed and the search sweep are all dropped by the same
repo#number key, and new tickets reach workqueue.py's normal checks.

Events carry no issue text by contract, and any extra field a relay sends is ignored. Issue
titles and bodies come only from the API and stay untrusted data. Events are acknowledged only
after they are handled, so a crash or a GitHub rate limit leaves them on the relay for the next
run. Standard library only.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from poller import (REPOSITORY, STAMP, GitHub, HTTPFailure, PollError, Poller, RateLimited, default_poller_db,
                    gh_token)
from workqueue import QueueError, WorkQueue, _outside_checkout, default_db


CONTRACT = 1
FEED = "relay"
SOURCE = "relay"
KEY_ENV = "EDGE_RELAY_KEY"
KEYCHAIN_SERVICE = "edge-relay"
EVENT = re.compile(r"[a-z_]{1,64}")
PULL_LIMIT = 100
MAX_ACK = 500
PAGES_PER_RUN = 20
SIGHTINGS_PER_RUN = 200  # bounds GitHub API calls if a relay ever sends a flood
MAX_REPLY_BYTES = 4 * 1024 * 1024
DEFAULTS = {"url": None, "repos": [], "poll_seconds": 60}


class RelayError(PollError):
    """A relay reply or setting the client refuses."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def default_config():
    return default_db().with_name("relay.json")


def _check(ok, message):
    if not ok:
        raise RelayError(message)


def load_config(path):
    """Read the operator's private relay settings from relay.json beside the queue."""
    path = _outside_checkout(Path(path))
    _check(path.exists(), f"Create {path} with the relay's url")
    raw = json.loads(path.read_text())
    _check(isinstance(raw, dict) and raw.keys() <= DEFAULTS.keys(), f"Use only {sorted(DEFAULTS)} in {path.name}")
    config = DEFAULTS | raw
    _check(isinstance(config["url"], str), "url is the relay's https address")
    parts = urlsplit(config["url"])
    _check(parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
           and not parts.query and not parts.fragment and parts.port in (None, 443),
           "url is an https address with no credentials, port, query or fragment")
    config["url"] = config["url"].rstrip("/")
    repos = config["repos"]
    _check(isinstance(repos, list) and all(isinstance(r, str) and REPOSITORY.fullmatch(r) for r in repos),
           "repos lists owner/name repositories to accept (empty accepts any)")
    seconds = config["poll_seconds"]
    _check(type(seconds) is int and 10 <= seconds <= 3600, "poll_seconds is 10 to 3600")
    return config


def relay_key(run=subprocess.run):
    """Read the client key from EDGE_RELAY_KEY, or from the macOS keychain item edge-relay."""
    key = os.environ.get(KEY_ENV)
    if not key:
        try:
            result = run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                         capture_output=True, text=True, timeout=15)
            key = result.stdout.strip() if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            key = None
    _check(bool(key), f"Set {KEY_ENV}, or add the key to the keychain: "
                      f"security add-generic-password -s {KEYCHAIN_SERVICE} -a \"$USER\" -w")
    _check(32 <= len(key) <= 256 and key.isprintable() and " " not in key, "The relay key looks malformed")
    return key


# Transport -------------------------------------------------------------------------------------

class _NoRedirects(HTTPRedirectHandler):
    """Never follow a redirect, so the key only ever goes to the configured host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirects)


def urllib_transport(method, url, headers, body):
    """Send one request; return (status, lowercase headers, body bytes). Status 0 means unreachable."""
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=30) as reply:
            return reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read(MAX_REPLY_BYTES + 1)
    except HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read(MAX_REPLY_BYTES + 1)
    except (URLError, TimeoutError, OSError):
        return 0, {}, b""


class Relay:
    """Pulls and acknowledges events. Only the configured https host ever sees the key."""

    def __init__(self, url, key, transport=urllib_transport):
        _check(url.startswith("https://"), "The relay url must be https")
        self.url, self.key, self.transport = url.rstrip("/"), key, transport

    def _call(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "User-Agent": "software-factory-relay-client"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, _, raw = self.transport(method, self.url + path, headers, data)
        if status == 401:
            raise RelayError("The relay refused the client key", status)
        _check(200 <= status < 300, f"The relay returned HTTP {status}" if status else "Could not reach the relay")
        _check(len(raw) <= MAX_REPLY_BYTES, "The relay's reply is too large")
        try:
            reply = json.loads(raw)
        except ValueError:
            raise RelayError("The relay's reply is not JSON") from None
        _check(isinstance(reply, dict) and reply.get("v") == CONTRACT and type(reply.get("v")) is int,
               f"The relay speaks a contract version other than {CONTRACT}")
        return reply

    def pull(self, limit=PULL_LIMIT):
        reply = self._call("GET", f"/v1/events?limit={int(limit)}")
        events = reply.get("events")
        _check(isinstance(events, list), "The relay's reply has no event list")
        return events, reply.get("more") is True

    def ack(self, seqs):
        acked = 0
        for start in range(0, len(seqs), MAX_ACK):
            reply = self._call("POST", "/v1/ack", {"v": CONTRACT, "seqs": seqs[start:start + MAX_ACK]})
            acked += reply.get("acked") if type(reply.get("acked")) is int else 0
        return acked


def seq_of(raw):
    seq = raw.get("seq") if isinstance(raw, dict) else None
    return seq if type(seq) is int and seq >= 1 else None


def parse_event(raw):
    """Keep only the contract fields this client uses, or None when the event is unusable."""
    if not isinstance(raw, dict) or seq_of(raw) is None or raw.get("v") != CONTRACT or type(raw.get("v")) is not int:
        return None
    event, repo, number = raw.get("event"), raw.get("repo"), raw.get("number")
    if not isinstance(event, str) or not EVENT.fullmatch(event):
        return None
    if not isinstance(repo, str) or not REPOSITORY.fullmatch(repo):
        return None
    if number is not None and (type(number) is not int or not 1 <= number < 10**10):
        return None
    if raw.get("kind") not in ("issue", "pull_request", None):
        return None
    updated = raw.get("updated_at")
    return {"seq": raw["seq"], "event": event, "repo": repo, "number": number, "kind": raw.get("kind"),
            "updated_at": updated if isinstance(updated, str) and STAMP.fullmatch(updated) else None}


# Intake ----------------------------------------------------------------------------------------

class Intake:
    """Drains the relay into the poller's tickets, then enqueues pending tickets."""

    def __init__(self, poller, relay, config, *, sleep=time.sleep):
        self.poller, self.relay, self.sleep = poller, relay, sleep
        self.config = config
        self.repos = {r.lower() for r in config.get("repos") or []}

    def run(self, *, now=None):
        now = int(time.time() if now is None else now)
        summary = {"events": 0, "new": 0, "repeats": 0, "skipped": 0, "ignored": 0, "acked": 0,
                   "left_on_relay": False, "queued": 0, "queue_skipped": 0, "errors": []}
        interval = self.config["poll_seconds"]
        next_at, status, error = now + interval, 200, None
        try:
            next_at, status, error = self._drain(summary, now, interval)
        except RelayError as failure:
            status, error = failure.status or 0, str(failure)
            summary["errors"].append(f"relay: {failure}")
        self.poller._save_feed(FEED, now, next_at=next_at, interval=interval, last_status=status, last_error=error)
        queued, skipped, errors = self.poller.enqueue_pending(now=now)
        summary["queued"], summary["queue_skipped"] = queued, skipped
        summary["errors"].extend(errors)
        return summary

    def _drain(self, summary, now, interval):
        sightings = 0
        for _ in range(PAGES_PER_RUN):
            events, more = self.relay.pull(PULL_LIMIT)
            done, stop = [], None
            for raw in events:
                seq = seq_of(raw)
                if seq is None:
                    continue  # nothing to acknowledge it by
                event = parse_event(raw)
                summary["events"] += 1
                if not self._wanted(event):
                    summary["ignored"] += 1
                    done.append(seq)
                    continue
                if sightings >= SIGHTINGS_PER_RUN:
                    stop = (now + interval, 200, "Sighting limit reached; the rest waits on the relay")
                    break
                sightings += 1
                try:
                    outcome = self.poller.sight(event["repo"], event["number"], SOURCE, event["updated_at"], now)
                except RateLimited as error:
                    stop = (error.retry_at, 429, str(error))
                    break
                except HTTPFailure as error:
                    if error.status != 404:
                        stop = (now + interval, error.status, str(error))
                        break
                    # Gone or not visible to this token: drop the hint without a ticket, so a later
                    # event can still create one once the issue is readable.
                    summary["errors"].append(f"{event['repo']}#{event['number']}: issue not found or not visible")
                    outcome = None
                summary[{"new": "new", "repeat": "repeats", "skipped": "skipped"}.get(outcome, "ignored")] += 1
                done.append(seq)
            if done:
                summary["acked"] += self.relay.ack(done)
            if stop is not None:
                summary["left_on_relay"] = True
                summary["errors"].append(f"github: {stop[2]}")
                return stop
            if not more:
                return now + interval, 200, None
        summary["left_on_relay"] = True
        return now, 200, "More events wait on the relay"

    def _wanted(self, event):
        return (event is not None and event["event"] == "issues" and event["kind"] == "issue"
                and event["number"] is not None and (not self.repos or event["repo"].lower() in self.repos))

    def watch(self, *, passes=None, clock=time.time):
        done = 0
        while passes is None or done < passes:
            summary = self.run(now=clock())
            print(json.dumps(summary, sort_keys=True), flush=True)
            done += 1
            feed = self.poller._feed(FEED)
            self.sleep(max(10, feed["next_at"] - int(clock())))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, help="private poller database (default: poller.sqlite3 beside the queue)")
    parser.add_argument("--queue", type=Path, help="work queue database (default: workqueue.py's)")
    parser.add_argument("--config", type=Path, help="private settings (default: relay.json beside the queue)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="drain the relay once, record tickets and enqueue new ones")
    p = sub.add_parser("watch", help="keep draining every poll_seconds")
    p.add_argument("--passes", type=int, help="stop after this many passes")
    sub.add_parser("status", help="show the relay feed's last check and error")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            with Poller(None, args.db or default_poller_db()) as poller:
                print(json.dumps([f for f in poller.feeds() if f["name"] == FEED], indent=2))
            return 0
        config = load_config(args.config or default_config())
        relay = Relay(config["url"], relay_key())
        github = GitHub(gh_token())
        with WorkQueue(args.queue) as queue, Poller(github, args.db, queue) as poller:
            intake = Intake(poller, relay, config)
            if args.command == "watch":
                intake.watch(passes=args.passes)
                return 0
            print(json.dumps(intake.run(), indent=2))
    except (PollError, QueueError, ValueError) as error:
        parser.exit(2, f"relay_client: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
