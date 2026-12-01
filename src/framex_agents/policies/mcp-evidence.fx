world open.
closed slot mcp#observed.
mcpEvidence[mcp#observed -> true] <- ?Call:mcp#Call[mcp#confirmed -> true; mcp#status -> "ok"; mcp#hasText -> true].
mcpEvidence[mcp#ready -> true] <- mcpEvidence[mcp#observed -> true].
mcpEvidence[mcp#ready -> false] <- NOT mcpEvidence[mcp#observed -> true].
// Optional MCP reading (user decision of 18 November 2026): permitted, not owed. A task that
// made no MCP call is satisfied; a task that called must still get a successful text result.
closed slot mcp#optional.
closed slot mcp#called.
mcpEvidence[mcp#called -> true] <- ?Call:mcp#Call.
mcpEvidence[mcp#observed -> true] <- mcpEvidence[mcp#optional -> true] AND NOT mcpEvidence[mcp#called -> true].
