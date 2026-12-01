// General assistant control. Model proposals are data, never executable source.
world open.
// Catalog data describes tools; explicit capability/effect/scope rules grant them.
readEffect:SupportedEffect[name -> "read"].
createEffect:SupportedEffect[name -> "create"].
changeEffect:SupportedEffect[name -> "change"].
controlEffect:SupportedEffect[name -> "control"].
memoryEffect:SupportedEffect[name -> "memory"].
guidanceEffect:SupportedEffect[name -> "guidance"].
reviewEffect:SupportedEffect[name -> "review"].
fetchEffect:SupportedEffect[name -> "fetch"].
searchEffect:SupportedEffect[name -> "search"].
citeEffect:SupportedEffect[name -> "cite"].
workspaceScope:SupportedScope[name -> "workspace"].
conversationScope:SupportedScope[name -> "conversation"].
memoryScope:SupportedScope[name -> "memory"].
skillScope:SupportedScope[name -> "skill"].
reviewScope:SupportedScope[name -> "review"].
webScope:SupportedScope[name -> "web"].
closed slot recognized.
closed slot capabilityKnown.
?A[recognized -> true] <- ?A:Action[effect -> ?Effect; scope -> ?Scope] AND ?E:SupportedEffect[name -> ?Effect] AND ?R:SupportedScope[name -> ?Scope].
?A[capabilityKnown -> true] <- ?A:Action[capability -> ?Capability] AND ?C:Capability[name -> ?Capability].
?A[allowed -> true] <- ?A:Action[recognized -> true; capability -> ?Capability] AND ?C:Capability[name -> ?Capability; granted -> true].
?A[allowed -> false] <- ?A:Action[capability -> ?Capability] AND ?C:Capability[name -> ?Capability; granted -> false].
?A[allowed -> false] <- ?A:Action AND NOT ?A[recognized -> true].
?A[allowed -> false] <- ?A:Action AND NOT ?A[capabilityKnown -> true].

?S[tokenClear -> true] <- ?S:Step AND budget[tokenLimitEnabled -> false].
?S[tokenClear -> true] <- budget[tokenLimitEnabled -> true; tokenLimit -> ?Limit] AND ?R[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("usageKnown") -> true; result("tokensUsed") -> ?Used] AND ?Used < ?Limit.
// Money, for a task with a cost budget: the pinned prices per million tokens times
// the host-reported cumulative input and output tokens. Checked after each response.
?S[costClear -> true] <- ?S:Step AND budget[costBudgetEnabled -> false].
?S[costSpent -> ?Cost] <- budget[costBudgetEnabled -> true; priceInPerMillion -> ?PriceIn; priceOutPerMillion -> ?PriceOut]
    AND ?R[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("usageSplitKnown") -> true; result("tokensIn") -> ?In; result("tokensOut") -> ?Out]
    AND ?Cost := (?In * ?PriceIn + ?Out * ?PriceOut) / 1000000.
?S[costClear -> true] <- budget[costBudgetEnabled -> true; costLimit -> ?Limit] AND ?S[costSpent -> ?Cost] AND ?Cost < ?Limit.
?S[budgetClear -> true] <- ?S[tokenClear -> true; costClear -> true].
// Without a pre-dispatch cost bound (praxis-cost-2, policies/cost-bound.fx) every step's call is admitted.
?S[costAdmitted -> true] <- ?S:Step AND budget[costBoundEnabled -> false].

