## 2026-12-27 — a third party added a second index beside the one we read, and every count stayed plausible

Ollama began to record pulled models in `manifests-v2` and emptied the old `manifests` entries. The weights stayed in the same `blobs`
folder, so our listing, move and backup still worked, on fewer and fewer models. A backup reported its files and its size and was
missing the newest models; the move's second step removed weights that a model it had never seen still named.

THE RULE: code that reads another program's store must also count what it did NOT understand there, and say it where the person acts
(the export dialog now says how many models a backup leaves out). "Found N" with no "could not read M" is a silence, not a result.

THE SECOND RULE: before removing an original because "nothing else names it", list every index the owner of that store has, not the one
index we happen to parse. An unknown folder beside the known one is a reason to keep everything.
