// The memory profile of the benchmark datasets (S, M, L): the slots the generator's people talk about,
// one view rule per slot and the derived reminder and gift idea. It plays the part of profile.fx in the
// agent: composed after the DreamRAG memory rules (src/framex_agents/policies/dreamrag.fx) and before the
// dataset's vocabulary.fx (people, places, procedures) and journal. bench.py states today as
// dr#clock[dr#today -> "2026-11-16"] (the dataset's meta.json).
//
// bench.py composes further rule files with --rules and takes a copy of the memory rules with --memory.

// Slots: three hold one current value, likes holds a list.
slot#livesIn:dr#Slot[dr#name -> "livesIn"; dr#functional -> true].
slot#worksAt:dr#Slot[dr#name -> "worksAt"; dr#functional -> true].
slot#birthday:dr#Slot[dr#name -> "birthday"; dr#functional -> true].
slot#likes:dr#Slot[dr#name -> "likes"; dr#functional -> false].
closed class dr#Place.

// What the router's exact route can answer (System overview, Route 1).
view#livesIn:dr#ViewSlot[dr#name -> "livesIn"]. view#worksAt:dr#ViewSlot[dr#name -> "worksAt"].
view#birthday:dr#ViewSlot[dr#name -> "birthday"]. view#likes:dr#ViewSlot[dr#name -> "likes"].
view#giftIdea:dr#ViewSlot[dr#name -> "giftIdea"].

// Current view, one rule per slot. A place must be one the assistant knows (vocabulary.fx).
?X[livesIn -> ?V] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#livesIn; dr#value -> ?V]
    AND ?P:dr#Place[dr#name -> ?V].
?X[worksAt -> ?V] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#worksAt; dr#value -> ?V].
?X[birthday -> ?V] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#birthday; dr#value -> ?V].
?X[likes -> ?V] <- ?M:dr#Memory[dr#current -> true; dr#about -> ?X; dr#slot -> slot#likes; dr#value -> ?V].

// Derived (needs today): an upcoming birthday of someone whose taste we know yields a reminder and a gift
// idea. Forgetting the birthday or the taste removes both.
?X[reminder -> ?D] <- ?X:dr#Person[birthday -> ?D] AND dr#clock[dr#today -> ?N] AND ?N <= ?D AND ?X[likes -> ?G].
?X[giftIdea -> ?G] <- ?X[reminder -> ?D] AND ?X[likes -> ?G].
