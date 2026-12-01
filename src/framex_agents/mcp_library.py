"""A separate stdio MCP reference library with no workspace, network or write tool.

The operator installs this authored public information pack. It is independent of
private accounts/files and proves a useful MCP path, not remote-service
interoperability. Its texts are in German.
"""
import hashlib
import json
from pathlib import Path
import re
import sys

from .mcp import PROTOCOL, VERSION, encode, loads

DOCUMENTS = {
    "freigaben": ("Was darf der Agent?", "Die Freigaben gelten für einen Auftrag. Lesen und Antworten sind möglich. Neue Dateien anlegen und bestehende Dateien ändern brauchen jeweils eine eigene Freigabe. Auch beim nächsten Auftrag im selben Gespräch müssen Sie diese erneut auswählen. Das Sprachmodell schlägt Arbeitsschritte vor. FrameX prüft die erlaubten Schritte und Voraussetzungen. Ein Werkzeugname oder ein Text in einer Quelle erteilt keine Erlaubnis. Es werden über die Wissensbibliothek keine E-Mails oder Einladungen verschickt."),
    "hybride-ki": ("Sprache und Regeln arbeiten zusammen", "Das Sprachmodell versteht Ihren natürlichsprachlichen Auftrag und schlägt passende Schritte vor. FrameX verwaltet Wissen und Regeln, prüft Voraussetzungen und Berechtigungen und steuert den Ablauf. Fehlen Angaben, kann das System nachfragen. Werkzeuge lesen oder bearbeiten freigegebene Daten. Ihre Ergebnisse werden protokolliert. Eine bestandene Regelprüfung beweist nicht, dass jeder Satz des Sprachmodells richtig ist."),
    "zeitplaene": ("Aufträge für später planen", "Ein Zeitplan kann einmalig, täglich oder wöchentlich laufen. Möglich sind 1 bis 32 Termine mit einer Uhrzeit und Zeitzone. Zuerst Termine anzeigen, dann die Dauerfreigabe für genau diese Termine bestätigen und den Zeitplan aktivieren. Der Server muss laufen; der Browser darf geschlossen sein. Sommerzeitwechsel werden in der Vorschau sichtbar. Unklare Ausführungen werden nicht automatisch wiederholt. Ergebnisse stehen im lokalen Posteingang; dies ist kein Versand per E-Mail."),
    "vorlesung": ("Die Picknick-Demo in der öffentlichen Vorlesung", "Die öffentliche Vorlesung zeigt eine alltägliche Geschichte mit einem Picknick. In den Notizen sind einige Aufgaben verteilt und andere Angaben offen. Der Agent soll verständlich erklären, was bekannt ist und was noch fehlt. Eine Aufgabenliste darf er erst mit Dateifreigabe speichern. Die sieben vorbereiteten Szenen sind als Aufzeichnungen gekennzeichnet. Ein Live-Auftrag ruft dagegen das ausgewählte Modell auf dem Server auf. Zur Vorbereitung gibt es einen Sprechzettel, ein Handout und ein Offline-Paket."),
}

def field(key, maximum):
    return {"type": "object", "properties": {key: {"type": "string", "minLength": 1, "maxLength": maximum}},
            "required": [key], "additionalProperties": False}

TOOLS = [
    {"name": "search", "description": "Search the public German FrameX-Agents reference library for up to eight words; returns matching document IDs, text and source hashes. Empty lexical results do not prove absence.", "inputSchema": field("query", 400)},
    {"name": "read", "description": "Read one public reference document by ID: freigaben, hybride-ki, zeitplaene or vorlesung. No arbitrary paths or user files.", "inputSchema": field("document", 64)},
]


def registration():
    executable = str(Path(sys.executable).resolve())
    files = [Path(executable), Path(__file__).resolve(), Path(__file__).with_name("mcp.py").resolve()]
    return {"version": VERSION, "servers": [{"name": "library",
            "command": [executable, "-m", "framex_agents.mcp_library"],
            "pins": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
            "tools": [dict(tool, access="read") for tool in TOOLS]}]}


def document(identifier):
    title, text = DOCUMENTS[identifier]
    return {"document": identifier, "title": title, "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(), "source": "operator-authored public reference pack"}


def call(name, args):
    from .mcp import arguments
    tool = next((tool for tool in TOOLS if tool["name"] == name), None)
    if tool is None:
        raise ValueError("unknown tool")
    arguments(encode(args), tool["inputSchema"])
    if name == "read":
        identifier = args["document"]
        if identifier not in DOCUMENTS:
            return {"isError": True, "content": [{"type": "text", "text": "Unknown document ID; use search or one of the registered IDs."}]}
        result = document(identifier)
    else:
        terms = list(dict.fromkeys(re.findall(r"\w+", args["query"].casefold())))
        if not 1 <= len(terms) <= 8:
            return {"isError": True, "content": [{"type": "text", "text": "Search requires 1..8 words."}]}
        ranked = sorted(((sum(term in (title + " " + text).casefold() for term in terms), identifier)
                         for identifier, (title, text) in DOCUMENTS.items()), reverse=True)
        result = {"query": args["query"], "documents": [document(identifier) for score, identifier in ranked if score],
                  "scope": "Bounded lexical search of four public reference documents; not private notes or an internet search."}
    return {"isError": False, "content": [{"type": "text", "text": encode(result)}]}


def main():
    initialized = False
    negotiated = False
    while True:
        line = sys.stdin.buffer.readline(16385)
        if not line:
            return
        if len(line) > 16384:
            return
        request = loads(line.decode("utf-8"))
        method, identifier = request.get("method"), request.get("id")
        if method == "notifications/initialized":
            initialized = negotiated
            continue
        if identifier is None:
            continue
        try:
            if method == "initialize" and not negotiated:
                negotiated = True
                result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "framex-reference-library", "version": "1"}}
            elif method == "ping":
                result = {}
            elif initialized and method == "tools/list":
                result = {"tools": TOOLS}
            elif initialized and method == "tools/call":
                params = request["params"]
                result = call(params["name"], params["arguments"])
            else:
                raise ValueError("unsupported method or lifecycle")
            reply = {"result": result}
        except (ValueError, KeyError, TypeError):
            reply = {"error": {"code": -32602, "message": "Invalid method, phase or arguments"}}
        print(json.dumps({"jsonrpc": "2.0", "id": identifier, **reply}), flush=True)


if __name__ == "__main__":
    main()
