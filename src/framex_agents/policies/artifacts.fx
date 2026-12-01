// Read-only presentation of recorded effects. No action or completion grant.
world open.
?A[artifact#state -> "recorded"] <- ?A[artifact#receipt -> "success";
    artifact#contentValid -> true; artifact#receiptMatches -> true; artifact#checkpointValid -> true].
?A[artifact#state -> "unconfirmed"] <- ?A[artifact#receipt -> "pending"].
?A[artifact#state -> "failed"] <- ?A[artifact#receipt -> "failure"].
?A[artifact#state -> "evidence_unavailable"] <- ?A[artifact#receipt -> "success"; artifact#contentValid -> false].
?A[artifact#state -> "evidence_unavailable"] <- ?A[artifact#receipt -> "success"; artifact#receiptMatches -> false].
?A[artifact#state -> "evidence_unavailable"] <- ?A[artifact#receipt -> "success"; artifact#checkpointValid -> false].
?A[artifact#downloadAllowed -> true] <- ?A[artifact#state -> "recorded"].
?A[artifact#current -> "matches"] <- ?A[artifact#state -> "recorded"; artifact#observed -> "read"; artifact#hashMatches -> true].
?A[artifact#current -> "changed"] <- ?A[artifact#state -> "recorded"; artifact#observed -> "read"; artifact#hashMatches -> false].
?A[artifact#current -> "missing"] <- ?A[artifact#state -> "recorded"; artifact#observed -> "missing"].
?A[artifact#current -> "unavailable"] <- ?A[artifact#state -> "recorded"; artifact#observed -> "unavailable"].
?A[artifact#current -> "not_checked"] <- ?A[artifact#state -> "recorded"; artifact#observed -> "not_checked"].
