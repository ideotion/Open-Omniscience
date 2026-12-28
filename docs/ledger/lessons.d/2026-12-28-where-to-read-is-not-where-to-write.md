## 2026-12-28 — one function answered "where do the models live" for the backup and for the restore, and learning to see more folders broke the restore

`default_store()` returned the first folder that holds readable models. It served the backup (which reads) and the restore (which writes).
When the listing learned Ollama's `manifests-v2`, the service's folder became visible: right for the backup, and a folder of another
user for the restore, which then stopped with "Permission denied". 0.7.1 had restored into the app's own folder because it saw nothing
in the service's. Every test of the new listing passed, since each restore test named its target.

THE RULE: a place to read from and a place to write to are two questions, also when one path answers both today. Before widening what a
finder can find, list its callers and ask of each what it does with the answer; a caller that writes must ask whether it can.

THE SECOND RULE: test a restore at least once with no target given, as an ordinary user, beside a folder of another owner. A test that
passes its own target proves the copying and not the choice of the place.
