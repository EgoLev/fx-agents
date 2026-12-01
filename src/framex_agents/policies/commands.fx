// Fragment: inherits the assistant program's explicit open world.
// Operator-registered commands: the host measures, these rules decide.
// The run action's effect is recognized here and governed by the existing
// capability rules (grant workspace.run per task).
executeEffect:SupportedEffect[name -> "execute"].

// For tasks with commands the composed assistant policy requires commandClear
// for granted. Kinds other than run and the file changes stay as they were.
?S[commandClear -> true] <- ?S[kind -> ?K] AND ?K != "write" AND ?K != "edit" AND ?K != "restore" AND ?K != "run".
// Git reads commands from .git/config (core.pager, diff.external, textconv):
// while a Git command is selected, the model cannot change anything under .git.
?S[commandClear -> true] <- ?S[kind -> ?K] AND (?K = "write" OR ?K = "edit" OR ?K = "restore")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("touchesGitDir") -> false].
?S[rejection -> "A Git command is selected for this task, so files under .git cannot be written, edited or restored."]
    <- ?S[kind -> ?K; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; mayWork -> true]
    AND (?K = "write" OR ?K = "edit" OR ?K = "restore")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("touchesGitDir") -> true].
// A run can change files: in grounded dialogue it waits for the declared inputs,
// as creating and changing files do.
?S[commandClear -> true] <- ?S[kind -> "run"; runInputsClear -> true].
?S[runInputsClear -> true] <- ?S:Step AND dialogueMode[grounded -> false].
?S[runInputsClear -> true] <- ?S[inputsReady -> true].
?S[rejection -> "Read all declared inputs before running a command; see files_to_read."]
    <- dialogueMode[grounded -> true] AND ?S[kind -> "run"; capabilityGranted -> true; mayWork -> true; hasMissingInput -> true].

// Each refused run gets exactly one reason: selection, then arguments, then trust.
?S[rejection -> "Choose a command selected for this task."]
    <- ?S[kind -> "run"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> false].
?S[rejection -> ?Reason]
    <- ?S[kind -> "run"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true;
        result("argumentsValid") -> false; result("argumentsError") -> ?Reason].
?S[runAdmissible -> true]
    <- ?S[kind -> "run"; granted -> true; mayWork -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("commandSelected") -> true; result("argumentsValid") -> true].
// Model-authored code runs only in a workspace the user trusted.
?S[codeClear -> true] <- ?S[runAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> false].
?S[codeClear -> true] <- ?S[runAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("modelAuthoredCount") -> 0].
?S[codeClear -> true] <- ?S[runAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("workspaceTrusted") -> true].
?S[untrustedCode -> true] <- ?S[runAdmissible -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("runsWorkspaceCode") -> true;
        result("modelAuthoredCount") -> ?Count; result("workspaceTrusted") -> false] AND ?Count > 0.
?S[rejection -> "This command runs workspace code that the model wrote or changed, and this workspace is not trusted."]
    <- ?S[untrustedCode -> true].
// The user decides about trust: the task stops and names the files and the trust command.
outcome[verdict -> "awaiting_user"; answer -> ?Question]
    <- ?S[untrustedCode -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("trustQuestion") -> ?Question].
// Progress guard: the same command and argv on an unchanged workspace changes nothing.
?S[rejection -> "Running this again changes nothing; change something or explain the result."]
    <- ?S[codeClear -> true] AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("repeatsUnchanged") -> true].
// Any two unchanged repeats in the task stall it, also when they repeat different commands.
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[number -> ?N1; codeClear -> true] AND ?Second:Step[number -> ?N2; codeClear -> true] AND ?N1 < ?N2
    AND ?A[tool#name -> "_praxis_plan"; tool#arg1 -> ?First; result("repeatsUnchanged") -> true]
    AND ?B[tool#name -> "_praxis_plan"; tool#arg1 -> ?Second; result("repeatsUnchanged") -> true].
external runCommand(?S) using _praxis_run[command -> ?Command; arguments -> ?Arguments; tool#order -> 2]
    <- ?S[codeClear -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("command") -> ?Command; result("arguments") -> ?Arguments;
        result("repeatsUnchanged") -> false].
// A confirmed or refused run receipt is an observation for the next proposal.
?S[advanced -> true] <- ?R[tool#arg1 -> ?S; tool#name -> "_praxis_run"; tool#completed -> true].
// A file that a run ending with exit code 0 and no timeout created or changed is a recorded artifact,
// as a confirmed file change is. The completion audit still verifies its hash; a run output without
// a hash fails there. A failed or timed-out run's outputs never count.
assistant[recordedArtifact -> ?Path; fileWorkObserved -> true]
    <- ?R[tool#name -> "_praxis_run"; tool#status -> "succeeded"; result("exit_code") -> 0;
        result("timed_out") -> false; row(?I, "changedPath") -> ?Path].
