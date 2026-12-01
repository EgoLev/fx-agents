// A search result is a candidate source, not a source capture or true claim.
world open.
fetch[web#budgetClear -> true] <- fetch[web#tokenLimitEnabled -> false].
fetch[web#budgetClear -> true] <- fetch[web#tokenLimitEnabled -> true; web#usageKnown -> true;
    web#tokensUsed -> ?Used; web#tokenLimit -> ?Limit] AND ?Used < ?Limit.
fetch[web#next -> "reading"] <- fetch[web#state -> "requested"; web#granted -> true;
    web#active -> true; web#queryValid -> true; web#priorQueries -> ?Count; web#budgetClear -> true] AND ?Count < 4.
fetch[web#reason -> "Search permission is required."] <- fetch[web#granted -> false].
fetch[web#reason -> "Task execution stopped."] <- fetch[web#active -> false].
fetch[web#reason -> "Use a nonempty query of at most 400 UTF-8 bytes and 50 words."] <- fetch[web#queryValid -> false].
fetch[web#reason -> "The four-query allowance is exhausted."] <- fetch[web#priorQueries -> ?Count] AND ?Count >= 4.
fetch[web#reason -> "Reported usage is unknown."] <- fetch[web#tokenLimitEnabled -> true; web#usageKnown -> false].
fetch[web#reason -> "The reported-token threshold was reached."] <- fetch[web#tokenLimitEnabled -> true;
    web#usageKnown -> true; web#tokensUsed -> ?Used; web#tokenLimit -> ?Limit] AND ?Used >= ?Limit.
fetch[web#next -> "refused"] <- fetch[web#state -> "requested"; web#reason -> ?Reason].
fetch[web#next -> "accepted"] <- fetch[web#state -> "received"; web#transportComplete -> true;
    web#httpStatus -> 200; web#bodyFits -> true; web#contentSupported -> true; web#jsonValid -> true].
fetch[web#reason -> "No complete bounded search response was captured."] <- fetch[web#transportComplete -> false].
fetch[web#reason -> "Search response status is not 200."] <- fetch[web#httpStatus -> ?Code] AND ?Code != 200.
fetch[web#reason -> "Search response exceeds the capture bound."] <- fetch[web#bodyFits -> false].
fetch[web#reason -> "Search requires identity-encoded JSON."] <- fetch[web#contentSupported -> false].
fetch[web#reason -> "Search response has no valid results array."] <- fetch[web#jsonValid -> false].
fetch[web#reason -> "The configured search credential is missing or invalid."] <- fetch[web#transportError -> "search_credential_unavailable"].
fetch[web#reason -> "A credential echo was withheld; no response evidence was accepted."] <- fetch[web#transportError -> "credential_echo_withheld"].
fetch[web#next -> "rejected"] <- fetch[web#state -> "received"; web#reason -> ?Reason].
fetch[web#next -> "uncertain"] <- fetch[web#state -> ?State; web#interrupted -> true]
    AND (?State = "reading" OR ?State = "received").
fetch[web#settled -> true] <- fetch[web#state -> ?State] AND (?State = "accepted" OR ?State = "rejected" OR ?State = "refused").
fetch[web#settled -> false] <- fetch[web#state -> ?State] AND (?State = "reading" OR ?State = "received" OR ?State = "uncertain").
?R[web#eligible -> true] <- ?R:web#Candidate[web#addressAllowed -> true; web#textFits -> true].
assessment[web#satisfied -> true] <- assessment[web#queried -> true; web#hasCandidates -> true; web#hasCapture -> true].
assessment[web#satisfied -> true] <- assessment[web#queried -> true; web#hasCandidates -> false; web#emptyResult -> true].
