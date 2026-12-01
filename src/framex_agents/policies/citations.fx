// Textual attribution only. A quote does not prove a model claim follows from it.
world open.
citation[cite#budgetClear -> true] <- citation[cite#tokenLimitEnabled -> false].
citation[cite#budgetClear -> true] <- citation[cite#tokenLimitEnabled -> true; cite#usageKnown -> true;
    cite#tokensUsed -> ?Used; cite#tokenLimit -> ?Limit] AND ?Used < ?Limit.
citation[cite#next -> "checking"] <- citation[cite#state -> "requested"; cite#granted -> true;
    cite#active -> true; cite#priorCitations -> ?Count; cite#budgetClear -> true] AND ?Count < 8.
citation[cite#reason -> "Select citation checking for this task."] <- citation[cite#granted -> false].
citation[cite#reason -> "Task execution stopped."] <- citation[cite#active -> false].
citation[cite#reason -> "The eight-citation allowance is exhausted."] <- citation[cite#priorCitations -> ?Count] AND ?Count >= 8.
citation[cite#reason -> "Reported usage is unknown."] <- citation[cite#tokenLimitEnabled -> true; cite#usageKnown -> false].
citation[cite#reason -> "The reported-token threshold was reached."] <- citation[cite#tokenLimitEnabled -> true;
    cite#usageKnown -> true; cite#tokensUsed -> ?Used; cite#tokenLimit -> ?Limit] AND ?Used >= ?Limit.
citation[cite#next -> "refused"] <- citation[cite#state -> "requested"; cite#reason -> ?Reason].
citation[cite#next -> "accepted"] <- citation[cite#state -> "checking"; cite#sourceConfirmed -> true;
    cite#quoteOccurs -> true; cite#fieldsValid -> true].
citation[cite#reason -> "Fetch this source in this task and supply its confirmed text hash."] <- citation[cite#sourceConfirmed -> false].
citation[cite#reason -> "Copy a nonempty exact quote from the captured text."] <- citation[cite#quoteOccurs -> false].
citation[cite#reason -> "Use bounded claim/quote strings without reserved citation markers and a SHA-256 text hash."] <- citation[cite#fieldsValid -> false].
citation[cite#next -> "rejected"] <- citation[cite#state -> "checking"; cite#reason -> ?Reason].
citation[cite#next -> "uncertain"] <- citation[cite#state -> "checking"; cite#interrupted -> true].
citation[cite#settled -> true] <- citation[cite#state -> ?State] AND (?State = "accepted" OR ?State = "rejected" OR ?State = "refused").
citation[cite#settled -> false] <- citation[cite#state -> ?State] AND (?State = "checking" OR ?State = "uncertain").

// The host observes literal marker placement. Rules decide coverage obligations.
?M[cite#satisfied -> true] <- ?M:cite#Mention[cite#confirmed -> true; cite#claimAdjacent -> true].
?C[cite#used -> true] <- ?C:cite#Record[cite#confirmed -> true]
    AND ?M:cite#Mention[cite#record -> ?C; cite#satisfied -> true].
?S[cite#satisfied -> true] <- ?S:cite#Source[cite#name -> ?Name; cite#required -> true]
    AND ?C:cite#Record[cite#source -> ?Name; cite#used -> true].
assessment[cite#satisfied -> true] <- assessment[cite#searchEnabled -> false].
assessment[cite#satisfied -> true] <- assessment[cite#searchEnabled -> true; cite#hasCandidates -> true]
    AND ?C:cite#Record[cite#discovered -> true; cite#used -> true].
assessment[cite#satisfied -> true] <- assessment[cite#searchEnabled -> true; cite#hasCandidates -> false;
    cite#confirmedEmpty -> true].
assessment[cite#mentionsSatisfied -> true] <- assessment[cite#mentionsFit -> true].
