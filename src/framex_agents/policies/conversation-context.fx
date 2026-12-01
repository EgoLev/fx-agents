// Historical projection only. No current claim or capability follows from it.
world open.
?T[history#projection -> "full"] <- ?T[history#compact -> false].
?T[history#projection -> "full"] <- ?T[history#compact -> true; history#recent -> true].
?T[history#projection -> "full"] <- ?T[history#compact -> true; history#recent -> false; history#settled -> false].
?T[history#projection -> "full"] <- ?T[history#compact -> true; history#recent -> false; history#settled -> true; history#completed -> false].
?T[history#projection -> "excerpt"] <- ?T[history#compact -> true; history#recent -> false; history#settled -> true; history#completed -> true].
