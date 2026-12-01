// Fragment: inherits the assistant program's explicit open world; composed after analysis.fx.
// Report review: appended only for tasks created with --review-required (they select render-report) or --review
// (critic tasks, below). For report tasks the host
// adds reviewMode[reviewRequired -> true] and gates the base completed outcome on NOT reviewMode[reviewRequired -> true];
// when every completion condition holds, the report waits for an independent critic instead. At the finish
// proposal the host measures (review.py check) whether the reviewed set has the hashes the backed-report check
// verified: reviewSetReady, and reviewSetReason when it has not.
// The host states reviewMode[reviewRequired -> true] completely, so the gated base rule may test its absence.
closed slot reviewRequired.
outcome[verdict -> "awaiting_review"; answer -> ?Text]
    <- ?S[kind -> "finish"; message -> ?Text; auditPassed -> true] AND reviewMode[reviewRequired -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetReady") -> true].
outcome[verdict -> "blocked"; answer -> ?Reason]
    <- ?S[kind -> "finish"; auditPassed -> true] AND reviewMode[reviewRequired -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetReady") -> false; result("reviewSetReason") -> ?Reason].
// Diagnostics (when that fragment is composed too): a report awaiting review is finished, so no prerequisite is
// still reported as needed.
diagnostics#current[diagnostics#finished -> true] <- workflow[status -> "awaiting_review"].
// Critic task (--review TASK): the host adds reviewMode[critic -> true] and makes granted require criticClear.
// For each write or edit proposal the host measures (review.py write_admission) whether its path names a file
// directly in the critic's own folder review/<critic-task>/: writeInCriticFolder, and criticFolderReason when
// not. Restore shares the edit capability and is never admitted in a critic task.
?S[criticClear -> true] <- reviewMode[critic -> true] AND ?S[kind -> ?Kind]
    AND ?Kind != "write" AND ?Kind != "edit" AND ?Kind != "restore" AND ?Kind != "finish".
?S[criticClear -> true] <- reviewMode[critic -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("writeInCriticFolder") -> true].
?S[rejection -> ?Reason] <- reviewMode[critic -> true]
    AND ?S[kind -> ?Kind; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; mayWork -> true]
    AND (?Kind = "write" OR ?Kind = "edit")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("writeInCriticFolder") -> false; result("criticFolderReason") -> ?Reason].
?S[rejection -> "A critic task cannot restore files; it writes and edits only files in its own review folder."]
    <- reviewMode[critic -> true] AND ?S[kind -> "restore"; capabilityGranted -> true; mayWork -> true].
// A critic ends with a verdict. The host gates the base finish offer on NOT reviewMode[critic -> true] (stated
// completely by the host, hence closed); an answer proposed anyway is refused. respond blocker stays available.
closed slot critic.
?S[rejection -> "A critic task ends with a verdict (approve or reject, with findings), not with an answer."]
    <- reviewMode[critic -> true] AND ?S[kind -> "finish"; capabilityGranted -> true].
// Verdict (catalog +review-1, only in critic tasks). For each verdict proposal the host measures (review.py
// verdict_measurement) verdictValid and verdictReason (decision, finding schema, quotes in the report), findingCount,
// seriousCount (critical and major findings), reviewSetRead with reviewSetUnread (every must-read file read in this
// task at its recorded hash) and reviewSetCurrent with reviewSetChanged (no file of the reviewed set changed).
?S[verdictWellFormed -> true] <- reviewMode[critic -> true] AND ?S[kind -> "verdict"; granted -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("verdictValid") -> true].
?S[rejection -> ?Reason] <- reviewMode[critic -> true] AND ?S[kind -> "verdict"; granted -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("verdictValid") -> false; result("verdictReason") -> ?Reason].
// Ruling C8: no verdict while a file of the reviewed set differs from its recorded hash (feedback: changed paths,
// then unread ones); the critic can still report a blocker, and the report stays awaiting_review.
?S[rejection -> ?Reason] <- ?S[verdictWellFormed -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetCurrent") -> false; result("reviewSetChanged") -> ?Reason].
// Ruling C14: the host measures modelIndependent (the critic's upstream model for this verdict step, normalized,
// differs from the author's declared and upstream models) with modelIndependenceReason; otherwise no verdict.
?S[rejection -> ?Reason] <- ?S[verdictWellFormed -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetCurrent") -> true; result("modelIndependent") -> false;
        result("modelIndependenceReason") -> ?Reason].
// Ruling C13: one decisive verdict per reviewed set. The host measures reportDecided (a verdict is already recorded
// on the report task for this set) with reportDecidedReason; a further verdict is refused, only a revision reopens.
?S[rejection -> ?Reason] <- ?S[verdictWellFormed -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetCurrent") -> true; result("modelIndependent") -> true;
        result("reportDecided") -> true; result("reportDecidedReason") -> ?Reason].
?S[verdictCurrent -> true] <- ?S[verdictWellFormed -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reviewSetCurrent") -> true; result("modelIndependent") -> true;
        result("reportDecided") -> false].
// Reject needs at least one finding.
?S[verdictAdmitted -> true] <- ?S[verdictCurrent -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("decision") -> "reject"; result("findingCount") -> ?Count]
    AND ?Count > 0.
?S[rejection -> "A reject verdict needs at least one finding."] <- ?S[verdictCurrent -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("decision") -> "reject"; result("findingCount") -> 0].
// Approve carries only minor findings, after every must-read file was read at its recorded hash.
?S[verdictAdmitted -> true] <- ?S[verdictCurrent -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("decision") -> "approve"; result("seriousCount") -> 0;
        result("reviewSetRead") -> true].
?S[rejection -> "An approve verdict may carry only minor findings; reject the report when a finding is critical or major."]
    <- ?S[verdictCurrent -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("decision") -> "approve"; result("seriousCount") -> ?Count]
    AND ?Count > 0.
?S[rejection -> ?Reason] <- ?S[verdictCurrent -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("decision") -> "approve"; result("seriousCount") -> 0;
        result("reviewSetRead") -> false; result("reviewSetUnread") -> ?Reason].
// The host records an admitted verdict in both journals before it replies; its success ends the critic task.
external recordVerdict(?S) using _praxis_verdict[number -> ?N; tool#order -> 3]
    <- ?S:Step[number -> ?N; verdictAdmitted -> true].
outcome[verdict -> "completed"; answer -> ?Decision] <- reviewMode[critic -> true]
    AND ?R[tool#name -> "_praxis_verdict"; tool#arg1 -> ?S; tool#status -> "succeeded"; result("decision") -> ?Decision].
?S[advanced -> true] <- ?R[tool#name -> "_praxis_verdict"; tool#arg1 -> ?S; tool#status -> "failed"].
