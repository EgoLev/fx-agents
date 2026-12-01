// V5 fragment: inherits the assistant program's explicit open world.
?S[proposalReady -> true] <- cooperationMode[enabled -> true] AND ?S[phase -> "contract"].
external observeOutputs(?S) using _praxis_outputs[number -> ?N; tool#order -> 0]
    <- cooperationMode[enabled -> true] AND ?S:Step[number -> ?N; enabled -> true; readyForModel -> true; phase -> "action"].
?S[proposalReady -> true] <- ?R[tool#name -> "_praxis_outputs"; tool#arg1 -> ?S; tool#status -> "succeeded"; result("unrecordedExistingCount") -> 0].
?S[proposalReady -> true] <- ?R[tool#name -> "_praxis_outputs"; tool#arg1 -> ?S; tool#status -> "succeeded"]
    AND ?A:Action[name -> "edit"; allowed -> true].
outcome[verdict -> "awaiting_user"; answer -> ?Question]
    <- ?R[tool#name -> "_praxis_outputs"; tool#status -> "succeeded"; result("unrecordedExistingCount") -> ?Count; result("question") -> ?Question]
    AND ?Count > 0 AND ?A:Action[name -> "edit"; allowed -> false].
outcome[verdict -> "blocked"; answer -> ?Error]
    <- ?R[tool#name -> "_praxis_outputs"; tool#status -> "failed"; error -> ?Error].
// The second identical rejected payload is evidence of stalled repair. Changed
// proposals retain the bounded repair path; no automatic source/content rewrite.
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[number -> ?N1; kind -> ?Kind; path -> ?Path; rejection -> ?Reason]
    AND ?Second:Step[number -> ?N2; kind -> ?Kind; path -> ?Path; rejection -> ?Reason] AND ?N1 < ?N2
    AND ?A[tool#name -> "_praxis_plan"; tool#arg1 -> ?First; result("contentValid") -> false; result("contentFingerprint") -> ?Hash]
    AND ?B[tool#name -> "_praxis_plan"; tool#arg1 -> ?Second; result("contentValid") -> false; result("contentFingerprint") -> ?Hash].
