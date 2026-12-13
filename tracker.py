"""Private, offline accounting for the software factory."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "software-factory-harness"
STAGES = ("scout", "reproduce", "implement", "verify", "publish", "review", "experiment")
STATUSES = ("candidate", "local", "open", "merged", "closed_unmerged", "abandoned")
TOKEN_FIELDS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens", "total_tokens",
)
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
CASE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.#/-]{0,119}")
VARIANT = re.compile(r"[a-z][a-z0-9-]{0,31}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}")
PR = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/[1-9]\d*")


def json_lines(path, *, tail_may_be_partial=False):
    with path.open(encoding="utf-8") as stream:
        for index, line in enumerate(stream, 1):
            if tail_may_be_partial and not line.endswith("\n"):
                break
            try:
                yield json.loads(line)
            except ValueError:
                raise ValueError(f"Invalid JSON record {index} in {path.name}") from None


def session_path(thread, codex_home):
    if not UUID.fullmatch(thread):
        raise ValueError("Expected a Codex thread UUID")
    paths = [
        p for folder in ("sessions", "archived_sessions")
        for p in (codex_home / folder).rglob(f"rollout-*{thread}.jsonl")
    ]
    if len(paths) != 1:
        raise ValueError(f"Expected one trace for thread {thread}; found {len(paths)}")
    return paths[0]


def snapshot(raw):
    values = {k: raw.get(k, 0) for k in TOKEN_FIELDS}
    for k in ("input_tokens", "output_tokens", "total_tokens"):
        if k not in raw:
            raise ValueError(f"Missing {k}")
    if any(type(v) is not int or v < 0 for v in values.values()):
        raise ValueError("Invalid token count")
    i, c, w, o, r, total = values.values()
    if c + w > i or r > o or i + o != total:
        raise ValueError("Inconsistent token count")
    return values


def read_turns(path):
    """Emit usage metadata only. Use cumulative deltas and skip repeated snapshots."""
    turns = {}
    current = None
    previous = dict.fromkeys(TOKEN_FIELDS, 0)
    model = None
    for entry in json_lines(path, tail_may_be_partial=True):
        p = entry.get("payload", {})
        kind = p.get("type")
        if entry.get("type") == "turn_context":
            if current is not None and p.get("turn_id") == current["turn_id"]:
                model = p.get("model")
            continue
        if entry.get("type") != "event_msg":
            continue
        if kind == "task_started":
            turn_id = p["turn_id"]
            current = {
                "turn_id": turn_id, "started": entry["timestamp"], "ended": None,
                "wall_seconds": None, "status": "in_progress", "requests": [],
                "usage_gaps": 0,
            }
            turns[turn_id] = current
            model = None
        elif kind in {"task_complete", "turn_aborted"}:
            if current is not None and p.get("turn_id") == current["turn_id"]:
                current["ended"] = entry["timestamp"]
                current["status"] = "complete" if kind == "task_complete" else "aborted"
                ms = p.get("duration_ms")
                current["wall_seconds"] = ms / 1000 if type(ms) in (int, float) and ms >= 0 else None
                current = None
        elif kind == "token_count" and p.get("info"):
            info = p["info"]
            total = snapshot(info["total_token_usage"])
            if total == previous:
                continue
            delta = {k: total[k] - previous[k] for k in TOKEN_FIELDS}
            previous = total
            if current is None:
                continue
            # A reset or skipped snapshot cannot be billed as a single API request.
            if delta != snapshot(info.get("last_token_usage") or total):
                current["usage_gaps"] += 1
                if any(v < 0 for v in delta.values()):
                    continue
                current["requests"].append((None, snapshot(delta)))
            else:
                current["requests"].append((model, snapshot(delta)))
    return turns


def estimate(model, usage, rate_card):
    rate = rate_card["models"].get(model)
    if rate is None:
        return None
    long = usage["input_tokens"] > rate["long_context_threshold"]
    prices = list(map(Decimal, rate["long"] if long else rate["short"]))
    i, c, w, o = (usage[k] for k in TOKEN_FIELDS[:4])
    return sum(price * count for price, count in zip(prices, (i - c - w, c, w, o))) / 1_000_000


def external_requests(path):
    requests = []
    for record in json_lines(path):
        if set(record) != {"model", "usage"} or not MODEL.fullmatch(record["model"]):
            raise ValueError("Expected a model ID and normalized usage for each request")
        if set(record["usage"]) - set(TOKEN_FIELDS):
            raise ValueError("Usage files can contain only token counters")
        requests.append([record["model"], snapshot(record["usage"])])
    if not requests:
        raise ValueError("No measured requests to import")
    return requests


def append_event(ledger, event):
    ledger.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(ledger, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps({**event, "recorded_at": datetime.now(timezone.utc).isoformat()}) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def read_ledger(ledger):
    labels, cases = {}, {}
    if not ledger.exists():
        return labels, cases
    with ledger.open(encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for line in stream:
            event = json.loads(line)
            if event["kind"] == "mark":
                labels[event["thread"], event["turn"]] = event
            elif event["kind"] == "usage":
                labels["external", event["adapter"], event["run"]] = event
            else:
                prior = cases.setdefault(event["case"], {})
                prior.update({k: v for k, v in event.items() if v is not None and k != "kind"})
                prior.setdefault("first_recorded_at", event["recorded_at"])
                if event["status"] == "open":
                    prior.setdefault("first_open_observed_at", event["recorded_at"])
                if event["status"] in {"merged", "closed_unmerged"}:
                    prior.setdefault("first_terminal_pr_state_observed_at", event["recorded_at"])
    return labels, cases


def aggregate(rows):
    tokens = Counter(dict.fromkeys(TOKEN_FIELDS, 0))
    missing, unpriced, amount = 0, 0, Decimal(0)
    stages = Counter()
    wall_seconds = 0
    for row in rows:
        stages[row["stage"]] += row["usage"].get("total_tokens", 0)
        if row["measurement"] != "complete":
            missing += 1
        tokens.update(row["usage"])
        amount += Decimal(row["priced_usage_usd"])
        unpriced += row["unpriced_tokens"]
        wall_seconds += row["wall_seconds"] or 0
    priced_complete = bool(rows) and not missing and not unpriced
    return {
        "turns": len(rows), "incomplete_turns": missing, "tokens": dict(tokens),
        "total_tokens_by_stage": dict(stages), "recorded_wall_seconds": round(wall_seconds, 3),
        "unpriced_tokens": unpriced, "priced_usage_usd": f"{amount:.8f}",
        "api_equivalent_usd": f"{amount:.8f}" if priced_complete else None,
    }


def report(ledger, codex_home, rate_card):
    labels, cases = read_ledger(ledger)
    sessions, groups, variants, rows = {}, defaultdict(list), defaultdict(list), []
    adapters = defaultdict(list)
    incomplete_sources = set()
    for key, label in labels.items():
        if label["kind"] == "usage":
            adapter = label["adapter"]
            entry = {"requests": label["requests"], "started": None, "ended": None,
                     "wall_seconds": None, "status": "complete", "usage_gaps": label["partial"]}
        else:
            adapter = "codex"
            thread, turn = key
            if thread not in sessions:
                try:
                    sessions[thread] = read_turns(session_path(thread, codex_home))
                except (OSError, ValueError, KeyError):
                    sessions[thread] = {}
                    incomplete_sources.add(thread)
            entry = sessions[thread].get(turn)
        tokens = Counter()
        amount, unpriced = Decimal(0), 0
        models = set()
        if entry is not None:
            for model, usage in entry["requests"]:
                tokens.update(usage)
                models.add(model or "unknown")
                price = estimate(model, usage, rate_card)
                if price is None:
                    unpriced += usage["total_tokens"]
                else:
                    amount += price
        if entry is None or not entry["requests"]:
            measurement = "missing"
        elif entry["status"] == "in_progress" or entry["usage_gaps"]:
            measurement = "partial"
        else:
            measurement = "complete"
        row = {
            "case": label["case"], "stage": label["stage"], "measurement": measurement,
            "variant": label.get("variant"), "adapter": adapter,
            "started": entry["started"] if entry else None, "ended": entry["ended"] if entry else None,
            "turn_status": entry["status"] if entry else None,
            "wall_seconds": entry["wall_seconds"] if entry else None,
            "usage": dict(tokens), "models": sorted(models), "unpriced_tokens": unpriced,
            "priced_usage_usd": f"{amount:.8f}",
        }
        rows.append(row)
        groups[label["case"]].append(row)
        variants[row["variant"] or "unlabeled"].append(row)
        adapters[adapter].append(row)
    results = {key: {**cases.get(key, {}), **aggregate(groups[key])} for key in sorted(cases.keys() | groups.keys())}
    for result in results.values():
        result.pop("case", None)
    published = {r["pr"] for r in cases.values() if r.get("pr") and r.get("status") in {"open", "merged", "closed_unmerged"}}
    merged = {r["pr"] for r in cases.values() if r.get("pr") and r.get("status") == "merged"}
    direct_costs = [Decimal(r["actual_usd"]) for r in cases.values() if "actual_usd" in r]
    overall = aggregate(rows)
    all_recorded_priced = overall["api_equivalent_usd"]
    return {
        "rate_card": rate_card["id"], "ledger_coverage": "labeled Codex turns and imported request usage",
        "cost_basis": "Standard API model-token estimate; actual Codex charges are separate",
        "scope": overall, "shared_overhead": aggregate(groups["overhead"]),
        "published_prs": len(published), "merged_prs": len(merged),
        "closed_prs": sum(r.get("status") == "closed_unmerged" for r in cases.values()),
        "cases_with_verified_direct_charge": len(direct_costs),
        "verified_direct_usd_subtotal": str(sum(direct_costs)) if direct_costs else None,
        "api_equivalent_usd_per_merge_with_overhead": (
            f"{Decimal(all_recorded_priced) / len(merged):.6f}" if merged and all_recorded_priced is not None else None
        ),
        "unavailable_or_invalid_traces": len(incomplete_sources),
        "cases": results, "variants": {key: aggregate(group) for key, group in sorted(variants.items())},
        "adapters": {key: aggregate(group) for key, group in sorted(adapters.items())},
        "turns": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, default=STATE_DIR / "events.jsonl")
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))
    commands = parser.add_subparsers(dest="command", required=True)
    mark = commands.add_parser("mark", help="Label the ongoing turn, or one explicit historical turn")
    mark.add_argument("case")
    mark.add_argument("stage", choices=STAGES)
    mark.add_argument("--thread", default=os.environ.get("CODEX_THREAD_ID"))
    mark.add_argument("--turn")
    mark.add_argument("--variant", help="Experiment variant, for example baseline or graphify")
    imported = commands.add_parser("import-usage", help="Import measured per-request counters from another agent")
    imported.add_argument("case")
    imported.add_argument("stage", choices=STAGES)
    imported.add_argument("requests", type=Path)
    imported.add_argument("--adapter", required=True)
    imported.add_argument("--run", required=True, help="Stable UUID for this run; re-imports replace it")
    imported.add_argument("--variant")
    imported.add_argument("--partial", action="store_true", help="Some request records are missing")
    outcome = commands.add_parser("outcome", help="Record an observed case or PR outcome")
    outcome.add_argument("case")
    outcome.add_argument("status", choices=STATUSES)
    outcome.add_argument("--pr")
    outcome.add_argument("--ci", choices=("pending", "passing", "failing", "unavailable"))
    outcome.add_argument("--human-minutes", type=float, help="Cumulative measured human effort for this case")
    outcome.add_argument("--review-rounds", type=int, help="Cumulative count of substantive review rounds")
    outcome.add_argument("--actual-usd", type=str, help="Verified cumulative direct charge, when attributable")
    commands.add_parser("report", help="Read current token usage and PR outcomes as JSON")
    args = parser.parse_args()
    try:
        if args.command == "report":
            rates = json.loads((ROOT / "rates.json").read_text())
            print(json.dumps(report(args.ledger, args.codex_home, rates), indent=2, allow_nan=False))
            return
        if not CASE.fullmatch(args.case):
            raise ValueError("Use a case ID, e.g. owner/repo#123 or overhead")
        if args.command in {"mark", "import-usage"}:
            if args.variant is not None and (
                args.variant == "unlabeled" or not VARIANT.fullmatch(args.variant)
            ):
                raise ValueError("Use a lowercase variant name (letters, numbers, hyphens)")
        if args.command == "import-usage":
            if not VARIANT.fullmatch(args.adapter) or not UUID.fullmatch(args.run):
                raise ValueError("Provide a lowercase adapter name and a stable run UUID")
            append_event(args.ledger, {
                "kind": "usage", "adapter": args.adapter, "run": args.run, "case": args.case,
                "stage": args.stage, "variant": args.variant, "partial": args.partial,
                "requests": external_requests(args.requests),
            })
        elif args.command == "mark":
            if args.thread is None:
                raise ValueError("This host did not expose a thread ID; pass --thread")
            turns = read_turns(session_path(args.thread, args.codex_home))
            ongoing = [t for t in turns.values() if t["status"] == "in_progress"]
            turn = turns.get(args.turn) if args.turn else (ongoing[0] if len(ongoing) == 1 else None)
            if turn is None:
                raise ValueError("No unique active turn; pass --turn to label a historical turn")
            append_event(args.ledger, {
                "kind": "mark", "thread": args.thread, "turn": turn["turn_id"],
                "case": args.case, "stage": args.stage, "variant": args.variant,
            })
        else:
            _, cases = read_ledger(args.ledger)
            previous_pr = cases.get(args.case, {}).get("pr")
            pr = args.pr or previous_pr
            if pr is not None and not PR.fullmatch(pr):
                raise ValueError("Expected a canonical public GitHub pull request URL")
            if previous_pr and args.pr and previous_pr != args.pr:
                raise ValueError("This case is already linked to a different PR")
            if args.status in {"open", "merged", "closed_unmerged"} and pr is None:
                raise ValueError("This outcome requires a PR URL")
            for other, record in cases.items():
                if pr and other != args.case and record.get("pr") == pr:
                    raise ValueError("This PR is already assigned to another case")
            if args.human_minutes is not None and not 0 <= args.human_minutes < float("inf"):
                raise ValueError("Expected a finite, nonnegative human effort")
            if args.review_rounds is not None and args.review_rounds < 0:
                raise ValueError("Review rounds must be nonnegative")
            amount = Decimal(args.actual_usd) if args.actual_usd is not None else None
            if amount is not None and (not amount.is_finite() or amount < 0):
                raise ValueError("Expected a finite, nonnegative direct charge")
            append_event(args.ledger, {
                "kind": "outcome", "case": args.case, "status": args.status, "pr": pr,
                "ci": args.ci, "human_minutes": args.human_minutes, "review_rounds": args.review_rounds,
                "actual_usd": str(amount) if amount is not None else None,
            })
    except (OSError, ValueError, ArithmeticError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
