// DreamRAG +memory-lite-5 (user requests of 24 November 2026): why with a value (explain or why-not, as in
// VL07), forget as in +memory-lite-4, and propose_rule: the agent drafts memory rules that the owner applies in
// the memory panel. Added only for lite tasks with this manifest; dreamrag-actions-4.fx stays for +memory-lite-4.
// why and propose_rule never change the memory: why is a read action, propose_rule stores a pending proposal.
external explainMemory(?S) using _praxis_explain[about -> ?About; key -> ?Key; value -> ?Value; tool#order -> 2]
    <- ?S[kind -> "why"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("about") -> ?About; result("key") -> ?Key;
           result("value") -> ?Value].
external forgetMemory(?S) using _praxis_forget[about -> ?About; key -> ?Key; value -> ?Value; quote -> ?Quote; tool#order -> 2]
    <- ?S[kind -> "forget"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("forgetQuoteFound") -> true; result("about") -> ?About;
           result("key") -> ?Key; result("value") -> ?Value; result("quote") -> ?Quote].
?S[rejection -> "Forget only what the current request asks to forget: quote its exact words."]
    <- ?S[kind -> "forget"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("forgetQuoteFound") -> false].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_forget"; tool#completed -> true].
external proposeRule(?S) using _praxis_propose_rule[rule -> ?Name; slots -> ?Slots; rules -> ?Rules; tool#order -> 2]
    <- ?S[kind -> "propose_rule"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("rule") -> ?Name; result("slots") -> ?Slots;
           result("rules") -> ?Rules].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_propose_rule"; tool#completed -> true].
