# Measurements

This is how Clear behaved under load on one home PC. It is the "real workload" check left to Phase 1 by Architecture 8.2, item 1.

**Phase 5, actions and the daily reminder (2027-01-01), measured at one-fifth scale.** The action gate and the daily phone reminder were measured on this PC against two stubs: a made-up OpenRouter (answering at once while the corpus was read, then in 0.2 s a call) and a made-up push service playing three phones. No real model, push service or phone was involved. The corpus was synthetic: 1,000 made-up notes in English, Finnish and Urdu, a third of them with a bill, a reply awaited or a choice on a line of its own. That is the one fifth of the planned 5,000 notes that Phase 4 could hold in this PC's memory, with the owner's own Clear running beside it. One gate cycle took at most 0.1 s under a capture load, and a recheck of every action 0.9 s. The daily message reached all three phones 1.4 s after its time, under the load; capture p95 stayed under 0.1 s. See "Actions and the daily reminder (Phase 5)" below.

**Phase 4, search and Ask (2026-12-31), measured at one-fifth scale.** Word search and Ask were measured on this PC against a made-up OpenRouter (the stub, 0.2 s a call), not a real model. A real model adds its own time to every Ask: Phase 0 measured about 1.8 to 2 s per call. The corpus was synthetic: 1,000 made-up notes in English, Finnish and Urdu (4,000 passages), then about 2,000 more items from the capture load. That is **one fifth of the planned year's worth** (5,000 notes). A 5,000-note run was stopped by memory, because the owner's own Clear was running beside it. Word search p95 was 0.14 s under load (NFR-1.3 asks for under 3 s). The rebuild from an empty index took 114 s, but its answers did not all match the ones before: see "Search and Ask (Phase 4)" below. Year-three size (300,000 meaning entries) was measured only in Phase 0, with more memory than the worker has now.

**Since Phase 3 (2026-12-21):** the worker is now measured as a writer alongside capture and an import: three writers on the holdings at once, and the worker killed five times mid-backlog. The model was a stub on the test's own network, so real model call times and costs are not measured here. A power cut is still untested. The material is synthetic: made-up files and notes, not a real folder. The Phase 3 corpus was a quarter of the planned size, because this PC's free memory cannot hold more (see below).

**Since Phase 2 (2026-12-14):** two writers on the real schema are tested: an import and phone captures writing the holdings at the same time.

## What this does not prove

- **A power cut is still untested** (Architecture 8.2). These tests kill the api process. They do not cut power to the disk. They show that SQLite and Clear keep what they acknowledged when a process dies. They do not show what the disk does when power is lost.
- **Three writers, against a stub.** Phase 2 tests an import alongside capture; Phase 3 adds the worker applying proposals. The worker's provider was a made-up OpenRouter answering in 0.2 s, so a real model's slower replies, its costs and its failures are not measured here.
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

(The worker's 64 MB was Phase 1's, before it read anything. Phase 3 measures it reading and sets 256 MB: see "The worker as a writer" below.)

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

## The worker as a writer (Phase 3, NFR-1.1)

Tests: `tests/stack/test_interpret_stack.py::test_nfr_1_1_capture_unblocked_while_the_worker_applies`, `::test_killed_worker_loses_nothing` and `::test_worker_memory_at_the_caps` (all marked `pc`). Each had a throwaway stack of its own. The worker's provider was the stub of `tests/stack/openrouter_stub.py`, answering every call in 0.2 s with proposals of up to 20 facts (it quotes words of the content it was sent; a short note has fewer different words, so fewer facts).

| | |
|---|---|
| Date | 2026-12-21 |
| Host memory free | 2.01 to 2.25 GiB before each run (the tests now wait for 2.0 GiB); 1.66 to 1.97 GiB once the stack was up |
| Other containers | The owner's own Clear install was running; other apps' containers were stopped |

