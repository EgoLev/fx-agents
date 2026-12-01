// praxis-cost-2 fragment: the monetary budget is checked before each model call.
// Loaded only for tasks with a request-size bound; it inherits the assistant's world.
// One call costs at most its pinned bound: the request-size limit plus a fixed
// reserve, as input tokens, and the provider's output limit, as output tokens,
// each at the pinned price. The host refuses larger requests without a call and
// reports each call's tokens; the bound's assumption is checked after each response.
budget[callBound -> ?B] <- budget[costBoundEnabled -> true; boundTokensIn -> ?In; maxOutputTokens -> ?Out;
        priceInPerMillion -> ?PI; priceOutPerMillion -> ?PO]
    AND ?B := (?In * ?PI + ?Out * ?PO) / 1000000.
// A step's model call is admitted only if the spending so far plus one bound stays within the budget.
?S[costAdmitted -> true] <- ?S:Step[number -> 1] AND budget[callBound -> ?B; costLimit -> ?L] AND ?B <= ?L.
?Next[costAdmitted -> true] <- ?S:Step[next -> ?Next] AND ?S[costSpent -> ?C]
    AND budget[callBound -> ?B; costLimit -> ?L] AND ?T := ?C + ?B AND ?T <= ?L.
?S[costRefused -> true] <- ?S:Step[number -> 1] AND budget[callBound -> ?B; costLimit -> ?L] AND ?B > ?L.
?Next[costRefused -> true] <- ?S:Step[next -> ?Next] AND ?S[costSpent -> ?C]
    AND budget[callBound -> ?B; costLimit -> ?L] AND ?T := ?C + ?B AND ?T > ?L.
outcome[verdict -> "cost_budget_exhausted"] <- ?S[enabled -> true; costRefused -> true].
// The host refused a request above the size bound without a call; this ends the task in any phase.
outcome[verdict -> "blocked"; answer -> ?Text] <- ?P[tool#name -> "_praxis_plan"; result("costRequestRefused") -> true; result("text") -> ?Text].
// The bound assumes that a request of N UTF-8 bytes holds at most N plus the reserve
// input tokens and that the provider keeps to its output limit. A response that
// contradicts either stops the task: the budget can no longer be called a cap.
outcome[verdict -> "cost_bound_violated"] <- ?R[tool#name -> "_praxis_plan"; result("callTokensIn") -> ?I; result("callBoundIn") -> ?B] AND ?I > ?B.
outcome[verdict -> "cost_bound_violated"] <- budget[maxOutputTokens -> ?M] AND ?R[tool#name -> "_praxis_plan"; result("callTokensOut") -> ?O] AND ?O > ?M.
