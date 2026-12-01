// DreamRAG memory rules (System overview, boxes "FrameX memory rules", "When?", "Archive" and
// "Accept an episode"). The rules decide what becomes a memory, what supersedes what, what conflicts,
// what the current view is, which procedure is current, when to dream, what leaves the active memory
// and which episodes become memory. A model only proposes; Python only checks quotes and states facts.
//
// It grew out of DreamRAG lite (applications/dreamrag/memory.fx, 21 November 2026) and the full
// DreamRAG system (procedures.fx and dream.fx, 20 to 23 November 2026), made generic: the people,
// slots and procedures come from the memory profile (profile.fx); the messages and proposals are the
// journal (journal.fx). A message uN has a date (saidAt) and a speaker; the agent's own requests are
// messages of the speaker me, dated to the moment they were made.
//
// Absence is unknown: a value never stated is not false. Proposal, memory and view slots
// have distinct names, because negation is stratified per slot name.
world open.

closed class dr#Person.
closed class dr#Slot.
closed class dr#Procedure.
closed slot dr#quoteFound.
closed slot dr#knownSlot.
closed slot dr#knownSubject.
closed slot dr#knownProcedure.
closed slot dr#detailInQuote.
closed slot dr#ownStory.
closed slot dr#activeSource.
closed slot dr#selfSaid.
closed slot dr#overruledBy.
closed slot dr#superseded.
closed slot dr#conflicted.
closed slot dr#current.
closed slot dr#stepSuperseded.
closed slot dr#hasStepAt.
closed slot dr#sameDateActive.
closed slot dr#holdsMemory.