**The corpus is a quarter of the plan.** The plan was 1,000 notes and 100 PDFs and photos, then 300 more files. A first run at that size was stopped: with Docker's VM borrowing memory for the import, free memory on this PC fell too low. So each run imported 250 made-up notes (with the corpus's ten awkward files) and 25 made-up media files: 12 text PDFs, the first of 30 pages, and 13 photos, the first of 12 MB. The third writer was a further import of 75 files. The worker ran alongside the load for 1 minute before that import, not 3.

### Capture while the worker applies, and an import runs too

`tests/stack/load.py` sent captures without pause, as above. The backlog was imported first (285 files in 5.7 s) and `interpret queue --all` run (it queued none: imported items come after the install's start and were waiting already). Then the load started; after 60 s a further import of 75 files ran (exit 0, 3.4 s); the load went on 30 s after it. Seed 2957544384, worker limit 448 MB.

| | Two writers: capture and worker (60 s) | Three writers: and an import (33 s) | Whole load |
|---|---|---|---|
| Text: captures, p50 / p95 / max | 1,976; 0.010 / 0.018 / 0.155 s | 853; 0.011 / 0.021 / 0.176 s | 2,829; 0.010 / 0.019 / 0.176 s |
| File: captures, p50 / p95 / max | 1,013; 0.027 / 0.058 / 0.152 s | 434; 0.039 / 0.070 / 0.210 s | 1,447; 0.029 / 0.065 / 0.210 s |
| Proposals applied by the worker (facts) | 107 (2,132) | 53 (1,057) | 160 (3,189) |

NFR-1.1 asks for a capture's 95th percentile under 2 seconds. With the worker applying a proposal about every 0.6 s, and an import alongside, it stayed under 0.1 s for both kinds.

| | |
|---|---|
| Captures acknowledged; missing or with other bytes | 4,276; 0 |
| `database is locked` or `SQLITE_BUSY` (api, worker, backup, import) | 0 |
| `integrity_check` (all five) / audit chain | `ok` / holds |
| Applied proposals whose facts are not all present; facts of a missing item or proposal | 0; 0 |
| `backup-now`, then `restore-drill` | both exit 0 (4,626 items, 1,481 files read back) |
| Lowest host memory free during the run | 1,103 MB |
| Peak memory (`docker stats`): api / worker / stub | 80.5 / 61.5 / 32.4 MB |

The worker reads the newest item first (NFR-1.4), so while the load ran it read the load's own captures before the imported backlog. It wrote all the same: 163 proposals, 158 of them with 20 facts.

### A killed worker loses nothing

The same backlog (284 items to read) was imported, and the worker was killed with `docker kill` five times, 10 to 40 s apart, then started again. Seed 1310996879. No load ran.

| | |
|---|---|
| Kills | 5, each exit 137, when 24, 83, 139, 216 and 252 items were done |
| Items the kills left waiting mid-read | 2; each was read again once its 10-minute wait was over |
| At the end | 281 done, 3 with nothing to read (made-up files with no text), 0 waiting |
| Proposals | 287 applied, each with all its facts (2,941 facts); no fact without its proposal or item |
| Model calls recorded | 302: 289 derive (2 cut off by a kill, recorded as interrupted), 13 read. At least one call for every proposal |
| `database is locked`; integrity (api's four); audit chain | 0; `ok`; holds |

### The worker's memory, and the reading children at their caps (pre-flight F17)

The worker read made-up files one at a time while its container's own cgroup was sampled every 0.1 s (`memory.current`). `docker stats`, sampled about once a second, misses short peaks: it showed 36 MB where the cgroup showed 88 MB on the PDF. Each reading child was also run alone in the worker's container with the worker's own command and caps, and its peak resident memory read from `getrusage`.

**First measured (Task 11), then fixed.** At first the worker held about 9 times a file it sent (the file, its base64 text, the data URL, the JSON text and the JSON bytes) and kept about 200 MB afterwards: 212 MB reading a 20 MiB voice note, so its limit went to 448 MB. The Phase 3 fix wave writes a request body as it is sent, 256 KiB of base64 at a time, and drops the file once the call returns. Measured again on 2026-12-21:

| The worker reads | Peak, limit lifted to 512 MB (host free 1.82 GiB) | Peak at the fix wave's 192 MB limit (host free 1.66 GiB) | Before the fix (Task 11) | Result |
|---|---|---|---|---|
| idle | 39 MB | | 12 MB | |
| a 30-page PDF (2.1 MB) | 79 MB | 88 MB | 68 MB | done, 80 facts |
| a 12 MB photo | 53 MB | 50 MB | 112 MB | done |
| a 20 MiB image (the send cap) | 74 MB | 70 MB | 186 MB | done |
| a 20 MiB voice note (the send cap) | **94 MB** | 90 MB | 212 MB | done |
| a PDF that inflates to 350 MB | 266 MB (the child at the old 224 MiB cap) | 165 MB | 413 MB | nothing to read |
| a Word file of 1,000,000 characters | 107 MB | 104 MB | 227 MB | done, text cut at the cap |
| a hostile Word file (2.4 million attributes) | 98 MB | 94 MB | 100 MB | "too large or too complex to read" |

(The idle figure was taken after the children below had run in the same container, so it includes some of their page cache.)

| The child alone, at the fix wave's caps (PDF 128 MiB) | Peak resident | Exit | Output it left in `/tmp` |
|---|---|---|---|
| PDF, 30 pages | 72 MB | 0 | 100 KB |
| PDF bomb | 107 MB (203 MB under the old 224 MiB cap) | 0 (pypdf's own inflate limits stop it first) | 58 B |
| Word, 1,000,000 characters | 46 MB | 0 | **1.47 MB**, the largest measured |
| Word, hostile | 58 MB | 3, "too large" | 0 |

The child's output goes to a temporary file in the worker's `/tmp`, which is memory (tmpfs). It is at most about 5.8 MiB (the child's own output cap), and the worker then reads it once into memory.

**What the worker keeps.** After a send at the cap the worker's container holds about 60 MB (the 350 MB PDF peaked at 165 MB: about 60 MB of the worker's own beside the child's 107 MB).

**The limits set.**

- **Worker `mem_limit` 256 MB** (448 MB in Task 11, 192 MB in the fix wave). Twice the peak of the four files the rule names (the voice note, 94 MB), rounded up to the next 32 MB, would be 192 MB. It was raised to 256 MB before release 0.3.0 so that a real PDF heavier than the made-up ones still reads: at 192 MB the PDF child had room for only 128 MiB, about 72 MiB of data on top of Python, and a PDF past that is marked "too large or too complex to read" for good. The Word file of 1,000,000 characters (107 MB) also fits.
- **PDF child cap 192 MiB** (224 MiB in Task 11, 128 MiB in the fix wave), so it fits beside the about 60 MB the worker keeps under 256 MB (256 - 60 leaves 196; 192 is the multiple of 32 below it). The 30-page PDF needs 72 MB resident and reads. The PDF bomb was not measured alone at this cap: under 224 MiB it peaked at 174 to 220 MB before pypdf's own inflate limits stopped it, so under 192 MiB either those limits or the cap stop it, and the item is "nothing to read" either way.
- **Word child cap stays 96 MiB.**

**At the final caps, a child dies and the worker does not** (`::test_f17_at_the_final_caps_a_child_dies_not_the_worker`). With the worker holding what it keeps after reading a 20 MiB voice note, a process in the worker's container marked as a reading child is (`oom_score_adj` 1000):

- under the PDF child's address-space cap, stopped by that cap (a memory error, exit 3) with no OOM kill in the container;
- without the cap, asking for 512 MB, killed by the kernel (exit 137, one OOM kill in the worker's cgroup). The worker's container was not restarted, its start time did not change, and it read the next note.

| Run | Worker limit / PDF cap | Host free before the check | Capped child stopped after | Uncapped child |
|---|---|---|---|---|
| Fix wave, 2026-12-21 | 192 MB / 128 MiB | 2.02 GiB | 72 MiB | killed (137), worker not restarted |
| Before release 0.3.0, 2026-12-21 | 256 MB / 192 MiB | 2.06 GiB | 136 MiB | killed (137), worker not restarted |

In Task 11's first run, at the old 192 MB limit with the worker near that limit after its sends, the same happened to the real PDF child reading the 350 MB PDF.

**Not rerun at 256 MB.** The capture and kill runs above (two and three writers, five kills) ran at the 448 MB limit, before the fix; they were not repeated at 192 MB or 256 MB. The worker's peaks in those runs (62 MB in `docker stats`) were under both.

## Search and Ask (Phase 4)

Tests: `tests/stack/test_search_stack.py::test_task6_nfr_1_3_search_and_ask_under_load` and `::test_task6_fr_13_2_rebuild_on_the_stack` (both marked `pc`; run alone with `pytest tests/stack -m pc -k task6`). They share one throwaway stack. The stack imports the made-up notes and waits until all are read and indexed against the stub. The stub answers at once for this set-up and in 0.2 s for everything measured.

**One fifth of the planned size.** The plan was 5,000 notes. The first run at that size was stopped about three minutes in, with 1.14 GiB free, while the notes were still being read. The owner's own Clear was running, and the tool driving the test stopped it for memory. So the corpus is 1,000 notes (`CLEAR_TEST_TASK6_NOTES=5000` runs the full size), as Phase 3 Task 11 ran a quarter. The memory floors were never lowered.

| | |
|---|---|
| Date, seed | 2026-12-31, 3983899634 |
| Host memory free | 1.53 GiB before the stack, 1.07 GiB with it up, 1.65 GiB before the load; lowest 787 MB (the floor is 700 MB) |
| Other containers | The owner's own Clear install was running |
| Corpus | 1,000 notes, 4,083,927 characters, captured over the last 18 months |
| Import, then read and indexed | 10.6 s, then 60.7 s (stub answering at once) |
| Index after the corpus | 1,000 items, 4,000 passages, all with a meaning entry; 45.7 MB on disk |

### Word search and Ask under a capture load (NFR-1.3)

The test ran 200 word searches and 50 asks, one after another, from fixed made-up lists, while `tests/stack/load.py` captured without pause and the worker read and indexed the new captures. The window lasted 45.6 s and the load got 2,572 captures acknowledged.

| | Count | Median | 95th percentile | Max |
|---|---|---|---|---|
| Word search (`GET /v1/search`) | 200 | 0.103 s | **0.137 s** | 0.153 s |
| Ask (`POST /v1/ask`, stub at 0.2 s a call) | 50 (all answered) | 0.493 s | 0.553 s | 0.632 s |
| Text capture meanwhile | 1,407 | 0.012 s | 0.021 s | 0.092 s |
| File capture meanwhile | 694 | 0.029 s | 0.062 s | 0.127 s |

- NFR-1.3 asks for word search p95 under 3 s. It was 0.14 s.
- An Ask is a question embedding and one `choose` call, about 0.4 s of stub time. With a real model, add about 1.8 to 2 s per call.
- Capture p95 stayed under 0.1 s, well inside NFR-1.1's 2 s.
- `database is locked`: 0 (api, worker, backup). `integrity_check` was `ok` on all five databases, and the audit chain held.

### Rebuild from an empty index (FR-13.2)

After the load's captures were read and indexed (142.6 s), the index held 3,080 items and 8,701 passages, all with a meaning entry. The test recorded the answers to 20 made-up questions. All 20 were answered. It then stopped and removed the api and worker containers (both mount the index volume), removed the volume and started them again.

| | |
|---|---|
| Rebuild, from `up` to "words and meaning" | **113.5 s** (8,701 passages, the stub at 0.2 s a call) |
| After the rebuild | 3,080 items and 8,701 passages, all with a meaning entry: the same counts |
| Same answers, quote for quote and in order | **5 of 20**: the test failed |
| First query after restarting api and worker | search 0.136 s (the next 0.141 s); Ask 0.623 s (the next 0.534 s) |

Two causes were found for the different answers:

1. **Equal scores were ordered by passage row id**, in word search, in the meaning list and in Ask's fusion. A rebuild hands row ids out again in another order. This was fixed in 0.4.1: ties go by item id, then by the passage's source, reading and offset. Engine tests prove it.
2. **Word ranking depended on the index's history.** In FTS5 tables made with `contentless_delete=1`, which the word index uses, a deleted row still counts in the row and token totals that bm25 weighs words by. `optimize` and `merge` do not lower them, and `rebuild` is refused for a contentless table. This was checked in the engine image (SQLite 3.46.1). The worker deletes and re-adds an item's rows every time it re-indexes it, so an index that had been used a while ranked differently from a freshly rebuilt one. Fixed in 0.4.2: the daily check makes the word tables again from base once deleted rows pass a fifth of the live ones, and `index rebuild` always makes them again. Search keeps working while it runs. Engine tests prove the scores then match a fresh build.

**Rerun on 0.4.2** (2026-12-31, seed 2243239406, 1,000 notes; host free 1.64 GiB before, lowest 942 MB):

| | |
|---|---|
| Deleted rows before the daily check | 7,232 against 8,306 live passages (87 %). Facts: 0 of 8,820 |
| Daily check, word tables made again | 6.9 s, then 0 deleted |
| Rebuild, from `up` to "words and meaning" | 103.2 s (8,306 passages, the same counts after) |
| Same answers, quote for quote and in order | **20 of 20** (all 20 answered): the test passed |
| Word search p50 / p95 under the capture load | 0.098 / 0.144 s |
| Ask p50 / p95 | 0.486 / 0.597 s |
| Worker peak during the rebuild | 92.0 MB (limit 256 MB) |

The test brings the daily check forward before it records its answers. A fresh stack runs its check on the empty index, long before the corpus is read, so without that step the answers would come from an index still carrying the deleted rows. Between daily checks the deleted rows can reach a fifth of the live ones, so a used index can still rank slightly differently from a rebuilt one until the next check.

### Memory, index size and the working set

| | api | worker | stub |
|---|---|---|---|
| Peak while the corpus was read and indexed | 64.8 MB | 99.5 MB | 32.7 MB |
| Peak during search, Ask and the capture load | 92.3 MB | 137.3 MB | 37.2 MB |
| Peak during the rebuild | 73.3 MB | 134.0 MB | 34.7 MB |
| `mem_limit` | 224 MB | 256 MB | |

Both peaks stayed under 75 % of their limits (api 41 %, worker 54 %), so the limits stay as they are.

- **Index on disk:** about 11.4 MB per 1,000 passages, with words, fragments and 768-number meaning entries together (45.7 MB for 4,000 passages; 98.7 MB for 8,701).
- **Working set:** 66.5 % of the corpus (notes captured over 18 months: the last 365 days are in it). With the load's new captures, 89.1 % of items.
- **Index commands:** `index status`, `index estimate`, `index estimate --held` and `index queue --held` (queued 0) all exited 0. `index rebuild` without `--yes` refused at a deliberately high $0.26 (exit 2). `index rebuild --yes` emptied the index, and `index status` then said it was catching up.

## Actions and the daily reminder (Phase 5)

Test: `tests/stack/test_remind_stack.py::test_task7_gate_and_reminder_under_load` (marked `pc`; run alone with `pytest tests/stack -m pc -k task7`). It has a throwaway stack of its own, with the OpenRouter stub and the push stub. The stack imports the made-up notes and waits until every one is read and the gate is up to date. The stub answers at once for this set-up and in 0.2 s for everything measured.

**One fifth of the planned size, and why.** Phase 4 could hold only 1,000 notes in this PC's memory beside the owner's own Clear, so this run used the same size (`CLEAR_TEST_TASK7_NOTES` changes it). Host memory was lower than in Phase 4 (about 1.6 to 1.9 GiB free before each run), and the 1.5 GiB guard and the 700 MB floor were never lowered.

| | |
|---|---|
| Date, seed | 2027-01-01, 1820719028 |
| Host memory free | 1.85 GiB before the stack and before the load; lowest 1.47 GiB (the floor is 700 MB) |
| Other containers | The owner's own Clear install was running |
| Corpus | 1,000 notes, 334 with a made-up bill (with a due day 1 to 60 days ahead), a reply awaited (with a day) or a choice |
| Import, then read, indexed and gated | 10.0 s, then 42.7 s (stub answering at once) |
| Actions after the corpus | 54 open (bills that entered on their own), 111 proposed (choices), 111 waiting for something to happen first. Bills on the same day were merged as duplicates, as designed |

### The gate and the reminder under a capture load

`tests/stack/load.py` captured without pause for 201 s, and got 9,373 captures acknowledged. Meanwhile the worker read, indexed and gated the load's own captures (33 reading passes, 32 index passes). During that window the test:

1. rechecked every action once, as the worker does daily;
2. ran 20 gate cycles beside the worker's own, one every 2 s, each timed around the gate alone;
3. turned the daily reminder on, for a time about three minutes ahead, with three made-up phones subscribed.

| | |
|---|---|
| Recheck of every action over the corpus | 0.63 s with nothing else running; **0.87 s** under the load |
| One gate cycle under the load (20 cycles, up to 50 items each) | median 0.007 s, 95th percentile 0.014 s, **max 0.101 s** |
| Gate passes while the corpus was read (the worker's own runs) | 4 passes, 444 items; 0.17 s each at most |
| Reminder, from its time to its run finished | **1.4 s** (the run itself 0.04 s): one `daily` notice, `sent`, 3 phones, 0 failed |
| Text capture meanwhile | 5,908: median 0.011 s, **p95 0.022 s**, max 0.148 s |
| File capture meanwhile | 2,958: median 0.027 s, **p95 0.077 s**, max 0.508 s |

- Capture p95 stayed well inside NFR-1.1's 2 s.
- Exactly one daily notice was recorded, and each phone got exactly one message, each with a valid signature. (The message's words and headers are checked by `test_daily_reminder_end_to_end`.)
- `database is locked`: 0 (api, worker, backup). `integrity_check` was `ok` on all five databases, and the audit chain held.
- The reminder runs after the worker's reading and index steps in each pass. In an earlier run of the same test (seed 4174676932) it finished 7.5 s after its time, because a reading pass was under way. The time the owner sets is a time to send from, not a deadline to the second.
- The worker records a gate run only when an action changed. The load's notes hold no promise, so its own gate passes during the load changed nothing and wrote no run. That is why the test times gate cycles of its own. After the load stopped, `actions status` said "catching up": the gate still had the load's last captures to look at.
- `actions status`, `actions recheck`, `interpret estimate --actions` and `interpret queue --actions` all ran on this stack, with exit code 0.

### Memory

| | api | worker | OpenRouter stub | push stub |
|---|---|---|---|---|
| Peak while the corpus was read, indexed and gated | 71.3 MB | 74.6 MB | 28.7 MB | 23.3 MB |
| Peak up to the gate cycles under the load | 83.4 MB | 128.1 MB | 21.3 MB | 36.5 MB |
| Peak over the whole load window, the send included | 128.5 MB | 166.9 MB | 37.7 MB | 36.5 MB |
| `mem_limit` | 224 MB | 256 MB | 192 MB | 96 MB |

Both peaks stayed under 75 % of their limits (api 57 %, worker 65 %), so the limits stay as they are.
