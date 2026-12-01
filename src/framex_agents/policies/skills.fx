// Skill metadata is trusted operator data. Guidance never becomes rules.
world open.
closed slot skills#capabilitySatisfied.
closed slot skills#hasMissingCapability.
closed slot skills#checkSatisfied.
closed slot skills#hasMissingCheck.
closed slot skills#modeMatches.

?R[skills#capabilitySatisfied -> true] <- ?R:skills#Requirement[skills#capability -> ?Name]
    AND ?C:skills#Grant[skills#capability -> ?Name].
?S[skills#missingCapability -> ?Name] <- ?R:skills#Requirement[skills#skill -> ?S; skills#capability -> ?Name]
    AND NOT ?R[skills#capabilitySatisfied -> true].
?S[skills#hasMissingCapability -> true] <- ?S[skills#missingCapability -> ?Name].
?S[skills#eligible -> true] <- ?S:skills#Skill AND NOT ?S[skills#hasMissingCapability -> true].
?S[skills#eligible -> false] <- ?S:skills#Skill[skills#hasMissingCapability -> true].

// Observations are supplied only to the read-only audit projection. They name
// successful, recorded calls from this task; prose and parent history do not count.
?C[skills#checkSatisfied -> true] <- ?C:skills#Check[skills#name -> "source_read"]
    AND ?O:skills#Observation[skills#tool -> "_praxis_read"; skills#succeeded -> true].
?C[skills#checkSatisfied -> true] <- ?C:skills#Check[skills#name -> "metadata_inspected"]
    AND ?O:skills#Observation[skills#tool -> "_praxis_stat"; skills#succeeded -> true].
?S[skills#missingCheck -> ?Name] <- ?C:skills#Check[skills#skill -> ?S; skills#name -> ?Name]
    AND NOT ?C[skills#checkSatisfied -> true].
?S[skills#hasMissingCheck -> true] <- ?S[skills#missingCheck -> ?Name].
?S[skills#modeMatches -> true] <- ?S:skills#Skill[skills#completionMode -> ?Mode] AND skillsTask[skills#mode -> ?Mode].
?S[skills#modeMatches -> false] <- ?S:skills#Skill[skills#completionMode -> ?Expected]
    AND skillsTask[skills#mode -> ?Actual] AND ?Expected != ?Actual.
?S[skills#auditPassed -> true] <- ?S:skills#Skill[skills#eligible -> true; skills#modeMatches -> true]
    AND NOT ?S[skills#hasMissingCheck -> true].
?S[skills#auditPassed -> false] <- ?S:skills#Skill[skills#eligible -> false].
?S[skills#auditPassed -> false] <- ?S:skills#Skill[skills#hasMissingCheck -> true].
?S[skills#auditPassed -> false] <- ?S:skills#Skill[skills#modeMatches -> false].
