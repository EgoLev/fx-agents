// DreamRAG: why and forget for the agent (user request of 24 November 2026: "explain, why and forget
// directly to the agent"). Added to the assistant policy only when the task's memory is DreamRAG; every
// other task keeps its policy byte-identical. why is a read action (assistant.fx advances it); forget is a
// memory action: it needs memory write permission (its capability) and an exact quote of the current request,
// which the host measures (forgetQuoteFound) and these rules decide.
external explainMemory(?S) using _praxis_why[about -> ?About; key -> ?Key; tool#order -> 2]
    <- ?S[kind -> "why"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("about") -> ?About; result("key") -> ?Key].
external forgetMemory(?S) using _praxis_forget[about -> ?About; key -> ?Key; value -> ?Value; quote -> ?Quote; tool#order -> 2]
    <- ?S[kind -> "forget"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("forgetQuoteFound") -> true; result("about") -> ?About;
           result("key") -> ?Key; result("value") -> ?Value; result("quote") -> ?Quote].
?S[rejection -> "Forget only what the current request asks to forget: quote its exact words."]
    <- ?S[kind -> "forget"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("forgetQuoteFound") -> false].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_forget"; tool#completed -> true].
