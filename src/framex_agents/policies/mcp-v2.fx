// Optional fragment. The complete assistant program declares world open.
mcpScope:SupportedScope[name -> "mcp"].
external callMcp(?S) using _praxis_mcp[server -> ?Server; tool -> ?Tool; arguments -> ?Arguments; tool#order -> 2]
    <- ?S[kind -> "mcp_call"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("server") -> ?Server;
        result("tool") -> ?Tool; result("arguments") -> ?Arguments; result("mcpSelected") -> true;
        result("mcpArgumentsValid") -> true; result("mcpCallsUsed") -> ?Count; result("mcpLastStatus") -> ?Previous] AND ?Count < 4
    AND ?Previous != "rate_limited" AND ?Previous != "authentication_required" AND ?Previous != "rejected" AND ?Previous != "service_error".
?S[rejection -> "Choose a tool from the explicitly selected MCP registration."]
    <- ?S[kind -> "mcp_call"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("mcpSelected") -> false].
?S[rejection -> "MCP arguments must match the pinned tool's exact input schema."]
    <- ?S[kind -> "mcp_call"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("mcpSelected") -> true; result("mcpArgumentsValid") -> false].
?S[rejection -> "The four-call MCP allowance is exhausted. Use confirmed evidence or explain the blocker."]
    <- ?S[kind -> "mcp_call"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("mcpCallsUsed") -> ?Count] AND ?Count >= 4.
?S[rejection -> "This selected service is unavailable for this task after its recorded refusal. Do not repeat the call. Explain the blocker or ask for operator help."]
    <- ?S[kind -> "mcp_call"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("mcpLastStatus") -> ?Previous]
    AND (?Previous = "rate_limited" OR ?Previous = "authentication_required" OR ?Previous = "rejected" OR ?Previous = "service_error").
