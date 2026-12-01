"""Operator-only MCP inventory inspection. No tools/call, registration or grant."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import time

from framex import Client
from framex.tools import decode, literal
from . import mcp

POLICY = Path(__file__).parent / "policies/mcp-discovery.fx"


def exclusive_bytes(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def discover(peer, version):
    hello, error = peer.request("initialize", {"protocolVersion": mcp.PROTOCOL, "capabilities": {},
                                "clientInfo": {"name": "FrameX-Agents", "version": version}})
    if (error or not isinstance(hello, dict) or hello.get("protocolVersion") != mcp.PROTOCOL
            or not isinstance(hello.get("capabilities", {}).get("tools"), dict)):
        raise ValueError("unsupported MCP initialization or tool capability")
    peer.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    discovered, cursors, cursor = [], set(), None
    for _ in range(4):
        page, error = peer.request("tools/list", {} if cursor is None else {"cursor": cursor})
        if error or not isinstance(page, dict) or not isinstance(page.get("tools"), list):
            raise ValueError("invalid MCP tools/list result")
        discovered.extend(page["tools"])
        if len(discovered) > 32:
            raise ValueError("MCP discovery tool bound exceeded")
        cursor = page.get("nextCursor")
        if cursor is None:
            break
        if not isinstance(cursor, str) or not cursor or len(cursor) > 512 or cursor in cursors:
            raise ValueError("invalid MCP discovery cursor")
        cursors.add(cursor)
    else:
        raise ValueError("MCP discovery page bound exceeded")
    names = [entry.get("name") for entry in discovered if isinstance(entry, dict)]
    if len(names) != len(discovered) or any(not isinstance(n, str) for n in names) or len(set(names)) != len(names):
        raise ValueError("invalid or duplicate discovered MCP tool")
    return discovered


def project(binary, server, discovered, query=""):
    if not isinstance(query, str) or len(query.encode()) > 128:
        raise ValueError("inventory query is limited to 128 bytes")
    registered = {item["name"]: item for item in server["tools"]}
    remote = {item["name"]: item for item in discovered}
    rows, facts = [], []
    for index, name in enumerate(sorted(set(registered) | set(remote))):
        selected, actual = registered.get(name), remote.get(name)
        matches, supported = False, False
        if actual and selected:
            if server.get("transport") == "streamable-http":
                matches = mcp.fingerprint(actual) == selected["remote_sha256"]
                supported = actual.get("execution", {}).get("taskSupport") != "required"
            else:
                matches = actual.get("inputSchema") == selected["inputSchema"] and actual.get("description") == selected["description"]
                supported = "outputSchema" not in actual and actual.get("execution", {}).get("taskSupport") != "required"
        measures = {"registered": selected is not None, "present": actual is not None,
                    "matches": matches, "supported": supported}
        facts.append(f"entry{index}[" + "; ".join(f"discovery#{key} -> {literal(value)}" for key, value in measures.items()) + "].")
        rows.append({"name": name, "description": (selected or actual).get("description", ""),
                     "remote_sha256": mcp.fingerprint(actual) if actual else None,
                     "registered_descriptor": selected, "observed_descriptor": actual})
    source = POLICY.read_text() + "\n" + "\n".join(facts)
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        for index, row in enumerate(rows):
            states = client.query(f"entry{index}[discovery#state -> ?State]").get("bindings", [])
            row["state"] = decode(states[0]["State"]) if len(states) == 1 else "unknown"
            row["proof"] = client.explain(f'entry{index}[discovery#state -> {literal(row["state"])}]')
    return {"tools": [row for row in rows if query.casefold() in (row["name"] + " " + str(row["description"])).casefold()],
            "total_tools": len(rows), "query": query, "program": source,
            "engine_sha256": hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
            "program_sha256": hashlib.sha256(source.encode()).hexdigest()}


def inspect(binding, server_name, binary, directory, query=""):
    from .mcp_write import VERSION as WRITE_VERSION, validate as validate_write
    if binding.get("version") == WRITE_VERSION:
        validate_write(binding)
    else:
        mcp.validate(binding, check_files=True)
    selected = [server for server in binding["servers"] if server["name"] == server_name]
    if len(selected) != 1:
        raise ValueError("select exactly one registered server")
    if not isinstance(query, str) or len(query.encode()) > 128:
        raise ValueError("inventory query is limited to 128 bytes")
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=False)
    intent = {"version": "praxis-mcp-discovery-1", "server": server_name,
              "registration_sha256": mcp.fingerprint(binding), "created": time.time(), "query": query}
    # Commit inspection intent before opening a transport, with exclusive output.
    exclusive_bytes(directory / "intent.json", mcp.encode(intent).encode())
    server, peer, result = selected[0], None, None
    try:
        if server.get("transport") == "streamable-http":
            from .mcp_http import Peer
            peer = Peer(server, lambda: True)
        else:
            peer = mcp.Peer(server["command"], lambda: True, environment=server.get("env"))
        discovered = discover(peer, mcp.HTTP_VERSION if server.get("transport") else mcp.VERSION)
        exclusive_bytes(directory / "response.json", mcp.encode(peer.evidence()).encode())
        result = intent | {"status": "observed", **project(binary, server, discovered, query)}
    except Exception as exc:
        result = intent | {"status": "unavailable", "reason": type(exc).__name__ + ": " + str(exc)[:256]}
    finally:
        if peer:
            peer.close()
            exclusive_bytes(directory / "exchange.json", mcp.encode(peer.evidence()).encode())
            if result is not None and peer.cleanup_error:
                result["cleanup_error"] = peer.cleanup_error
    if result is not None:
        result.update(tool_calls=0, scope="Observed descriptors only. No registration, task capability or execution permission is changed.")
        exclusive_bytes(directory / "report.json", mcp.encode(result).encode())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--binary", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--query", default="")
    args = parser.parse_args()
    path = Path(args.registration)
    if path.stat().st_size > 131072:
        parser.error("registration exceeds 128 KiB")
    result = inspect(mcp.loads(path.read_text()), args.server, args.binary, args.output, args.query)
    print(json.dumps({key: value for key, value in result.items() if key != "program"}, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["status"] == "observed" else 1)


if __name__ == "__main__":
    main()
