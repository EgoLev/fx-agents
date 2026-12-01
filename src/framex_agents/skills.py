"""Immutable local guidance packages; eligibility and completion use FrameX."""
import hashlib
import json
from pathlib import Path
import re
import time

from framex import Client
from framex.tools import decode, literal

VERSION = "praxis-skills-1"
FORMAT = "praxis-skill-1"
POLICY = Path(__file__).parent / "policies/skills.fx"
CHECKS = {"source_read", "metadata_inspected"}


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value):
        raise ValueError("skill names must be lowercase identifiers of at most 48 characters")
    return value


def validate(descriptor, instructions):
    fields = {"format", "name", "version", "description", "requires", "completion_mode", "checks"}
    if not isinstance(descriptor, dict) or set(descriptor) != fields or descriptor["format"] != FORMAT:
        raise ValueError("unsupported skill manifest fields or format")
    identifier(descriptor["name"])
    version = descriptor["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}", version):
        raise ValueError("skill version must be three numeric components, each at most four digits")
    for field, text, bound in (("description", descriptor["description"], 512), ("instructions", instructions, 32768)):
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > bound:
            raise ValueError(f"skill {field} must be nonempty and at most {bound} UTF-8 bytes")
    required = descriptor["requires"]
    if (not isinstance(required, list) or len(required) > 8 or
            any(not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", item) for item in required) or
            len(set(required)) != len(required)):
        raise ValueError("skill requires must contain at most eight distinct capability names")
    checks = descriptor["checks"]
    if not isinstance(checks, list) or any(not isinstance(c, str) or c not in CHECKS for c in checks) or len(set(checks)) != len(checks):
        raise ValueError("unsupported or duplicate skill completion check")
    if descriptor["completion_mode"] not in ("answer", "files", "memory"):
        raise ValueError("skill completion mode must be answer, files or memory")
    payload = {"descriptor": descriptor, "instructions": instructions}
    return payload | {"sha256": fingerprint(payload)}


def tables(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS skill_versions (
        name TEXT NOT NULL, version TEXT NOT NULL, package TEXT NOT NULL,
        sha256 TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(name,version));
      CREATE TABLE IF NOT EXISTS skill_activations (
        seq INTEGER PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
        sha256 TEXT NOT NULL, created REAL NOT NULL);
    """)
    from .skill_learning import install
    install(db)


def register(db, directory):
    directory = Path(directory).resolve(strict=True)
    # Fixed filenames only. Packages cannot name imports, executable hooks or tools.
    def read(filename, bound):
        with (directory / filename).open("rb") as stream:
            value = stream.read(bound + 1)
        if len(value) > bound:
            raise ValueError(f"{filename} exceeds its byte bound")
        return value.decode("utf-8")
    package = validate(json.loads(read("skill.json", 16384)), read("GUIDE.md", 32768))
    desc = package["descriptor"]
    with db:
        old = db.execute("SELECT sha256 FROM skill_versions WHERE name=? AND version=?", (desc["name"], desc["version"])).fetchone()
        if old and old["sha256"] != package["sha256"]:
            raise ValueError("skill version is immutable; publish a new version")
        if not old:
            db.execute("INSERT INTO skill_versions VALUES(?,?,?,?,?)", (
                desc["name"], desc["version"], encode(package), package["sha256"], time.time()))
    return {"name": desc["name"], "version": desc["version"], "sha256": package["sha256"],
            "registered": True, "activation": "unchanged; use skill activate explicitly"}


def get(db, name, version):
    row = db.execute("SELECT * FROM skill_versions WHERE name=? AND version=?", (name, version)).fetchone()
    if row is None:
        raise ValueError("unknown skill version")
    package = json.loads(row["package"])
    if (validate(package["descriptor"], package["instructions"]) != package or package["sha256"] != row["sha256"]
            or package["descriptor"]["name"] != name or package["descriptor"]["version"] != version):
        raise ValueError("skill package fingerprint mismatch")
    return package


def activate(db, name, version):
    if db.execute("SELECT 1 FROM skill_candidates WHERE name=? AND version=?", (name, version)).fetchone():
        raise ValueError("learned candidates require skill promote with reviewed trials and exact version hashes")
    package = get(db, name, version)
    with db:
        latest = db.execute("SELECT * FROM skill_activations WHERE name=? ORDER BY seq DESC LIMIT 1", (name,)).fetchone()
        if latest is None or latest["version"] != version:
            db.execute("INSERT INTO skill_activations(name,version,sha256,created) VALUES(?,?,?,?)", (
                name, version, package["sha256"], time.time()))
    return {"name": name, "active_version": version, "sha256": package["sha256"], "scope": "new tasks only; grants no capabilities"}


def inventory(db):
    active = {row["name"]: row["version"] for row in db.execute("SELECT name,version FROM skill_activations ORDER BY seq")}
    return [{"name": row["name"], "version": row["version"], "sha256": row["sha256"],
             "active": active.get(row["name"]) == row["version"]}
            for row in db.execute("SELECT name,version,sha256 FROM skill_versions ORDER BY name,created")]


def bind(db, names):
    if names is None:
        names = []
    if not isinstance(names, list) or len(names) > 8:
        raise ValueError("select at most eight skills")
    for name in names:
        identifier(name)
    if len(set(names)) != len(names):
        raise ValueError("select each skill once")
    packages = []
    for name in sorted(names):
        active = db.execute("SELECT * FROM skill_activations WHERE name=? ORDER BY seq DESC LIMIT 1", (name,)).fetchone()
        if active is None:
            raise ValueError("skill has no activated version: " + name)
        package = get(db, name, active["version"])
        if package["sha256"] != active["sha256"]:
            raise ValueError("skill activation fingerprint mismatch")
        packages.append(package)
    policy = POLICY.read_text()
    return {"version": VERSION, "policy": policy, "policy_sha256": hashlib.sha256(policy.encode()).hexdigest(), "packages": packages}


def facts(binding, grants):
    if binding["version"] != VERSION or hashlib.sha256(binding["policy"].encode()).hexdigest() != binding["policy_sha256"]:
        raise ValueError("unsupported or changed skill policy binding")
    lines = [f'skillGrant{index}:skills#Grant[skills#capability -> {literal(capability)}].'
             for index, capability in enumerate(grants)]
    for index, package in enumerate(binding["packages"]):
        desc = package["descriptor"]
        if validate(desc, package["instructions"]) != package:
            raise ValueError("pinned skill fingerprint mismatch")
        obj = f"skill{index}"
        lines.append(f'{obj}:skills#Skill[skills#name -> {literal(desc["name"])}; skills#completionMode -> {literal(desc["completion_mode"])}].')
        for n, capability in enumerate(desc["requires"]):
            lines.append(f'{obj}requirement{n}:skills#Requirement[skills#skill -> {obj}; skills#capability -> {literal(capability)}].')
        for n, check in enumerate(desc["checks"]):
            lines.append(f'{obj}check{n}:skills#Check[skills#skill -> {obj}; skills#name -> {literal(check)}].')
    return "\n".join(lines) + "\n"


def selected(config, calls):
    packages = {p["descriptor"]["name"]: p for p in config["skills"]["packages"]}
    names = set()
    for call in calls:
        request = json.loads(call["request"])
        if request["tool"] != "_praxis_skill" or call["reply"] is None:
            continue
        reply = json.loads(call["reply"])
        if not reply["ok"]:
            continue
        package = packages.get(request["parameters"]["skill"])
        if package is None or reply["output"] != {"name": package["descriptor"]["name"],
                "version": package["descriptor"]["version"], "sha256": package["sha256"]}:
            raise ValueError("recorded skill selection does not match the pinned package")
        names.add(package["descriptor"]["name"])
    return names


def project(config, calls, contract, binary):
    binding = config["skills"]
    source = binding["policy"] + "\n" + facts(binding, config["capability_grants"])
    if contract is not None:
        source += f'skillsTask[skills#mode -> {literal(contract["mode"])}].\n'
    for index, call in enumerate(calls):
        if call["reply"] is None:
            continue
        request, reply = json.loads(call["request"]), json.loads(call["reply"])
        if request["tool"] not in {"_praxis_read", "_praxis_stat"}:
            continue
        source += (f'observation{index}:skills#Observation[skills#tool -> {literal(request["tool"])}; '
                   f'skills#succeeded -> {literal(reply["ok"])}].\n')
        source += (f'annotate observation{index}[skills#succeeded -> {literal(reply["ok"])}] '
                   f'source {literal(call["name"])} time {literal("receipt-order:" + str(index))}.\n')
    active = selected(config, calls)
    catalog, checks, proofs, eligibility_proofs = [], [], {}, {}
    with Client(binary) as client:
        client.load(source)
        def values(obj, slot):
            return [decode(r["Value"]) for r in client.query(f'{obj}[skills#{slot} -> ?Value]').get("bindings", [])]
        for index, package in enumerate(binding["packages"]):
            desc, obj = package["descriptor"], f"skill{index}"
            eligible = values(obj, "eligible") == [True]
            eligibility_proofs[desc["name"]] = client.explain(f'{obj}[skills#eligible -> {literal(eligible)}]')
            missing = sorted(values(obj, "missingCapability"))
            item = dict(desc, sha256=package["sha256"], eligible=eligible, missing_capabilities=missing,
                        mode_matches=None if contract is None else values(obj, "modeMatches") == [True])
            catalog.append(item)
            if desc["name"] in active:
                passed = values(obj, "auditPassed") == [True]
                checks.append({"skill": desc["name"], "version": desc["version"], "verified": passed,
                               "missing_capabilities": missing, "missing_checks": sorted(values(obj, "missingCheck")),
                               "required_mode": desc["completion_mode"], "actual_mode": (contract or {}).get("mode"),
                               "scope": "native capability, contract mode and recorded observation checks; not semantic quality"})
                proofs[desc["name"]] = client.explain(f'{obj}[skills#auditPassed -> {literal(passed)}]')
    context = {"status": "explicit task catalog", "catalog": catalog,
               "selected": [p["descriptor"] | {"sha256": p["sha256"], "instructions": p["instructions"],
                    "status": "operator-activated guidance; cannot grant capabilities or modify policy"}
                    for p in binding["packages"] if p["descriptor"]["name"] in active]}
    return context, checks, {"program": source, "program_sha256": hashlib.sha256(source.encode()).hexdigest(),
                            "proofs": proofs, "eligibility_proofs": eligibility_proofs}
