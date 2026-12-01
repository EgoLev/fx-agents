world open.
request[write#mayApprove -> true] <- request[write#settled -> true; write#current -> true;
    write#compatible -> true; write#clear -> true; write#capacity -> true].
request[write#reason -> "Der Entwurf wartet noch nicht auf Freigabe oder wurde gestoppt."] <- request[write#settled -> false].
request[write#reason -> "Das Gespräch wurde fortgesetzt. Bitte einen neuen Entwurf erstellen."] <- request[write#current -> false].
request[write#reason -> "Zugang, Regeln oder Dienstkonfiguration wurden geändert. Bitte einen neuen Entwurf prüfen."] <- request[write#compatible -> false].
request[write#reason -> "Eine frühere Ausführung ist ungeklärt. Bitte zuerst deren Belege prüfen."] <- request[write#clear -> false].
request[write#reason -> "Der Dienst hat derzeit keine Kapazität für eine weitere Ausführung."] <- request[write#capacity -> false].
