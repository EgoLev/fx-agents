// Birthday reminder and gift idea (user request of 24 November 2026; the VL07 "derived memories" example).
// birthday is stored as "MM-DD", without a year. The next birthday is this year's date, or next year's once it
// has passed; a reminder is due from fourteen days before it, and a gift idea is what that person likes.
// Nobody states these facts: the rules derive them, and forgetting the birthday or the taste removes them.
?X[next_birthday -> ?This] <- ?X[birthday -> ?MD] AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?This := concat(text(?Y), concat("-", ?MD)) AND ?D := days(?This) AND ?Now := days(?T) AND ?D >= ?Now.
?X[next_birthday -> ?Next] <- ?X[birthday -> ?MD] AND dr#clock[dr#today -> ?T; dr#year -> ?Y]
    AND ?This := concat(text(?Y), concat("-", ?MD)) AND ?D := days(?This) AND ?Now := days(?T) AND ?D < ?Now
    AND ?Y2 := ?Y + 1 AND ?Next := concat(text(?Y2), concat("-", ?MD)).
?X[reminder -> ?N] <- ?X[next_birthday -> ?N] AND dr#clock[dr#today -> ?T]
    AND ?D := days(?N) AND ?Now := days(?T) AND ?Left := ?D - ?Now AND ?Left <= 14.
?X[gift_idea -> ?G] <- ?X[reminder -> ?N] AND ?X[likes -> ?G].
