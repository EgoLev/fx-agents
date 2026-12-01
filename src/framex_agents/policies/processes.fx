// Fragment: inherits the assistant program's explicit open world; composed after commands.fx.
// Background processes (start, poll, stop): the host measures, these rules decide.
// start passes the gates of run. commands.fx keys them on kind "run" and stays unchanged for tasks
// without background commands, so this fragment states them for "start" over the same measurement.

// Each refused start gets exactly one reason: selection, background, arguments, the running bound, then trust.
?S[startGated -> true] <- ?S[kind -> "start"; granted -> true; mayWork -> true; runInputsClear -> true].
?S[rejection -> "Read all declared inputs before starting a command; see files_to_read."]
    <- dialogueMode[grounded -> true] AND ?S[kind -> "start"; capabilityGranted -> true; mayWork -> true; hasMissingInput -> true].
?S[rejection -> "Choose a command selected for this task."]
    <- ?S[startGated -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> false].
?S[rejection -> "This command cannot run in the background; use run for it."]
    <- ?S[startGated -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true; result("commandBackground") -> false].
?S[rejection -> ?Reason]
    <- ?S[startGated -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true; result("commandBackground") -> true;
        result("argumentsValid") -> false; result("argumentsError") -> ?Reason].
?S[rejection -> "At most three background processes run at a time; stop one first."]
    <- ?S[startGated -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true; result("commandBackground") -> true;
        result("argumentsValid") -> true; result("runningProcesses") -> ?Count] AND ?Count >= 3.
?S[startAdmissible -> true]
    <- ?S[startGated -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true; result("commandBackground") -> true;
        result("argumentsValid") -> true; result("runningProcesses") -> ?Count] AND ?Count < 3.
// Model-authored code runs only in a workspace the user trusted; untrustedCode reuses the run's
// rejection and the awaiting_user question of commands.fx.
?S[startClear -> true] <- ?S[startAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> false].
?S[startClear -> true] <- ?S[startAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("modelAuthoredCount") -> 0].
?S[startClear -> true] <- ?S[startAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("workspaceTrusted") -> true].
?S[untrustedCode -> true] <- ?S[startAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> true;
        result("modelAuthoredCount") -> ?Count; result("workspaceTrusted") -> false] AND ?Count > 0.
external startProcess(?S) using _praxis_start[command -> ?Command; arguments -> ?Arguments; tool#order -> 2]
    <- ?S[startClear -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("command") -> ?Command; result("arguments") -> ?Arguments].
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_start"; tool#completed -> true].

// poll and stop accept only process IDs of this task. stop is no work (catalog: work false), so it stays
// available in the completion reserve: after the work budget the model can still stop and then finish.
?S[processGated -> true] <- ?S[kind -> "poll"; granted -> true; mayWork -> true].
?S[processGated -> true] <- ?S[kind -> "stop"; granted -> true].
?S[rejection -> "Choose a process started in this task."]
    <- ?S[processGated -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("processKnown") -> false].
?S[processClear -> true]
    <- ?S[processGated -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("processKnown") -> true].
external pollProcess(?S) using _praxis_poll[process -> ?Process; tool#order -> 2]
    <- ?S[kind -> "poll"; processClear -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("process") -> ?Process].
external stopProcess(?S) using _praxis_stop[process -> ?Process; tool#order -> 2]
    <- ?S[kind -> "stop"; processClear -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("process") -> ?Process].
// A poll receipt advances through the generic read rule; a stop receipt here.
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_stop"; tool#completed -> true].

// A running process that executes workspace code would run the model's changes: while one runs in an
// untrusted workspace, write, edit and restore wait (granted requires fileProcessClear in these tasks).
?S[fileProcessClear -> true] <- ?S[kind -> ?Kind] AND ?Kind != "write" AND ?Kind != "edit" AND ?Kind != "restore"
    AND ?Kind != "run" AND ?Kind != "start" AND ?Kind != "finish".
?S[fileProcessClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "write" OR ?Kind = "edit" OR ?Kind = "restore")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("codeProcessRunning") -> false].
?S[fileProcessClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "write" OR ?Kind = "edit" OR ?Kind = "restore")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("workspaceTrusted") -> true].
?S[rejection -> "A running background process executes workspace code; stop it or ask the user to trust this workspace before changing files."]
    <- ?S[kind -> ?Kind; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true; mayWork -> true]
    AND (?Kind = "write" OR ?Kind = "edit" OR ?Kind = "restore")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("codeProcessRunning") -> true; result("workspaceTrusted") -> false].
// A network run or start produces model-authored files (spec section 9) that such a process could execute
// at once: it waits under the same condition. A run or start without allowed_hosts is unaffected.
?S[networkRunClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("networkCommand") -> false].
?S[networkRunClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("codeProcessRunning") -> false].
?S[networkRunClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("processWorkspaceTrusted") -> true].
// The converse order: while a process with allowed_hosts runs, its downloads are model-authored files in the
// making, so a run or start that executes workspace code needs trust, like model-authored files (commands.fx).
?S[downloadClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> false].
?S[downloadClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("networkProcessRunning") -> false].
?S[downloadClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("processWorkspaceTrusted") -> true].
?S[fileProcessClear -> true] <- ?S[networkRunClear -> true; downloadClear -> true].
?S[untrustedDownload -> true]
    <- ?S[kind -> ?Kind; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true; mayWork -> true]
    AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> true; result("networkProcessRunning") -> true;
        result("processWorkspaceTrusted") -> false].
?S[rejection -> "A background process that uses the network is running; its files count as model-authored, so running workspace code needs the user's trust in this workspace."]
    <- ?S[untrustedDownload -> true].
// The user decides about trust: the task stops and names the processes and the trust command.
outcome[verdict -> "awaiting_user"; answer -> ?Question]
    <- ?S[untrustedDownload -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("downloadTrustQuestion") -> ?Question].
?S[rejection -> "A running background process executes workspace code; stop it or ask the user to trust this workspace before changing files."]
    <- ?S[kind -> ?Kind; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true; mayWork -> true]
    AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("networkCommand") -> true; result("codeProcessRunning") -> true;
        result("processWorkspaceTrusted") -> false].

// Finish gate: a finish waits while a process of this task runs (the host counts them at the proposal).
// A blocked or ask proposal is unaffected and ends the task; the host then stops and records the processes.
?S[fileProcessClear -> true] <- ?S[kind -> "finish"]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runningProcesses") -> 0].
?S[rejection -> "Stop the running background processes first, or explain why they must keep running"]
    <- ?S[kind -> "finish"; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runningProcesses") -> ?Count] AND ?Count > 0.

// Progress guard: three consecutive steps that each poll and return no new output in an unchanged state
// make no progress; the task ends as repair_stalled.
?S[idlePoll -> ?State] <- ?S[kind -> "poll"]
    AND ?R[tool#arg1 -> ?S; tool#name -> "_praxis_poll"; tool#status -> "succeeded"; result("output") -> ""; result("state") -> ?State].
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[next -> ?Second; idlePoll -> ?State] AND ?Second:Step[next -> ?Third; idlePoll -> ?State]
    AND ?Third:Step[idlePoll -> ?State].
