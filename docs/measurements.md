# Measurements

This is how Clear behaved under load on one home PC. It is the "real workload" check left to Phase 1 by Architecture 8.2, item 1.

**Since Phase 2 (2026-12-14):** two writers on the real schema are now tested: an import and phone captures writing the holdings at the same time. The Phase 3 worker as a second writer is not tested yet. A power cut is still untested. Every corpus here is synthetic, made-up files and notes, not a real folder.

## What this does not prove

- **A power cut is still untested** (Architecture 8.2). These tests kill the api process. They do not cut power to the disk. They show that SQLite and Clear keep what they acknowledged when a process dies. They do not show what the disk does when power is lost.
- **Two writers: import and capture only.** Phase 2 tests an import writing the holdings while the api takes captures (below). The worker does not write the holdings yet; that pair is first tested in Phase 3.
- **The corpus is synthetic.** The import tests use made-up folders: random bytes behind real file signatures, and notes of made-up words. A real folder may hold larger files or many more files.
- **One PC, one client.** All numbers come from a single Windows PC running Docker Desktop, with one client sending captures one after another.
- **Other containers were stopped (Phase 1 only).** For the Phase 1 numbers, other containers on the same PC were stopped, so Clear had the PC's spare memory to itself. For the Phase 2 import numbers, the owner's own Clear install was running alongside.

## The PC

