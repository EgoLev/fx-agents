// Scoped, quote-supported memory. Host observations are evidence, not rules.
world open.
closed slot mem#knownKey.
closed slot mem#authorized.
closed slot mem#superseded.
closed slot mem#conflicted.
closed slot mem#hasCurrent.
closed slot mem#hasConflict.

?C[mem#knownKey -> true] <- ?C:mem#Candidate[mem#key -> ?Name] AND ?K:mem#Key[mem#name -> ?Name].
?C[mem#authorized -> true] <- ?C:mem#Candidate[mem#source -> ?S] AND ?S:mem#Source[mem#origin -> "user"; mem#active -> true].
?C[mem#accepted -> true] <- ?C:mem#Candidate[mem#knownKey -> true; mem#authorized -> true; mem#quoteFound -> true; mem#quote -> ?Quote] AND ?Quote != "".
?C[mem#rejected -> "unknown memory key"] <- ?C:mem#Candidate AND NOT ?C[mem#knownKey -> true].
?C[mem#rejected -> "source is withdrawn or lacks user authority"] <- ?C:mem#Candidate AND NOT ?C[mem#authorized -> true].
?C[mem#rejected -> "quote is not in the original user request"] <- ?C:mem#Candidate[mem#quoteFound -> false].

// A later user source replaces older claims on a single-valued key. Claims
// from the same source share an order and cannot erase each other's conflict.
?Old[mem#superseded -> true] <- ?Old:mem#Candidate[mem#accepted -> true; mem#key -> ?Name; mem#source -> ?S1]
    AND ?New:mem#Candidate[mem#accepted -> true; mem#key -> ?Name; mem#source -> ?S2]
    AND ?K:mem#Key[mem#name -> ?Name; mem#single -> true]
    AND ?S1[mem#order -> ?First] AND ?S2[mem#order -> ?Second] AND ?First < ?Second.
?A[mem#conflicted -> true] <- ?A:mem#Candidate[mem#accepted -> true; mem#key -> ?Name; mem#value -> ?V1]
    AND ?B:mem#Candidate[mem#accepted -> true; mem#key -> ?Name; mem#value -> ?V2]
    AND ?K:mem#Key[mem#name -> ?Name; mem#single -> true] AND ?V1 != ?V2
    AND NOT ?A[mem#superseded -> true] AND NOT ?B[mem#superseded -> true].
?C[mem#current -> true] <- ?C:mem#Candidate[mem#accepted -> true]
    AND NOT ?C[mem#superseded -> true] AND NOT ?C[mem#conflicted -> true].
?K[mem#hasCurrent -> true] <- ?K:mem#Key[mem#name -> ?Name] AND ?C:mem#Candidate[mem#key -> ?Name; mem#current -> true].
?K[mem#hasConflict -> true] <- ?K:mem#Key[mem#name -> ?Name] AND ?C:mem#Candidate[mem#key -> ?Name; mem#conflicted -> true].
?K[mem#state -> "known"] <- ?K:mem#Key[mem#hasCurrent -> true].
?K[mem#state -> "conflict"] <- ?K:mem#Key[mem#hasConflict -> true].
?K[mem#state -> "unknown"] <- ?K:mem#Key AND NOT ?K[mem#hasCurrent -> true] AND NOT ?K[mem#hasConflict -> true].
memory[mem#needsClarification -> true] <- ?K:mem#Key[mem#hasConflict -> true].
