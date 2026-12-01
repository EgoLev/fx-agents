// Fragment: inherits the assistant program's explicit open world; appended only for grounded dialogue tasks
// that can write, edit or run (rulings R18, R19; the configuration records unread_inputs).
// The first blocker proposed in the work phase while a declared input is neither read nor refused by a read is
// held back once with the list of those inputs; a later blocker ends the task as before. For each model blocker
// the host measures unreadInputCount (from the same receipts as the input counts), holdShown (an earlier step
// showed this feedback) and the feedback text; these rules decide. Every blocker is either cleared or held with
// feedback. All conditions are positive: the plan receipts feed granted, so a negation over them would not be
// stratified.
// For these tasks the composed policy requires blockerClear for granted.
?S[blockerClear -> true] <- ?S[kind -> ?Kind] AND ?Kind != "blocked".
// A blocker the host itself proposes (context or request bound) is no respond-blocker of the model.
?S[blockerClear -> true] <- ?S[kind -> "blocked"] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("kind") -> "blocked"].
?S[blockerClear -> true] <- ?S[kind -> "blocked"] AND ?S:Step[number -> ?N] AND budget[workSteps -> ?Max] AND ?N > ?Max.
?S[blockerClear -> true] <- ?S[kind -> "blocked"] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("unreadInputCount") -> 0].
?S[blockerClear -> true] <- ?S[kind -> "blocked"] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("holdShown") -> true].
?S[rejection -> ?Reason]
    <- ?S[kind -> "blocked"; capabilityGranted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("unreadInputCount") -> ?Count; result("holdShown") -> false;
        result("unreadFeedback") -> ?Reason] AND ?Count > 0.
