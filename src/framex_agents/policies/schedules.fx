// Clock values and fingerprints are host observations; eligibility is derived here.
world open.
prior[timer#predecessorClear -> true] <- prior[timer#state -> ?State; timer#uncertain -> false]
    AND (?State = "none" OR ?State = "finished" OR ?State = "stopped" OR ?State = "failed"
         OR ?State = "rejected" OR ?State = "expired" OR ?State = "cancelled").
closed slot timer#predecessorClear.
entry[timer#window -> "waiting"] <- entry[timer#due -> ?Due] AND clock[timer#now -> ?Now] AND ?Now < ?Due.
entry[timer#window -> "ready"] <- entry[timer#due -> ?Due; timer#expires -> ?End]
    AND clock[timer#now -> ?Now] AND ?Now >= ?Due AND ?Now < ?End.
entry[timer#window -> "expired"] <- entry[timer#expires -> ?End] AND clock[timer#now -> ?Now] AND ?Now >= ?End.
entry[timer#gate -> "cancelled"] <- schedule[timer#active -> false].
entry[timer#gate -> ?Window] <- schedule[timer#active -> true] AND entry[timer#window -> ?Window].

entry[timer#next -> "cancelled"] <- entry[timer#state -> "pending"] AND schedule[timer#active -> false].
entry[timer#next -> "rejected"] <- entry[timer#state -> "pending"; timer#compatible -> false] AND schedule[timer#active -> true].
entry[timer#next -> "expired"] <- entry[timer#state -> "pending"; timer#compatible -> true; timer#window -> "expired"]
    AND schedule[timer#active -> true].
entry[timer#next -> "issued"] <- entry[timer#state -> "pending"; timer#compatible -> true; timer#window -> "ready";
    timer#queueSpace -> true; timer#workspaceClear -> true; timer#admissionSpace -> true] AND schedule[timer#active -> true] AND prior[timer#predecessorClear -> true].

entry[timer#waiting -> "daily admission limit reached"] <- entry[timer#state -> "pending"; timer#window -> "ready"; timer#admissionSpace -> false].
entry[timer#waiting -> "execution queue is full"] <- entry[timer#state -> "pending"; timer#window -> "ready"; timer#queueSpace -> false].
entry[timer#waiting -> "workspace has an unresolved action"] <- entry[timer#state -> "pending"; timer#window -> "ready"; timer#workspaceClear -> false].
entry[timer#waiting -> "previous occurrence has not reached a safe boundary"] <- entry[timer#state -> "pending"; timer#window -> "ready"] AND NOT prior[timer#predecessorClear -> true].

// Changes means equality of the declared observation fingerprint, not semantic relevance.
entry[timer#notify -> true] <- entry[timer#hasOutcome -> true] AND schedule[timer#active -> true; timer#notifyMode -> "always"].
entry[timer#notify -> true] <- entry[timer#hasOutcome -> true; timer#previousKnown -> false]
    AND schedule[timer#active -> true; timer#notifyMode -> "changes"].
entry[timer#notify -> true] <- entry[timer#hasOutcome -> true; timer#previousKnown -> true; timer#fingerprint -> ?Current; timer#previousFingerprint -> ?Previous]
    AND ?Current != ?Previous AND schedule[timer#active -> true; timer#notifyMode -> "changes"].
entry[timer#notify -> false] <- entry[timer#hasOutcome -> true] AND schedule[timer#active -> false].
entry[timer#notify -> false] <- entry[timer#hasOutcome -> true; timer#previousKnown -> true; timer#fingerprint -> ?Same; timer#previousFingerprint -> ?Same]
    AND schedule[timer#active -> true; timer#notifyMode -> "changes"].
