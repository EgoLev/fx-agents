"""Bounded local conversation queue. FrameX derives dispatch/finalization states."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import tempfile
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from framex import Client
from framex.tools import decode, literal
from . import skills, memory, schedules, delivery, delegation
from .assistant import create_assistant
from .providers import ModelConfig
from . import processes
from .runtime import database, encode, run, stop_task

POLICY = Path(__file__).parent / "policies/service.fx"
VERSION = "praxis-service-1"
TERMINAL = {"finished", "stopped", "failed", "rejected", "expired"}


class Conflict(ValueError):
    pass


class NotFound(ValueError):
    pass


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def provider_for(model):
    """The pinned provider of a run: the service's provider with the chosen model, or, for a
    chatgpt/ model, the ChatGPT subscription (Codex sign-in) with the same time and output limits."""
    base = ModelConfig.environment().snapshot()
    if model and model.startswith("chatgpt/"):
        from . import chatgpt
        return ModelConfig(**chatgpt.provider(model, base.get("timeout_seconds") or 90,
                                              base.get("max_output_tokens") or 4096)).snapshot()
    return base | ({"model": model} if model else {})


def request_text(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 16000:
        raise ValueError("request must be nonempty and at most 16000 UTF-8 bytes")
    return value


def token_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value):
        raise ValueError("identifiers must use 1..96 letters, digits, underscores or hyphens")
    return value


def load_principals(config):
    """The one local user's scope: {"me": {...}}. The service runs on this machine only and has no sign-in;
    the scope is the ceiling every request is checked against (workspace, write rights, memories, tools)."""
    if not isinstance(config, dict) or len(config) != 1:
        raise ValueError("configure exactly one local scope, for example {\"me\": {...}}")
    principals = {}
    for identity, raw in config.items():
        token_id(identity)
        required = {"workspace", "allow_write", "allow_memory_write", "memories", "skills"}
        if isinstance(raw, dict) and {"token_env", "invite_env"} & set(raw):
            raise ValueError("sign-in was removed: delete token_env and invite_env from the service configuration")
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {"destinations", "allow_delegation", "allow_edit", "web_sources", "search_provider", "allow_retrieval", "allow_session_retrieval", "mcp", "mcp_internet", "mcp_writes", "commands", "rules", "agents", "models", "memory_default", "daily_cost_limit_usd"}:
            raise ValueError("the scope needs workspace, allow_write, allow_memory_write, memories and skills")
        if any(type(raw.get(flag, False)) is not bool for flag in ("allow_write", "allow_memory_write", "allow_delegation", "allow_edit", "allow_retrieval", "allow_session_retrieval")):
            raise ValueError("principal permission ceilings must be booleans")
        from .research import sources
        sources(raw.get("web_sources", {}))
        if raw.get("search_provider") is not None:
            from .search import provider
            provider(raw["search_provider"])
        if raw.get("mcp") is not None:
            from . import mcp
            mcp.validate(raw["mcp"], check_files=True)
        if raw.get("mcp_internet") is not None:
            from . import mcp
            mcp.validate(raw["mcp_internet"], check_files=True)
        if raw.get("mcp_writes") is not None:
            from .mcp_write import validate
            validate(raw["mcp_writes"])
        # Operator-registered commands (docs/tools.md): the principal's ceiling; a task selects a subset.
        if "commands" in raw and (not isinstance(raw["commands"], list) or len(raw["commands"]) > 16
                                  or len(set(raw["commands"])) != len(raw["commands"])
                                  or any(not isinstance(n, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", n) for n in raw["commands"])):
            raise ValueError("principal commands are up to sixteen distinct registered command names")
        # Operator rule files the owner may view and change (rule_editor.py), outside the workspace.
        if "rules" in raw and (not isinstance(raw["rules"], str) or not Path(raw["rules"]).is_absolute()):
            raise ValueError("principal rules must be an absolute directory path")
        if "agents" in raw and (not isinstance(raw["agents"], str) or not Path(raw["agents"]).is_absolute()):
            raise ValueError("principal agents must be an absolute directory path")
        # Models a request may select instead of the service default (same provider and endpoint).
        if "models" in raw and (not isinstance(raw["models"], list) or len(raw["models"]) > 16 or any(
                not isinstance(m, str) or not re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", m) for m in raw["models"])):
            raise ValueError("principal models are up to sixteen model identifiers")
        for field in ("memories", "skills"):
            if not isinstance(raw[field], list) or len(raw[field]) > 8:
                raise ValueError("principal memory and skill lists are bounded to eight names")
            for name in raw[field]:
                memory.name(name)
            if len(set(raw[field])) != len(raw[field]):
                raise ValueError("duplicate principal scope name")
        # An optional daily spending limit in USD.
        if "daily_cost_limit_usd" in raw and (not isinstance(raw["daily_cost_limit_usd"], str)
                                              or not re.fullmatch(r"\d{1,6}(\.\d{1,4})?", raw["daily_cost_limit_usd"])):
            raise ValueError("principal daily_cost_limit_usd is a decimal string such as \"10\"")
        # The memory profile the browser preselects (with permission to remember when the ceiling allows it).
        if "memory_default" in raw and raw["memory_default"] not in raw["memories"]:
            raise ValueError("principal memory_default must be one of its memories")
        if not isinstance(raw["workspace"], str) or not raw["workspace"]:
            raise ValueError("principal workspace must be a path string")
        workspace = Path(raw["workspace"]).resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("principal workspace must be a directory")
        # Delivery grants are selected/pinned separately. Adding a receiver does
        # not retroactively grant or invalidate an ordinary conversation's scope.
        principals[identity] = {key: value for key, value in raw.items() if key != "destinations"} | {"workspace": str(workspace)}
    return principals


def runtime_hash():
    base = Path(__file__).parent
    paths = sorted([*base.glob("*.py"), *base.glob("policies/*.fx")])
    import framex as core  # the pinned framex-core package (pyproject.toml)
    framex = Path(core.__file__).resolve().parent
    paths += [framex / name for name in ("__init__.py", "tools.py", "provider.py")]
    return digest({str(path.relative_to(base) if path.is_relative_to(base) else path.name + ":framex"):
                   hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})


def tables(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS service_meta (version TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS service_conversations (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, channel TEXT NOT NULL, tail TEXT, created REAL NOT NULL);
      -- Conversations the owner removed from the list.
      -- The journal stays: removing hides, it never deletes evidence.
      CREATE TABLE IF NOT EXISTS service_hidden (
        owner TEXT NOT NULL, conversation TEXT NOT NULL, hidden REAL NOT NULL, PRIMARY KEY(owner, conversation));
      CREATE TABLE IF NOT EXISTS service_messages (
        seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, owner TEXT NOT NULL, conversation TEXT NOT NULL,
        predecessor TEXT, delivery_key TEXT NOT NULL, payload TEXT NOT NULL, payload_hash TEXT NOT NULL,
        snapshot TEXT NOT NULL, state TEXT NOT NULL, stop_requested INTEGER NOT NULL,
        task TEXT, result TEXT, error TEXT, waiting TEXT, created REAL NOT NULL, UNIQUE(owner,delivery_key));
      CREATE TABLE IF NOT EXISTS service_attempts (
        id TEXT PRIMARY KEY, message TEXT NOT NULL, task TEXT NOT NULL, started REAL NOT NULL,
        finished REAL, outcome TEXT, error TEXT);
      CREATE TABLE IF NOT EXISTS service_events (
        seq INTEGER PRIMARY KEY, message TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL);
    """)
    row = db.execute("SELECT version FROM service_meta").fetchone()
    if row and row[0] != VERSION:
        raise ValueError("service schema requires an explicit migration")
    with db:
        db.execute("INSERT OR IGNORE INTO service_meta VALUES(?)", (VERSION,))


