// Durable transport states are distinct from native assistant workflow status.
world open.
parent[svc#ready -> true] <- parent[svc#state -> ?State; svc#uncertain -> false]
    AND (?State = "none" OR ?State = "finished" OR ?State = "stopped" OR ?State = "failed" OR ?State = "rejected" OR ?State = "expired").
closed slot svc#ready.
job[svc#waiting -> "predecessor has not reached a safe execution boundary"]
    <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true] AND NOT parent[svc#ready -> true].
job[svc#waiting -> "workspace has an unresolved action; inspect and reconcile it"]
    <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true; svc#workspaceClear -> false].

job[svc#next -> "stopped"] <- job[svc#state -> "queued"; svc#stop -> true].
job[svc#next -> "rejected"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> false].
job[svc#next -> "rejected"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true; svc#prepareFailed -> true].
job[svc#next -> "expired"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true; svc#prepareFailed -> false; svc#scheduleGate -> "expired"].
job[svc#next -> "stopped"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true; svc#prepareFailed -> false; svc#scheduleGate -> "cancelled"].
job[svc#waiting -> "scheduled start time has not arrived"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true; svc#scheduleGate -> "waiting"].
job[svc#next -> "running"] <- job[svc#state -> "queued"; svc#stop -> false; svc#compatible -> true;
    svc#prepareFailed -> false; svc#workspaceClear -> true; svc#scheduleGate -> "ready"] AND parent[svc#ready -> true].

// awaiting_review is not listed: the service never creates --review-required tasks. A service option that does
// must add it here, or such jobs end failed.
job[svc#nativeTerminal -> true] <- job[svc#nativeStatus -> ?Status]
    AND (?Status = "completed" OR ?Status = "awaiting_user" OR ?Status = "blocked" OR ?Status = "budget_exhausted"
         OR ?Status = "token_budget_exhausted" OR ?Status = "usage_unknown" OR ?Status = "repair_stalled").
closed slot svc#nativeTerminal.
job[svc#next -> "needs_resolution"] <- job[svc#state -> "running"; svc#processFinished -> true; svc#uncertain -> true].
job[svc#next -> "stopped"] <- job[svc#state -> "running"; svc#processFinished -> true; svc#uncertain -> false; svc#stop -> true].
job[svc#next -> "finished"] <- job[svc#state -> "running"; svc#processFinished -> true; svc#uncertain -> false;
    svc#stop -> false; svc#nativeTerminal -> true].
job[svc#next -> "failed"] <- job[svc#state -> "running"; svc#processFinished -> true; svc#uncertain -> false; svc#stop -> false]
    AND NOT job[svc#nativeTerminal -> true].
job[svc#next -> "stopped"] <- job[svc#state -> "needs_resolution"; svc#uncertain -> false].
