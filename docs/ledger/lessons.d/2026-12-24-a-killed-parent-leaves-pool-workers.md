## 2026-12-24 — a killed server leaves its pool workers for good, and PR_SET_PDEATHSIG is the wrong cure

Row 1329 (audit A9-2). A `ProcessPoolExecutor` worker waits on queues whose pipe ends every worker holds, so when the parent is
killed no end-of-file ever reaches them: 5 processes and about 2.1 GiB stayed after `kill -9`, and a restart added a set of its own.
An orderly-shutdown fix (row 1067) says nothing about this, because no handler runs on SIGKILL.

- `multiprocessing.parent_process()` gives every child a sentinel that is ready when the parent is gone: wait on it in a thread. Portable.
- `PR_SET_PDEATHSIG` follows the THREAD that made the child, so a pool started from a helper thread would lose healthy workers when
  that thread ends; and under forkserver a worker's parent is the forkserver, not the app.
- The thread cannot run while one regular expression holds the interpreter lock. On Linux, `O_ASYNC` + `F_SETOWN` on the same pipe
  makes the kernel raise SIGIO (default action: end the process) when the write end closes, with no lock needed. Set it up in the
  worker's initializer, not later from the thread: the thread may never get the lock (both reads of #2793 found that). A write to the
  pipe raises SIGIO too, so ignore it until the worker's start is over.
- `ProcessPoolExecutor.shutdown()` sets `_processes` to None: list the workers BEFORE it, or a "terminate what is left" loop is empty.
- And once that loop works, close the parent's own write end of the result pipe after it: a worker ended in the middle of a result
  otherwise leaves the pool's manager thread waiting for the rest, and `concurrent.futures` joins that thread at exit (a hang).
- The forkserver and the resource tracker end by themselves once no process holds their pipes: fix the workers and they follow.

THE RULE: a child process that must not outlive the app needs a test that KILLS its parent (tests/test_workers_end_with_the_app_row1329.py).
