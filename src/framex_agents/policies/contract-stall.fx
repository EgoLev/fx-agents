// Fragment: inherits the assistant program's explicit open world; appended only for tasks with a contract phase that select
// render-report, restrict variants or wait on their inputs (ruling R22; the configuration records contract_stall).
// The host fingerprints every invalid proposal of the contract phase (sha256 of the raw proposal). Two consecutive
// invalid contract steps with the same feedback and the same fingerprint are a stalled repair: the model repeats a
// proposal the host refused, and a third try would change nothing. A changed proposal keeps the repair path.
outcome[verdict -> "repair_stalled"]
    <- ?First:Step[next -> ?Second; phase -> "contract"] AND ?Second:Step[phase -> "contract"]
    AND ?A[tool#name -> "_praxis_plan"; tool#arg1 -> ?First; result("kind") -> "invalid"; result("text") -> ?Reason;
        result("contractFingerprint") -> ?Hash]
    AND ?B[tool#name -> "_praxis_plan"; tool#arg1 -> ?Second; result("kind") -> "invalid"; result("text") -> ?Reason;
        result("contractFingerprint") -> ?Hash].
