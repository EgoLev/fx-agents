// Fragment: inherits the assistant program's explicit open world; composed after commands.fx (and processes.fx).
// Backed reports: appended only for tasks that select render-report. Every required output ending in
// .report.md is a report. At a finish proposal the host measures each one (analysis/backing.py: rendered
// by render-report in this task, unchanged since, provenance unchanged, source unchanged, every results file
// and figure produced by a successful run-analysis or run-notebook run); these rules decide.
// For these tasks the composed policy requires reportClear for granted.
?S[reportClear -> true] <- ?S[kind -> ?K] AND ?K != "finish".
?S[reportClear -> true] <- ?S[kind -> "finish"]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reportsBacked") -> true].
// A finish with an unbacked report gets exactly one reason: the first failing condition of the first such report.
?S[rejection -> ?Reason]
    <- ?S[kind -> "finish"; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; commandClear -> true]
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("reportsBacked") -> false; result("reportReason") -> ?Reason].
