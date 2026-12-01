// Fragment: inherits the assistant program's explicit open world; composed after commands.fx (and processes.fx).
// Per-task variant restriction (allow_variants): appended only for tasks with the option, together with one
// VariantRestriction fact per restricted command that lists the values the task allows and refuses. For each
// run or start the host measures whether a restricted argument applies (a selected, restricted command with
// valid arguments) and then its command, argument and value; these rules decide. All conditions are positive:
// the plan receipts feed granted, so a negation over them would not be stratified.
// For these tasks the composed policy requires variantClear for granted.
?S[variantClear -> true] <- ?S[kind -> ?Kind] AND ?Kind != "run" AND ?Kind != "start".
?S[variantClear -> true] <- ?S[kind -> ?Kind] AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("variantApplies") -> false].
?S[variantClear -> true]
    <- ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("variantApplies") -> true; result("variantCommand") -> ?Command;
        result("variantArgument") -> ?Argument; result("variantValue") -> ?Value]
    AND ?R:VariantRestriction[command -> ?Command; argument -> ?Argument; allows -> ?Value].
// A run or start with a value the task refuses gets this one reason; the selection and argument reasons come
// first (the restriction applies only to a selected command with valid arguments).
?S[rejection -> ?Reason]
    <- ?S[kind -> ?Kind; capabilityGranted -> true; inputGateClear -> true; contentClear -> true; runInputsClear -> true;
        mayWork -> true]
    AND (?Kind = "run" OR ?Kind = "start")
    AND ?P[tool#name -> "_praxis_plan"; tool#arg1 -> ?S; result("variantApplies") -> true; result("variantCommand") -> ?Command;
        result("variantArgument") -> ?Argument; result("variantValue") -> ?Value; result("variantRefusal") -> ?Reason]
    AND ?R:VariantRestriction[command -> ?Command; argument -> ?Argument; refuses -> ?Value].
