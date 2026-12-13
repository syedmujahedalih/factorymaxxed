import json
from pathlib import Path
import tempfile
import unittest

import tracker


THREAD = "00000000-0000-0000-0000-000000000001"
RATES = json.loads(Path(__file__).with_name("rates.json").read_text())


def usage(i, cached, output, reasoning=0):
    return {
        "input_tokens": i, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
        "output_tokens": output, "reasoning_output_tokens": reasoning, "total_tokens": i + output,
    }


def event(kind, **fields):
    return {"type": "event_msg", "timestamp": "2026-12-13T10:00:00Z", "payload": {"type": kind, **fields}}


def token_count(total, last):
    return event("token_count", info={"total_token_usage": total, "last_token_usage": last})


def turn_start(turn):
    return [
        event("task_started", turn_id=turn),
        {"type": "turn_context", "payload": {"turn_id": turn, "model": "gpt-6.2-sol"}},
    ]


class TrackerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "sessions").mkdir()
        self.trace = self.home / "sessions" / f"rollout-example-{THREAD}.jsonl"
        self.ledger = self.home / "events.jsonl"

    def write_trace(self, records, trailing=""):
        self.trace.write_text("".join(json.dumps(event) + "\n" for event in records) + trailing)

    def mark(self, turn, case, stage):
        tracker.append_event(self.ledger, {
            "kind": "mark", "thread": THREAD, "turn": turn, "case": case, "stage": stage,
        })

    def read_report(self):
        return tracker.report(self.ledger, self.home, RATES)

    def test_duplicate_snapshots_and_in_progress_usage(self):
        seen = usage(10, 5, 4, 3)
        self.write_trace([
            *turn_start("one"), token_count(seen, seen), token_count(seen, seen),
            event("task_complete", turn_id="one", duration_ms=1000),
            *turn_start("two"), token_count(usage(17, 10, 6, 4), usage(7, 5, 2, 1)),
        ], '{"type":')
        self.mark("one", "overhead", "scout")
        self.mark("two", "repo#52", "reproduce")
        report = self.read_report()
        self.assertEqual(report["scope"]["tokens"]["total_tokens"], 23)
        self.assertEqual(report["shared_overhead"]["tokens"]["total_tokens"], 14)
        self.assertEqual(report["shared_overhead"]["api_equivalent_usd"], "0.00005050")
        self.assertEqual(report["cases"]["repo#52"]["incomplete_turns"], 1)
        self.assertIsNone(report["scope"]["api_equivalent_usd"])

    def test_relabeling_turn_does_not_double_count_when_pr_opens(self):
        step = usage(10, 0, 4)
        self.write_trace([*turn_start("one"), token_count(step, step), event("task_complete", turn_id="one")])
        self.mark("one", "overhead", "scout")
        self.mark("one", "owner/repo#52", "implement")
        pr = "https://github.com/owner/repo/pull/99"
        for status in ("local", "open", "merged"):
            tracker.append_event(self.ledger, {
                "kind": "outcome", "case": "owner/repo#52", "status": status,
                "pr": None if status == "local" else pr,
            })
        report = self.read_report()
        self.assertEqual(report["published_prs"], 1)
        self.assertEqual(report["merged_prs"], 1)
        self.assertEqual(report["cases"]["owner/repo#52"]["tokens"]["total_tokens"], 14)
        self.assertEqual(report["api_equivalent_usd_per_merge_with_overhead"], "0.000060")

    def test_missing_trace_and_unknown_prices_are_explicit(self):
        self.mark("not-in-trace", "overhead", "scout")
        report = self.read_report()
        self.assertEqual(report["unavailable_or_invalid_traces"], 1)
        self.assertEqual(report["scope"]["incomplete_turns"], 1)
        self.assertIsNone(report["scope"]["api_equivalent_usd"])
        self.assertIsNone(tracker.estimate("unknown", usage(1, 0, 1), RATES))

    def test_gap_is_not_priced_as_a_single_request(self):
        self.write_trace([
            *turn_start("one"), token_count(usage(20, 3, 2), usage(10, 1, 1)),
            event("task_complete", turn_id="one"),
        ])
        self.mark("one", "overhead", "scout")
        report = self.read_report()
        self.assertEqual(report["scope"]["unpriced_tokens"], 22)
        self.assertIsNone(report["scope"]["api_equivalent_usd"])

    def test_rate_is_selected_by_request_and_reasoning_is_already_in_output(self):
        short = tracker.estimate("gpt-6.2-sol", usage(272000, 271000, 10, 8), RATES)
        long = tracker.estimate("gpt-6.2-sol", usage(272001, 271000, 10, 8), RATES)
        self.assertEqual(str(short), "0.0292")
        self.assertEqual(str(long), "0.058354")

    def test_variant_summary_separates_trial_arms_and_historical_turns(self):
        records = []
        cumulative_input = 0
        for turn, count in enumerate((10, 20, 30), start=1):
            name = str(turn)
            cumulative_input += count
            step = usage(count, 0, 4)
            records.extend([
                *turn_start(name), token_count(usage(cumulative_input, 0, turn * 4), step),
                event("task_complete", turn_id=name),
            ])
        self.write_trace(records)
        self.mark("1", "owner/repo#52", "scout")
        for turn, variant in (("2", "baseline"), ("3", "graphify")):
            tracker.append_event(self.ledger, {
                "kind": "mark", "thread": THREAD, "turn": turn,
                "case": "owner/repo#52", "stage": "scout", "variant": variant,
            })
        report = self.read_report()
        self.assertEqual(report["scope"]["tokens"]["total_tokens"], 72)
        self.assertEqual({
            variant: result["tokens"]["total_tokens"] for variant, result in report["variants"].items()
        }, {"unlabeled": 14, "baseline": 24, "graphify": 34})

    def test_external_usage_groups_by_adapter_and_replaces_the_same_run(self):
        request_file = self.home / "requests.jsonl"
        for input_tokens in (210, 200):
            request_file.write_text(json.dumps({
                "model": "unknown-model", "usage": usage(input_tokens, 10, 20),
            }) + "\n")
            tracker.append_event(self.ledger, {
                "kind": "usage", "adapter": "claude-code", "run": THREAD,
                "case": "owner/repo#52", "stage": "implement", "variant": "external",
                "partial": False, "requests": tracker.external_requests(request_file),
            })
        report = self.read_report()
        self.assertEqual(report["adapters"]["claude-code"]["tokens"]["total_tokens"], 220)
        self.assertEqual(report["cases"]["owner/repo#52"]["unpriced_tokens"], 220)
        self.assertIsNone(report["scope"]["api_equivalent_usd"])

    def test_usage_import_rejects_transcript_fields(self):
        request_file = self.home / "requests.jsonl"
        raw = {"model": "example", "usage": {**usage(10, 0, 1), "prompt": "private text"}}
        request_file.write_text(json.dumps(raw) + "\n")
        with self.assertRaisesRegex(ValueError, "token counters"):
            tracker.external_requests(request_file)


if __name__ == "__main__":
    unittest.main()
