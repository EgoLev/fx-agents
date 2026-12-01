// Regression cases for policies/dreamrag.fx with profile.fx: a move, a same-utterance
// conflict left open, a list slot, three rejections and a forgotten utterance.
// Absence is unknown, never false: a superseded or forgotten value is no longer known.
world open.

u1:dr#Utterance[dr#saidAt -> "2026-09-01"; dr#speaker -> me; dr#order -> 1; dr#active -> true].
u2:dr#Utterance[dr#saidAt -> "2026-09-02"; dr#speaker -> me; dr#order -> 2; dr#active -> true].
u3:dr#Utterance[dr#saidAt -> "2026-09-03"; dr#speaker -> me; dr#order -> 3; dr#active -> true].
u4:dr#Utterance[dr#saidAt -> "2026-09-04"; dr#speaker -> me; dr#order -> 4; dr#active -> false].
// u1 "Alice lives in Zurich and likes jazz."
c1:dr#Proposal[dr#of -> u1; dr#subjectText -> "alice"; dr#slotText -> "lives_in"; dr#valueText -> "Zurich";
    dr#quote -> "Alice lives in Zurich"; dr#quoteFound -> true; dr#valueInQuote -> true].
c2:dr#Proposal[dr#of -> u1; dr#subjectText -> "alice"; dr#slotText -> "likes"; dr#valueText -> "jazz";
    dr#quote -> "likes jazz"; dr#quoteFound -> true; dr#valueInQuote -> true].
// u2 "Alice moved to Bern. Bob's birthday is 3 May or 5 May, I forget." (a conflict within one utterance)
c3:dr#Proposal[dr#of -> u2; dr#subjectText -> "alice"; dr#slotText -> "lives_in"; dr#valueText -> "Bern";
    dr#quote -> "Alice moved to Bern"; dr#quoteFound -> true; dr#valueInQuote -> true].
c4:dr#Proposal[dr#of -> u2; dr#subjectText -> "bob"; dr#slotText -> "birthday"; dr#valueText -> "05-03";
    dr#quote -> "3 May"; dr#quoteFound -> true; dr#valueInQuote -> true].
c5:dr#Proposal[dr#of -> u2; dr#subjectText -> "bob"; dr#slotText -> "birthday"; dr#valueText -> "05-05";
    dr#quote -> "5 May"; dr#quoteFound -> true; dr#valueInQuote -> true].
// u3 "Alice also likes hiking." plus three proposals the rules reject
c6:dr#Proposal[dr#of -> u3; dr#subjectText -> "alice"; dr#slotText -> "likes"; dr#valueText -> "hiking";
    dr#quote -> "likes hiking"; dr#quoteFound -> true; dr#valueInQuote -> true].
c7:dr#Proposal[dr#of -> u3; dr#subjectText -> "alice"; dr#slotText -> "likes"; dr#valueText -> "opera";
    dr#quote -> "loves opera"; dr#quoteFound -> false; dr#valueInQuote -> true].
c8:dr#Proposal[dr#of -> u3; dr#subjectText -> "carol"; dr#slotText -> "likes"; dr#valueText -> "tea";
    dr#quote -> "likes hiking"; dr#quoteFound -> true; dr#valueInQuote -> false].
c9:dr#Proposal[dr#of -> u3; dr#subjectText -> "alice"; dr#slotText -> "works_at"; dr#valueText -> "ACME";
    dr#quote -> "likes hiking"; dr#quoteFound -> true; dr#valueInQuote -> false].
// u4 "Bob's birthday is 5 May." forgotten afterwards, so the conflict stays open
c10:dr#Proposal[dr#of -> u4; dr#subjectText -> "bob"; dr#slotText -> "birthday"; dr#valueText -> "05-05";
    dr#quote -> "Bob's birthday is 5 May"; dr#quoteFound -> true; dr#valueInQuote -> true].

expect true: alice[lives_in -> "Bern"].
expect unknown: alice[lives_in -> "Zurich"].
expect true: c1[dr#superseded -> true].
expect true: alice[likes -> "jazz"].
expect true: alice[likes -> "hiking"].
expect true: c4[dr#conflicted -> true].
expect unknown: bob[birthday -> "05-03"].
expect true: bob[dr#needsClarification -> slot#birthday].
expect true: c7[dr#rejected -> "quote not found in the message"].
expect true: c8[dr#rejected -> "person not in the memory profile"].
expect true: c9[dr#rejected -> "slot not in the memory profile"].
expect true: c10[dr#rejected -> "the message was forgotten"].
expect unknown: bob[birthday -> "05-05"].
