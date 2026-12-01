"""Bounded, literal comparisons of confirmed journal versions; no workspace reads."""
import difflib

from .runtime import digest


def compare(before, after):
    left, right = before.decode("utf-8").splitlines(keepends=True), after.decode("utf-8").splitlines(keepends=True)
    result = {"before_sha256": digest(before), "after_sha256": digest(after),
              "before_bytes": len(before), "after_bytes": len(after), "identical": before == after}
    # Bound the quadratic sequence matching work as well as the response size.
    if len(left) + len(right) > 4000 or len(left) * len(right) > 1000000:
        return result | {"state": "too_large", "diff": "", "complete": False}
    lines = list(difflib.unified_diff(left, right, fromfile="before", tofile="after", n=3))
    output, size = [], 0
    for line in lines:
        # Preserve the distinction between an empty line and a missing final newline.
        rendered = line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        if len(output) >= 500 or size + len(rendered.encode()) > 65536:
            break
        output.append(rendered)
        size += len(rendered.encode())
    return result | {"state": "available", "diff": "".join(output), "complete": len(output) == len(lines)}


def recorded_change(views, owner, message, identifier):
    from .service import Conflict
    context, records, _ = views.load(owner, message, identifier)
    views.project(records, proof=True)
    item, _, after = records[0]
    if not item["download_allowed"]:
        raise Conflict("no confirmed, hash-matched recorded version is available")
    before = b""
    if item["operation"] != "create":
        from .editing import confirmed
        with views.service.connect() as db:
            row = db.execute("SELECT * FROM file_checkpoints WHERE task=? AND call=?", (context["task"], item["call"])).fetchone()
            if not row or not confirmed(db, row) or digest(row["content"]) != row["before_sha256"] or row["after_sha256"] != item["sha256"]:
                raise Conflict("the recorded preimage cannot be verified")
            before = bytes(row["content"])
    return context | {"version": "praxis-recorded-change-1", "artifact": identifier,
                      "path": item["path"], "operation": item["operation"],
                      "before_exists": item["operation"] != "create", "receipt_origin": item["receipt_origin"],
                      "comparison": compare(before, after), "evidence": item["evidence"],
                      "scope": "Recorded before/after versions only; no current workspace read, mutation or completion claim."}
