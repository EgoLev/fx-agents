world open.
closed slot mcp#observed.
closed slot mcp#missing.

?Source[mcp#observed -> true] <- (
    ?Source:mcp#Source[mcp#server -> ?Server] AND
    ?Call:mcp#Call[mcp#server -> ?Server; mcp#confirmed -> true; mcp#status -> "ok"; mcp#hasText -> true]
).
mcpEvidence[mcp#missing -> true] <- (
    ?Source:mcp#Source AND NOT ?Source[mcp#observed -> true]
).
mcpEvidence[mcp#ready -> false] <- mcpEvidence[mcp#missing -> true].
mcpEvidence[mcp#ready -> true] <- NOT mcpEvidence[mcp#missing -> true].
