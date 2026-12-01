"""Facts for the FrameX gate: τ²-bench records and one proposed write call as F-Logic.

Field names stay those of τ²-bench, so a policy sentence maps to the data it talks
about. Python only transcribes and measures (hours since booking, counts); every
decision is a rule in rules/<domain>.fx. No τ²-bench import: the tests run without it.
"""
import json
import re
from datetime import datetime

NOW = re.compile(r"current time is (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})")


def policy_now(policy):
    """The fixed 'current time' a τ²-bench policy states, e.g. 2024-05-15 15:00:00."""
    match = NOW.search(policy)
    if not match:
        raise ValueError("the policy states no current time")
    return datetime.fromisoformat(f"{match.group(1)}T{match.group(2)}")


def name(*parts):
    """An object name from record identifiers: lower case, letters, digits and _."""
    text = "_".join(str(p) for p in parts)
    return re.sub(r"[^a-z0-9_]", "_", text.lower())


def value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v), ensure_ascii=False)


class Facts:
    """Collects frames and the multi-valued slots that need `closed slot`."""

    def __init__(self):
        self.lines = []
        self.closed = set()

    def frame(self, obj, cls, slots):
        parts = []
        for slot, v in slots.items():
            if v is None:
                continue
            if isinstance(v, set):
                self.closed.add(slot)
                if v:
                    parts.append(f"{slot} -> {{{', '.join(sorted(v))}}}")
            elif isinstance(v, Ref):
                parts.append(f"{slot} -> {v.obj}")
            else:
                parts.append(f"{slot} -> {value(v)}")
        body = f"[{'; '.join(parts)}]" if parts else ""
        self.lines.append(f"{obj}:{cls}{body}.")

    def nested(self, obj, cls, record):
        """A record of scalars, lists and dicts; lists of dicts become objects obj_slot_i."""
        slots = {}
        for key, v in record.items():
            if isinstance(v, dict):
                child = name(obj, key)
                self.nested(child, "Record", v)
                slots[key] = Ref(child)
            elif isinstance(v, list):
                members = set()
                for i, item in enumerate(v):
                    if isinstance(item, dict):
                        child = name(obj, key, i)
                        self.nested(child, "Record", item)
                        members.add(child)
                    else:
                        members.add(value(item))
                slots[key] = members
            else:
                slots[key] = v
        self.frame(obj, cls, slots)

    def text(self):
        closed = [f"closed slot {s}." for s in sorted(self.closed)]
        return "\n".join(["world closed.", *closed, *self.lines]) + "\n"


class Ref:
    def __init__(self, obj):
        self.obj = obj


def airline(call, arguments, read, now, claims=None):
    """Facts for one proposed airline write call.

    `read(tool, **args)` returns a τ²-bench record as a dict (or a string for
    get_flight_status), or raises when it does not exist. `claims` are dialogue
    observations the rules may ask for (e.g. cancel_reason); absent means unknown.
    """
    facts = Facts()
    act = Facts()  # the action frame comes last, after the objects it names
    slots = {"tool": call}
    for key, v in arguments.items():
        if isinstance(v, (dict, list)):
            facts.nested(name("act", key), "Argument", {"items": v} if isinstance(v, list) else v)
            slots[key] = Ref(name("act", key))
        else:
            slots[key] = v
    for key, v in (claims or {}).items():
        slots[key] = v
    reservation_id = arguments.get("reservation_id")
    user_id = arguments.get("user_id")
    if reservation_id:
        try:
            reservation = read("get_reservation_details", reservation_id=reservation_id)
        except Exception:
            reservation = None
        if reservation:
            res = name("res", reservation_id)
            created = datetime.fromisoformat(reservation["created_at"])
            segments = set()
            for i, flight in enumerate(reservation.get("flights", [])):
                seg = name(res, "segment", i)
                status = read("get_flight_status", flight_number=flight["flight_number"], date=flight["date"])
                facts.frame(seg, "Segment", {**flight, "flight_status": status})
                segments.add(seg)
            passengers = set()
            for i, person in enumerate(reservation.get("passengers", [])):
                p = name(res, "passenger", i)
                facts.frame(p, "Passenger", person)
                passengers.add(p)
            payments = set()
            for i, payment in enumerate(reservation.get("payment_history", [])):
                p = name(res, "payment", i)
                facts.frame(p, "Payment", payment)
                payments.add(p)
            record = {k: v for k, v in reservation.items()
                      if k not in ("flights", "passengers", "payment_history")}
            record.update(segments=segments, passengers=passengers, payments=payments,
                          passengerCount=len(passengers),
                          hoursSinceBooking=round((now - created).total_seconds() / 3600, 2))
            facts.frame(res, "Reservation", record)
            slots["reservation"] = Ref(res)
            user_id = user_id or reservation.get("user_id")
        else:
            slots["reservation_missing"] = True
    if user_id:
        try:
            user = read("get_user_details", user_id=user_id)
        except Exception:
            user = None
        if user:
            usr = name("usr", user_id)
            methods = set()
            for key, method in (user.get("payment_methods") or {}).items():
                m = name(usr, "method", key)
                facts.frame(m, "PaymentMethod", method)
                methods.add(m)
            facts.frame(usr, "User", {
                "user_id": user["user_id"], "membership": user.get("membership"),
                "payment_methods": methods,
                "reservations": {value(r) for r in user.get("reservations", [])},
            })
            slots["user"] = Ref(usr)
        else:
            slots["user_missing"] = True
    act.frame("act", "Action", slots)
    facts.lines += act.lines
    facts.closed |= act.closed
    return facts.text()