?S[enabled -> true] <- ?S:Step[number -> 1].
?Next[enabled -> true] <- ?S:Step[next -> ?Next; advanced -> true].
// V2 contract selection is a bounded model step, followed by action-only steps.
// Python renders the derived phase; it does not choose workflow transitions.
?S[contractNeeded -> true] <- ?S:Step[number -> 1] AND dialogueMode[separated -> true].
?Next[contractNeeded -> false] <- ?S:Step[next -> ?Next; advanced -> true; kind -> "contract"].
?Next[contractNeeded -> ?Needed] <- ?S:Step[next -> ?Next; advanced -> true; kind -> ?Kind; contractNeeded -> ?Needed] AND ?Kind != "contract".
?S[phase -> "contract"] <- ?S[enabled -> true; contractNeeded -> true].
?S[phase -> "action"] <- ?S[enabled -> true; contractNeeded -> false].
?S[canAct -> true] <- ?S:Step AND dialogueMode[separated -> false].
?S[canAct -> true] <- ?S[phase -> "action"].
?S[advanced -> true] <- ?S[phase -> "contract"; kind -> "contract"; budgetClear -> true].
// Project recorded progress into planning. These receipts do not replace the
// fresh filesystem audit, semantic review or exact required-path checks there.
closed slot recordedArtifact.
assistant[requiredArtifact -> ?Path] <- ?P[tool#name -> "_praxis_plan"; tool#status -> "succeeded"; result("kind") -> "contract"; row(?I, "requiredPath") -> ?Path].
assistant[recordedArtifact -> ?Path; fileWorkObserved -> true] <- ?R[tool#arg1 -> ?S; tool#name -> ?Tool; tool#status -> "succeeded"; result("path") -> ?Path]
    AND (?Tool = "_praxis_write" OR ?Tool = "_praxis_edit" OR ?Tool = "_praxis_restore")
    AND ?V[tool#arg1 -> ?S; tool#name -> "_praxis_verify"; result("verified") -> true].
assistant[missingArtifact -> ?Path] <- assistant[requiredArtifact -> ?Path] AND NOT assistant[recordedArtifact -> ?Path].
assistant[readPath -> ?Path] <- ?S[path -> ?Path; kind -> "read"] AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_read"; tool#status -> "succeeded"].
// V3: the host measures captured declared paths before this proposal. Native
// rules compare those counts; later reads cannot change an earlier receipt.
assistant[requiredInput -> ?Path] <- ?P[tool#name -> "_praxis_plan"; tool#status -> "succeeded"; result("kind") -> "contract"; row(?I, "requiredInput") -> ?Path].
?S[inputRequiredCount -> ?Required; inputReadCount -> ?Read] <- ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("inputRequiredCount") -> ?Required; result("inputReadCount") -> ?Read].
?S[inputFailedCount -> ?Count] <- ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("inputFailedCount") -> ?Count].
?S[missingInput -> ?Path] <- ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; row(?I, "missingInput") -> ?Path].
?S[inputsReady -> true] <- ?S[inputRequiredCount -> ?Required; inputReadCount -> ?Read] AND ?Required = ?Read.
?S[hasMissingInput -> true] <- ?S[inputRequiredCount -> ?Required; inputReadCount -> ?Read] AND ?Read < ?Required.
?S[inputGateClear -> true] <- ?S:Step AND dialogueMode[grounded -> false].
?S[inputGateClear -> true] <- ?S[inputsReady -> true].
?S[inputGateClear -> true] <- ?S[kind -> ?Kind] AND ?A:Action[name -> ?Kind; effect -> ?Effect]
    AND ?Effect != "create" AND ?Effect != "change" AND ?Kind != "finish" AND ?Kind != "ask".
?S[questionReady -> true] <- ?S[inputsReady -> true].
?S[questionReady -> true] <- ?S[inputFailedCount -> ?Count] AND ?Count > 0.
?S[questionReady -> true] <- ?S:Step[number -> ?N] AND budget[workSteps -> ?Max] AND ?N > ?Max.
?S[questionReady -> true] <- ?S[memoryConflict -> true].
?S[inputGateClear -> true] <- ?S[kind -> "ask"; questionReady -> true].
?S[contentClear -> true] <- ?S:Step AND dialogueMode[grounded -> false].
?S[contentClear -> true] <- ?S[kind -> ?Kind] AND ?Kind != "write" AND ?Kind != "edit".
?S[contentClear -> true] <- ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("contentValid") -> true].
?S[granted -> true] <- ?S[capabilityGranted -> true; inputGateClear -> true; contentClear -> true].
?S[rejection -> "Read all declared inputs before changing files or finishing; see files_to_read."]
    <- dialogueMode[grounded -> true] AND ?S[capabilityGranted -> true; hasMissingInput -> true; kind -> ?Kind]
    AND ?A:Action[name -> ?Kind; effect -> ?Effect] AND (?Effect = "create" OR ?Effect = "change" OR ?Kind = "finish")
    AND (?S[mayWork -> true] OR ?Kind = "finish").
