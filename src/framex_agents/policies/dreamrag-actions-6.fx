// DreamRAG +dreamrag-6 (1 December 2026, user request "upgrade DreamRAG lite with the new features"): why with a
// value (explain or why-not), forget and propose_rule as in +memory-lite-5, and remember_step, which proposes one
// step of a procedure (procedural memory), and ask_memory, which answers a question through the router of
// policies/dreamrag-route.fx (System overview, part 2). Added only for DreamRAG tasks with this manifest; dreamrag-actions-4.fx
// and dreamrag-actions-5.fx stay for tasks recorded with +memory-lite-4 and +memory-lite-5. why and propose_rule
// never change the memory; remember_step is a memory proposal like remember, which policies/dreamrag.fx decides.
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
external rememberStep(?S) using _praxis_remember_step[procedure -> ?Procedure; step -> ?Step; text -> ?Text; quote -> ?Quote; tool#order -> 2]
    <- ?S[kind -> "remember_step"; granted -> true; mayWork -> true] AND assistant[memoryContract -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("procedure") -> ?Procedure; result("step") -> ?Step;
           result("text") -> ?Text; result("quote") -> ?Quote].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_remember_step"; tool#completed -> true].
?S[rejection -> "Remember requires a memory completion contract."]
    <- ?S[kind -> "remember_step"; granted -> true; mayWork -> true] AND assistant[memoryContract -> false].
external askMemory(?S) using _praxis_ask_memory[question -> ?Question; tool#order -> 2]
    <- ?S[kind -> "ask_memory"; granted -> true; mayWork -> true]
    AND ?P[tool#arg1 -> ?S; tool#name -> "_praxis_plan"; result("question") -> ?Question].
