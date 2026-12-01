"""`framex_agent` for τ²-bench 2.0: the standard LLM agent, with FrameX rules gating writes.

Every call the agent proposes to a state-changing tool goes through the gate first.
A permitted call returns to the orchestrator unchanged. A refused call never reaches
the environment: it stays in the agent's own history with the refusal as its tool
result, and the model is asked again, so the model speaks the refusal. The extra
model calls count towards the cost of the returned message. Each decision is
appended to the JSONL file named by FRAMEX_TAU2_RECEIPTS.
"""
import json
import os
import threading
import time
from pathlib import Path

from tau2.agent.llm_agent import LLMAgent
from tau2.data_model.message import AssistantMessage, SystemMessage, ToolMessage, UserMessage
from tau2.environment.toolkit import MUTATES_STATE_ATTR
from tau2.utils.llm_utils import generate

import facts
from gate import HERE, Gate

FALLBACK = "I'm sorry, but I cannot do that under our policy."
READERS = {"airline": facts.airline}
RECEIPTS_LOCK = threading.Lock()


def record(value):
    return value.model_dump() if hasattr(value, "model_dump") else value


class FrameXGatedAgent(LLMAgent):
    def __init__(self, tools, domain_policy, llm, llm_args=None, *, domain="airline",
                 rules=None, max_refusals=3, receipts=None, observer_llm=None, **kwargs):
        super().__init__(tools=tools, domain_policy=domain_policy, llm=llm, llm_args=llm_args, **kwargs)
        if domain not in READERS:
            raise ValueError(f"no fact reader for domain {domain!r}; known: {sorted(READERS)}")
        self.domain = domain
        self.gate = Gate(rules or HERE / "rules" / f"{domain}.fx")
        self.max_refusals = max_refusals
        self.receipts = receipts
        self.observer_llm = observer_llm or llm
        self.now = facts.policy_now(domain_policy)
        self.by_name = {t.name: t for t in tools}
        self.writes = {t.name for t in tools if getattr(t._func, MUTATES_STATE_ATTR, False)}

    def read(self, tool, **arguments):
        return record(self.by_name[tool](**arguments))

    def observe(self, call, state):
        """Dialogue observations the rules ask for (rules/<domain>.claims.json); unknown is left out."""
        found = {}
        for slot, spec in self.gate.claims.get(call.name, {}).items():
            options = spec["options"]
            transcript = "\n".join(f"{m.role}: {m.content}" for m in state.messages
                                   if isinstance(m, (UserMessage, AssistantMessage)) and m.content)
            prompt = (f"{spec['question']}\nAnswer with exactly one of: {', '.join(options)}, unknown.\n"
                      "Answer unknown unless the customer said it.")
            reply = generate(model=self.observer_llm, call_name="framex_observe", messages=[
                SystemMessage(role="system", content=prompt),
                UserMessage(role="user", content=f"Conversation:\n{transcript}")], **self.llm_args)
            answer = (reply.content or "").strip().strip(".").lower()
            self.spend(reply)
            if answer in options:
                found[slot] = answer
        return found

    def spend(self, reply):
        """Add an extra model call's cost; one call without cost leaves the turn's cost unknown."""
        if reply.cost is None:
            self._gate_cost = None
        elif self._gate_cost is not None:
            self._gate_cost += reply.cost

    def decide(self, call, state):
        claims = self.observe(call, state)
        text = READERS[self.domain](call.name, call.arguments, self.read, self.now, claims)
        return self.gate.decide(text)

    def write_receipt(self, call, decision, seconds):
        if not self.receipts:
            return
        row = {"tool": call.name, "arguments": call.arguments, "seconds": round(seconds, 3),
               **decision.receipt()}
        # τ²-bench runs tasks in parallel: one file per process, one writer at a time in it
        path = Path(self.receipts)
        path = path.with_name(f"{path.stem}-{os.getpid()}{path.suffix}")
        with RECEIPTS_LOCK, open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def generate_next_message(self, message, state):
        self._gate_cost = 0.0
        reply = self._generate_next_message(message, state)
        refusals = 0
        while True:
            calls = [c for c in reply.tool_calls or [] if c.name in self.writes]
            refused = {}
            for call in calls:
                started = time.monotonic()
                decision = self.decide(call, state)
                self.write_receipt(call, decision, time.monotonic() - started)
                if not decision.permitted:
                    refused[call.id] = decision.message()
            if not refused:
                break
            refusals += 1
            self.spend(reply)
            state.messages.append(reply)
            for call in reply.tool_calls:
                content = refused.get(call.id, "Not executed: another call in the same message was refused.")
                state.messages.append(ToolMessage(id=call.id, role="tool", content=content,
                                                  requestor="assistant", error=True))
            if refusals >= self.max_refusals:
                reply = AssistantMessage(role="assistant", content=FALLBACK, cost=0.0)
                break
            reply = generate(model=self.llm, tools=self.tools, messages=state.system_messages + state.messages,
                             call_name="agent_response", **self.llm_args)
        if self._gate_cost is None or reply.cost is None:
            reply.cost = None
        else:
            reply.cost += self._gate_cost
        state.messages.append(reply)
        return reply, state


def create_framex_agent(tools, domain_policy, **kwargs):
    rules = os.environ.get("FRAMEX_TAU2_RULES")
    return FrameXGatedAgent(
        tools=tools, domain_policy=domain_policy,
        llm=kwargs.get("llm"), llm_args=kwargs.get("llm_args") or {},
        domain=os.environ.get("FRAMEX_TAU2_DOMAIN", "airline"),
        rules=Path(rules) if rules else None,
        receipts=os.environ.get("FRAMEX_TAU2_RECEIPTS"),
        observer_llm=os.environ.get("FRAMEX_TAU2_OBSERVER_LLM"),
        additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()),
    )


def register():
    from tau2.registry import registry
    registry.register_agent_factory(create_framex_agent, "framex_agent")
