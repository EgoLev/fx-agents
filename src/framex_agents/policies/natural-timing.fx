// A readable timing proposal is not a standing grant or an execution request.
world open.
timing[timing#status -> "preview"] <- timing[timing#understood -> true; timing#complete -> true; timing#calendarValid -> true; timing#future -> true].
timing[timing#status -> "clarify"] <- timing[timing#understood -> false].
timing[timing#status -> "clarify"] <- timing[timing#complete -> false].
timing[timing#status -> "clarify"] <- timing[timing#calendarValid -> false].
timing[timing#status -> "clarify"] <- timing[timing#future -> false].
