// Optional fragment: the complete assistant task declares world open.
writeScope:SupportedScope[name -> "external-write"].
external prepareWrite(?S) using _praxis_mcp_prepare[server -> ?Server; tool -> ?Tool; arguments -> ?Arguments; tool#order -> 2]
    <- ?S[kind -> "mcp_prepare"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S;
        result("server") -> ?Server; result("tool") -> ?Tool; result("arguments") -> ?Arguments;
        result("writeSelected") -> true; result("writeArgumentsValid") -> true].
?S[rejection -> "Choose the registered write operation and its exact bounded arguments. Preparation sends nothing."]
    <- ?S[kind -> "mcp_prepare"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("writeSelected") -> ?Selected; result("writeArgumentsValid") -> ?Valid]
    AND (?Selected = false OR ?Valid = false).
?S[advanced -> true] <- ?R[tool#name -> "_praxis_mcp_prepare"; tool#arg1 -> ?S; tool#status -> "failed"].
workflow[status -> "awaiting_user"; answer -> "Der Schreibauftrag ist vorbereitet. Bitte Ziel und vollständigen Inhalt prüfen und anschließend separat freigeben. Es wurde noch nichts an den externen Dienst gesendet."]
    <- ?R[tool#name -> "_praxis_mcp_prepare"; tool#status -> "succeeded"].
