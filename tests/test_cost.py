"""Monetary budget (praxis-cost-1): pinned prices, native cost, stops after a response.

The loopback stub reports 7 input and 3 output tokens per call. With test prices of
1000 and 10000 per million tokens, each call costs exactly 0.037.
"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_assistant as base  # noqa: E402  (not its test classes: only their helpers)
from test_assistant import BINARY, first, finish  # noqa: E402
from framex_agents import dialogue  # noqa: E402
from framex_agents.assistant import create_assistant  # noqa: E402

FILES = {"mode": "files", "paths": ["out.txt"]}
WRITE = {"kind": "write", "path": "out.txt", "text": "Recorded result"}
FINISH = {"kind": "finish", "text": "Done"}

PRICES = {"schema": "framex-agents-prices-1", "currency": "USD", "as_of": "2026-10-03",
          "source": "test prices, invented", "models": {
              "local-test-model": {"input_per_million": "1000", "output_per_million": "10000"},
              "authored": {"input_per_million": "1", "output_per_million": "1"}}}


class CostTests(unittest.TestCase):
    setUp = base.HybridTests.setUp
    serve = base.HybridTests.serve
    create = base.HybridTests.create
    run_task = base.HybridTests.run_task
    calls = base.HybridTests.calls

    def plan(self, task):
        return json.loads(self.calls(task, "_praxis_plan")[-1]["reply"])["output"]

    def test_the_cost_budget_stops_after_the_response_that_reaches_it(self):
        received = self.serve([first({"kind": "read", "path": "notes.txt"}), finish("Read it.")])
        task = self.create(None, cost_budget="0.05", prices=PRICES)
        result = self.run_task(task)
        # 0.037 after the first call is within 0.05; 0.074 after the second is not.
        self.assertEqual(result["status"], "cost_budget_exhausted", result)
        self.assertEqual(len(received), 2)
        self.assertEqual((self.plan(task)["tokensIn"], self.plan(task)["tokensOut"]), (14, 6))
        self.assertEqual(self.run_task(task)["status"], "cost_budget_exhausted")
        self.assertEqual(len(received), 2)  # replay makes no new call

    def test_within_the_budget_the_task_completes(self):
        self.serve([first({"kind": "read", "path": "notes.txt"}), finish("Read it.")])
        task = self.create(None, cost_budget="1.00", prices=PRICES)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertTrue(self.plan(task)["usageSplitKnown"])

    def test_unreported_usage_is_cost_unknown_not_zero(self):
        received = self.serve([first({"kind": "read", "path": "notes.txt"}), finish()], usage=False)
        task = self.create(None, cost_budget="100", prices=PRICES)
        self.assertEqual(self.run_task(task)["status"], "cost_unknown")
        self.assertEqual(len(received), 1)

    def test_a_model_without_a_price_creates_no_task(self):
        self.serve([finish()])
        prices = dict(PRICES, models={"other-model": PRICES["models"]["authored"]})
        with self.assertRaisesRegex(ValueError, "no prices for model 'local-test-model'"):
            self.create(None, cost_budget="1", prices=prices)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM assistant_tasks").fetchone()[0], 0)

    def test_delegation_with_a_cost_budget_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not yet available for tasks that delegate"):
            self.create([first(finish())], cost_budget="1", prices=PRICES, allow_delegation=True)

    def test_invalid_price_tables_and_amounts_are_refused(self):
        for table, message in ((dict(PRICES, currency="usd"), "three-letter"),
                               (dict(PRICES, schema="other"), "schema"),
                               ({k: v for k, v in PRICES.items() if k != "source"}, "needs schema")):
            with self.assertRaisesRegex(ValueError, message):
                self.create([first(finish())], cost_budget="1", prices=table)
        for amount in ("0", "-1", "1e3", 5):
            with self.assertRaises(ValueError):
                self.create([first(finish())], cost_budget=amount, prices=PRICES)

    def test_without_a_budget_nothing_new_is_recorded(self):
        self.serve([first({"kind": "read", "path": "notes.txt"}), finish("Read it.")])
        task = self.create(None)
        self.assertEqual(self.run_task(task)["status"], "completed")
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertNotIn("cost", config)
        self.assertNotIn("tokensIn", self.plan(task))

    def test_the_prices_are_pinned_with_their_provenance(self):
        task = self.create([first(finish())], cost_budget="2.5", prices=PRICES)
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual(config["cost"], {"version": "praxis-cost-1", "limit": "2.5", "currency": "USD", "model": "authored",
                                          "input_per_million": "1", "output_per_million": "1",
                                          "prices_as_of": "2026-10-03", "prices_source": "test prices, invented"})
        self.assertEqual(self.run_task(task)["status"], "completed")

    def test_command_line_options(self):
        prices = self.root / "prices.json"
        prices.write_text(json.dumps(PRICES))
        script = self.root / "actions.json"
        script.write_text(json.dumps([first(finish("Within budget"))]))
        base = [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY),
                "ask", "Say hello", "--workspace", str(self.workspace), "--fixture", str(script)]
        result = subprocess.run(base + ["--cost-budget", "0.10", "--prices", str(prices)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Within budget", result.stdout)


class BoundTests(unittest.TestCase):
    """praxis-cost-2: the budget is checked before each call.

    With request bytes R, an output limit of 512 and the test prices, one call's bound
    is (R + 512) * 0.001 + 512 * 0.01; the stub's calls cost 0.037 each.
    """
    setUp = base.HybridTests.setUp
    serve = base.HybridTests.serve
    run_task = base.HybridTests.run_task
    calls = base.HybridTests.calls

    def create(self, limit, request_bytes=20000, **kwargs):
        with patch.dict(os.environ, {"PRAXIS_MODEL_OUTPUT_TOKENS": "512"}):
            return create_assistant(self.db, "Create out.txt", BINARY, self.workspace, allow_write=True,
                                    dialogue_version=dialogue.VERSION, cost_budget=limit, prices=PRICES,
                                    cost_request_bytes=request_bytes, **kwargs)

    def plans(self, task):
        return [json.loads(c["reply"])["output"] for c in self.calls(task, "_praxis_plan") if c["reply"]]

    def test_a_call_whose_bound_would_exceed_the_budget_is_never_made(self):
        received = self.serve([FILES, WRITE, FINISH], adapter="praxis-json-2")
        task = self.create("25.65")  # one bound is 25.632; after one call 0.037 + 25.632 > 25.65
        self.assertEqual(self.run_task(task)["status"], "cost_budget_exhausted")
        self.assertEqual(len(received), 1)
        plan = self.plans(task)[-1]
        self.assertEqual((plan["tokensIn"], plan["tokensOut"]), (7, 3))
        self.assertLessEqual(plan["callTokensIn"], plan["callBoundIn"])  # the assumption held

    def test_a_budget_below_one_bound_admits_no_call(self):
        received = self.serve([FILES], adapter="praxis-json-2")
        task = self.create("25")
        self.assertEqual(self.run_task(task)["status"], "cost_budget_exhausted")
        self.assertEqual(len(received), 0)
        self.assertEqual(self.calls(task, "_praxis_plan"), [])

    def test_within_the_budget_the_task_completes_and_spending_stays_below_it(self):
        received = self.serve([FILES, WRITE, FINISH], adapter="praxis-json-2")
        task = self.create("100")
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(received), 3)
        self.assertEqual(self.plans(task)[-1]["tokensIn"], 21)

    def test_a_request_above_the_size_bound_is_refused_without_a_call(self):
        received = self.serve([FILES], adapter="praxis-json-2")
        task = self.create("100", request_bytes=1024)
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("exceeds the size the cost bound allows", result["answer"])
        self.assertEqual(len(received), 0)

    def test_tokens_beyond_the_bound_stop_the_task(self):
        for counts in ((2_000_000, 3), (7, 600)):  # more input tokens than bytes; more output than the limit
            with self.subTest(counts=counts):
                self.setUp()
                received = self.serve([FILES, WRITE, FINISH], adapter="praxis-json-2", counts=counts)
                task = self.create("999999")
                self.assertEqual(self.run_task(task)["status"], "cost_bound_violated")
                self.assertEqual(len(received), 1)

    def test_the_bound_is_pinned_and_needs_an_output_limit(self):
        self.serve([FILES], adapter="praxis-json-2")
        task = self.create("2.5", request_bytes=30000)
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual({k: config["cost"][k] for k in ("version", "request_bytes", "reserve_tokens", "max_output_tokens")},
                         {"version": "praxis-cost-2", "request_bytes": 30000, "reserve_tokens": 512, "max_output_tokens": 512})
        with self.assertRaisesRegex(ValueError, "pinned output limit"):
            create_assistant(self.db, "x", BINARY, self.workspace, fixture=[first(finish())], cost_budget="1",
                             prices=PRICES, cost_request_bytes=20000)
        with self.assertRaisesRegex(ValueError, "needs a cost budget"):
            self.create(None)
        for size in (1023, 524289, "20000"):
            with self.assertRaises(ValueError):
                self.create("1", request_bytes=size)

    def test_command_line_option(self):
        self.serve([FILES, WRITE, FINISH], adapter="praxis-json-2")
        prices = self.root / "prices.json"
        prices.write_text(json.dumps(PRICES))
        done = subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY),
                               "ask", "Create out.txt", "--workspace", str(self.workspace), "--allow-write",
                               "--cost-budget", "25.65", "--prices", str(prices), "--cost-request-bytes", "20000"],
                              capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PRAXIS_MODEL_OUTPUT_TOKENS="512"))
        self.assertIn("cost_budget_exhausted", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
