# 0.7.1 release lines (one per row)

- Row 1084 (follow-up): A short program that opens the library and ends at once, such as the installer's database step, now waits up to 10 seconds for the part of the start that still runs in the background, instead of ending under it. A crash while closing, seen once in a test on macOS, is the likely effect of the old order; it came after the work was done and lost nothing. The app itself does not start or stop more slowly.