def uncertain(db, task):
    return bool(task and db.execute("SELECT 1 FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone())


def control(db, row, binary, *, compatible=True, workspace_clear=True, finished=False, prepare_failed=False, schedule_gate="ready"):
    snapshot = json.loads(row["snapshot"])
    parent = db.execute("SELECT state,task FROM service_messages WHERE id=?", (row["predecessor"],)).fetchone()
    result = json.loads(row["result"]) if row["result"] else {}
    fields = {"state": row["state"], "stop": bool(row["stop_requested"]), "compatible": compatible,
              "prepareFailed": prepare_failed, "workspaceClear": workspace_clear, "processFinished": finished,
              "uncertain": uncertain(db, row["task"]), "nativeStatus": result.get("status", "unavailable"), "scheduleGate": schedule_gate}
    source = snapshot["control_policy"] + "\njob[" + "; ".join(f"svc#{key} -> {literal(value)}" for key, value in fields.items()) + "].\n"
    source += (f'parent[svc#state -> {literal(parent["state"] if parent else "none")}; '
               f'svc#uncertain -> {literal(uncertain(db, parent["task"]) if parent else False)}].\n')
    with Client(binary, request_timeout=5) as client:
        client.load(source)
        values = client.query("job[svc#next -> ?State]").get("bindings", [])
        if len(values) > 1:
            raise ValueError("ambiguous native service transition")
        state = decode(values[0]["State"]) if values else None
        proof = client.explain(f'job[svc#next -> {literal(state)}]') if state else None
        waiting = sorted(decode(item["Reason"]) for item in client.query("job[svc#waiting -> ?Reason]").get("bindings", []))
    return state, {"program": source, "program_sha256": hashlib.sha256(source.encode()).hexdigest(), "proof": proof, "waiting": waiting}


def transition(db, row, state, evidence, kind="transition"):
    db.execute("UPDATE service_messages SET state=?,waiting=NULL WHERE id=? AND state=?", (state, row["id"], row["state"]))
    db.execute("INSERT INTO service_events(message,kind,payload,created) VALUES(?,?,?,?)", (
        row["id"], kind, encode({"from": row["state"], "to": state, "native": evidence}), time.time()))


OUTPUT_BYTES = 65536


def live_chunk(path, offset, budget):
    """(text, next offset, truncated) of at most `budget` bytes of JSON-encoded text from one spool, decoded
    as UTF-8 with replacement; None when the spool is gone (removed at the task end) or unreadable. The spool
    is opened without creating it, so a reader never recreates a removed spool."""
    from .spool import Spool
    try:
        spool = Spool(path, create=False)
    except (OSError, ValueError):
        return None
    try:
        limit = budget
        while True:
            value = spool.read(offset, limit)
            text = value["data"].decode("utf-8", "replace")
            excess = len(json.dumps(text, ensure_ascii=False).encode()) - 2 - budget
            if excess <= 0:
                return text, value["offset"], value["truncated"]
            if limit <= 1:
                return None  # not even one byte fits the remaining budget; the next request has a fresh one
            # Tag prefixes, replacement characters and escapes took the room. Output that expands more than
            # twofold (newlines, binary) would drive limit - excess below one, so halve instead: the read
            # always advances with a full budget and never stalls on the same offset.
            limit = limit - excess if limit - excess >= 1 else max(1, limit // 2)
    except (OSError, ValueError):
        return None
    finally:
        spool.close()


class Service:
    """One execution worker, concurrent HTTP control; local SQLite is authoritative."""
    def __init__(self, path, binary, config, *, fixtures=None, review_fixtures=None, queue_limit=32, clock=None):
        if type(queue_limit) is not int or not 1 <= queue_limit <= 64:
            raise ValueError("queue limit must be 1..64")
        self.path = Path(path).resolve()
        self.binary = Path(binary).resolve(strict=True)
        self.principals = load_principals(config)
        self.owner = next(iter(self.principals))  # the one local user; every request acts in this scope
        self.destinations = {owner: delivery.destinations(raw.get("destinations", {})) for owner, raw in config.items()}
        if any(self.path.is_relative_to(Path(p["workspace"])) for p in self.principals.values()):
            raise ValueError("service database must be outside every principal workspace")
        self.fixtures = fixtures
        if fixtures is not None and not isinstance(fixtures, dict):
            raise ValueError("fixture set must map original requests to authored action lists")
        if review_fixtures is not None and (fixtures is None or not isinstance(review_fixtures, dict)):
            raise ValueError("review fixtures need authored parent fixtures and a request-to-response-list map")
        self.review_fixtures = review_fixtures or {}
        self.queue_limit = queue_limit
        self.clock = clock or (lambda: time.time_ns() // 1000)
        self.scheduler = schedules.Scheduler(self)
        self.delivery = delivery.Delivery(self)
        from .mcp_write_service import Writes
        self.writes = Writes(self)
        self.runtime_hash = runtime_hash()
        self.engine_hash = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lease = open(str(self.path) + ".lock", "a")
        try:
            fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lease.close()
            raise Conflict("another CLI run, service or surviving native worker owns this database") from None
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        self.wake = threading.Event()
        self.closing = threading.Event()
        self.worker = None
        try:
            with self.connect() as db:
                tables(db)
                schedules.install(db)
                delivery.install(db)
                from .mcp_write_service import install
                install(db)
            self.recover()
            self.delivery.recover()
        except BaseException:
            os.close(self.read_fd)
            os.close(self.write_fd)
            self.lease.close()
            raise

    @contextmanager
    def connect(self):
        db = database(self.path)
        try:
            yield db
        finally:
            db.close()

    def transition(self, db, row, state, evidence, kind="transition"):
        transition(db, row, state, evidence, kind)
        # Final result and any notification are one transaction. Recovery repeats
        # the same operation only if that transaction did not commit.
        self.scheduler.complete(db, row["id"], state)

    def compatible(self, owner, snapshot, current_runtime, current_engine):
        current = self.principals.get(owner)
        return (current is not None and digest(current) == snapshot["authority_hash"] and
                snapshot["runtime_hash"] == self.runtime_hash == current_runtime and
                snapshot["engine_hash"] == self.engine_hash == current_engine)

    def owned(self, db, owner, message):
        row = db.execute("SELECT * FROM service_messages WHERE id=? AND owner=?", (message, owner)).fetchone()
        if row is None:
            raise NotFound("unknown message")
        return row

    def options(self, owner, raw):
        defaults = {"allow_write": False, "allow_memory_write": False, "memory_profile": None,
                    "memory_keys": None, "skill_names": None, "steps": 12, "token_limit": None, "timeout": 180,
                    "allow_delegation": False, "allow_edit": False, "web_sources": [], "allow_search": False, "search_optional": False, "mcp_optional": False,
                    "require_citations": False, "allow_retrieval": False, "allow_session_retrieval": False, "allow_mcp": False,
                    "allow_internet": False, "allow_mcp_write": False, "allow_commands": None, "model": None}
        if not isinstance(raw, dict) or set(raw) - set(defaults):
            raise ValueError("unsupported request options")
        values = defaults | raw
        scope = self.principals[owner]
        if type(values["allow_mcp_write"]) is not bool:
            raise ValueError("external draft preparation requires an explicit boolean")
        if values["allow_mcp_write"]:
            if not scope.get("mcp_writes"):
                raise PermissionError("external write preparation is outside this principal's scope")
            from .mcp_write import validate
            values["mcp_write_binding"] = validate(scope["mcp_writes"])
        if type(values["allow_mcp"]) is not bool:
            raise ValueError("MCP permission must be an explicit boolean")
        if values["allow_mcp"]:
            if not scope.get("mcp"):
                raise PermissionError("MCP is outside this principal's registered scope")
            from . import mcp
            values["mcp_binding"] = mcp.validate(scope["mcp"], check_files=True)
        if type(values["allow_internet"]) is not bool:
            raise ValueError("Internet permission must be an explicit boolean")
        if values["allow_internet"]:
            if not scope.get("mcp_internet"):
                raise PermissionError("Internet search is outside this principal's registered scope")
            from . import mcp
            binding = {"version": mcp.HTTP_VERSION, "servers": [
                *values.get("mcp_binding", {}).get("servers", []), *scope["mcp_internet"]["servers"]]}
            values["mcp_binding"] = mcp.validate(binding, check_files=True)
        if type(values["mcp_optional"]) is not bool or values["mcp_optional"] and not values["allow_mcp"]:
            raise ValueError("optional MCP needs allow_mcp")
        if type(values["search_optional"]) is not bool or values["search_optional"] and not values["allow_search"]:
            raise ValueError("optional search needs allow_search")
        if type(values["allow_search"]) is not bool:
            raise ValueError("search permission must be an explicit boolean")
        if values["allow_search"]:
            if scope.get("search_provider") is None:
                raise PermissionError("search is outside this principal's scope")
            values["search_config"] = dict(scope["search_provider"])
        selected = values["web_sources"]
        if (not isinstance(selected, list) or len(selected) > 4 or any(not isinstance(name, str) for name in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError("select up to four distinct registered web source names")
        if any(name not in scope.get("web_sources", {}) for name in selected):
            raise PermissionError("web source is outside this principal's scope")
        values["web_sources"] = {name: scope["web_sources"][name] for name in selected}
        if type(values["require_citations"]) is not bool or values["require_citations"] and not (selected or values["allow_search"]):
            raise ValueError("citation checking requires an explicit boolean and selected web sources or search")
        for flag in ("allow_write", "allow_memory_write", "allow_delegation", "allow_edit", "allow_retrieval", "allow_session_retrieval"):
            if type(values[flag]) is not bool:
                raise ValueError("permissions must be explicit booleans")
            if values[flag] and not scope.get(flag, False):
                raise PermissionError("requested permission exceeds this principal's ceiling")
        if type(values["steps"]) is not int or not 3 <= values["steps"] <= 32:
            raise ValueError("steps must be 3..32")
        if type(values["timeout"]) is not int or not 1 <= values["timeout"] <= 3600:
            raise ValueError("timeout must be 1..3600")
        if values["token_limit"] is not None and (type(values["token_limit"]) is not int or values["token_limit"] <= 0):
            raise ValueError("token limit must be positive")
        if values["memory_profile"] is not None and values["memory_profile"] not in scope["memories"]:
            raise PermissionError("memory profile is outside this principal's scope")
        if values["memory_profile"] is None and (values["memory_keys"] is not None or values["allow_memory_write"]):
            raise ValueError("memory options require an explicit profile")
        if values["memory_keys"] is not None:
            if not isinstance(values["memory_keys"], list) or not 1 <= len(values["memory_keys"]) <= 8:
                raise ValueError("select 1..8 memory keys")
            for key in values["memory_keys"]:
                memory.name(key)
        if values["model"] is not None and values["model"] not in scope.get("models", []):
            raise PermissionError("this model is not among the models allowed for this account")
        chosen = values["allow_commands"]
        if chosen is not None:
            if (not isinstance(chosen, list) or not 1 <= len(chosen) <= 16 or len(set(chosen)) != len(chosen)
                    or any(not isinstance(n, str) for n in chosen)):
                raise ValueError("select 1..16 distinct command names")
            if any(n not in scope.get("commands", []) for n in chosen):
                raise PermissionError("command is outside this principal's scope")
        names = values["skill_names"]
        if names is not None and (not isinstance(names, list) or any(not isinstance(n, str) or n not in scope["skills"] for n in names)):
            raise PermissionError("skill names are outside this principal's scope")
        return values

    def submit(self, owner, payload):
        if self.closing.is_set():
            raise Conflict("service is shutting down")
        if not isinstance(payload, dict) or set(payload) - {"idempotency_key", "request", "conversation", "after", "options"}:
            raise ValueError("unsupported message fields")
        key = token_id(payload.get("idempotency_key"))
        request = request_text(payload.get("request"))
        fingerprint = digest(payload)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.closing.is_set():
                raise Conflict("service is shutting down")
            previous = db.execute("SELECT * FROM service_messages WHERE owner=? AND delivery_key=?", (owner, key)).fetchone()
            if previous:
                if previous["payload_hash"] != fingerprint:
                    raise Conflict("idempotency key was already used for a different request")
                return {"message": previous["id"], "conversation": previous["conversation"], "duplicate": True}
            if db.execute("SELECT COUNT(*) FROM service_messages WHERE state IN ('queued','running','needs_resolution')").fetchone()[0] >= self.queue_limit:
                raise Conflict("durable queue is full")
            self.check_budget(db, owner)
            snapshot = self.snapshot(db, owner, request, payload.get("options", {}))
            result = self.enqueue(db, owner, payload, snapshot)
            db.commit()
        self.wake.set()
        return result

    def spent_today(self, db, owner):
        """USD of the owner's tasks started since midnight in Zurich, as the chat cards show them (reported usage)."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        midnight = datetime.now(ZoneInfo("Europe/Zurich")).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        tasks = {r[0] for r in db.execute("""SELECT a.task FROM service_attempts a JOIN service_messages m ON m.id=a.message
                                             WHERE m.owner=? AND a.started>=?""", (owner, midnight))}
        return sum(float((usage(db, task) or {}).get("usd") or 0) for task in tasks)

    def check_budget(self, db, owner):
        """The daily limit is checked before a request is accepted and again before a task starts (scheduled
        runs too). A task already running finishes, so one task can go past the limit by its own cost."""
        limit = self.principals[owner].get("daily_cost_limit_usd")
        if limit is None:
            return
        spent = self.spent_today(db, owner)
        if spent >= float(limit):
            raise PermissionError(f"daily cost limit reached: {spent:.2f} of {limit} USD today; it resets at midnight (Zurich)")

    def admission_available(self, db, owner):
        """Host capacity observation, also supplied to the native timer policy."""
        return True

    def schedule_snapshot(self, db, owner, payload, calendar):
        if payload.get("options", {}).get("allow_mcp_write"):
            raise ValueError("external writes require an individually reviewed draft, not a calendar grant")
        return self.snapshot(db, owner, payload["request"], payload.get("options", {}))

    def snapshot(self, db, owner, request, raw_options):
        options = self.options(owner, raw_options)
        chosen_model = options.pop("model")
        if options["memory_profile"]:
            memory.bind(db, options["memory_profile"], options["memory_keys"], self.binary)
        binding = skills.bind(db, options["skill_names"])
        fixture = None
        if self.fixtures is not None:
            if request not in self.fixtures:
                raise ValueError("no authored proposal fixture for this request")
            fixture = self.fixtures[request]
            if not isinstance(fixture, list) or not fixture or len(encode(fixture).encode()) > 131072:
                raise ValueError("invalid or oversized authored fixture")
        review_fixture = self.review_fixtures.get(request) if options["allow_delegation"] else None
        delegation.bind(options["allow_delegation"], fixture is not None, review_fixture)
        snapshot = {"runtime_hash": self.runtime_hash, "engine_hash": self.engine_hash,
                "authority_hash": digest(self.principals[owner]), "workspace": self.principals[owner]["workspace"],
                "options": options, "skills": binding, "fixture": fixture, "review_fixture": review_fixture,
                "provider": None if fixture is not None else provider_for(chosen_model),
                "control_policy": POLICY.read_text()}
        from .conversation_context import VERSION as CONTEXT_VERSION
        snapshot["conversation_context_version"] = CONTEXT_VERSION
        if options["allow_session_retrieval"]:
            from .session_retrieval import bind
            snapshot["session_retrieval"] = bind(db, owner)
        return snapshot

    def enqueue(self, db, owner, payload, snapshot, *, channel="local-http"):
        """Insert only within the caller's admission transaction and capacity check."""
        conversation, predecessor = payload.get("conversation"), payload.get("after")
        if conversation is None:
            if predecessor is not None:
                raise ValueError("after requires an explicit conversation")
            conversation = uuid.uuid4().hex
            db.execute("INSERT INTO service_conversations VALUES(?,?,?,NULL,?)", (conversation, owner, channel, self.clock() / 1000000))
        else:
            token_id(conversation)
            row = db.execute("SELECT * FROM service_conversations WHERE id=? AND owner=?", (conversation, owner)).fetchone()
            if row is None:
                raise NotFound("unknown conversation")
            if row["tail"] != predecessor:
                raise Conflict("after must equal the current conversation tail")
            if db.execute("SELECT COUNT(*) FROM service_messages WHERE conversation=?", (conversation,)).fetchone()[0] >= 64:
                raise Conflict("conversation has reached its 64-message bound")
        identifier = uuid.uuid4().hex
        fingerprint = digest(payload)
        db.execute("""INSERT INTO service_messages(id,owner,conversation,predecessor,delivery_key,payload,payload_hash,
                   snapshot,state,stop_requested,created) VALUES(?,?,?,?,?,?,?,?, 'queued',0,?)""",
                   (identifier, owner, conversation, predecessor, payload["idempotency_key"], encode(payload), fingerprint, encode(snapshot), self.clock() / 1000000))
        db.execute("UPDATE service_conversations SET tail=? WHERE id=?", (identifier, conversation))
        db.execute("INSERT INTO service_events(message,kind,payload,created) VALUES(?,?,?,?)", (
            identifier, "accepted", encode({"owner": owner, "channel": channel, "payload_sha256": fingerprint}), time.time()))
        return {"message": identifier, "conversation": conversation, "duplicate": False}

    def status(self, owner, message):
        from .editing import summaries as checkpoints
        from .research import summaries as captures
        from .search import summaries as searches
        from .citations import summaries as citations
        from .steps import summarise
        with self.connect() as db:
            row = self.owned(db, owner, message)
            result = json.loads(row["result"]) if row["result"] else {}
            pending = [{"call": r["name"], "tool": json.loads(r["request"])["tool"]} for r in
                       db.execute("SELECT name,request FROM calls WHERE task=? AND reply IS NULL", (row["task"],))]
            latest = db.execute("SELECT payload FROM service_events WHERE message=? AND kind IN ('transition','recovered','reconciled') ORDER BY seq DESC LIMIT 1",
                                (message,)).fetchone()
            attempts = [dict(r) for r in db.execute("SELECT * FROM service_attempts WHERE message=? ORDER BY started", (message,))]
            return {"message": message, "conversation": row["conversation"], "after": row["predecessor"], "task": row["task"],
                    "execution_status": row["state"], "stop_requested": bool(row["stop_requested"]),
                    "workflow_status": result.get("status"), "answer": result.get("answer", ""), "error": row["error"],
                    "waiting_reasons": json.loads(row["waiting"]) if row["waiting"] else [],
                    "uncertain_calls": pending, "attempts": attempts, "delegations": delegation.summaries(db, row["task"]),
                    "checkpoints": checkpoints(db, row["task"]),
                    "web_captures": captures(db, row["task"]),
                    "web_searches": searches(db, row["task"]),
                    "citations": citations(db, row["task"]),
                    "control_evidence": json.loads(latest[0]) if latest else None,
                    "summary": summarise(db, row["task"])}

    def conversation(self, owner, identifier):
        with self.connect() as db:
            row = db.execute("SELECT * FROM service_conversations WHERE id=? AND owner=?", (identifier, owner)).fetchone()
            if row is None:
                raise NotFound("unknown conversation")
            messages = [dict(item) for item in db.execute("SELECT id,predecessor,task,state,stop_requested FROM service_messages WHERE conversation=? ORDER BY seq", (identifier,))]
            return {"conversation": identifier, "tail": row["tail"], "channel": row["channel"], "messages": messages}

    def ui_session(self, owner):
        scope = self.principals[owner]
        return {"principal": owner, "workspace": Path(scope["workspace"]).name,
                "permissions": {name: scope.get(name, False) for name in
                                ("allow_write", "allow_edit", "allow_delegation", "allow_memory_write")},
                "search_available": scope.get("search_provider") is not None,
                "web_sources": [{"name": name, "url": url} for name, url in scope.get("web_sources", {}).items()],
                "memories": scope["memories"], "memory_default": scope.get("memory_default"), "skills": scope["skills"], "commands": scope.get("commands", []),
                "models": scope.get("models", []), "default_model": os.environ.get("FRAMEX_MODEL", ""),
                "mcp_servers": [server["name"] for server in (scope.get("mcp") or {}).get("servers", [])],
                "authored_demo": self.fixtures is not None,
                **({"daily_cost_limit_usd": scope["daily_cost_limit_usd"]} if scope.get("daily_cost_limit_usd") else {})}

    def memories(self, owner):
        """The owner's memory profiles as the model sees them, with every proposal and the rules' decision."""
        from . import memory, dreamrag, memory_rules
        scope, listed = self.principals[owner], []
        with self.connect() as db:
            for name in scope["memories"]:
                try:
                    binding = memory.bind(db, name, None, self.binary)
                    view, evidence = memory.project(db, binding, self.binary)
                except ValueError as exc:
                    listed.append({"profile": name, "error": str(exc)})
                    continue
                folder = dreamrag.folder(db, name) if dreamrag.is_kind(binding.get("kind")) else None
                rag = dreamrag.is_kind(binding.get("kind"))
                listed.append({"profile": name, "kind": binding.get("kind", "classic"), "view": view,
                               "utterances": dreamrag.decisions(dreamrag.rows(db, name), evidence),
                               "files": str(folder) if folder else None,
                               # The memory in F-Logic: the view as facts and the program FrameX ran.
                               "flogic": ({"view.fx": dreamrag.view_source(view), **evidence["files"]} if rag
                                          else {"program.fx": evidence["program"]}),
                               # Rules the agent drafted (pending) and those the owner applied (memory_rules.py).
                               **({"rules": {"pending": memory_rules.listing(db, name), "approved": memory_rules.approved(
                                   json.loads(memory.profile_row(db, name, self.binary)["schema_json"])),
                                   "writable": bool(scope.get("allow_memory_write"))}} if rag else {})})
        return {"memories": listed, "default": scope.get("memory_default")}

    def memory_rule_change(self, owner, profile, payload):
        """The owner applies or rejects a rule the agent drafted, or removes an applied one (memory_rules.py)."""
        from . import memory_rules
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not change memory")
        with self.connect() as db:
            if isinstance(payload, dict) and set(payload) == {"proposal", "decision"} and all(
                    isinstance(payload[k], str) for k in payload):
                return memory_rules.decide(db, profile, payload["proposal"], payload["decision"], self.binary)
            if isinstance(payload, dict) and set(payload) == {"remove"} and isinstance(payload["remove"], str):
                return memory_rules.remove(db, profile, payload["remove"], self.binary)
        raise ValueError("send {\"proposal\": ID, \"decision\": \"apply\" or \"reject\"} or {\"remove\": NAME}")

    def memory_forget(self, owner, profile, payload):
        """Withdraw one utterance from a profile of the owner; its proposals stop counting. The record stays, unless
        purge is true: then the utterance's content is deleted too (memory.forget). source: uN, source_ or claim_ id."""
        from . import memory
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not change memory")
        if (not isinstance(payload, dict) or not {"source", "reason"} <= set(payload) <= {"source", "reason", "purge", "dry_run"}
                or not all(isinstance(payload[k], str) for k in ("source", "reason"))
                or not all(isinstance(payload.get(k, False), bool) for k in ("purge", "dry_run"))):
            raise ValueError("send {\"source\": ID, \"reason\": TEXT, \"purge\": BOOL (optional), \"dry_run\": BOOL (optional)}")
        with self.connect() as db:
            return memory.forget(db, profile, payload["source"], payload["reason"], self.binary,
                                 purge=payload.get("purge", False), dry_run=payload.get("dry_run", False))

    def memory_reset(self, owner, profile, payload):
        """Clean slate: withdraw every request of one of the owner's profiles (the record stays)."""
        from . import memory
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not change memory")
        if (not isinstance(payload, dict) or not {"reason"} <= set(payload) <= {"reason", "purge"}
                or not isinstance(payload["reason"], str) or not isinstance(payload.get("purge", False), bool)):
            raise ValueError("send {\"reason\": TEXT, \"purge\": BOOL (optional)}")
        with self.connect() as db:
            return memory.forget_all(db, profile, payload["reason"], self.binary, purge=payload.get("purge", False))

    def memory_ingest(self, owner, profile, payload):
        """Take a whole text into a DreamRAG profile: one model call proposes its facts, the rules decide each one.
        The owner's explicit action in the memory panel; it needs the principal's memory write ceiling."""
        from . import memory, dreamrag
        from .runtime import Refused
        import uuid
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not write memory")
        if not isinstance(payload, dict) or set(payload) != {"text"} or not isinstance(payload["text"], str):
            raise ValueError("send {\"text\": TEXT}")
        text = payload["text"].strip()
        if not text or len(text.encode()) > 16000:
            raise ValueError("the text must not be empty and may have at most 16000 UTF-8 bytes")
        provider = provider_for(None)
        with self.connect() as db:
            binding = memory.bind(db, profile, None, self.binary)
            if binding.get("kind") != dreamrag.KIND:
                raise ValueError("text import needs a DreamRAG profile")
            view, _ = memory.project(db, binding, self.binary)
            facts, reply = dreamrag.extract(provider, view, text)
            task = "ingest_" + uuid.uuid4().hex  # one utterance: the whole text
            results = []
            for n, fact in enumerate(facts):
                try:
                    result, _ = memory.remember(db, {"id": task, "goal": text}, f"ingest_{n}",
                                                memory.bind(db, profile, None, self.binary),
                                                {"key": fact["key"], "value": fact["value"], "quote": fact["quote"]},
                                                self.binary, about=fact["about"], basis=fact["basis"])
                    results.append(fact | {"accepted": result["accepted"], "reason": result["reason"]})
                except Refused as exc:
                    results.append(fact | {"accepted": False, "reason": str(exc)})
        return {"version": dreamrag.INGEST_VERSION, "model": provider.get("model"), "tokens": reply.tokens,
                "proposed": len(facts), "accepted": sum(r["accepted"] for r in results), "facts": results}

    def memory_dream(self, owner, profile, payload):
        """Dream now (the owner's explicit action in the memory panel): archive what the rules mark outdated or
        rejected and, with {"episodes": true}, let one model call per 40 requests propose episodes from the requests
        that hold no memory; the rules accept or reject each. Needs the principal's memory write ceiling."""
        from . import memory, dreamrag
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not write memory")
        if not isinstance(payload, dict) or not set(payload) <= {"episodes"} or type(payload.get("episodes", False)) is not bool:
            raise ValueError("send {\"episodes\": true|false}")
        with self.connect() as db:
            if not dreamrag.is_kind(memory.bind(db, profile, None, self.binary).get("kind")):
                raise ValueError("only a DreamRAG memory dreams")
            return dreamrag.dream(db, profile, self.binary, force=True,
                                  provider=provider_for(None) if payload.get("episodes") else None)

    def memory_ask(self, owner, profile, payload):
        """Ask the memory (System overview, part 2): interpretation, router, route; the answer with its trace."""
        from . import dreamrag_pipeline
        if profile not in self.principals[owner]["memories"]:
            raise NotFound("unknown memory profile")
        if not isinstance(payload, dict) or set(payload) != {"question"} or not isinstance(payload["question"], str):
            raise ValueError("send {\"question\": TEXT}")
        with self.connect() as db:
            return dreamrag_pipeline.answer(db, profile, payload["question"], self.binary, provider_for(None))

    def memory_message(self, owner, profile, payload):
        """A message for the memory (System overview, part 1): date, speaker, text; the extraction model proposes,
        the rules decide. Needs the principal's memory write ceiling."""
        from . import dreamrag_pipeline
        scope = self.principals[owner]
        if profile not in scope["memories"]:
            raise NotFound("unknown memory profile")
        if not scope.get("allow_memory_write"):
            raise PermissionError("this account may not write memory")
        if not isinstance(payload, dict) or "text" not in payload or not set(payload) <= {"text", "speaker", "date"} \
                or not all(isinstance(v, str) for v in payload.values()):
            raise ValueError("send {\"text\": TEXT, \"speaker\": NAME, \"date\": YYYY-MM-DD} (speaker and date optional)")
        with self.connect() as db:
            return dreamrag_pipeline.remember_message(db, profile, payload["text"], self.binary, provider_for(None),
                                                      speaker=payload.get("speaker") or "me", said=payload.get("date") or None)

    def rules_root(self, owner):
        root = self.principals[owner].get("rules")
        if not root:
            raise PermissionError("no rule files are registered for this principal")
        workspace = Path(self.principals[owner]["workspace"])
        if Path(root).resolve().is_relative_to(workspace) or workspace.is_relative_to(Path(root).resolve()):
            raise PermissionError("rule files must lie outside the agent's workspace")
        return root

    def rules(self, owner):
        from . import rule_editor, agent_specs
        root = self.principals[owner].get("rules")
        listing = rule_editor.listing(self.rules_root(owner)) if root else {"rules": []}
        # Rules belong to an application; agents only refer to them. Show who uses each file.
        specs = agent_specs.load(self.principals[owner]["agents"]) if self.principals[owner].get("agents") else []
        for item in listing["rules"]:
            path = f"{item['application']}/{item['name']}.fx"
            item["used_by"] = [spec.get("title", spec["name"]) for spec in specs if path in spec.get("rules", [])]
        return listing

    def rules_change(self, owner, name, payload):
        """Change one rule file: {"param", "op", "value", "sha256"} or {"text", "sha256"}; checked and tested first."""
        from . import rule_editor
        try:
            path = rule_editor.find(self.rules_root(owner), name)
        except LookupError as exc:
            raise NotFound(str(exc)) from None
        if not isinstance(payload, dict) or not isinstance(payload.get("sha256"), str):
            raise ValueError("send the sha256 of the rules you edited")
        if set(payload) == {"text", "sha256"} and isinstance(payload["text"], str):
            return rule_editor.install(path, payload["text"], str(self.binary), payload["sha256"])
        if set(payload) == {"param", "op", "value", "sha256"} and all(isinstance(payload[k], str) for k in ("param", "op", "value")):
            try:
                return rule_editor.change_param(path, payload["param"], payload["op"], payload["value"], str(self.binary), payload["sha256"])
            except LookupError as exc:
                raise ValueError(str(exc)) from None
        raise ValueError("send either text and sha256, or param, op, value and sha256")

    def agents(self, owner):
        """The owner's agent specifications with their measured runs (agent_specs.py)."""
        from . import agent_specs
        root = self.principals[owner].get("agents")
        if not root:
            return {"agents": [], "measurements": None}
        with self.connect() as db:
            listed = [spec | {"stats": agent_specs.stats(db, owner, spec["name"])} for spec in agent_specs.load(root)]
            # What each tool does, from its registered descriptor (latest version).
            names = sorted({n for spec in listed for n in spec.get("options", {}).get("allow_commands") or []})
            tools = {}
            for name in names:
                try:
                    row = db.execute("SELECT descriptor FROM command_versions WHERE name=? ORDER BY version DESC LIMIT 1", (name,)).fetchone()
                except sqlite3.Error:
                    row = None
                if row:
                    tools[name] = json.loads(row[0]).get("description", "")
            for spec in listed:
                spec["tools"] = {n: tools.get(n, "") for n in spec.get("options", {}).get("allow_commands") or []}
        # The owner's card order (a display preference, stored beside the specifications).
        try:
            view = json.loads((Path(root) / "_order.json").read_text())
        except (OSError, ValueError):
            view = {}
        view = {"order": view} if isinstance(view, list) else view if isinstance(view, dict) else {}
        order, collapsed = view.get("order", []), set(view.get("collapsed", []) if isinstance(view.get("collapsed"), list) else [])
        for spec in listed:
            spec["collapsed"] = spec["name"] in collapsed
        if isinstance(order, list):
            rank = {name: i for i, name in enumerate(order) if isinstance(name, str)}
            listed.sort(key=lambda spec: rank.get(spec["name"], len(rank)))
        extra = Path(root) / "_measurements.json"
        try:
            measurements = json.loads(extra.read_text()) if extra.is_file() and extra.stat().st_size < 65536 else None
        except ValueError:
            measurements = None
        return {"agents": listed, "measurements": measurements}

    def order_agents(self, owner, order, collapsed=()):
        """Store the card order the owner chose; only names of existing specifications."""
        from . import agent_specs
        root = self.principals[owner].get("agents")
        if not root:
            raise PermissionError("no agent specifications are registered for this principal")
        names = {spec["name"] for spec in agent_specs.load(root)}
        if any(not isinstance(value, list) or len(value) > 64 or any(not isinstance(n, str) or n not in names for n in value)
               for value in (order, list(collapsed))):
            raise ValueError("order and collapsed list the names of existing agents")
        # Drags can send several saves at once: each writes its own temporary file and replaces the
        # target under a lock, so the last save wins and none fails on another's temporary file.
        target = Path(root) / "_order.json"
        with ORDER_LOCK:
            fd, temp = tempfile.mkstemp(prefix="_order.", suffix=".tmp", dir=root)
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps({"order": order, "collapsed": list(collapsed)}))
            Path(temp).replace(target)
        return {"order": order, "collapsed": list(collapsed)}

    def retitle_agent(self, owner, name, title):
        """Change the displayed title of a specification (its file name and runs stay)."""
        from . import agent_specs
        root = self.principals[owner].get("agents")
        if not root or name not in {spec["name"] for spec in agent_specs.load(root)}:
            raise NotFound("unknown agent")
        title = title.strip() if isinstance(title, str) else ""
        if not 1 <= len(title) <= 120 or any(c in title for c in "\n\r\t"):
            raise ValueError("title: 1 to 120 characters on one line")
        path = Path(root) / f"{name}.json"
        with ORDER_LOCK:
            spec = json.loads(path.read_text())
            spec["title"] = title
            fd, temp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=root)
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(spec, indent=2, ensure_ascii=False) + "\n")
            Path(temp).replace(path)
        return {"name": name, "title": title}

    def delete_agent(self, owner, name):
        """Remove a specification from the list: the file moves to agents/_deleted/ (restorable by the
        operator); recorded runs and their conversations stay."""
        from . import agent_specs
        root = self.principals[owner].get("agents")
        if not root or name not in {spec["name"] for spec in agent_specs.load(root)}:
            raise NotFound("unknown agent")
        with ORDER_LOCK:
            archive = Path(root) / "_deleted"
            archive.mkdir(exist_ok=True)
            target = archive / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.json"
            (Path(root) / f"{name}.json").replace(target)
        return {"name": name, "deleted": True, "kept_as": str(target)}

    def run_agent(self, owner, name, model=None):
        """Run a spec now: an ordinary message, admitted like any other request."""
        from . import agent_specs
        root = self.principals[owner].get("agents")
        spec = next((s for s in agent_specs.load(root) if s["name"] == name), None) if root else None
        if spec is None:
            raise NotFound("unknown agent")
        if model and model not in self.principals[owner].get("models", []):
            raise PermissionError(f"Das Modell {model} ist für dieses Konto nicht freigegeben; "
                                  "der Betrieb kann es in service.json unter models eintragen. Es wurde nichts gestartet.")
        try:
            message = agent_specs.message(spec)
            if model:
                message["options"]["model"] = model
            return self.submit(owner, message)
        except PermissionError as exc:
            missing = agent_specs.missing(spec, self.principals[owner])
            raise PermissionError(
                f"Der Agent «{spec.get('title', name)}» braucht " + (", ".join(missing) if missing else "ein Recht")
                + ", das dieses Konto nicht hat. Der Betrieb kann es in service.json freigeben; "
                f"es wurde nichts gestartet. ({exc})") from None

    def ui_conversations(self, owner, before=None):
        if before is not None and (type(before) is not int or not 0 < before < 2**63):
            raise ValueError("invalid conversation page cursor")
        with self.connect() as db:
            rows = db.execute("""SELECT c.id,c.channel,m.seq,m.state,
                (SELECT payload FROM service_messages first WHERE first.conversation=c.id ORDER BY first.seq LIMIT 1) AS initial,
                (SELECT delivery_key FROM service_messages first WHERE first.conversation=c.id ORDER BY first.seq LIMIT 1) AS initial_key
                FROM service_conversations c JOIN service_messages m ON m.id=c.tail
                WHERE c.owner=? AND (? IS NULL OR m.seq < ?)
                  AND NOT EXISTS (SELECT 1 FROM service_hidden h WHERE h.owner=c.owner AND h.conversation=c.id)
                ORDER BY m.seq DESC LIMIT 33""", (owner, before, before)).fetchall()
            # A conversation started by "Jetzt ausführen" is titled by its agent, not by the agent's long request.
            from . import agent_specs
            root = self.principals[owner].get("agents")
            titles = {spec["name"]: spec.get("title", spec["name"]) for spec in agent_specs.load(root)} if root else {}

            def title(row):
                match = re.fullmatch(r"spec-([a-z][a-z0-9-]{0,47})-[0-9a-f]{16}", row["initial_key"] or "")
                if match and match[1] in titles:
                    return "Agent: " + titles[match[1]][:110]
                return json.loads(row["initial"])["request"][:120]
            return {"conversations": [{"conversation": row["id"], "channel": row["channel"], "execution_status": row["state"],
                    "title": title(row)} for row in rows[:32]],
                    "next_before": rows[31]["seq"] if len(rows) > 32 else None}

    def hide_conversation(self, owner, identifier, hidden=True):
        """Remove a conversation from the owner's list, or bring it back. Nothing is deleted."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM service_conversations WHERE id=? AND owner=?", (identifier, owner)).fetchone() is None:
                raise NotFound("unknown conversation")
            if hidden and db.execute("SELECT 1 FROM service_messages WHERE conversation=? AND state IN "
                                     "('queued','running','needs_resolution')", (identifier,)).fetchone():
                raise Conflict("Dieses Gespräch läuft noch oder braucht eine Klärung; es kann erst danach entfernt werden.")
            if hidden:
                db.execute("INSERT OR IGNORE INTO service_hidden VALUES(?,?,?)", (owner, identifier, time.time()))
            else:
                db.execute("DELETE FROM service_hidden WHERE owner=? AND conversation=?", (owner, identifier))
            db.commit()
        return {"conversation": identifier, "hidden": hidden}

    def ui_message(self, owner, identifier):
        # Read one complete message at a time. A 64-message conversation can
        # exceed the HTTP bound; never replace full answers with silent excerpts.
        with self.connect() as db:
            row = self.owned(db, owner, identifier)
            payload = json.loads(row["payload"])
            result = json.loads(row["result"]) if row["result"] else {}
            return {"message": row["id"], "conversation": row["conversation"], "task": row["task"],
                    "request": payload["request"], "options": payload.get("options", {}), "created": row["created"],
                    "execution_status": row["state"], "workflow_status": result.get("status"),
                    "answer": result.get("answer", ""), "error": row["error"],
                    "stop_requested": bool(row["stop_requested"]), "uncertain": uncertain(db, row["task"]),
                    "waiting_reasons": json.loads(row["waiting"]) if row["waiting"] else [],
                    "usage": usage(db, row["task"])}

    def output(self, owner, task, offsets):
        """Live view of one owned task: new spool output per source since the given absolute offsets
        ({label: offset}; a missing label starts at 0, unknown labels are ignored), at most OUTPUT_BYTES of
        JSON-encoded text per request. Another owner's task is unknown, not forbidden."""
        if (not isinstance(offsets, dict) or len(offsets) > 64
                or any(not isinstance(k, str) or len(k) > 200 or type(v) is not int or not 0 <= v < 2**63
                       for k, v in offsets.items())):
            raise ValueError("invalid output offsets")
        from .commands import live_sources
        with self.connect() as db:
            row = db.execute("SELECT state FROM service_messages WHERE task=? AND owner=?", (task, owner)).fetchone()
            if row is None:
                raise NotFound("unknown task")
            sources = live_sources(db, task)
        chunks, budget = [], OUTPUT_BYTES
        for source, path in sources:
            chunk = live_chunk(path, offsets.get(source, 0), budget) if budget > 0 else None
            if chunk is None:
                continue
            text, offset, truncated = chunk
            if text or truncated:
                chunks.append({"source": source, "data": text, "offset": offset, "truncated": truncated})
                budget -= len(json.dumps(text, ensure_ascii=False).encode()) - 2
        return {"chunks": chunks, "running": row["state"] == "running"}

    def stop(self, owner, message):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = self.stop_in(db, owner, message, "Authenticated service stop")
            db.commit()
        self.wake.set()
        return result

    def stop_in(self, db, owner, message, reason):
        row = self.owned(db, owner, message)
        if row["state"] in TERMINAL:
            return {"message": message, "already_terminal": True}
        if not row["stop_requested"]:
            db.execute("UPDATE service_messages SET stop_requested=1 WHERE id=?", (message,))
            if row["task"]:
                stop_task(db, row["task"], reason)
                if row["state"] != "running":
                    # No host of this service runs the task now: rows still running belong to a dead host.
                    processes.mark_lost(db, row["task"])
            db.execute("INSERT INTO service_events(message,kind,payload,created) VALUES(?,?,?,?)", (
                message, "stop_requested", encode({"owner": owner}), time.time()))
        row = self.owned(db, owner, message)
        next_state, evidence = control(db, row, self.binary)
        if next_state:
            self.transition(db, row, next_state, evidence)
        return {"message": message, "stop_requested": True,
                "scope": "no new action intents after the stop commit; already admitted effects may be uncertain"}

    def recover(self):
        from .research import interrupt as interrupt_research
        from .search import interrupt as interrupt_search
        from .citations import interrupt as interrupt_citations
        # The inherited database lease excludes any surviving native/host process.
        # Never rerun a recorded execution attempt after a supervisor crash.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for old in db.execute("SELECT * FROM service_messages WHERE state='running'").fetchall():
                if old["task"]:
                    stop_task(db, old["task"], "Service execution was interrupted")
                    # The lease excludes a surviving host: its background processes are gone with it.
                    processes.mark_lost(db, old["task"])
                    delegation.interrupt(db, old["task"], self.binary)
                    interrupt_research(db, old["task"], self.binary)
                    interrupt_search(db, old["task"], self.binary)
                    interrupt_citations(db, old["task"], self.binary)
                db.execute("UPDATE service_messages SET stop_requested=1,error=? WHERE id=?", ("Supervisor interrupted; inspect retained execution evidence", old["id"]))
                row = db.execute("SELECT * FROM service_messages WHERE id=?", (old["id"],)).fetchone()
                state, evidence = control(db, row, self.binary, finished=True)
                self.transition(db, row, state, evidence, "recovered")
                db.execute("UPDATE service_attempts SET finished=?,outcome=?,error=? WHERE message=? AND finished IS NULL",
                           (time.time(), state, "supervisor_interrupted", row["id"]))
            for row in db.execute("SELECT * FROM service_messages WHERE state='needs_resolution'").fetchall():
                state, evidence = control(db, row, self.binary)
                if state:
                    self.transition(db, row, state, evidence, "reconciled")
            db.commit()

    def workspace_clear(self, db, workspace):
        path = Path(workspace)
        for row in db.execute("SELECT DISTINCT t.workspace FROM tasks t JOIN calls c ON t.id=c.task WHERE c.reply IS NULL"):
            other = Path(row[0]).resolve()
            if path.is_relative_to(other) or other.is_relative_to(path):
                return False
        return True

    def task_request(self, db, row, snapshot):
        """Transport extension point for explicitly selected, pinned inputs."""
        return json.loads(row["payload"])["request"]

    def claim(self):
        if self.closing.is_set():
            return None
        current_runtime = runtime_hash()
        current_engine = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.scheduler.tick(db, current_runtime, current_engine)
            for row in db.execute("SELECT * FROM service_messages WHERE state='queued' ORDER BY seq").fetchall():
                snapshot = json.loads(row["snapshot"])
                compatible = self.compatible(row["owner"], snapshot, current_runtime, current_engine)
                gate, gate_evidence = self.scheduler.gate(db, row["id"])
                state, evidence = control(db, row, self.binary, compatible=compatible,
                                          workspace_clear=self.workspace_clear(db, snapshot["workspace"]), schedule_gate=gate)
                if gate_evidence:
                    evidence["schedule"] = gate_evidence
                if state != "running":
                    if state:
                        self.transition(db, row, state, evidence)
                        db.execute("UPDATE service_messages SET error=? WHERE id=?", ("Nicht ausgeführt: Der Dienst wurde neu gestartet oder seine Einstellungen haben sich geändert, während der Auftrag wartete. FrameX führt wartende Aufträge nicht unter geänderten Bedingungen aus. Bitte den Auftrag erneut senden." if state == "rejected" else None, row["id"]))
                    elif row["waiting"] != encode(evidence["waiting"]):
                        db.execute("UPDATE service_messages SET waiting=? WHERE id=?", (encode(evidence["waiting"]), row["id"]))
                        db.execute("INSERT INTO service_events(message,kind,payload,created) VALUES(?,?,?,?)", (
                            row["id"], "waiting", encode(evidence), time.time()))
                    continue
                history, parent = [], None
                for previous in db.execute("SELECT * FROM service_messages WHERE conversation=? AND seq<? ORDER BY seq", (row["conversation"], row["seq"])):
                    history.append({"role": "user", "text": json.loads(previous["payload"])["request"]})
                    outcome = json.loads(previous["result"]) if previous["result"] else {"status": "execution_" + previous["state"], "answer": ""}
                    history.append({"role": "assistant", "text": outcome | {"execution_status": previous["state"]}})
                    parent = previous["task"] or parent
                options = snapshot["options"].copy()
                timeout = options.pop("timeout")
                if options.get("allow_session_retrieval"):
                    options["session_binding"] = {"message": row["id"], "selection": snapshot["session_retrieval"]}
                # A savepoint preserves the queue while rolling back a failed
                # task preparation, including any inserted task/event rows.
                db.execute("SAVEPOINT prepare_message")
                try:
                    self.check_budget(db, row["owner"])
                    if snapshot.get("external_write_execution"):
                        from .mcp_write import create_execution
                        task = create_execution(db, self.binary, snapshot["workspace"], snapshot["external_write_execution"])
                    else:
                        if snapshot.get("conversation_context_version"):
                            from .conversation_context import VERSION as CONTEXT_VERSION, build
                            if snapshot["conversation_context_version"] != CONTEXT_VERSION:
                                raise ValueError("unsupported conversation context version")
                            history, options["history_binding"] = build(db, row["owner"], row["conversation"], row["seq"], self.binary)
                        task = create_assistant(db, self.task_request(db, row, snapshot), self.binary, snapshot["workspace"],
                            **options, fixture=snapshot["fixture"], provider_config=snapshot["provider"],
                            skill_binding=snapshot["skills"], parent=parent, history=history, trigger=snapshot.get("trigger"),
                            review_fixture=snapshot.get("review_fixture"))
                except Exception as exc:
                    db.execute("ROLLBACK TO prepare_message")
                    db.execute("RELEASE prepare_message")
                    state, evidence = control(db, row, self.binary, prepare_failed=True)
                    self.transition(db, row, state, evidence)
                    db.execute("UPDATE service_messages SET error=? WHERE id=?", (str(exc)[:1024], row["id"]))
                    continue
                # Preparation itself can cross a deadline. Recheck native timer
                # eligibility before committing a task/attempt, then discard only
                # the unexecuted preparation if the window closed or moved back.
                if snapshot.get("trigger"):
                    gate, gate_evidence = self.scheduler.gate(db, row["id"])
                    evidence["schedule"] = gate_evidence
                    if gate != "ready":
                        db.execute("ROLLBACK TO prepare_message")
                        db.execute("RELEASE prepare_message")
                        state, evidence = control(db, row, self.binary, schedule_gate=gate)
                        evidence["schedule"] = gate_evidence
                        if state:
                            self.transition(db, row, state, evidence)
                        else:
                            db.execute("UPDATE service_messages SET waiting=? WHERE id=?", (encode(evidence["waiting"]), row["id"]))
                            db.execute("INSERT INTO service_events(message,kind,payload,created) VALUES(?,?,?,?)", (
                                row["id"], "waiting", encode(evidence), time.time()))
                        continue
                db.execute("RELEASE prepare_message")
                attempt = uuid.uuid4().hex
                db.execute("UPDATE service_messages SET task=? WHERE id=?", (task, row["id"]))
                db.execute("INSERT INTO service_attempts VALUES(?,?,?,?,NULL,NULL,NULL)", (attempt, row["id"], task, time.time()))
                self.transition(db, row, "running", evidence)
                db.commit()
                return row["id"], task, attempt, options["steps"], timeout
            db.commit()
        return None

    def work_once(self):
        claimed = self.claim()
        if claimed is None:
            return False
        message, task, attempt, steps, timeout = claimed
        failure = None
        try:
            with self.connect() as db:
                run(db, self.path, task, self.binary, steps * 5 + 1, timeout,
                    lifeline_fd=self.read_fd, lease_fd=self.lease.fileno())
        except Exception as exc:
            failure = type(exc).__name__
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Native result evidence can exist even if later directory cleanup failed.
            recorded = db.execute("SELECT payload FROM events WHERE task=? AND kind='assistant_result' ORDER BY seq DESC LIMIT 1", (task,)).fetchone()
            outcome = json.loads(recorded[0]) if recorded else None
            db.execute("UPDATE service_messages SET result=?,error=? WHERE id=?", (encode(outcome) if outcome else None, failure, message))
            row = db.execute("SELECT * FROM service_messages WHERE id=?", (message,)).fetchone()
            state, evidence = control(db, row, self.binary, finished=True)
            self.transition(db, row, state, evidence)
            db.execute("UPDATE service_attempts SET finished=?,outcome=?,error=? WHERE id=?", (time.time(), state, failure, attempt))
            if state in {"needs_resolution", "stopped", "failed"}:
                stop_task(db, task, "Service attempt ended; any continuation is a new task")
            db.commit()
        return True

    def start(self):
        if self.worker is not None:
            raise ValueError("service worker already started")
        def loop():
            while not self.closing.is_set():
                self.wake.clear()
                try:
                    worked = self.work_once()
                except Exception:
                    # A finalization failure remains a durable running attempt.
                    # Refuse further dispatch until restart performs recovery.
                    self.closing.set()
                    break
                if not worked:
                    self.wake.wait(1)
        self.worker = threading.Thread(target=loop, name="praxis-service-worker")
        self.worker.start()
        self.delivery.start()

    def close(self):
        if self.lease.closed:
            return
        self.closing.set()
        self.wake.set()
        with self.connect() as db:
            with db:
                for row in db.execute("SELECT id,task FROM service_messages WHERE state='running'").fetchall():
                    db.execute("UPDATE service_messages SET stop_requested=1 WHERE id=?", (row["id"],))
                    stop_task(db, row["task"], "Service shutdown")
        if self.worker:
            self.worker.join(timeout=10)
            if self.worker.is_alive():
                raise RuntimeError("worker cleanup is still running; database lease retained")
        self.delivery.close()
        os.close(self.write_fd)
        os.close(self.read_fd)
        self.lease.close()


ORDER_LOCK = threading.Lock()


def usage(db, task):
    """Model calls, tokens and cost of one task for the chat card (None before the task exists)."""
    if not task:
        return None
    from .steps import summarise
    s = summarise(db, task)
    return {key: s.get(key) for key in ("model_calls", "tokens", "usd", "models", "rules")}
