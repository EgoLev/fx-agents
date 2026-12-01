// Appended to search.fx only for a task with optional search, so that the policy text bound
// into every other task stays byte-identical to the one before 18 November 2026.
// Optional search (user decision of 18 November 2026): search is permitted but not owed.
// A task that did not search is satisfied; a task that searched must still read a result.
assessment[web#satisfied -> true] <- assessment[web#optional -> true; web#queried -> false].
