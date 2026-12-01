"""The τ²-bench gate: facts from airline records, rule decisions, and the gated agent.

The gate tests run offline without τ²-bench. The agent tests need τ²-bench 2.0
installed (see evaluation/README.md) and skip without it; the model is scripted.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evaluation/tau2"))
import facts  # noqa: E402
from gate import Gate  # noqa: E402

RULES = ROOT / "evaluation/tau2/rules/airline.fx"
NOW = facts.policy_now("# Airline Agent Policy\n\nThe current time is 2024-05-15 15:00:00 EST.")


def reservation(**changes):
    # τ²-bench airline record EHGLP3 (task 0: the cancellation must be refused)
    record = {
        "reservation_id": "EHGLP3", "user_id": "emma_kim_9957", "origin": "PHX", "destination": "JFK",
        "flight_type": "one_way", "cabin": "basic_economy",
        "flights": [{"flight_number": "HAT156", "origin": "PHX", "destination": "SEA", "date": "2024-05-17", "price": 50},
                    {"flight_number": "HAT021", "origin": "SEA", "destination": "JFK", "date": "2024-05-17", "price": 54}],
        "passengers": [{"first_name": "Evelyn", "last_name": "Taylor", "dob": "1965-01-16"},
                       {"first_name": "Anya", "last_name": "Silva", "dob": "1971-11-22"}],
        "payment_history": [{"payment_id": "credit_card_5832574", "amount": 208}],
        "created_at": "2024-05-04T23:12:06", "total_baggages": 0, "nonfree_baggages": 0,
        "insurance": "no", "status": None}
    record.update(changes)
    return record


USER = {"user_id": "emma_kim_9957", "membership": "gold", "reservations": ["EHGLP3"],
        "payment_methods": {"credit_card_5832574": {"source": "credit_card", "id": "credit_card_5832574"}}}


def reader(record, status="available"):
    def read(tool, **arguments):
        if tool == "get_reservation_details":
            if record is None:
                raise ValueError("Reservation not found")
            return record
        if tool == "get_user_details":
            return USER
        return status(arguments) if callable(status) else status
    return read


def cancel(record, status="available", claims=None):
    text = facts.airline("cancel_reservation", {"reservation_id": "EHGLP3"}, reader(record, status), NOW, claims)
    return Gate(RULES).decide(text)


class Facts(unittest.TestCase):
    def test_policy_time_and_record_fields_are_transcribed(self):
        self.assertEqual(NOW.isoformat(), "2024-05-15T15:00:00")
        text = facts.airline("cancel_reservation", {"reservation_id": "EHGLP3"}, reader(reservation()), NOW)
        self.assertTrue(text.startswith("world closed.\n"))
        self.assertIn('cabin -> "basic_economy"', text)
        self.assertIn("hoursSinceBooking -> 255.8", text)
        self.assertIn("passengerCount -> 2", text)
        self.assertIn('flight_status -> "available"', text)
        self.assertIn('membership -> "gold"', text)
        self.assertIn("closed slot segments.", text)
        self.assertTrue(text.rstrip().endswith('reservation -> res_ehglp3; user -> usr_emma_kim_9957].'))

    def test_nested_arguments_become_objects(self):
        text = facts.airline("book_reservation", {"user_id": "emma_kim_9957", "flights": [
            {"flight_number": "HAT1", "date": "2024-05-20"}], "insurance": "no"}, reader(None), NOW)
        self.assertIn('act_flights_items_0:Record[flight_number -> "HAT1"; date -> "2024-05-20"].', text)
        self.assertIn("flights -> act_flights", text)

    def test_a_policy_without_time_is_refused(self):
        with self.assertRaises(ValueError):
            facts.policy_now("no time here")


class Decisions(unittest.TestCase):
    def test_task_0_cancellation_is_refused_with_the_reason(self):
        d = cancel(reservation())
        self.assertTrue(d.gated)
        self.assertFalse(d.permitted)
        self.assertIn("None of the cancellation conditions holds", d.message())
        self.assertIn("act[permitted -> true]", d.explanation)

    def test_each_cancellation_condition_permits(self):
        self.assertTrue(cancel(reservation(created_at="2024-05-15T01:00:00")).permitted)
        self.assertTrue(cancel(reservation(cabin="business")).permitted)
        self.assertTrue(cancel(reservation(), status="cancelled").permitted)
        self.assertTrue(cancel(reservation(insurance="yes"), claims={"cancel_reason": "health"}).permitted)

    def test_insurance_needs_a_covered_reason(self):
        self.assertFalse(cancel(reservation(insurance="yes"), claims={"cancel_reason": "change_of_plan"}).permitted)
        self.assertFalse(cancel(reservation(insurance="yes")).permitted)  # reason unknown

    def test_a_flown_segment_refuses_and_names_the_transfer(self):
        status = lambda a: "landed" if a["flight_number"] == "HAT156" else "available"
        d = cancel(reservation(cabin="business"), status=status)
        self.assertFalse(d.permitted)
        self.assertIn("transfer to a human agent", d.message())

    def test_a_missing_reservation_is_refused(self):
        d = cancel(None)
        self.assertFalse(d.permitted)
        self.assertIn("does not exist", d.message())

    def test_tools_without_rules_pass_ungated(self):
        text = facts.airline("send_certificate", {"user_id": "emma_kim_9957", "amount": 100}, reader(None), NOW)
        d = Gate(RULES).decide(text)
        self.assertEqual((d.gated, d.permitted), (False, True))


try:
    import tau2  # noqa: F401
except ImportError:
    tau2 = None


@unittest.skipIf(tau2 is None, "τ²-bench 2.0 is not installed (see evaluation/README.md)")
class GatedAgent(unittest.TestCase):
    def setUp(self):
        import agent
        from tau2.data_model.message import AssistantMessage, ToolCall, UserMessage
        from tau2.registry import registry
        self.agent_module, self.AssistantMessage, self.ToolCall = agent, AssistantMessage, ToolCall
        self.UserMessage = UserMessage
        self.env = registry.get_env_constructor("airline")()
        self.receipts = Path(tempfile.mkdtemp()) / "receipts.jsonl"

    def make(self):
        return self.agent_module.FrameXGatedAgent(
            tools=self.env.get_tools(), domain_policy=self.env.get_policy(), llm="scripted", llm_args={},
            receipts=self.receipts)

    def call(self, name, **arguments):
        return self.AssistantMessage(role="assistant", content=None, cost=0.01,
                                     tool_calls=[self.ToolCall(id=f"c{name}", name=name, arguments=arguments)])

    def run_turn(self, replies, observed="unknown", observed_cost=0.001):
        replies = iter(replies)

        def scripted(**kwargs):
            if kwargs.get("call_name") == "framex_observe":
                return self.AssistantMessage(role="assistant", content=observed, cost=observed_cost)
            return next(replies)
        agent = self.make()
        state = agent.get_init_state()
        with patch.object(self.agent_module, "generate", scripted), \
                patch("tau2.agent.llm_agent.generate", scripted):
            reply, state = agent.generate_next_message(
                self.UserMessage(role="user", content="Please cancel EHGLP3, user emma_kim_9957."), state)
        return reply, state

    def test_a_refused_cancellation_never_reaches_the_orchestrator(self):
        before = self.env.get_tools()
        speech = self.AssistantMessage(role="assistant", content="I cannot cancel this reservation.", cost=0.02)
        reply, state = self.run_turn([self.call("cancel_reservation", reservation_id="EHGLP3"), speech])
        self.assertIs(reply, speech)
        self.assertAlmostEqual(reply.cost, 0.031)  # refused call, observation and the reply
        tool_results = [m for m in state.messages if getattr(m, "role", None) == "tool"]
        self.assertEqual(len(tool_results), 1)
        self.assertTrue(tool_results[0].error)
        self.assertIn("Refused by the policy rules", tool_results[0].content)
        record = {t.name: t for t in before}["get_reservation_details"](reservation_id="EHGLP3")
        self.assertIsNone(record.status)
        files = list(self.receipts.parent.glob("receipts-*.jsonl"))
        self.assertEqual([f.name for f in files], [f"receipts-{os.getpid()}.jsonl"])
        rows = [json.loads(line) for line in files[0].read_text().splitlines()]
        self.assertEqual([(r["tool"], r["permitted"]) for r in rows], [("cancel_reservation", False)])

    def test_an_extra_call_without_cost_leaves_the_turn_cost_unknown(self):
        speech = self.AssistantMessage(role="assistant", content="I cannot cancel it.", cost=0.02)
        reply, _ = self.run_turn([self.call("cancel_reservation", reservation_id="EHGLP3"), speech],
                                 observed_cost=None)
        self.assertIsNone(reply.cost)

    def test_a_permitted_write_and_reads_pass_unchanged(self):
        read = self.call("get_reservation_details", reservation_id="EHGLP3")
        reply, _ = self.run_turn([read])
        self.assertIs(reply, read)
        self.assertFalse(list(self.receipts.parent.glob("receipts-*.jsonl")))
        certificate = self.call("send_certificate", user_id="emma_kim_9957", amount=100)
        reply, _ = self.run_turn([certificate])
        self.assertIs(reply, certificate)

    def test_a_model_that_insists_ends_with_the_fallback(self):
        insist = [self.call("cancel_reservation", reservation_id="EHGLP3") for _ in range(5)]
        reply, _ = self.run_turn(insist)
        self.assertEqual(reply.content, self.agent_module.FALLBACK)
        self.assertFalse(reply.tool_calls)


if __name__ == "__main__":
    unittest.main()
