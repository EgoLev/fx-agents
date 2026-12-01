"""The FrameX gate: the rules decide whether one proposed write call may run.

One fresh FrameX process per decision loads the domain rules and the facts of the
call (facts.py), then asks act[gated], act[permitted] and act[refusal]. The decision
keeps the facts and FrameX's explanation as its receipt. No τ²-bench import.
"""
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
import framex  # noqa: E402


def binary():
    return os.environ.get("FRAMEX_BIN") or str(ROOT / ".venv" / "bin" / "framex")


@dataclass
class Decision:
    gated: bool
    permitted: bool
    refusals: list = field(default_factory=list)
    explanation: str = ""
    facts: str = ""

    def message(self):
        """The tool result the agent reads for a refused call."""
        reasons = " ".join(self.refusals) or "The domain rules do not permit this call."
        return f"Refused by the policy rules, not executed: {reasons}"

    def receipt(self):
        return {"gated": self.gated, "permitted": self.permitted, "refusals": self.refusals,
                "explanation": self.explanation, "facts": self.facts}


class Gate:
    def __init__(self, rules, claims=None):
        self.rules_path = Path(rules)
        self.rules = self.rules_path.read_text(encoding="utf-8")
        claims_path = self.rules_path.with_suffix(".claims.json")
        self.claims = claims if claims is not None else (
            json.loads(claims_path.read_text(encoding="utf-8")) if claims_path.exists() else {})

    def decide(self, facts):
        client = framex.Client(binary())
        try:
            client.load(self.rules + "\n" + facts)
            gated = holds(client, "act[gated -> true]")
            if not gated:
                return Decision(False, True, facts=facts)
            permitted = holds(client, "act[permitted -> true]")
            refusals = [] if permitted else sorted(
                unquote(b["T"]) for b in client.query("act[refusal -> ?T]").get("bindings", []))
            explanation = client.explain("act[permitted -> true]") if permitted else client.why_not(
                "act[permitted -> true]")
            return Decision(True, permitted, refusals, text(explanation), facts)
        finally:
            client.close()


def holds(client, goal):
    answer = client.query(goal)
    return answer.get("status") == "true" or bool(answer.get("bindings"))


def unquote(v):
    return json.loads(v) if v.startswith('"') else v


def text(answer):
    return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
