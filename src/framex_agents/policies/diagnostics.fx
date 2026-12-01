// Read-only inspection fragment; inherits the task's explicit world.
// No request, capability, workflow transition or effect is derived here.
closed slot diagnostics#finished.
diagnostics#current[diagnostics#finished -> true] <- workflow[status -> "completed"].

diagnostics#inputs[diagnostics#ready -> true]
    <- diagnostics#current[diagnostics#step -> ?S] AND ?S[inputsReady -> true].
diagnostics#inputs[diagnostics#needed -> true]
    <- diagnostics#current[diagnostics#step -> ?S] AND ?S[hasMissingInput -> true]
    AND NOT diagnostics#current[diagnostics#finished -> true].

diagnostics#create[diagnostics#ready -> true] <- ?A:Action[name -> "write"; allowed -> true].
diagnostics#create[diagnostics#needed -> true]
    <- diagnostics#current[diagnostics#step -> ?S]
    AND ?R[tool#name -> "_praxis_outputs"; tool#arg1 -> ?S; tool#status -> "succeeded"; row(?I, "state") -> "missing"]
    AND ?A:Action[name -> "write"; allowed -> false]
    AND NOT diagnostics#current[diagnostics#finished -> true].
// Legacy combined fixtures have no output observations; retain their scope.
diagnostics#create[diagnostics#needed -> true]
    <- dialogueMode[separated -> false] AND assistant[contractMode -> "files"]
    AND ?A:Action[name -> "write"; allowed -> false]
    AND NOT diagnostics#current[diagnostics#finished -> true].

diagnostics#edit[diagnostics#ready -> true] <- ?A:Action[name -> "edit"; allowed -> true].
diagnostics#edit[diagnostics#needed -> true]
    <- diagnostics#current[diagnostics#step -> ?S]
    AND ?R[tool#name -> "_praxis_outputs"; tool#arg1 -> ?S; tool#status -> "succeeded"; result("unrecordedExistingCount") -> ?Count]
    AND ?Count > 0 AND ?A:Action[name -> "edit"; allowed -> false]
    AND NOT diagnostics#current[diagnostics#finished -> true].

closed slot diagnostics#missingOutput.
diagnostics#current[diagnostics#missingOutput -> true] <- assistant[missingArtifact -> ?Path].
diagnostics#output[diagnostics#ready -> true]
    <- assistant[contractMode -> "files"] AND NOT diagnostics#current[diagnostics#missingOutput -> true].
diagnostics#output[diagnostics#needed -> true]
    <- diagnostics#current[diagnostics#missingOutput -> true]
    AND assistant[contractMode -> "files"]
    AND NOT diagnostics#current[diagnostics#finished -> true].
