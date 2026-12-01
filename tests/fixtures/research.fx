// Authored offline demonstration. The fixture is not a live model response.
world open.
external readNotes using _praxis_read[path -> "notes.txt"].
external propose using _praxis_fixture[response -> "{\"summary\":\"FrameX derives actions. Praxis records execution.\"}"]
    <- readNotes[tool#status -> "succeeded"].
external saveSummary using _praxis_write[path -> "summary.txt"; text -> ?Text]
    <- propose[tool#status -> "succeeded"; result("summary") -> ?Text].
workflow[status -> "completed"] <- saveSummary[tool#status -> "succeeded"].
workflow[status -> "blocked"] <- ?Call[tool#status -> "failed"].
