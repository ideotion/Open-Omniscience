## 2026-12-24 — a start that has not yet proved it is the only one must not write "how the last session ended"

Row 1336 (audit A9-1). The session record was stamped long before the port was bound, so a second launch closed the live session, put its own
pid in the record and stamped it "clean" on its way out; a later crash then read as a clean end and every check after a crash was skipped.

- A file that says how a session ended needs an OWNER that can be checked (pid + start time, `src/safety/process_owner.py`), taken under the
  file's own lock before anything else is written. A pid alone is not one: it is reused.
- The owner has to stop holding it once its state is past `running`: the ordinary restart starts while the old process is still closing, and
  a strict "alive means refuse" rule would leave the new session without a record.
- And "alive and running" is still not "serving": uvicorn closes the port first and then waits up to 30 s for the requests under way, with the
  state still `running`. The first version of this fix refused a restart in that window and left no app at all (found by a review with two real
  servers). Say "already running" only while its port is OPEN; otherwise wait, with a limit, and then start.
- Do not ask the port by connecting to it: the app's own socket layer notes every connect in the native-call record, which is the running server's, so
  the second start wiped it; and a server on a network address may not be asked at all. The system's list of open ports answers both. Linux hides the
  open files of a process that forbids core dumps from its own user, so read the computer-wide list there.
- A process killed but not reaped still has its `/proc/<pid>/stat` with the same start ticks: state Z is dead.
- Two processes on one folder are allowed (R176), so refuse by ADDRESS (same host and port), never by folder.
- Any "it was running, so it died" reading of a file on disk (an import queue, a run journal) has the same fault: check the owner is dead first.

THE RULE: test a second start with two REAL processes and a kill of the first; a single-process test cannot see either half.
