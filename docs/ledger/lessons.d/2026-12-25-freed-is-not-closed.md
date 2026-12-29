## 2026-12-25 — a deleted file's blocks are not free while anything of ours has it open, and SQLite empties a log without writing it

Rows 1579 and 1627. An overwrite of the free disk space after a panic wipe wrote around the erased library: this process still had it
open in three places. The wipe's own kept descriptors (about 15 s); a connection a request was using when the pool was closed, which
goes back to the REPLACED pool and stays open there for the life of the app; and the one descriptor R789's readers keep on the library.
No test met it, because a test client has no busy page: a real browser did, at the first try.

THE RULE: before writing over freed space, list `/proc/self/fd` for "(deleted)" and wait until none is the store's. Count what is left and
say it.

FACTS (measured): SQLite's TRUNCATE checkpoint and the last close free the log's blocks unwritten. To write a log over
safely, make SQLite start it again first: after a RESTART checkpoint, one transaction that spills out of its cache and is then ROLLED BACK writes a new
log header (new salts), so no old frame is valid any more, and commits nothing. The first version used two small committed saves instead; those left frames
a slow reader could hold on to, and then the log could not be emptied at all (found in review). The second
version took the new salts as proof that ITS transaction had started the log over; another connection's save between the RESTART and `BEGIN IMMEDIATE`
starts it over with the very same salts (old + 1), and overwriting that save's page 1 destroyed the library (found in review, before any release).
What was seen before a lock says nothing under it: with the write lock held, compare the whole log header AND `PRAGMA data_version` with what they were
before step 1. A test that saves at exactly that point fails without either; a second process saving without a pause meets it in seconds only when the first is
busy enough to leave the gap open. The switch to WAL finishes only when the PRAGMA's answer
is read out (`fetchall()`), and saves page 1 in a rollback journal that it always unlinks, `journal_mode=PERSIST` or not. ext4 gives freed blocks
out again only after its journal commit (`os.sync()`). A filler that leaves 64 MB free left three quarters of a 40 MB file in exactly that part,
after three passes as after one: the allocator leaves the same blocks.
