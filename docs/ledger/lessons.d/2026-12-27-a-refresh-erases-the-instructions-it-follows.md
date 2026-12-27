## 2026-12-27 — the step that refreshes the page erased the instructions it had just written, and every part of it passed its tests

A person could not install Ollama from the app and saw no error. The verified command, the refusal and the failed run's log were all written
correctly into the install box; the set-up button then refreshed every panel, and the box's own loader redrew itself empty. Each function
was right alone and tested alone. Only the button that calls both, clicked in a real browser on the shipped page, showed it.

THE RULE: a panel that a refresh redraws must know what it is holding for the person (`_ollamaKeep`), and is only emptied by the state it was
waiting for. Test the refresh AFTER the message, not only the message.

THE SECOND RULE: when the report is "it does not work", run the third party's REAL script or program before reading our own code again. Ollama's
`install.sh` refused for a missing `zstd`, and with an NVIDIA card ended with an error after a complete install; its `server/download.go`
showed that a falling percentage is a lost connection's bytes taken back, not the stalled part everyone had assumed.

THE THIRD: check the storage format of the version people install, not the one a module was written for. Ollama's model names moved from files
under `manifests` to links under `manifests-v2`; a copy that knew only the first looked complete, because every large file was there.
