// One model review, one frozen evidence snapshot, no child tools or descendants.
world open.
review[review#budgetClear -> true] <- review[review#tokenLimitEnabled -> false].
review[review#budgetClear -> true] <- review[review#tokenLimitEnabled -> true;
    review#usageKnown -> true; review#tokensUsed -> ?Used; review#tokenLimit -> ?Limit] AND ?Used < ?Limit.
review[review#reason -> "Delegation was not granted."] <- review[review#state -> "requested"; review#granted -> false].
review[review#reason -> "Parent execution has stopped."] <- review[review#state -> "requested"; review#parentActive -> false].
review[review#reason -> "Read the selected file before delegating its review."] <- review[review#state -> "requested"; review#sourceKnown -> false].
review[review#reason -> "Selected evidence exceeds the review context bound."] <- review[review#state -> "requested"; review#contextFits -> false].
review[review#reason -> "The two-review allowance is exhausted."] <- review[review#state -> "requested"; review#priorChildren -> ?Count] AND ?Count >= 2.
review[review#reason -> "Reported token usage is unknown."] <- review[review#state -> "requested";
    review#tokenLimitEnabled -> true; review#usageKnown -> false].
review[review#reason -> "The shared reported-token threshold was reached."] <- review[review#state -> "requested";
    review#tokenLimitEnabled -> true; review#usageKnown -> true; review#tokensUsed -> ?Used; review#tokenLimit -> ?Limit] AND ?Used >= ?Limit.
review[review#next -> "refused"] <- review[review#state -> "requested"; review#reason -> ?Reason].
review[review#next -> "running"] <- review[review#state -> "requested"; review#granted -> true;
    review#parentActive -> true; review#sourceKnown -> true; review#contextFits -> true;
    review#priorChildren -> ?Count; review#budgetClear -> true] AND ?Count < 2.

review[review#next -> "uncertain"] <- review[review#state -> "running"; review#interrupted -> true].
review[review#next -> "reviewed"] <- review[review#state -> "running"; review#interrupted -> false;
    review#responseReceived -> true; review#shapeValid -> true; review#quoteMatches -> true].
review[review#next -> "invalid"] <- review[review#state -> "running"; review#interrupted -> false;
    review#responseReceived -> true; review#shapeValid -> false].
review[review#next -> "invalid"] <- review[review#state -> "running"; review#interrupted -> false;
    review#responseReceived -> true; review#shapeValid -> true; review#quoteMatches -> false].
review[review#reason -> "Reviewer response must contain only bounded answer and quote strings."] <- review[review#shapeValid -> false].
review[review#reason -> "The quoted text is absent from the selected evidence."] <- review[review#shapeValid -> true; review#quoteMatches -> false].

// Settled only means that the bounded review has a recorded outcome.
review[review#settled -> true] <- review[review#state -> ?State]
    AND (?State = "reviewed" OR ?State = "invalid" OR ?State = "refused").
review[review#settled -> false] <- review[review#state -> ?State]
    AND (?State = "requested" OR ?State = "running" OR ?State = "uncertain").
