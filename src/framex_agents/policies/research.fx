// Explicit sources are required observations, not trusted assertions.
world open.
fetch[web#budgetClear -> true] <- fetch[web#tokenLimitEnabled -> false].
fetch[web#budgetClear -> true] <- fetch[web#tokenLimitEnabled -> true; web#usageKnown -> true;
    web#tokensUsed -> ?Used; web#tokenLimit -> ?Limit] AND ?Used < ?Limit.
fetch[web#next -> "reading"] <- fetch[web#state -> "requested"; web#granted -> true;
    web#active -> true; web#sourceSelected -> true; web#priorReads -> ?Count; web#budgetClear -> true] AND ?Count < 8.
fetch[web#reason -> "Web reading was not granted."] <- fetch[web#granted -> false].
fetch[web#reason -> "Task execution stopped."] <- fetch[web#active -> false].
fetch[web#reason -> "Choose a source explicitly selected for this task."] <- fetch[web#sourceSelected -> false].
fetch[web#reason -> "The eight-read allowance is exhausted."] <- fetch[web#priorReads -> ?Count] AND ?Count >= 8.
fetch[web#reason -> "Reported usage is unknown."] <- fetch[web#tokenLimitEnabled -> true; web#usageKnown -> false].
fetch[web#reason -> "The reported-token threshold was reached."] <- fetch[web#tokenLimitEnabled -> true;
    web#usageKnown -> true; web#tokensUsed -> ?Used; web#tokenLimit -> ?Limit] AND ?Used >= ?Limit.
fetch[web#next -> "refused"] <- fetch[web#state -> "requested"; web#reason -> ?Reason].
fetch[web#next -> "accepted"] <- fetch[web#state -> "received"; web#transportComplete -> true;
    web#httpStatus -> 200; web#bodyFits -> true; web#contentSupported -> true; web#textValid -> true; web#textFits -> true; web#hasText -> true].
fetch[web#reason -> "No complete bounded HTTP response was captured."] <- fetch[web#transportComplete -> false].
fetch[web#reason -> "HTTP response status is not 200; redirects are not followed."] <- fetch[web#httpStatus -> ?Code] AND ?Code != 200.
fetch[web#reason -> "Response exceeds the capture bound."] <- fetch[web#bodyFits -> false].
fetch[web#reason -> "Only identity-encoded UTF-8 HTML, plain text or Markdown is supported."] <- fetch[web#contentSupported -> false].
fetch[web#reason -> "Response text could not be decoded or parsed."] <- fetch[web#textValid -> false].
fetch[web#reason -> "Extracted text exceeds the context bound."] <- fetch[web#textFits -> false].
fetch[web#reason -> "No nonempty text was extracted."] <- fetch[web#hasText -> false].
fetch[web#next -> "rejected"] <- fetch[web#state -> "received"; web#reason -> ?Reason].
fetch[web#next -> "uncertain"] <- fetch[web#state -> ?State; web#interrupted -> true]
    AND (?State = "reading" OR ?State = "received").
fetch[web#settled -> true] <- fetch[web#state -> ?State] AND (?State = "accepted" OR ?State = "rejected" OR ?State = "refused").
fetch[web#settled -> false] <- fetch[web#state -> ?State] AND (?State = "reading" OR ?State = "received" OR ?State = "uncertain").
?S[web#satisfied -> true] <- ?S:web#Source[web#selected -> true; web#confirmedSnapshot -> true].
?S[web#satisfied -> false] <- ?S:web#Source[web#selected -> true; web#confirmedSnapshot -> false].
