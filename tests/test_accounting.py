import json
from pathlib import Path
import tempfile
import unittest

from harness_accounting import cli_time, load_rate_sheet, report


def counters(input_tokens, cached, output, reasoning):
    return {
        "input_tokens": input_tokens, "cached_input_tokens": cached,
        "output_tokens": output, "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output,
    }


class AccountingTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "rollout.jsonl"
        self.steps = []
        self.event("session_meta", {"id": "thread"})
        self.event("turn_context", {"model": "example", "effort": "low"})

    def event(self, kind, payload):
        stamp = f"2026-12-18T09:{len(self.steps):02d}:00Z"
        self.steps.append({"timestamp": stamp, "type": kind, "payload": payload})

    def count(self, total, last, quota, reset):
        self.event("event_msg", {
            "type": "token_count", "info": {"last_token_usage": last, "total_token_usage": total},
            "rate_limits": {
                "limit_id": "codex",
                "primary": {"window_minutes": 300, "used_percent": quota, "resets_at": reset},
                "secondary": {"window_minutes": 10080, "used_percent": quota, "resets_at": 77},
            },
        })

    def run_report(self, rates=(), **kwargs):
        self.path.write_text("".join(json.dumps(event) + "\n" for event in self.steps))
        return report([self.path, self.path], rates, **kwargs)

    def test_cumulative_reset_and_duplicate(self):
        first = counters(20, 10, 10, 7)
        second = counters(30, 15, 20, 10)
        restart = counters(5, 0, 2, 1)
        self.count(first, first, 20, 11)
        self.count(first, first, 20, 11)
        self.count(second, counters(10, 5, 10, 3), 25, 11)
        self.count(restart, restart, 2, 22)
        result = self.run_report()
        self.assertEqual(result["usage"]["tokens"]["input_tokens"], 35)
        self.assertEqual(result["usage"]["tokens"]["reasoning_output_tokens"], 11)
        self.assertEqual(result["evidence"][0]["records"], 3)
        for window in result["quota"]:
            self.assertEqual(window["observed_increase_percentage_points"], "5")
            self.assertIsNone(window["points"][-1]["delta_percentage_points"])
        scoped = self.run_report(since=cli_time("2026-12-18T09:03:00+00:00"),
                                 until=cli_time("2026-12-18T09:05:00+00:00"))
        self.assertEqual(scoped["usage"]["tokens"]["input_tokens"], 10)

    def test_cost_and_duplicate_complete_records(self):
        usage = counters(20, 10, 10, 7)
        self.count(usage, usage, 20, 11)
        item = {"model": "example", "response_id": "abc", "usage": usage}
        self.event("token_usage_record", item)
        self.event("token_usage_record", item)
        price_path = self.path.with_name("rates.json")
        price_path.write_text(json.dumps({"rates": [{
            "model": "example", "effective_from": "2026-12-18", "source": "fixture",
            "codex_credits_per_million": {"input": 100, "cached_input": 10, "output": 1000},
        }]}))
        result = self.run_report(load_rate_sheet(price_path))
        self.assertEqual(result["usage"]["tokens"]["total_tokens"], 30)
        self.assertEqual(result["evidence"][0]["source"], "token_usage_record")
        self.assertEqual(result["estimates"]["codex_credits"]["value"], "0.0111")
        self.assertIsNone(result["estimates"]["api_usd"]["value"])

    def test_unknown_rate_is_unavailable(self):
        usage = counters(20, 10, 10, 7)
        self.count(usage, usage, 20, 11)
        result = self.run_report()
        self.assertEqual(result["estimates"]["codex_credits"]["status"], "unavailable")
        self.assertIsNone(result["estimates"]["codex_credits"]["value"])


if __name__ == "__main__":
    unittest.main()
