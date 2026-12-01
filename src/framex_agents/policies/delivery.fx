// The host observes transport results; FrameX owns admission, retry and stop.
world open.
entry[delivery#idle -> true] <- entry[delivery#state -> ?State]
    AND (?State = "pending" OR ?State = "retry").
entry[delivery#timeReady -> true] <- entry[delivery#state -> "pending"; delivery#created -> ?Created]
    AND clock[delivery#now -> ?Now] AND ?Now >= ?Created.
entry[delivery#timeReady -> true] <- entry[delivery#state -> "retry"; delivery#finishedAt -> ?Finished]
    AND clock[delivery#now -> ?Now] AND ?Elapsed := ?Now - ?Finished AND ?Elapsed >= 30000000.
entry[delivery#next -> "cancelled"] <- entry[delivery#idle -> true; delivery#cancelled -> true].
entry[delivery#next -> "rejected"] <- entry[delivery#idle -> true; delivery#cancelled -> false; delivery#compatible -> false].
entry[delivery#next -> "rejected"] <- entry[delivery#idle -> true; delivery#cancelled -> false;
    delivery#compatible -> true; delivery#payloadFits -> false].
entry[delivery#next -> "exhausted"] <- entry[delivery#idle -> true; delivery#cancelled -> false;
    delivery#compatible -> true; delivery#payloadFits -> true; delivery#attempts -> ?Count] AND ?Count >= 3.
entry[delivery#next -> "sending"] <- entry[delivery#idle -> true; delivery#cancelled -> false;
    delivery#compatible -> true; delivery#payloadFits -> true; delivery#credentialAvailable -> true;
    delivery#timeReady -> true; delivery#attempts -> ?Count] AND ?Count < 3.
entry[delivery#waiting -> "retry time has not arrived"] <- entry[delivery#state -> "retry";
    delivery#cancelled -> false; delivery#compatible -> true; delivery#finishedAt -> ?Finished]
    AND clock[delivery#now -> ?Now] AND ?Elapsed := ?Now - ?Finished AND ?Elapsed < 30000000.
entry[delivery#waiting -> "receiver credential is unavailable"] <- entry[delivery#idle -> true;
    delivery#cancelled -> false; delivery#compatible -> true; delivery#credentialAvailable -> false].

// Cancellation cannot retract an already admitted request or an accepted receipt.
entry[delivery#next -> "delivered"] <- entry[delivery#state -> "sending";
    delivery#finished -> true; delivery#accepted -> true].
entry[delivery#next -> "cancelled"] <- entry[delivery#state -> "sending";
    delivery#finished -> true; delivery#accepted -> false; delivery#cancelled -> true].
entry[delivery#next -> "exhausted"] <- entry[delivery#state -> "sending";
    delivery#finished -> true; delivery#accepted -> false; delivery#cancelled -> false;
    delivery#attempts -> ?Count] AND ?Count >= 3.
entry[delivery#next -> "retry"] <- entry[delivery#state -> "sending";
    delivery#finished -> true; delivery#accepted -> false; delivery#cancelled -> false;
    delivery#attempts -> ?Count] AND ?Count < 3.
