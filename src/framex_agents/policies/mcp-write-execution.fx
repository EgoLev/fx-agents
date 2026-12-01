// A separate immutable task created by authenticated, exact human approval.
world open.
external commitWrite using _praxis_mcp_commit[proposal_sha256 -> ?Hash]
    <- approval[write#approved -> true; write#proposal -> ?Hash].
workflow[status -> "completed"; answer -> "Der externe Dienst hat die Ausführung dieses freigegebenen Schreibauftrags bestätigt. Die Kennung des Ergebnisses steht im Beleg."]
    <- approval[write#approved -> true; write#proposal -> ?Hash]
    AND commitWrite[tool#status -> "succeeded"; result("status") -> "applied"; result("proposal_sha256") -> ?Hash].
workflow[status -> "blocked"; answer -> "Der externe Dienst hat ausdrücklich bestätigt, dass dieser Schreibauftrag nicht ausgeführt wurde. Der Grund steht im Beleg."]
    <- approval[write#approved -> true; write#proposal -> ?Hash]
    AND commitWrite[tool#status -> "succeeded"; result("status") -> "not_applied"; result("proposal_sha256") -> ?Hash].
workflow[status -> "blocked"; answer -> "Der Schreibauftrag wurde vor dem Werkzeugaufruf abgelehnt. Es erfolgt keine automatische Wiederholung."]
    <- commitWrite[tool#status -> "succeeded"; result("status") -> ?Status]
    AND (?Status = "rejected" OR ?Status = "authentication_required" OR ?Status = "rate_limited" OR ?Status = "protocol_error").
workflow[status -> "blocked"; answer -> "Die gespeicherte Freigabe konnte vor der Ausführung nicht bestätigt werden."]
    <- commitWrite[tool#status -> "failed"].
