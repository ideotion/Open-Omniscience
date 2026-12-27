## 2026-12-26 — a wheel has a processor floor that pip does not check, and the first plausible library was not the one that failed

duckdb 2.0's Linux wheel needs AVX2/BMI2 and numpy 2.4's needs SSE4.2. pip installs both on any x86-64; the process then ends with SIGILL
(exit 132), which no `except` catches. A fresh install on a 2012 laptop died within two minutes of every start. CI could not see it: its
runners are recent, and the bump to duckdb 2.0 was read for its storage format, its API and its encryption, never for its processor.

THE RULE: when a new major release of a compiled dependency is taken over, import it under `qemu-x86_64 -cpu IvyBridge` and `-cpu qemu64`
(package qemu-user, with a uv-managed Python: the distribution's own Python may need SSE4.2 itself, and then EVERY import seems to fail).
qemu-user shows the HOST's /proc/cpuinfo, so code that reads the flags is tested with a file mounted over it.

THE SECOND RULE: test what the installer installs. The first diagnosis tried only `requirements.lock`, which does not cover the default
`columnar` extra, found numpy failing on the oldest model, and told the operator to change numpy. Their processor ran numpy; duckdb, which
the lock never names, was the one. List the installed set first (`pip list` of a default install), then emulate the operator's own model.

`src/cpu_fit.py` holds the limits; `tests/test_cpu_fit.py` pins them.