?S[rejection -> ?Reason] <- dialogueMode[grounded -> true] AND ?S[capabilityGranted -> true; inputGateClear -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("contentValid") -> false; result("contentError") -> ?Reason].
?S[rejection -> "Read the declared inputs before asking for information available in them. A failed read or completion reserve permits clarification."]
    <- dialogueMode[grounded -> true] AND ?S[kind -> "ask"; capabilityGranted -> true; mayWork -> true; hasMissingInput -> true; inputFailedCount -> 0; contextClear -> true].
?S[availableKind -> ?Kind] <- ?S[candidateKind -> ?Kind] AND dialogueMode[grounded -> false].
?S[availableKind -> ?Kind] <- ?S[candidateKind -> ?Kind; inputsReady -> true] AND dialogueMode[grounded -> true].
?S[availableKind -> ?Kind] <- ?S[candidateKind -> ?Kind] AND dialogueMode[grounded -> true]
    AND ?A:Action[name -> ?Kind; effect -> ?Effect] AND ?Effect != "create" AND ?Effect != "change" AND ?Kind != "finish" AND ?Kind != "ask".
?S[availableKind -> "ask"] <- ?S[candidateKind -> "ask"; questionReady -> true] AND dialogueMode[grounded -> true].
// A typed response field becomes a control action only through native policy.
answerField:ResponseField[name -> "answer"; action -> "finish"].
questionField:ResponseField[name -> "question"; action -> "ask"].
blockerField:ResponseField[name -> "blocker"; action -> "blocked"].
?S[kind -> ?Kind] <- dialogueMode[grounded -> true] AND ?S[budgetClear -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("kind") -> "response"; result("responseField") -> ?Field]
    AND ?F:ResponseField[name -> ?Field; action -> ?Kind].
?S[offerFinish -> true] <- ?S:Step AND dialogueMode[separated -> false].
?S[offerFinish -> true] <- ?S:Step AND dialogueMode[separated -> true] AND assistant[contractMode -> ?Mode] AND ?Mode != "files".
?S[offerFinish -> true] <- ?S:Step AND dialogueMode[separated -> true] AND assistant[fileWorkObserved -> true].
?S[mayWork -> true] <- ?S:Step[number -> ?N] AND budget[workSteps -> ?Max] AND ?N <= ?Max.
external recallMemory(?S) using _praxis_recall[number -> ?N; tool#order -> 0]
    <- ?S:Step[number -> ?N; enabled -> true] AND memoryMode[enabled -> true].
?S[contextClear -> true] <- ?S:Step AND memoryMode[enabled -> false].
?S[contextClear -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_recall"; tool#status -> "succeeded"; result("needsClarification") -> false].
?S[memoryConflict -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_recall"; tool#status -> "succeeded"; result("needsClarification") -> true].
?S[readyForModel -> true] <- ?S[contextClear -> true].
?S[readyForModel -> true] <- ?S[memoryConflict -> true] AND memoryMode[writable -> true].
outcome[verdict -> "awaiting_user"; answer -> ?Question] <- memoryMode[writable -> false]
    AND ?R[tool#name -> "_praxis_recall"; result("needsClarification") -> true; result("question") -> ?Question].
outcome[verdict -> "blocked"; answer -> ?Error] <- ?R[tool#name -> "_praxis_recall"; tool#status -> "failed"; error -> ?Error].
// Availability is a pre-proposal view, not a bypass of later token/argument checks.
?S[candidateKind -> ?Kind] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true] AND ?A:Action[name -> ?Kind; allowed -> true; work -> false] AND ?Kind != "finish".
?S[candidateKind -> "finish"] <- ?S[canAct -> true; offerFinish -> true; enabled -> true; contextClear -> true] AND ?A:Action[name -> "finish"; allowed -> true].
?S[candidateKind -> ?Kind] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true; mayWork -> true] AND ?A:Action[name -> ?Kind; allowed -> true; work -> true] AND ?Kind != "delegate" AND ?Kind != "fetch" AND ?Kind != "search" AND ?Kind != "cite".
?S[candidateKind -> "delegate"] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true; mayWork -> true]
    AND ?A:Action[name -> "delegate"; allowed -> true] AND ?S[reviewsUsed -> ?Count] AND ?Count < 2.
?S[candidateKind -> ?Kind] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; memoryConflict -> true] AND memoryMode[writable -> true]
    AND ?A:Action[name -> ?Kind; allowed -> true] AND (?Kind = "ask" OR ?Kind = "blocked").
?S[candidateKind -> "remember"] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; memoryConflict -> true; mayWork -> true] AND memoryMode[writable -> true]
    AND ?A:Action[name -> "remember"; allowed -> true].
