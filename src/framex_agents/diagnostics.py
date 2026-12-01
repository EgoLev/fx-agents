"""Bounded read-only native prerequisite reports; explanations confer no rights."""
import hashlib
import json
from pathlib import Path

from framex.tools import decode

VERSION = "praxis-diagnostics-1"
POLICY = Path(__file__).with_name("policies") / "diagnostics.fx"
LABELS = {
    "diagnostics#inputs": ("inputs", "Unterlagen zuerst lesen", "Der Agent hat noch nicht alle für diesen Auftrag vorgesehenen Dateien gelesen.",
                           "Zuerst die genannten Dateien lesen. Scheitert das Lesen, die fehlende oder unlesbare Unterlage klären."),
    "diagnostics#create": ("creation_permission", "Erlaubnis zum Anlegen fehlt", "Für diesen Auftrag ist das Anlegen neuer Dateien nicht freigegeben.",
                           "Den Auftrag erneut vorbereiten, bei Bedarf «Neue Dateien anlegen» auswählen und starten."),
    "diagnostics#edit": ("editing_permission", "Vorhandene Datei bleibt erhalten", "Eine benötigte Ergebnisdatei existiert bereits. Ihre Änderung ist für diesen Auftrag nicht freigegeben.",
                         "Bei gewünschter Ersetzung einen neuen Auftrag mit «Bestehende Dateien ändern» starten. Der Agent muss die aktuelle Version zuerst lesen."),
    "diagnostics#output": ("output", "Das Ergebnis fehlt noch", "Eine benötigte Ergebnisdatei wurde in diesem Auftrag noch nicht als erstellt oder geändert bestätigt.",
                           "Die fehlenden Ergebnisse mit erlaubten Werkzeugen erstellen und prüfen oder die konkrete Blockade erklären."),
}


def binding():
    policy = POLICY.read_text()
    base = POLICY.with_name("assistant.fx").read_text()
    return {"version": VERSION, "policy": policy, "sha256": hashlib.sha256(policy.encode()).hexdigest(),
            "base_policy_lines": len(base.splitlines()), "base_policy_sha256": hashlib.sha256(base.encode()).hexdigest()}


def fragment(config, number):
    if (not isinstance(config, dict) or config.get("version") != VERSION
            or not isinstance(config.get("policy"), str)
            or hashlib.sha256(config["policy"].encode()).hexdigest() != config.get("sha256")
            or type(number) is not int or not 1 <= number <= 96):
        raise ValueError("invalid pinned diagnostic configuration")
    return config["policy"] + f'\ndiagnostics#current[diagnostics#step -> step{number}].\n'


def inspect(client, config, *, source_hash, program_hash, first_line):
    rows = client.query("?Check[diagnostics#needed -> true]").get("bindings", [])
    checks = []
    for row in rows:
        identity = decode(row["Check"])
        if identity not in LABELS:
            raise ValueError("unexpected native diagnostic kind")
        goal = identity + "[diagnostics#ready -> true]"
        report = client.why_not(goal)
        if report.get("version") != 1:
            return {"version": VERSION, "supported": False, "checks": [],
                    "notice": "Dieser aufgezeichnete Engine-Stand unterstützt die ausführliche Diagnose noch nicht."}
        if report.get("nodes") and report["nodes"][0]["status"] == "true":
            continue
        code, title, message, next_step = LABELS[identity]
        # Bound the transport, not logical truth: omitted inspection is labelled.
        if len(json.dumps(report).encode()) > 24000:
            report = {"version": 1, "fact": goal, "complete": False, "nodes": [],
                      "scope": "native report exceeded the presentation bound; not proof of success or impossibility"}
        for node in report["nodes"]:
            for rule in node["rules"]:
                location = rule.get("location")
                if location and location["line"] >= first_line:
                    rule["authored_location"] = {"file": "src/framex_agents/policies/diagnostics.fx",
                                                 "line": location["line"] - first_line + 1,
                                                 "policy_sha256": config["sha256"]}
                elif location and location["line"] <= config.get("base_policy_lines", 0):
                    rule["authored_location"] = {"file": "src/framex_agents/policies/assistant.fx",
                                                 "line": location["line"], "policy_sha256": config["base_policy_sha256"]}
        checks.append({"code": code, "title": title, "message": message, "next_step": next_step, "report": report})
    return {"version": VERSION, "supported": True, "checks": checks,
            "source_sha256": source_hash, "inspection_program_sha256": program_hash,
            "policy_sha256": config["sha256"], "scope": "Recorded native prerequisites only; not semantic understanding, authorization, or an exhaustive repair plan."}


def task_view(service, owner, identifier):
    from .context import native_view
    with service.connect() as db:
        message = service.owned(db, owner, identifier)
        if not message["task"]:
            return {"supported": False, "checks": [], "notice": "Die native Prüfung hat noch nicht begonnen."}
        row = db.execute("SELECT * FROM tasks WHERE id=?", (message["task"],)).fetchone()
        config = json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (message["task"],)).fetchone()[0])
        snapshot = json.loads(message["snapshot"])
        calls = db.execute("SELECT * FROM calls WHERE task=? ORDER BY rowid", (message["task"],)).fetchall()
    if not config.get("diagnostics") or snapshot["engine_hash"] != service.engine_hash:
        return {"supported": False, "checks": [], "notice": "Historische Ausführung: Ihre ursprünglichen Nachweise bleiben unverändert. Die neue Diagnose gilt für neu gestartete Aufträge."}
    numbers = [json.loads(call["request"])["parameters"]["number"] for call in calls
               if json.loads(call["request"])["tool"] in {"_praxis_plan", "_praxis_outputs"}]
    number = max(numbers, default=1)
    result = native_view(row, calls, number, service.binary, diagnostics=config["diagnostics"])
    return result["diagnostics"] | {"task": row["id"], "step": number, "execution_status": message["state"]}
