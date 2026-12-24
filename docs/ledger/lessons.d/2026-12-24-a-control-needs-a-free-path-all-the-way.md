## 2026-12-24 — a stop button needs a free path all the way: the browser's connections, the server's threads, and the job it starts

Row 1337 (audit A9-3). Airplane mode, Stop, the power button and the panic wipe waited up to 31 s behind slow reads. The server's shared thread pool
was the finding; the measurement in a real browser found a second queue in front of it.

- A plain `def` route waits for one of 40 shared threads, and so does every plain `def` DEPENDENCY of an `async` route: the Origin and token guards had
  to become `async` too, or the press still queued. Do the one thing that must not wait (set the flag) on the event loop, the rest on a thread that
  nothing else can take.
- A browser opens six connections to one address. Six slow reads held the press for 4.3 s before it left the page, and no server change can see that.
  Only the page can make room, and in every tab: it aborts its own unfinished reads and asks for them again. Measure a control from the click.
- Once the stop is fast, "go online" and "go offline" can cross. Compare against the count of stops seen when the request ARRIVED, not when its turn
  comes, or an old request to go online undoes a newer stop.
- "Ends every child" needs a list by owner. Killing by parent alone would end the reader's own browser and the uninstaller; and a stop that ends work the
  person did not press Stop on (a library re-index) is a second fault.
- **One `task.cancel()` is not the end of a task that waits under Starlette's http middlewares.** `request.receive` there runs a task group whose own scope is cancelled
  when the message has come; a cancel that lands in that moment counts as the scope's own and is swallowed, and whoever awaits the task waits for ever. A refused article
  export hung that way and kept its slot: 5 of 5 on macOS, invisible on Linux and Windows until the event loop was made busy for 0.2 ms at every turn (then 5 of 5 too). Use
  `src/api/ended_task.py` (`end(task)`), also in place of `asyncio.wait_for` around a receive. And run the macOS jobs on a change to how requests are watched.
- **A wait for "did the page leave" is counted in turns of the event loop as well as in time, and its answer is read after the wait has been ended.** The closing message
  needs several turns through every middleware; with 50 ms alone a dropped "go online" was taken for a live one on a loop at 2 ms a turn, or after one stall.