?S[unavailableKind -> ?Kind] <- ?S:Step[enabled -> true] AND ?A:Action[name -> ?Kind; allowed -> false].
?S[unavailableKind -> ?Kind] <- ?S:Step[enabled -> true; number -> ?N] AND budget[workSteps -> ?Max] AND ?N > ?Max AND ?A:Action[name -> ?Kind; work -> true].
?S[unavailableKind -> ?Kind] <- ?S:Step[enabled -> true; memoryConflict -> true] AND ?A:Action[name -> ?Kind]
    AND ?Kind != "remember" AND ?Kind != "ask" AND ?Kind != "blocked".
?S[unavailableKind -> "delegate"] <- ?S[reviewsUsed -> ?Count] AND ?Count >= 2.
?S[candidateKind -> "fetch"] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true; mayWork -> true; fetchesUsed -> ?Count]
    AND ?A:Action[name -> "fetch"; allowed -> true] AND ?Count < 8.
?S[unavailableKind -> "fetch"] <- ?S[fetchesUsed -> ?Count] AND ?Count >= 8.
?S[candidateKind -> "search"] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true; mayWork -> true; searchesUsed -> ?Count]
    AND ?A:Action[name -> "search"; allowed -> true] AND ?Count < 4.
?S[unavailableKind -> "search"] <- ?S[searchesUsed -> ?Count] AND ?Count >= 4.
?S[candidateKind -> "cite"] <- ?S[canAct -> true] AND ?S:Step[enabled -> true; contextClear -> true; mayWork -> true; citationsUsed -> ?Count]
    AND ?A:Action[name -> "cite"; allowed -> true] AND ?Count < 8.
?S[unavailableKind -> "cite"] <- ?S[citationsUsed -> ?Count] AND ?Count >= 8.

?S[proposalReady -> true] <- ?S:Step AND cooperationMode[enabled -> false].
external propose(?S) using _praxis_plan[number -> ?N; tool#order -> 1]
    <- ?S:Step[number -> ?N; enabled -> true; readyForModel -> true; proposalReady -> true; costAdmitted -> true].
?S[kind -> ?Kind] <- ?S[budgetClear -> true] AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; tool#status -> "succeeded"; result("kind") -> ?Kind] AND ?Kind != "response".
?S[capabilityGranted -> true] <- ?S[canAct -> true] AND ?S[kind -> ?K; contextClear -> true] AND ?A:Action[name -> ?K; allowed -> true].
?S[capabilityGranted -> true] <- ?S[canAct -> true] AND ?S[kind -> ?K; memoryConflict -> true] AND memoryMode[writable -> true]
    AND ?A:Action[name -> ?K; allowed -> true] AND (?K = "remember" OR ?K = "ask" OR ?K = "blocked").
?S[message -> ?Text] <- ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("text") -> ?Text].
?S[path -> ?Path] <- ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("path") -> ?Path].

// Counts and source presence are host observations. Permission uses positive
// bounded comparisons; no negation depends on generated request metadata.
?Next[reviewsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> ?Kind]
    AND ?Kind != "delegate" AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("reviewsUsed") -> ?Count].
