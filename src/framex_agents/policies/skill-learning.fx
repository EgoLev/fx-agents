// Guidance lifecycle; no generated rule or Python source is executed.
world open.
candidate[learning#proposable -> true] <- candidate[learning#sourceComplete -> true; learning#sourceSettled -> true; learning#sourceStable -> true; learning#supportedWork -> true].
candidate[learning#activatable -> true] <- candidate[learning#proposable -> true; learning#reviewCount -> ?N; learning#reviewsAccepted -> true; learning#trialsStable -> true; learning#trialsCompleted -> true; learning#guidanceSelected -> true; learning#varied -> true; learning#expectedCurrent -> true; learning#exactPackage -> true] AND ?N >= 3.
