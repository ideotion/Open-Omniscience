## 2026-12-24 — a press must survive its page, and an erase must survive its server

Rows 1491, 1358, 1493, 1359 and 1392 (audit A9 and what its fixes brought up).

- **uvicorn gives up a request that has a body when its connection closes before the body was read**, so a control sent with a JSON body and a closing tab can be lost without a
  trace. Send a control without a body, to an address of its own, with `keepalive`. What the page could not confirm is remembered as a time, and only for the safe direction.
- **Work that must finish does not belong to a request or to the server's stop limit.** Hand it to a thread of its own, have `main()` wait for it, and leave a mark outside the
  erased set, written first and removed last, that the next start asks about. Never finish an erase by itself: ask.
- **A mark that says "this did not finish" must say whose work it was.** Its owner can still be at it (a restart while the old process waits for its erase): the question
  is asked only when that very process, by number and start time, is gone, and nothing but a process that is really running may hold up a wipe.
- **Several servers can share one data folder.** What one erases another can write back; end the others by process number AND start time, before the key is destroyed, and say which
  one could not be ended.
- **A `finally:` in the parent is not a clean-up.** SIGHUP, SIGTERM and SIGKILL never reach it. The child watches its parent's pipe, and the next start sweeps what both left.
- **A wait without a limit is a control that never answers.** Give each lock, join and lane a limit, and make what was given up on be taken back, not merely unanswered: a person
  told "nothing was opened" must stay right.
- **When a block of code is replaced by index in a script, look at what lay between the two marks.** Three functions went that way in one edit; the type checker found them.