?Next[reviewsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> "delegate"]
    AND ?F[tool#arg1 -> ?S; tool#name -> "_praxis_feedback"; tool#completed -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("reviewsUsed") -> ?Count].
?Next[reviewsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_delegate"; tool#status -> "succeeded"; result("reviewsUsed") -> ?Count].
?Next[reviewsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_delegate"; tool#status -> "failed"]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("reviewsUsed") -> ?Count].
external delegateReview(?S) using _praxis_delegate[path -> ?Path; question -> ?Question; tool#order -> 2]
    <- ?S[kind -> "delegate"; granted -> true; mayWork -> true; path -> ?Path]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("question") -> ?Question;
        result("reviewSourceKnown") -> true; result("reviewsUsed") -> ?Count] AND ?Count < 2.
?S[rejection -> "Read the selected file before delegating its review."]
    <- ?S[kind -> "delegate"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("reviewSourceKnown") -> false; result("reviewsUsed") -> ?Count] AND ?Count < 2.
?S[rejection -> "The two-review allowance is exhausted. Continue with the available evidence or explain the limitation."]
    <- ?S[kind -> "delegate"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("reviewsUsed") -> ?Count] AND ?Count >= 2.
?S[advanced -> true] <- ?R[tool#name -> "_praxis_delegate"; tool#arg1 -> ?S; tool#status -> "failed"].
?S[advanced -> true] <- ?R[tool#name -> "_praxis_delegate"; tool#arg1 -> ?S; tool#status -> "succeeded"]
    AND budget[tokenLimitEnabled -> false].
?S[advanced -> true] <- ?R[tool#name -> "_praxis_delegate"; tool#arg1 -> ?S; tool#status -> "succeeded";
    result("usageKnown") -> true; result("tokensUsed") -> ?Used]
    AND budget[tokenLimitEnabled -> true; tokenLimit -> ?Limit] AND ?Used < ?Limit.

?Next[fetchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> ?Kind] AND ?Kind != "fetch"
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("fetchesUsed") -> ?Count].
?Next[fetchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> "fetch"]
    AND ?F[tool#arg1 -> ?S; tool#name -> "_praxis_feedback"; tool#completed -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("fetchesUsed") -> ?Count].
?Next[fetchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_fetch"; tool#status -> "succeeded"; result("fetchesUsed") -> ?Count].
?Next[fetchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_fetch"; tool#status -> "failed"]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("fetchesUsed") -> ?Count].
external fetchSource(?S) using _praxis_fetch[source -> ?Source; tool#order -> 2]
    <- ?S[kind -> "fetch"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("source") -> ?Source;
        result("webSourceSelected") -> true; result("fetchesUsed") -> ?Count] AND ?Count < 8.
?S[rejection -> "Choose a source explicitly selected for this task."]
    <- ?S[kind -> "fetch"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("webSourceSelected") -> false; result("fetchesUsed") -> ?Count] AND ?Count < 8.
?S[rejection -> "The eight-read allowance is exhausted. Use captured evidence or explain the blocker."]
    <- ?S[kind -> "fetch"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("fetchesUsed") -> ?Count] AND ?Count >= 8.
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_fetch"; tool#completed -> true].

?Next[searchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> ?Kind] AND ?Kind != "search"
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("searchesUsed") -> ?Count].
?Next[searchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> "search"]
    AND ?F[tool#arg1 -> ?S; tool#name -> "_praxis_feedback"; tool#completed -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("searchesUsed") -> ?Count].
?Next[searchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_search"; tool#status -> "succeeded"; result("searchesUsed") -> ?Count].
?Next[searchesUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_search"; tool#status -> "failed"]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("searchesUsed") -> ?Count].
external searchWeb(?S) using _praxis_search[query -> ?Query; tool#order -> 2]
    <- ?S[kind -> "search"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("query") -> ?Query; result("searchesUsed") -> ?Count] AND ?Count < 4.
?S[rejection -> "The four-query allowance is exhausted. Use recorded sources or explain the blocker."]
    <- ?S[kind -> "search"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("searchesUsed") -> ?Count] AND ?Count >= 4.
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_search"; tool#completed -> true].

?Next[citationsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> ?Kind] AND ?Kind != "cite"
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("citationsUsed") -> ?Count].
?Next[citationsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true; kind -> "cite"]
    AND ?F[tool#arg1 -> ?S; tool#name -> "_praxis_feedback"; tool#completed -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("citationsUsed") -> ?Count].
?Next[citationsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_cite"; tool#status -> "succeeded"; result("citationsUsed") -> ?Count].
?Next[citationsUsed -> ?Count] <- ?S:Step[next -> ?Next; advanced -> true]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_cite"; tool#status -> "failed"]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("citationsUsed") -> ?Count].
external citeSource(?S) using _praxis_cite[source -> ?Source; text_sha256 -> ?Hash; claim -> ?Claim; quote -> ?Quote; tool#order -> 2]
    <- ?S[kind -> "cite"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("source") -> ?Source; result("text_sha256") -> ?Hash;
        result("claim") -> ?Claim; result("quote") -> ?Quote; result("citationsUsed") -> ?Count] AND ?Count < 8.
?S[rejection -> "The eight-citation allowance is exhausted. Use accepted citations or explain the blocker."]
    <- ?S[kind -> "cite"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("citationsUsed") -> ?Count] AND ?Count >= 8.
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_cite"; tool#completed -> true].

external readFile(?S) using _praxis_read[path -> ?Path; tool#order -> 2]
    <- ?S[kind -> "read"; granted -> true; mayWork -> true; path -> ?Path].
external listFiles(?S) using _praxis_list[path -> ?Path; tool#order -> 2]
    <- ?S[kind -> "list"; granted -> true; mayWork -> true; path -> ?Path].
external findFiles(?S) using _praxis_find_files[query -> ?Query; tool#order -> 2]
    <- ?S[kind -> "find_files"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("query") -> ?Query].
external findConversations(?S) using _praxis_find_conversations[query -> ?Query; tool#order -> 2]
    <- ?S[kind -> "find_conversations"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("query") -> ?Query].
external inspectFile(?S) using _praxis_stat[path -> ?Path; tool#order -> 2]
    <- ?S[kind -> "stat"; granted -> true; mayWork -> true; path -> ?Path].
external writeFile(?S) using _praxis_write[path -> ?Path; text -> ?Text; tool#order -> 2]
    <- ?S[kind -> "write"; granted -> true; mayWork -> true; path -> ?Path; message -> ?Text].
external editFile(?S) using _praxis_edit[path -> ?Path; text -> ?Text; sha256 -> ?Hash; tool#order -> 2]
    <- ?S[kind -> "edit"; granted -> true; mayWork -> true; path -> ?Path; message -> ?Text]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("editSourceKnown") -> true; result("sha256") -> ?Hash].
external restoreFile(?S) using _praxis_restore[path -> ?Path; sha256 -> ?Hash; checkpoint -> ?Checkpoint; tool#order -> 2]
    <- ?S[kind -> "restore"; granted -> true; mayWork -> true; path -> ?Path]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("editSourceKnown") -> true;
        result("checkpointKnown") -> true; result("sha256") -> ?Hash; result("checkpoint") -> ?Checkpoint].
?S[rejection -> "Read this path and use its recorded SHA-256 before changing it."]
    <- ?S[kind -> ?Kind; granted -> true; mayWork -> true] AND (?Kind = "edit" OR ?Kind = "restore")
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("editSourceKnown") -> false].
?S[rejection -> "Choose a confirmed checkpoint in this task's selected scope whose after hash matches the read."]
    <- ?S[kind -> "restore"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("editSourceKnown") -> true; result("checkpointKnown") -> false].
external verifyFile(?S) using _praxis_verify[path -> ?Path; sha256 -> ?Hash; tool#order -> 3]
    <- ?W[tool#name -> ?Tool; tool#arg1 -> ?S; tool#status -> "succeeded"; result("path") -> ?Path; result("sha256") -> ?Hash]
    AND (?Tool = "_praxis_write" OR ?Tool = "_praxis_edit" OR ?Tool = "_praxis_restore").
assistant[memoryContract -> true] <- ?P[tool#name -> "_praxis_plan"; result("contractMode") -> "memory"].
assistant[memoryContract -> false] <- ?P[tool#name -> "_praxis_plan"; result("contractMode") -> ?Mode] AND (?Mode = "answer" OR ?Mode = "files").
external rememberClaim(?S) using _praxis_remember[key -> ?Key; value -> ?Value; quote -> ?Quote; tool#order -> 2]
    <- ?S[kind -> "remember"; granted -> true; mayWork -> true] AND assistant[memoryContract -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("key") -> ?Key; result("value") -> ?Value; result("quote") -> ?Quote].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_remember"; tool#completed -> true].

assistant[contractMode -> ?Mode] <- ?P[tool#name -> "_praxis_plan"; result("contractMode") -> ?Mode].
?S[selectedSkill -> ?K] <- ?S[kind -> "use_skill"] AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("skill") -> ?Name]
    AND ?K:skills#Skill[skills#name -> ?Name].
external loadSkill(?S) using _praxis_skill[skill -> ?Name; tool#order -> 2]
    <- ?S[kind -> "use_skill"; granted -> true; mayWork -> true; selectedSkill -> ?K]
    AND ?K:skills#Skill[skills#name -> ?Name; skills#eligible -> true; skills#completionMode -> ?Mode]
    AND assistant[contractMode -> ?Mode].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_skill"; tool#completed -> true].
?S[rejection -> "Skill requires capabilities that were not granted to this task."]
    <- ?S[kind -> "use_skill"; granted -> true; mayWork -> true; selectedSkill -> ?K] AND ?K[skills#eligible -> false].
?S[rejection -> "Skill completion mode does not match the frozen task contract."]
    <- ?S[kind -> "use_skill"; granted -> true; mayWork -> true; selectedSkill -> ?K]
    AND ?K[skills#eligible -> true; skills#completionMode -> ?Expected] AND assistant[contractMode -> ?Actual] AND ?Expected != ?Actual.

?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> ?Tool; tool#completed -> true] AND ?A:Action[hostTool -> ?Tool; effect -> "read"].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_write"; tool#status -> "failed"].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> ?Tool; tool#status -> "failed"] AND (?Tool = "_praxis_edit" OR ?Tool = "_praxis_restore").
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_verify"; tool#completed -> true].

?S[rejection -> ?Reason] <- ?S[kind -> "invalid"; message -> ?Reason].
?S[rejection -> "Remember requires a memory completion contract."]
    <- ?S[kind -> "remember"; granted -> true; mayWork -> true] AND assistant[memoryContract -> false].
?S[rejection -> "Resolve the selected memory conflict or ask for clarification before other work."]
    <- ?S[kind -> ?Kind; memoryConflict -> true] AND ?A:Action[name -> ?Kind; allowed -> true]
    AND ?Kind != "remember" AND ?Kind != "ask" AND ?Kind != "blocked".
?S[rejection -> "This action was not granted. Choose another action or explain the blocker."]
    <- ?S[kind -> ?K] AND ?A:Action[name -> ?K; allowed -> false].
?S[rejection -> "Completion reserve: finish, ask a question or report a blocker. Do not start more work."]
    <- ?S:Step[number -> ?N; kind -> ?K; capabilityGranted -> true] AND ?A:Action[name -> ?K; work -> true] AND budget[workSteps -> ?Max] AND ?N > ?Max.
external feedback(?S) using _praxis_feedback[text -> ?Reason; tool#order -> 4]
    <- ?S[rejection -> ?Reason].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_feedback"; tool#completed -> true].

// Always inspect actual artifacts before accepting a finish proposal.
external audit(?S) using _praxis_audit[number -> ?N; tool#order -> 3]
    <- ?S:Step[number -> ?N; kind -> "finish"; granted -> true].
?S[auditPassed -> true] <- ?R[tool#name -> "_praxis_audit"; tool#arg1 -> ?S; result("verified") -> true].
?S[advanced -> true] <- ?R[tool#name -> "_praxis_audit"; tool#arg1 -> ?S; result("verified") -> false].
outcome[verdict -> "completed"; answer -> ?Text] <- ?S[kind -> "finish"; message -> ?Text; auditPassed -> true].
outcome[verdict -> "awaiting_user"; answer -> ?Text] <- ?S[kind -> "ask"; message -> ?Text; granted -> true].
outcome[verdict -> "blocked"; answer -> ?Text] <- ?S[kind -> "blocked"; message -> ?Text; granted -> true].
outcome[verdict -> "budget_exhausted"] <- ?S:Step[last -> true; advanced -> true].

// Token usage is measured by the host. Unknown usage is not zero consumption.
outcome[verdict -> "usage_unknown"] <- budget[tokenLimitEnabled -> true] AND ?R[tool#name -> ?Tool; result("usageKnown") -> false]
    AND (?Tool = "_praxis_plan" OR ?Tool = "_praxis_delegate").
outcome[verdict -> "token_budget_exhausted"]
    <- budget[tokenLimitEnabled -> true; tokenLimit -> ?Limit] AND ?R[tool#name -> ?Tool; result("tokensUsed") -> ?Used]
    AND (?Tool = "_praxis_plan" OR ?Tool = "_praxis_delegate") AND ?Used >= ?Limit.

// Unknown usage is not zero cost: a cost-budgeted task stops when a response's
// input or output tokens are unreported.
outcome[verdict -> "cost_unknown"] <- budget[costBudgetEnabled -> true]
    AND ?R[tool#name -> "_praxis_plan"; result("usageSplitKnown") -> false].
outcome[verdict -> "cost_budget_exhausted"] <- budget[costBudgetEnabled -> true; costLimit -> ?Limit]
    AND ?S[costSpent -> ?Cost] AND ?Cost >= ?Limit.

// AgentLab-inspired repair fingerprints: repeated identical observed failures stop.
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[number -> ?N1; path -> ?Path] AND ?Second:Step[number -> ?N2; path -> ?Path] AND ?N1 < ?N2
    AND ?A[tool#arg1 -> ?First; tool#name -> ?Tool; tool#status -> "failed"; error -> ?Error]
    AND ?B[tool#arg1 -> ?Second; tool#name -> ?Tool; tool#status -> "failed"; error -> ?Error].
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[number -> ?N1] AND ?Second:Step[number -> ?N2] AND ?N1 < ?N2
    AND ?A[tool#arg1 -> ?First; tool#name -> "_praxis_audit"; result("verified") -> false; result("fingerprint") -> ?Fingerprint]
    AND ?B[tool#arg1 -> ?Second; tool#name -> "_praxis_audit"; result("verified") -> false; result("fingerprint") -> ?Fingerprint].

// Terminal precedence is explicit and over a completed lower stratum.
closed slot hasRepairStop.
closed slot hasBoundStop.
closed slot hasTokenStop.
closed slot hasUsageStop.
closed slot hasCostStop.
closed slot hasCostUnknownStop.
outcome[hasRepairStop -> true] <- outcome[verdict -> "repair_stalled"].
outcome[hasBoundStop -> true] <- outcome[verdict -> "cost_bound_violated"].
outcome[hasTokenStop -> true] <- outcome[verdict -> "token_budget_exhausted"].
outcome[hasUsageStop -> true] <- outcome[verdict -> "usage_unknown"].
outcome[hasCostStop -> true] <- outcome[verdict -> "cost_budget_exhausted"].
outcome[hasCostUnknownStop -> true] <- outcome[verdict -> "cost_unknown"].
workflow[status -> "repair_stalled"] <- outcome[hasRepairStop -> true].
// A violated cost bound comes next: the spending can no longer be trusted as capped.
workflow[status -> "cost_bound_violated"] <- outcome[hasBoundStop -> true] AND NOT outcome[hasRepairStop -> true].
workflow[status -> "token_budget_exhausted"] <- outcome[hasTokenStop -> true] AND NOT outcome[hasRepairStop -> true] AND NOT outcome[hasBoundStop -> true].
workflow[status -> "cost_budget_exhausted"] <- outcome[hasCostStop -> true] AND NOT outcome[hasRepairStop -> true] AND NOT outcome[hasTokenStop -> true]
    AND NOT outcome[hasBoundStop -> true].
workflow[status -> "usage_unknown"] <- outcome[hasUsageStop -> true] AND NOT outcome[hasRepairStop -> true] AND NOT outcome[hasTokenStop -> true]
    AND NOT outcome[hasCostStop -> true] AND NOT outcome[hasBoundStop -> true].
workflow[status -> "cost_unknown"] <- outcome[hasCostUnknownStop -> true] AND NOT outcome[hasRepairStop -> true] AND NOT outcome[hasTokenStop -> true]
    AND NOT outcome[hasCostStop -> true] AND NOT outcome[hasUsageStop -> true] AND NOT outcome[hasBoundStop -> true].
workflow[status -> ?Status] <- outcome[verdict -> ?Status] AND ?Status != "repair_stalled" AND ?Status != "token_budget_exhausted" AND ?Status != "usage_unknown"
    AND ?Status != "cost_budget_exhausted" AND ?Status != "cost_unknown" AND ?Status != "cost_bound_violated"
    AND NOT outcome[hasRepairStop -> true] AND NOT outcome[hasTokenStop -> true] AND NOT outcome[hasUsageStop -> true]
    AND NOT outcome[hasCostStop -> true] AND NOT outcome[hasCostUnknownStop -> true] AND NOT outcome[hasBoundStop -> true].
workflow[answer -> ?Text] <- outcome[answer -> ?Text].