| | |
|---|---|
| Date | 2026-12-13 |
| Host memory free before each run | 2.55 GiB (durability), 2.59 GiB (speed and memory) |
| Host CPUs | 16 logical (Docker's VM: 6 CPUs, 7.8 GiB) |
| Docker Desktop | 4.94.0 (Engine 29.8.2, Compose v5.5.1) |

## No acknowledged capture is lost (NFR-2.1)

Test: `tests/stack/test_durability.py::test_nfr_2_1_no_acknowledged_capture_is_lost`, with seed 166278695.

`tests/stack/load.py` sent captures without pause. Two in three were text of 100 to 5,000 characters. One in three was a file of 0.2 to 3 MB of random bytes. One in five was locked. While the load ran, the api container was killed with `docker kill` ten times, each at a random moment between 3 and 14 seconds into its round. It exited with code 137 every time, and was healthy again 4.5 to 4.7 seconds later. In rounds 3 and 7 a `backup-now` was running when the kill landed; both backups finished with exit code 0.

| | |
|---|---|
| Kill rounds | 10 (2 of them during a backup) |
| Captures acknowledged | 3,300 (2,176 text, 1,124 files; 626 locked) |
| Re-sends after a kill | 20 (1 answered 200 "already stored": the capture was saved before its answer was lost) |
| Acknowledged captures missing or with other bytes | 0 |
| Items stored with the test's `client_capture_id`s | 3,300 (no duplicates) |
| `database is locked` in the logs (api, worker, backup) | 0 |
| `PRAGMA integrity_check` (holdings, locked, index, audit, ops) | `ok` on all five |
| Audit chain (`AuditLog.verify()`) | holds |
| Final `backup-now`, then `restore-drill` | both passed; the drill read back 3,300 items and 1,124 files |

"Matching bytes" means two things here. For text, the sha256 of the text read back equals the sha256 of the text that was sent. For a file, the sha256 of `GET /v1/items/{id}/original` equals the sha256 of the bytes that were sent.

## Speed (NFR-1.1)

Test: `test_nfr_1_1_capture_answers_within_two_seconds`, with seed 4230692077. The stack was idle for five minutes, then ran five minutes of the same load with no kills. Each time below runs from sending a capture to receiving its 201.

| | Captures | Median | 95th percentile |
|---|---|---|---|
| Text | 6,816 | 0.013 s | 0.031 s |
| File (0.2 to 3 MB) | 3,429 | 0.034 s | 0.096 s |

NFR-1.1 asks for a 95th percentile under 2 seconds. Both kinds met it. `database is locked`: 0.

## Memory

These are the peak values from `docker stats`, sampled about every three seconds.

| Service | Idle peak | Load peak | `mem_limit` set |
|---|---|---|---|
| api | 63 MB | 108 MB | 224 MB |
| worker | 18 MB | 18 MB | 64 MB |
| connector-gmail | 18 MB | 18 MB | 64 MB |
| backup | 19 MB | 19 MB | 64 MB |
| web (Caddy) | 12 MB | 17 MB | 64 MB |
| **Total** | **130 MB** | **181 MB** | **480 MB** |

Each limit is twice the observed peak, rounded up to the next 32 MB, and never below 48 MB. The backup peak above was measured between backups. The rerun below shows that backups also fit within 64 MB. The `restore` service runs only by hand with the stack stopped, so this test did not measure it; it keeps its 256 MB.

### Rerun with these limits

The NFR-2.1 test was run once more with the limits above, on 2026-12-13, with seed 726470055 and 2.51 GiB of host memory free.

| | |
|---|---|
| Kill rounds | 10 (rounds 4 and 7 during a backup; both backups exited 0 within the 64 MB limit) |
| Exit code / back to healthy after | 137 every time / 4.6 to 4.8 s |
| Captures acknowledged | 5,701 (3,782 text, 1,919 files; 1,124 locked) |
| Re-sends | 20 |
| Missing or with other bytes | 0 |
| Items stored | 5,701 (no duplicates) |
| `database is locked` | 0 |
| Integrity on all five databases, audit chain | `ok`, holds |
| Final `backup-now`, `restore-drill` | both passed (5,701 items, 1,919 files read back) |

### The largest upload

The load above sends files of at most 3 MB. The default upload cap is 50 MB (`max_upload_mb`). So `test_a_50_mb_upload_fits_the_api_memory_limit` sends one 50 MB file through Caddy, then sends it again, with the limits above in place. The capture got 201, the re-send got 200 with the same id, and the file read back with the same sha256. **The api peaked at 146 MB, under its 224 MB limit**, so the limit stays. This peak was sampled about once a second.

Afterwards, the NFR-2.1 test was run once more with its new checks: it now fails if fewer than 200 captures are acknowledged, if any kill fails to exit with 137, if no capture had to be re-sent, or if a backup round's backup ended before the kill or failed. Seed 80576217: 5,728 captures acknowledged, 20 re-sends, all ten kills exited 137, both backup rounds were running at the kill and exited 0, and nothing was missing or duplicated.

**What Clear costs this PC in memory: about 180 MB in use under load, with at most 480 MB allowed.**

## Import alongside capture (Phase 2, FR-14.11 and FR-14.7)

Tests: `tests/stack/test_import_stack.py::test_fr_14_11_capture_unblocked_while_importing` and `::test_fr_14_7_killed_import_leaves_nothing` (three runs). Each test had a throwaway stack of its own. `tests/stack/load.py` sent captures without pause throughout, the same load as above. The folder is made up by `tests/stack/corpus.py` on the host disk and shared read-only through the Windows share.

| | |
|---|---|
| Date | 2026-12-14 |
| Host memory free before each import | 1.84 GiB and 1.71 GiB (load test); 1.64, 1.69 and 1.53 GiB (kill runs) |
| Other containers | The owner's own Clear install was running; other apps' containers were stopped |

### Capture is not blocked by an import (FR-14.11, NFR-1.1)

The folder held 2,000 notes and 310 other files, 2,310 in all, about 500 MB. The import ran as `import run --yes` while the load ran. The load then went on for 30 seconds after the import ended.

| | Run 1 (limit 128 MB, seed 2037562343) | Run 2 (limit 64 MB, seed 2576785067) |
|---|---|---|
| Folder | 2,310 files, 502 MB | 2,310 files, 452 MB |
| Import | exit 0: 2,309 imported, 1 skipped (empty), 0 failed | the same |
| Real time (whole `import run`) | 42.9 s | 35.6 s |
| Of which the batch itself | 34.0 s | 26.0 s |
| Estimate shown before it started | 48.7 s ("about 50 seconds") | 48.5 s |
| Files per second / MB per second | 53.9 / 11.7 | 64.9 / 12.7 |
| Share read rate (the estimate's own sample) | 202 MB/s | 198 MB/s |
| Per-file overhead (real time less bytes at the read rate, per file) | 0.0175 s | 0.0144 s |
| Text capture while importing: p50 / p95 / max | 0.013 / 0.034 / 0.121 s (1,083) | 0.012 / 0.021 / 0.191 s (959) |
| File capture while importing: p50 / p95 / max | 0.038 / 0.083 / 0.322 s (496) | 0.032 / 0.073 / 0.413 s (508) |
| Captures acknowledged; missing or with other bytes | 2,930; 0 | 2,756; 0 |
| `database is locked` or `SQLITE_BUSY` (api, worker, backup, import) | 0 | 0 |
| `integrity_check` (all five) / audit chain | `ok` / holds | `ok` / holds |
| `backup-now`, then `restore-drill`, afterwards | both exit 0 | both exit 0 |
| Peak memory: import / api | 28.8 MB / 83.1 MB | 28.6 MB / 84.7 MB |

NFR-1.1 asks for a capture's 95th percentile under 2 seconds. While the import ran, it stayed under 0.1 s for both kinds.

**The estimate.** `PER_FILE_SECONDS` stays at 0.02 s: the measured 0.0144 to 0.0175 s, rounded up. The estimate came out 13 % and 36 % longer than the real time, which is the side to err on. The read rate was measured on files Windows had just written and still held in its cache. A real folder read for the first time will read more slowly, but the estimate times its own sample of that same folder, so it should slow down with it.

### A killed import leaves nothing (FR-14.7)

Each run's folder held 1,000 notes and 40 other files: 1,040 files of 40 to 46 MB. The reason it is smaller is under "Memory on this PC" below. The load ran throughout.

The kill is timed by the copy's progress, not by the clock. A read-only poller in the api container watches the batch, and the import container is killed with `docker kill` once a random 30 to 70 % of the files are in. In run 3, `backup-now` starts when the copy is about 15 % of the files short of the kill, so the backup is reading when the kill lands. After the kill, the test waits until the status page reports the interrupted import, then runs `import run --yes` again.

| Run (seed) | Kill aimed at | Batch at the kill | Exit | Imported items shown | `interrupted_import` shown after | Second run | Captures (missing) |
|---|---|---|---|---|---|---|---|
| 1 (3951734429) | 353 of 1,039 files | running, 407 files in | 137 | 0 | 58.8 s | exit 0 in 19.2 s; first reverted, then complete (1,039) | 4,091 (0) |
| 2 (938954744) | 324 of 1,039 | running, 373 files in | 137 | 0 | 56.7 s | exit 0 in 19.0 s; the same | 3,977 (0) |
| 3 (2010173166), during `backup-now` | 675 of 1,039 | running, 712 files in | 137 | 0 | 56.8 s | exit 0 in 18.8 s; the same | 3,694 (0) |

The test requires every kill to land while the batch is still `running`, with some files in and some not. In every run:

- The killed batch was `reverted` with no items left, and its revert finished before the second batch started.
- No artifact file was left unreferenced. The test requires none at all; only a temporary file cut short by the kill may stay until the hourly sweep. None did.
- The status page showed no interrupted import afterwards.
- `database is locked` appeared 0 times, and `integrity_check` was `ok` on the api's four databases.
- The import peaked at 25.1 to 26.0 MB, the api at 80.6 to 110.5 MB.

In run 3 the `backup-now` was running when the kill landed, and it exited 0. Pre-flight F22 is a known carry, so the test does not require that exit code: a backup taken while a batch is pending may be marked damaged once that batch is reverted, and the restore drill fails until the next backup. The backup and drill are checked only in the load test, with nothing running alongside.

An earlier round of these runs, with 1,570-file folders, timed the kill by the clock. It passed, but one kill landed after the copy had finished. That is why the kill is now timed by progress.

### Memory on this PC, and the import limit

| | |
|---|---|
| Import peak, 1,040 files (three runs) | 25.1 to 26.0 MB |
| Import peak, 1,570 files (three runs, earlier round) | 28.6 to 29.9 MB |
| Import peak, 2,310 files (two runs) | 28.6 to 28.8 MB |
| Import `mem_limit` set | **64 MB** (was 128 MB) |

The limit is twice the highest peak (29.9 MB), rounded up to the next 32 MB, and never below 64 MB. From 1,040 to 2,310 files the peak stayed between 25 and 30 MB, with no clear growth: the import streams each file in chunks, and the memory it keeps per file is small. A folder of a few thousand files should stay well under 64 MB. A folder of tens of thousands of files is not measured. If the limit ever stops an import, the import is interrupted, and the next `import run` reverts it first, as the kill runs above show.

**Docker's VM borrows host memory during an import.** The containers stay small, but while 500 MB passes through the Windows share into the volumes, Docker Desktop's VM (`vmmemWSL`) grows by about 0.8 to 0.9 GB on the host. That is its file cache, and WSL gives it back about two minutes later. On this PC, with 1.5 to 1.9 GiB free, the first kill runs at 500 MB went under the tests' 700 MB floor and were stopped. So the kill runs moved first to 100 MB, then, with even less memory free, to about 50 MB in many small files. In the last run free memory still fell to 749 MB, just above the floor. The full-size load test stands as the load proof. On a PC this tight, import large folders while little else is running.

