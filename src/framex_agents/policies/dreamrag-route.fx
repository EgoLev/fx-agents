// DreamRAG router and citation check (System overview, part 2 · ANSWER: boxes "Router (rules)",
// "Route 1 · exact", "Route 2 · steps", "Route 3 · search", "⑥ Citation check" and "Episode route").
// A model interprets the question into dr#Question[kind, personText, slotText, valueText,
// procedureText]; these rules pick the memory that answers, not the model. Ported from
// applications/dreamrag/route.fx and dream-route.fx.
//
// The router runs in a small session of its own (dreamrag_pipeline.Router): these rules, the memory's
// vocabulary (people, view slots, procedures), dr#config and dr#hasEpisode for every person with an
// accepted episode, all stated by Python from the memory session. Then one question at a time.
world open.
closed class dr#ViewSlot. closed class dr#FunctionalSlot.
closed slot dr#episodic. closed slot dr#hasPrimary. closed slot dr#clarify. closed slot dr#stepsFound. closed slot dr#stepsMissing.
closed slot dr#procUnclear. closed slot dr#episodesFound. closed slot dr#hasEpisode.
closed slot dr#shown. closed slot dr#citesSome. closed slot dr#hasUncited.

// ---- Routes ----
// Route 1 · exact: if the question names a known person and slot.
?Q[dr#primary -> "exact"] <- ?Q:dr#Question[dr#kind -> ?K; dr#personText -> ?N; dr#slotText -> ?SN]
    AND (?K = "fact" OR ?K = "list") AND ?X:dr#Person[dr#name -> ?N] AND ?V:dr#ViewSlot[dr#name -> ?SN].
// Route 2 · steps: if the question names a known procedure.
?Q[dr#primary -> "steps"] <- ?Q:dr#Question[dr#kind -> "procedure"; dr#procedureText -> ?N] AND ?R:dr#Procedure[dr#name -> ?N].
// Episode route: an open question about a person who has episodes from dreaming.
?Q[dr#primary -> "episodes"] <- ?Q:dr#Question[dr#kind -> "open"; dr#personText -> ?N]
    AND ?X:dr#Person[dr#name -> ?N; dr#hasEpisode -> true].
// Route 4 · count and Route 5 · history: how many times someone said something, and what a value was before another.
// Same gate as the exact route (a known person and a known slot); anything else falls through as before.
?Q[dr#primary -> "count"] <- ?Q:dr#Question[dr#kind -> "count"; dr#personText -> ?N; dr#slotText -> ?SN]
    AND ?X:dr#Person[dr#name -> ?N] AND ?V:dr#ViewSlot[dr#name -> ?SN].
// History needs a slot that holds one value at a time ("before" is ill-defined for likes); any other history
// question falls through to search as before.
?Q[dr#primary -> "history"] <- ?Q:dr#Question[dr#kind -> "history"; dr#personText -> ?N; dr#slotText -> ?SN]
    AND ?X:dr#Person[dr#name -> ?N] AND ?V:dr#ViewSlot[dr#name -> ?SN] AND ?F:dr#FunctionalSlot[dr#name -> ?SN].
?Q[dr#hasPrimary -> true] <- ?Q[dr#primary -> ?P].
?Q[dr#route -> ?P] <- ?Q[dr#primary -> ?P].
// Route 3 · search: everything else, when the strategy has a search (dr#config[dr#episodic -> true]).
?Q[dr#route -> "search"] <- ?Q:dr#Question AND NOT ?Q[dr#hasPrimary -> true] AND dr#config[dr#episodic -> true].
?Q[dr#route -> "none"] <- ?Q:dr#Question AND NOT ?Q[dr#hasPrimary -> true] AND NOT dr#config[dr#episodic -> true].

// ---- Outcomes: answered · conflict · unknown · fallback. Python adds what FrameX found in the memory
// (exactStatus, clarify, stepsFound, procUnclear, episodesFound) and asks again ----
// Exact: never said -> unknown; conflict -> please clarify. In contextual mode an unknown falls back to search.
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "bindings"].
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "true"].
// A slot with one value and a different value is known: "Does Bob live in Zurich?" is a "no, Basel", not an "unknown".
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "no"].
?Q[dr#outcome -> "conflict"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "unknown"; dr#clarify -> true].
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "unknown"]
    AND NOT ?Q[dr#clarify -> true] AND dr#config[dr#fallback -> "strict"].
?Q[dr#outcome -> "fallback"] <- ?Q[dr#route -> "exact"; dr#exactStatus -> "unknown"]
    AND NOT ?Q[dr#clarify -> true] AND dr#config[dr#fallback -> "contextual"] AND dr#config[dr#episodic -> true].
// Steps.
// A gap in the numbering (step K exists, step K-1 does not) is not answered: the missing step is named instead.
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> "steps"; dr#stepsFound -> true] AND NOT ?Q[dr#procUnclear -> true]
    AND NOT ?Q[dr#stepsMissing -> true].
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> "steps"; dr#stepsFound -> true; dr#stepsMissing -> true]
    AND NOT ?Q[dr#procUnclear -> true].
?Q[dr#outcome -> "conflict"] <- ?Q[dr#route -> "steps"; dr#procUnclear -> true].
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> "steps"] AND NOT ?Q[dr#stepsFound -> true].
// Count and history: Python adds dr#recallStatus (found, none, incomplete, conflict). Nothing found is unknown in every
// mode: these routes never fall back to a model's guess.
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "found"] AND (?R = "count" OR ?R = "history").
?Q[dr#outcome -> "conflict"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "conflict"] AND (?R = "count" OR ?R = "history").
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "none"] AND (?R = "count" OR ?R = "history").
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> ?R; dr#recallStatus -> "incomplete"] AND (?R = "count" OR ?R = "history").
// Episodes: the model picked at least one of the person's episodes by id; otherwise search.
?Q[dr#outcome -> "answered"] <- ?Q[dr#route -> "episodes"; dr#episodesFound -> true].
?Q[dr#outcome -> "fallback"] <- ?Q[dr#route -> "episodes"] AND NOT ?Q[dr#episodesFound -> true] AND dr#config[dr#episodic -> true].
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> "episodes"] AND NOT ?Q[dr#episodesFound -> true] AND NOT dr#config[dr#episodic -> true].
?Q[dr#outcome -> "unknown"] <- ?Q[dr#route -> "none"].

// ---- ⑥ Citation check: was every cited line shown to the model? The verdict is recorded with the answer ----
?A[dr#citesSome -> true] <- ?A:dr#Answer[dr#cites -> ?U].
?A[dr#uncited -> ?U] <- ?A:dr#Answer[dr#cites -> ?U] AND NOT ?A[dr#shown -> ?U].
?A[dr#hasUncited -> true] <- ?A[dr#uncited -> ?U].
?A[dr#citation -> "accepted"] <- ?A[dr#citesSome -> true] AND NOT ?A[dr#hasUncited -> true].
?A[dr#citation -> "rejected"] <- ?A[dr#hasUncited -> true].
?A[dr#citation -> "none"] <- ?A:dr#Answer AND NOT ?A[dr#citesSome -> true].
