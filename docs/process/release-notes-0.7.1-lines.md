# 0.7.1 release lines (one per row)

- Rows 1562 and 1563: A short program that opens the library and ends at once, such as the installer's database step, now waits up to 10 seconds for the part of the start that still runs in the background, instead of ending under it. A crash while closing, seen once in a test on macOS, is the likely effect of the old order; it came after the work was done and lost nothing. The app itself starts and stops as fast as before.
- Row 1369: A backup with a damaged country value in it (bytes that are not text) can now be imported. One such value used to stop the whole import. The value is kept in a readable spelling, and the import's detailed record lists it. A damaged value in some other fields, such as an article's title, can still stop an import.
- Row 1500: An import no longer trusts what a backup says about its own size when it plans its work. False figures in a backup could make the import many times slower. Your backup file is not changed.
- Row 1502: Importing a backup with many versions of tracked laws is faster: the time for one step no longer grows with the square of their number.
