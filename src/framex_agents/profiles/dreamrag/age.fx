// Ages in DreamRAG (user decision of 22 November 2026): remember what was said, derive what follows.
// Stored slots: age_said (an age, with the day the user said it), birthday ("MM-DD"), born (a year).
// Derived: born_year, age_now (exact, needs the birthday) and age_now_range ("18-19" without it).
// journal.fx states today (dr#clock) and the day of each utterance; dr#valueNumber is a value
// that is a whole number. A birthday on 29 February has no day in other years: no value, not a guess.
closed slot dr#hasBirthday.
?X[dr#hasBirthday -> true] <- ?X[birthday -> ?MD].

// The year of birth, stated outright.
?X[born_year -> ?B] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#born;
                                      dr#valueNumber -> ?B].
// The year of birth from a stated age, the day it was said and the birthday.
?X[born_year -> ?B] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#age_said;
                                      dr#valueNumber -> ?N; dr#of -> ?U]
    AND ?U[dr#day -> ?Said; dr#year -> ?YS] AND ?X[birthday -> ?MD]
    AND ?S := days(?Said) AND ?D := days(concat(text(?YS), concat("-", ?MD))) AND ?S >= ?D AND ?B := ?YS - ?N.
?X[born_year -> ?B] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#age_said;
                                      dr#valueNumber -> ?N; dr#of -> ?U]
    AND ?U[dr#day -> ?Said; dr#year -> ?YS] AND ?X[birthday -> ?MD]
    AND ?S := days(?Said) AND ?D := days(concat(text(?YS), concat("-", ?MD))) AND ?S < ?D AND ?B := ?YS - ?N - 1.

// The age today, exact: year of birth and birthday known.
?X[age_now -> ?A] <- ?X[born_year -> ?B; birthday -> ?MD] AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?NowD := days(?T) AND ?D := days(concat(text(?Y), concat("-", ?MD))) AND ?NowD >= ?D AND ?A := ?Y - ?B.
?X[age_now -> ?A] <- ?X[born_year -> ?B; birthday -> ?MD] AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?NowD := days(?T) AND ?D := days(concat(text(?Y), concat("-", ?MD))) AND ?NowD < ?D AND ?A := ?Y - ?B - 1.

// Without the birthday only a range follows. From a stated age: the whole years since it was said
// (counted on the anniversary of that day) plus the age, or one more if the birthday has passed since.
?X[age_now_range -> ?R] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#age_said;
                                          dr#valueNumber -> ?N; dr#of -> ?U]
    AND NOT ?X[dr#hasBirthday -> true] AND ?U[dr#year -> ?YS; dr#monthDay -> ?SMD]
    AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?NowD := days(?T) AND ?D := days(concat(text(?Y), concat("-", ?SMD))) AND ?NowD >= ?D
    AND ?L := ?N + ?Y - ?YS AND ?H := ?L + 1 AND ?R := concat(text(?L), concat("-", text(?H))).
?X[age_now_range -> ?R] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#age_said;
                                          dr#valueNumber -> ?N; dr#of -> ?U]
    AND NOT ?X[dr#hasBirthday -> true] AND ?U[dr#year -> ?YS; dr#monthDay -> ?SMD]
    AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?NowD := days(?T) AND ?D := days(concat(text(?Y), concat("-", ?SMD))) AND ?NowD < ?D
    AND ?L := ?N + ?Y - ?YS - 1 AND ?H := ?L + 1 AND ?R := concat(text(?L), concat("-", text(?H))).
// From a stated year of birth: this year minus it, or one less before the birthday.
?X[age_now_range -> ?R] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#born;
                                          dr#valueNumber -> ?B]
    AND NOT ?X[dr#hasBirthday -> true] AND dr#clock[dr#year -> ?Y]
    AND ?L := ?Y - ?B - 1 AND ?H := ?Y - ?B AND ?R := concat(text(?L), concat("-", text(?H))).
