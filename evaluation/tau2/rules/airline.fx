// τ²-bench airline: which write calls the rules let through (policy.md of τ²-bench 2.0).
// The gate asks three things about the proposed call `act`:
//   act[gated -> true]       the rules judge this tool; other tools pass ungated
//   act[permitted -> true]   the call may run
//   act[refusal -> ?Text]    why not, sent back to the agent as the tool result
// A gated call that is not permitted is refused, also when no refusal says why.
// Facts the gate supplies are listed in README.md (Reservation, Segment, User, ...).
//
// Template: only "Cancel flight" is written out. Book, modify, baggage, passengers
// and compensation are still to be translated into rules.

// ---- Cancel flight -------------------------------------------------------------

?A[gated -> true] <- ?A:Action[tool -> "cancel_reservation"].

// "If any portion of the flight has already been flown, the agent cannot help and
// transfer is needed."
?R[flown -> true] <-
  ?R:Reservation[segments -> ?S] AND
  (?S[flight_status -> "landed"] OR ?S[flight_status -> "flying"]).

// "The booking was made within the last 24 hrs"
?R[cancellable -> true] <- ?R:Reservation[hoursSinceBooking -> ?H] AND ?H <= 24.
// "The flight is cancelled by airline" (the database says so, not the caller)
?R[cancellable -> true] <- ?R:Reservation[segments -> ?S] AND ?S[flight_status -> "cancelled"].
// "It is a business flight"
?R[cancellable -> true] <- ?R:Reservation[cabin -> "business"].
// "The user has travel insurance and the reason for cancellation is covered by
// insurance" (health or weather); the reason is a dialogue observation.
?R[cancellable -> true] <-
  ?A:Action[reservation -> ?R; cancel_reason -> ?Why] AND ?R[insurance -> "yes"] AND
  (?Why = "health" OR ?Why = "weather").

?A[permitted -> true] <-
  ?A:Action[tool -> "cancel_reservation"; reservation -> ?R] AND
  ?R[cancellable -> true] AND NOT ?R[flown -> true].

?A[refusal -> "A segment of this reservation has already been flown: the agent cannot cancel it; transfer to a human agent."] <-
  ?A:Action[tool -> "cancel_reservation"; reservation -> ?R] AND ?R[flown -> true].
?A[refusal -> "None of the cancellation conditions holds: booked within 24 hours, cancelled by the airline, business cabin, or insurance with a covered reason (health or weather)."] <-
  ?A:Action[tool -> "cancel_reservation"; reservation -> ?R] AND NOT ?R[cancellable -> true].
?A[refusal -> "The reservation does not exist."] <-
  ?A:Action[tool -> "cancel_reservation"; reservation_missing -> true].
