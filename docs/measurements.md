# Measurements

This is how Clear behaved under load on one home PC. It is the "real workload" check left to Phase 1 by Architecture 8.2, item 1.

## What this does not prove

- **A power cut is still untested** (Architecture 8.2). These tests kill the api process. They do not cut power to the disk. They show that SQLite and Clear keep what they acknowledged when a process dies. They do not show what the disk does when power is lost.
- **Two writers on the real schema are not tested yet.** In Phase 1 only the api writes to the holdings; the worker does not. Two-writer contention on the real schema is first tested in Phase 3.
- **One PC, one client.** All numbers come from a single Windows PC running Docker Desktop, with one client sending captures one after another.
- **Other containers were stopped.** Other containers on the same PC were stopped while these measurements ran, so Clear had the PC's spare memory to itself.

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
