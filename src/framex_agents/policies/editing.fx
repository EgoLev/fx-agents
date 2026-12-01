// Observed file conditions, explicit rights and checkpoint scope govern changes.
world open.
change[edit#permitted -> true] <- change[edit#granted -> true; edit#active -> true;
    edit#sourceKnown -> true; edit#fileEligible -> true; edit#expectedMatches -> true;
    edit#replacementFits -> true; edit#different -> true; edit#checkpointKnown -> true].
change[edit#reason -> "Editing was not granted."] <- change[edit#granted -> false].
change[edit#reason -> "Task execution has stopped."] <- change[edit#active -> false].
change[edit#reason -> "Read this path and use its recorded SHA-256 before changing it."] <- change[edit#sourceKnown -> false].
change[edit#reason -> "Only bounded, owned, regular UTF-8 files without links or extended attributes can be changed."] <- change[edit#fileEligible -> false].
change[edit#reason -> "The file changed since the selected read. Read it again before replanning."] <- change[edit#expectedMatches -> false].
change[edit#reason -> "Replacement content exceeds its bound."] <- change[edit#replacementFits -> false].
change[edit#reason -> "Replacement content is unchanged."] <- change[edit#different -> false].
change[edit#reason -> "Checkpoint is outside the selected scope, unconfirmed, corrupt or does not undo the selected version."] <- change[edit#checkpointKnown -> false].
