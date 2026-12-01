// Relations in DreamRAG (user decision of 22 November 2026): things and the links between them.
// The profile's relations link two things (child, partner, works_at, ...); their types follow from the
// relations' domain and range (profile.fx). These rules derive links nobody stated.

// Parent: the inverse of child.
?C[parent -> ?P] <- ?P[child -> ?C].
// Family: partner, child or parent, in both directions.
?X[family -> ?Y] <- ?X[partner -> ?Y].
?X[family -> ?Y] <- ?X[child -> ?Y].
?X[family -> ?Y] <- ?X[parent -> ?Y].
?Y[family -> ?X] <- ?X[family -> ?Y].
// Belongs to: an organisation someone works at, leads, co-directs or founded, and what it is part of.
?X[belongs_to -> ?O] <- ?X[works_at -> ?O].
?X[belongs_to -> ?O] <- ?X[leads -> ?O].
?X[belongs_to -> ?O] <- ?X[co_directs -> ?O].
?X[belongs_to -> ?P] <- ?X[belongs_to -> ?O] AND ?O[part_of -> ?P].
