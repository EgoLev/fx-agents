# File inspection

Use stat on the user-selected workspace path. Report its observed type and size
in bytes. Explain that a directory's byte count describes its entry, not the sum
of descendant file sizes. A metadata observation does not reveal content or
certify file integrity. If the path is missing or outside the workspace, report
the observed limitation.

FrameX requires a successful metadata inspection before completion. This skill
does not add file access rights or enforce a per-file content-read prohibition;
follow the user's requested scope.
