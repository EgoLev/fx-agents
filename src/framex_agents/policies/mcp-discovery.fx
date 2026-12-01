// Discovery describes compatibility. It never authorizes a tool call.
world open.
?T[discovery#state -> "current"] <- ?T[discovery#registered -> true; discovery#present -> true; discovery#matches -> true; discovery#supported -> true].
?T[discovery#state -> "changed"] <- ?T[discovery#registered -> true; discovery#present -> true; discovery#matches -> false].
?T[discovery#state -> "missing"] <- ?T[discovery#registered -> true; discovery#present -> false].
?T[discovery#state -> "unregistered"] <- ?T[discovery#registered -> false; discovery#present -> true].
?T[discovery#state -> "unsupported"] <- ?T[discovery#registered -> true; discovery#present -> true; discovery#matches -> true; discovery#supported -> false].