// ---- accept: known person · slot in schema · quote found (and a message that was not forgotten) ----
?P[dr#knownSlot -> true] <- ?P:dr#Proposal[dr#slotText -> ?N] AND ?S:dr#Slot[dr#name -> ?N].
?P[dr#knownSubject -> true] <- ?P:dr#Proposal[dr#subjectText -> ?N] AND ?X:dr#Person[dr#name -> ?N].
?P[dr#activeSource -> true] <- ?P:dr#Proposal[dr#of -> ?U] AND ?U:dr#Utterance[dr#active -> true].
?P:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V; dr#saidBy -> ?Sp; dr#validFrom -> ?T]
    <- ?P:dr#Proposal[dr#of -> ?U; dr#subjectText -> ?N; dr#slotText -> ?SN; dr#valueText -> ?V;
                        dr#quote -> ?Q; dr#quoteFound -> true; dr#activeSource -> true]
       AND ?Q != "" AND ?X:dr#Person[dr#name -> ?N] AND ?S:dr#Slot[dr#name -> ?SN]
       AND ?U:dr#Utterance[dr#speaker -> ?Sp; dr#saidAt -> ?T].
// Rejection reasons stay visible.
?P[dr#rejected -> "quote not found in the message"] <- ?P:dr#Proposal AND NOT ?P[dr#quoteFound -> true].
?P[dr#rejected -> "slot not in the memory profile"] <- ?P:dr#Proposal AND NOT ?P[dr#knownSlot -> true].
?P[dr#rejected -> "person not in the memory profile"] <- ?P:dr#Proposal AND NOT ?P[dr#knownSubject -> true].
?P[dr#rejected -> "the message was forgotten"] <- ?P:dr#Proposal AND NOT ?P[dr#activeSource -> true].

// ---- authority: a memory a person stated about themselves (speaker = subject) is self-said; any
// other memory is hearsay. Hearsay never overrides or ties with a self-said memory of the same slot;
// hearsay still counts while the person has said nothing about that slot ----
?M[dr#selfSaid -> true] <- ?M:dr#Memory[dr#about -> ?X; dr#saidBy -> ?X].
// ---- supersede: on a one-value slot the later date wins, also when it repeats the value, so a
// clarification settles an earlier conflict. Within one authority level only, plus: hearsay is
// overruled by any self-said memory of the same person and slot, earlier, same day or later ----
// A self-statement supersedes every earlier memory (self-said or hearsay).
?M1[dr#superseded -> true] <- ?M1:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T1]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T2; dr#selfSaid -> true]
    AND ?S[dr#functional -> true] AND ?T1 < ?T2.
// Hearsay supersedes earlier hearsay.
?M1[dr#superseded -> true] <- ?M1:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T1]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T2]
    AND ?S[dr#functional -> true] AND ?T1 < ?T2
    AND NOT ?M1[dr#selfSaid -> true] AND NOT ?M2[dr#selfSaid -> true].
// Hearsay is overruled by a self-statement of the same person and slot, whatever its date.
?M1[dr#overruledBy -> ?M2] <- ?M1:dr#Memory[dr#about -> ?X; dr#slot -> ?S]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#selfSaid -> true]
    AND ?S[dr#functional -> true] AND NOT ?M1[dr#selfSaid -> true].
?M1[dr#superseded -> true] <- ?M1[dr#overruledBy -> ?M2].
// ---- conflict: same date, two values, same authority -> ask. Neither is current until a later
// message settles it ----
?M1[dr#conflicted -> true] <- ?M1:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V1; dr#validFrom -> ?T; dr#selfSaid -> true]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V2; dr#validFrom -> ?T; dr#selfSaid -> true]
    AND ?S[dr#functional -> true] AND ?V1 != ?V2 AND ?M1 != ?M2.
?M1[dr#conflicted -> true] <- ?M1:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V1; dr#validFrom -> ?T]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#value -> ?V2; dr#validFrom -> ?T]
    AND ?S[dr#functional -> true] AND ?V1 != ?V2 AND ?M1 != ?M2
    AND NOT ?M1[dr#selfSaid -> true] AND NOT ?M2[dr#selfSaid -> true].
// ---- current view: one rule per slot in profile.fx reads the current memories ----
?M[dr#current -> true] <- ?M:dr#Memory AND NOT ?M[dr#superseded -> true] AND NOT ?M[dr#conflicted -> true].
?X[dr#needsClarification -> ?S] <- ?M:dr#Memory[dr#conflicted -> true; dr#about -> ?X; dr#slot -> ?S]
    AND NOT ?M[dr#superseded -> true].
// ---- derived (reminder, gift idea, ages: they need today, dr#clock) are rules of the profile ----

// ---- procedures: steps, versions, «unclear». A model proposes the steps of a procedure from one message;
// the same contract as a statement: a verbatim quote and a procedure the profile knows ----
?P[dr#knownProcedure -> true] <- ?P:dr#StepProposal[dr#procedureText -> ?N] AND ?R:dr#Procedure[dr#name -> ?N].
?P[dr#activeSource -> true] <- ?P:dr#StepProposal[dr#of -> ?U] AND ?U:dr#Utterance[dr#active -> true].
?P:dr#Step[dr#procedure -> ?R; dr#stepNo -> ?K; dr#stepText -> ?T; dr#fromUtterance -> ?U; dr#version -> ?D]
    <- ?P:dr#StepProposal[dr#of -> ?U; dr#procedureText -> ?N; dr#stepNo -> ?K; dr#stepText -> ?T;
                          dr#quote -> ?Q; dr#quoteFound -> true; dr#activeSource -> true]
       AND ?Q != "" AND ?R:dr#Procedure[dr#name -> ?N] AND ?U:dr#Utterance[dr#saidAt -> ?D].
?P[dr#rejected -> "quote not found in the message"] <- ?P:dr#StepProposal AND NOT ?P[dr#quoteFound -> true].
?P[dr#rejected -> "procedure not in the memory profile"] <- ?P:dr#StepProposal AND NOT ?P[dr#knownProcedure -> true].
?P[dr#rejected -> "the message was forgotten"] <- ?P:dr#StepProposal AND NOT ?P[dr#activeSource -> true].
// Versions: the steps of a later message replace every step of an earlier one.
?S1[dr#stepSuperseded -> true] <- ?S1:dr#Step[dr#procedure -> ?R; dr#version -> ?D1]
    AND ?S2:dr#Step[dr#procedure -> ?R; dr#version -> ?D2] AND ?D1 < ?D2.
?R[dr#currentStep -> ?S] <- ?S:dr#Step[dr#procedure -> ?R] AND NOT ?S[dr#stepSuperseded -> true].
// Unclear: two descriptions with the same date from different messages.
?R[dr#procedureUnclear -> true] <- ?R[dr#currentStep -> ?S1] AND ?R[dr#currentStep -> ?S2]
    AND ?S1[dr#fromUtterance -> ?U1] AND ?S2[dr#fromUtterance -> ?U2] AND ?U1 != ?U2.
// A gap in the numbering of the current version: step K exists, step K-1 does not.
?R[dr#hasStepAt -> ?K] <- ?R[dr#currentStep -> ?S] AND ?S[dr#stepNo -> ?K].
?R[dr#missingStep -> ?J] <- ?R[dr#hasStepAt -> ?K] AND ?K > 1 AND ?J := ?K - 1 AND NOT ?R[dr#hasStepAt -> ?J].

// ======== 3 · CONSOLIDATE / DREAM ========
// ---- When? at least 50 new messages and at least 60 quiet minutes. Python states
// dr#night[dr#newUtterances -> N; dr#quietMinutes -> M] and asks ----
dr#night[dr#dreamDue -> true] <- dr#night[dr#newUtterances -> ?N; dr#quietMinutes -> ?M] AND ?N >= 50 AND ?M >= 60.

// ---- Archive: outdated and rejected memories leave the active memory, with their source; a same-day
// contradiction stays active (a superseded memory stays while another memory of the same person, slot
// and date is still active) ----
?M[dr#sameDateActive -> true] <- ?M:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T]
    AND ?M2:dr#Memory[dr#about -> ?X; dr#slot -> ?S; dr#validFrom -> ?T] AND ?M2 != ?M AND NOT ?M2[dr#superseded -> true].
?M[dr#archive -> "outdated"] <- ?M:dr#Memory[dr#superseded -> true] AND NOT ?M[dr#sameDateActive -> true].
?S[dr#archive -> "outdated"] <- ?S:dr#Step[dr#stepSuperseded -> true].
// Rejected proposals of messages that still count; a forgotten message stays in the journal, so the
// rules can still show why it no longer counts.
?P[dr#archive -> "rejected"] <- ?P[dr#rejected -> ?R; dr#activeSource -> true].

// ---- Episodes (LLM): a model reads the new messages that hold no memory ----
?U[dr#holdsMemory -> true] <- ?M:dr#Memory[dr#of -> ?U].
?U[dr#holdsMemory -> true] <- ?S:dr#Step[dr#fromUtterance -> ?U].
?U[dr#holdsMemory -> true] <- ?E:dr#Episode[dr#fromUtterance -> ?U].
?U[dr#dreamInput -> true] <- ?U:dr#Utterance[dr#active -> true; dr#pending -> true] AND NOT ?U[dr#holdsMemory -> true].

// ---- Accept an episode: quote in the message (quoteFound, the one check Python makes) · detail in the
// quote · it is the speaker's own story ----
?E[dr#activeSource -> true] <- ?E:dr#EpisodeProposal[dr#of -> ?U] AND ?U:dr#Utterance[dr#active -> true].
?E[dr#detailInQuote -> true] <- ?E:dr#EpisodeProposal[dr#quote -> ?Q; dr#detailText -> ?D] AND ?D != ""
    AND ?H := hasWord(?Q, ?D) AND ?H = true.
?E[dr#ownStory -> true] <- ?E:dr#EpisodeProposal[dr#of -> ?U; dr#subjectText -> ?N]
    AND ?X:dr#Person[dr#name -> ?N] AND ?U:dr#Utterance[dr#speaker -> ?X].
?E:dr#Episode[dr#about -> ?X; dr#topic -> ?T; dr#detail -> ?D; dr#quoted -> ?Q; dr#fromUtterance -> ?U]
    <- ?E:dr#EpisodeProposal[dr#of -> ?U; dr#subjectText -> ?N; dr#topicText -> ?T; dr#detailText -> ?D;
                             dr#quote -> ?Q; dr#quoteFound -> true; dr#detailInQuote -> true; dr#ownStory -> true;
                             dr#activeSource -> true]
       AND ?X:dr#Person[dr#name -> ?N].
?E[dr#rejected -> "quote not found in the message"] <- ?E:dr#EpisodeProposal AND NOT ?E[dr#quoteFound -> true].
?E[dr#rejected -> "detail not in the quote"] <- ?E:dr#EpisodeProposal AND NOT ?E[dr#detailInQuote -> true].
?E[dr#rejected -> "not the speaker's own story"] <- ?E:dr#EpisodeProposal AND NOT ?E[dr#ownStory -> true].
?E[dr#rejected -> "the message was forgotten"] <- ?E:dr#EpisodeProposal AND NOT ?E[dr#activeSource -> true].
