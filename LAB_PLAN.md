# BackupGuard Lab: plan and status

*Break the backup. Prove the integrity.*

The Lab is a local web page that makes a throwaway backup, damages it on
purpose, and shows whether the real verifier notices.

## Rules

- **Existing code is not changed.** The Lab is new files only, in `backupguard/lab/` and `tests/test_lab_*.py`.
- The Lab runs the real `python -m backupguard backup` and `verify` commands in a separate process and reads their audit files. It never decides a status itself.
- Each experiment has its own folder, store, `state/` and signing key. The process gets no AWS settings and never sees the project's `.env` or `state/`.
- The record of what was damaged is kept apart from everything the verifier reads, and is compared with the result only after the check ends.
- Anything not built is shown as `NOT IMPLEMENTED`.

## What exists already

| Needed by the Lab | Available |
|---|---|
| Backup, fingerprints, signed manifests | `backup.py`, `hashing.py`, `manifest.py` |
| Full check with damaged chunks and byte ranges | `verify.py` (L3), audit JSON in `state/audits/` |
| Statuses L3 can report | `VERIFIED`, `CORRUPTED`, `CONTENT_MISMATCH`, `MISSING`, `STALE`, `UNPROTECTED`, `OUTDATED`, `SOURCE_DELETED`, `ORPHANED`, `MANIFEST_INVALID`, `MANIFEST_ROLLBACK`, `UNREACHABLE`, `PERMISSION_DENIED`, `UNSTABLE_FILE`, `NOT_VERIFIED` |
| L1, L2, restore | Not built. The Lab will say so and show no numbers for them |

## Gaps and how the Lab handles them

| Gap | Handling |
|---|---|
| L3 has no progress callback | Count the bytes really read by wrapping the store in the Lab's own process. `verify.py` stays as it is |
| The audit lists damaged chunks, not healthy ones | L3 compares every chunk of a file it can read and lists each one that differs. A chunk is green only if L3 read its whole file and did not list it; otherwise it is orange |
| Chunks average 1 MiB and the backup command has no setting for it | 10,000 chunks come from 10,000 small files |
| Permission faults, killed checks and originals that change during a check depend on the computer or on timing | `worker.py` runs the unchanged L3 while the storage or the original misbehaves; labelled as simulated |

## Sprints

| Sprint | Content | Status |
|---|---|---|
| 1 | Sandbox, dataset generation, real backup with a clean L3 control | Done |
| 2 | Fault injection, separate fault record, timestamp baselines | Done |
| 3 | L3 results compared with the fault record | Done |
| 4 | Web page and live controls | Done |
| 5 | Chunk map and bit view | Done |
| 6 | Live progress, CPU and memory | Done |
| 7 | 30 edge cases | Done |
| 8 | Stress tests and benchmark | Done |
| 9 | Regression run, polish, setup and demo guide | |

## Decisions

- **FastAPI**, as in `ARCHITECTURE.md` section 14 (decided 2026-12-31).
- **The web app runs on this computer only**, on port 5000 (decided 2026-12-31; this replaces the earlier plan to host it on AWS). AWS is used only as S3 storage. The login and limits for a public server still exist but are not used.

## What hosting on AWS would change (earlier plan, not followed)

| Need | When |
|---|---|
| Code runs on Linux as well as Windows | Every sprint; must be tested on Linux before hosting |
| Login, HTTPS, and protection for every action that changes something | Sprint 4 |
| Each visitor has their own experiment, with limits on size, number and running time | Sprint 4 |
| Smaller size limits on the server than on a laptop (settings, not code) | Sprint 4 |
| No AWS keys or access to real backups on the Lab server | Every sprint |
| Leftover experiments are deleted automatically | Sprint 4 |
| Deployment guide with expected cost | Sprint 9 |

Without a login setting the server will listen on this computer only.

## Sprint 1 results (2026-12-31, one run each on the development laptop)

| Dataset | Chunks | Generate | Backup | Clean L3 control |
|---|---|---|---|---|
| One 1 GiB file | 1,006 | 3.0 s | 5.9 s | 2.5 s |
| 10,000 files of 4 KiB | 10,000 | 6.1 s | 54.2 s | 25.3 s |

The two ran at the same time, so these are rough figures, not benchmark
results. Times include starting Python. Not run yet: 2 GiB and 4 GiB files.

Tests: 88 for the Lab, 482 existing ones, all passing.

Files: `sandbox.py` (folders, path checks, clean-up), `dataset_generator.py`,
`verification_adapter.py` (runs the real commands), `experiment.py` (states and log).

## Sprint 2 results (2026-12-31)

20 faults, 8 silent and 12 visible. Each was injected into a real backup and
checked with the real L3 and both timestamp checks:

| Fault | Timestamp only | Timestamp and size | L3 |
|---|---|---|---|
| 8 silent faults (flipped bits, changed bytes, whole chunk, chunk boundary, zeros) | missed | missed | `CORRUPTED` |
| Truncated; bytes added | missed | found | `CONTENT_MISMATCH` |
| Stored file deleted | found | found | `MISSING` |
| Older version put back | missed | missed | `STALE` |
| Original edited after the backup | found | found | `OUTDATED` |
| New original never backed up | found | found | `UNPROTECTED` |
| Original deleted | missed | missed | `SOURCE_DELETED` |
| Unknown file in the store | missed | missed | `ORPHANED` |
| Manifest edited; different signing key | missed | missed | `MANIFEST_INVALID` |
| Older manifest put back | missed | missed | `MANIFEST_ROLLBACK` |
| Store disconnected | could not check | could not check | `UNREACHABLE` |

The timestamp checks miss silent faults **by definition**, because those faults
keep the time and size (`ARCHITECTURE.md` section 17.3). This shows each fault
once; detection rates come from the benchmark in Sprint 8.

One bit flipped in a 1 GiB file: both timestamp checks found nothing; L3 named
the damaged chunk in 2.6 s.

Tests: 157 for the Lab, 482 existing ones, all passing.

Files: `fault_injector.py`, `baseline.py`; `experiment.py` and `sandbox.py` extended.

Left for Sprint 3, because they happen while L3 is running: permission denied,
interrupted check, and an original that changes during the check. L3
writes no audit file for a disconnected store, so that status must be read from
the command's output.

## Sprint 3 results (2026-12-31)

`Experiment.verify()` runs both timestamp checks and the real L3 on the same
files, and compares L3's findings with the damage record after L3 has ended.

- 23 of 23 faults got the expected status with no false alarm, one run each.
- For the 8 silent faults and the truncated file, L3 named exactly the damaged chunks.
- A healthy backup was reported as healthy.
- Damage was also named correctly in a one-byte file and in files with Unicode or very long names.

The three faults added in this sprint happen while L3 is running, and are simulated:

| Fault | L3 | Outcome |
|---|---|---|
| Storage refuses to let a file be read | `PERMISSION_DENIED` | inconclusive |
| Original keeps changing | `UNSTABLE_FILE` | inconclusive |
| Check killed part-way | no result; the Lab shows `INTERRUPTED` | inconclusive |

"Inconclusive" is counted as neither found nor healthy. `INTERRUPTED` is the
Lab's own label for a check that ended without reporting anything.

L3 names the damaged **chunk**, not the exact bit. The page must show the
injected position and the detected chunk as two different things.

Tests: 216 for the Lab, 482 existing ones, all passing.

Files: `worker.py`, `scoring.py`; `verification_adapter.py`, `fault_injector.py` and `experiment.py` extended.

## Sprint 4 results (2026-12-31)

The Live Experiment page works from start to finish in a real browser (Edge),
at desktop and phone width, with no script errors and no requests to other
sites. The other three tabs say `NOT IMPLEMENTED` until their sprints.

### Start it

```powershell
cd $HOME\projects\BackupGuard
python -m backupguard.lab
```

Then open http://127.0.0.1:5000 (8000 before the upgrade). Press Ctrl+C to stop; every experiment is deleted.

### Settings (environment variables)

| Name | Default | On a public server |
|---|---|---|
| `LAB_PASSWORD` | none | required, 12 characters or more |
| `LAB_ALLOWED_HOSTS` | `localhost,127.0.0.1` | your domain name; exact names only |
| `LAB_HOST`, `LAB_PORT` | `127.0.0.1`, `5000` | |
| `LAB_MAX_FILE_MIB`, `LAB_MAX_TOTAL_MIB` | 4096, 8192 | 256, 256 |
| `LAB_MAX_FILES`, `LAB_MAX_UPLOAD_MIB` | 10000, 100 | 1000, 20 |
| `LAB_MAX_VISITORS`, `LAB_MAX_RUNNING` | 5, 2 | 5, 1 |
| `LAB_MAX_RUN_MINUTES`, `LAB_IDLE_MINUTES` | 30, 60 | 5, 15 |

The server counts as public as soon as another host or host name is set. It
then refuses to start without a password, and its cookie works over HTTPS only,
so it needs an HTTPS proxy in front (Sprint 9).

### Safety

- Changes need a secret token from the page; requests from other websites are refused.
- No request can name a path. A file to damage is chosen by its number in a list.
- Each visitor has their own experiment. It is deleted on reset, on log-out, when idle, and when the server stops.
- The page never receives the signing key, the password or the server's folder names.
- After 10 wrong passwords in a minute, logging in is blocked for everyone for up to a minute.
- Experiments live in the memory of one server process, so do not start several workers.

Tests: 266 for the Lab, 482 existing ones, all passing. Tested on Linux in Sprint 5.

Files: `web/` (`app.py`, `visitors.py`, `views.py`, `settings.py`, templates, static files) and `__main__.py`.

## Sprint 5 results (2026-12-31)

**Chunk map:** every chunk of the backup on one canvas, with zoom, keyboard
control, and details for each chunk (byte range, recorded hash, present hash).

| Colour and shape | Meaning |
|---|---|
| Grey, solid | Not checked yet |
| Green, solid | L3 compared the hash and it matched |
| Red, crossed | L3 reported a hash mismatch |
| Orange, hollow | L3 could not compare it (file missing, unreadable, replaced by an older version, or check stopped) |
| White corner | Damaged by the Lab; L3 is not told |

- The shapes are there because the requested red, orange and green are hard to tell apart for some colour-blind viewers.
- Up to about 6,600 chunks have a square each at desktop width. Above that, a square stands for several chunks and shows the worst of them.
- 10,000 chunks redraw in about 1 ms, without adding page elements.
- Not built: purple "sampled" (needs L2). Blue "being read" came in Sprint 6.

**Bit view:** the changed byte before and after, in binary and hexadecimal,
beside the chunk and byte range L3 reported.

**Linux:** all tests pass in a `python:3.11-slim` container as a normal user,
without network, with 2 GB of memory. 13 tests of Windows-only behaviour are
skipped there.

Tests: 276 for the Lab, 482 existing ones, all passing on Windows.

Files: `web/chunks.py`, `web/static/chunk_map.js`, `web/static/bit_view.js`; page, styles and `app.py` extended.

## Sprint 6 results (2026-12-31)

**How it is measured:** `worker.py` runs the unchanged `backupguard` command in
its own process and wraps the store and the file reader to count the bytes that
really pass through. It passes on L3's finding for each file as soon as L3 has
made it. A test compares the audits of the plain and the watched command: they
are the same. The system reports processor and memory use, through `psutil`.

- The cost of counting: +0.5% for one 400 MiB file, +1.4% for 1,500 small files (medians, close to the noise).
- The time left is an estimate. It appears only after 1 second of reading and 5% of the data.
- What is not known is shown as "not known yet" or "not measured". Generating runs in the server itself, so its processor and memory use are not measured.
- 100% processor means one core in full use.

**Chunk map:** follows L3 during the check. A half-filled blue square means that
L3 has read bytes of the chunk but has not judged its file yet. L3 judges whole
files, so the chunks of one large file change colour together at the end.

**Measured on the development laptop, one 1 GiB file, one bit flipped:**

| Step | Time | Data | Average processor | Highest memory |
|---|---|---|---|---|
| Backup | 6.3 s | 1,024 MiB | 93% | 805 MiB |
| Clean L3 control | 3.1 s | 2,048 MiB | 93% | 40 MiB |
| L3 check | 3.3 s | 2,048 MiB | 94% | 40 MiB |

These are single runs, not a benchmark (Sprint 8).

**Memory during a backup:** the 805 MiB is almost all the file itself, mapped
into memory while FastCDC splits it; about 22 MiB belongs to the process. The
system can take the rest back: the same experiment also works on Linux in a
container limited to 300 MB.

**Fixed:** the server could for a moment send the state before a step ended
together with the actions allowed after it (from Sprint 4, seen on Linux).

Tests: 295 for the Lab, 482 existing ones, all passing on Windows. On Linux all
pass too, except 13 tests of Windows-only behaviour, which are skipped.

New dependency: `psutil`. Files: `progress.py`, `worker.py` (rewritten),
`web/static/progress.js`; adapter, experiment, chunk map, page and `app.py` extended.

## Sprint 7 results (2026-12-31)

**The page:** 30 cards in 7 groups, each with a test ID, description, expected
and actual status, time, result, evidence and a run button; "Run all tests" and
"Cancel" for the whole set. The evidence can be downloaded as JSON.

**The cases** follow the fault classes F1 to F11 and the statuses of
`ARCHITECTURE.md` (sections 6.2 and 17.2); the list of 30 was chosen here,
because the request did not name them.

| Group | Cards |
|---|---|
| Healthy backups | 5 |
| Silent damage | 7 |
| Stored file replaced or lost | 6 |
| Originals that no longer match | 4 |
| Manifest that cannot be trusted | 3 |
| Check that cannot finish | 3 |
| Not built yet | 2 |

**Result:** 28 passed, 0 failed, 2 `NOT IMPLEMENTED` (restore; L1 and L2), in
about 30 seconds on the development laptop.

- Each case is a whole experiment in its own sandbox: files, backup, clean control, damage, L3. The sandbox is deleted afterwards; the evidence stays in memory until the visitor leaves.
- A case passes only if L3 reports exactly the expected status and no false alarm. Tests change L3's answer on purpose and require the card to say `FAILED`.
- For the three checks that cannot finish, passing means that L3 said so. They are not detections.
- Three cards (EC-22, EC-27, EC-28) use simulated faults and are labelled so.
- A test fails as soon as restore, L1 or L2 exist, so that their cards get real tests.
- A visitor runs one thing at a time, on either page.

**Added fault:** "Unrelated content written over the stored file" (F6), also on
the Live Experiment page. That makes 24 faults.

Tests: 320 for the Lab, 482 existing ones, all passing on Windows. On Linux all
pass too, except 13 tests of Windows-only behaviour, which are skipped.

Files: `edge_cases.py`, `web/templates/edge_cases.html`, `web/static/edge_cases.js`;
fault injector, scoring, visitors, views and `app.py` extended.

## Sprint 8 results (2026-12-31)

### Stress tests

One run each on the development laptop, one after another. In every run one bit
was flipped in one file, and L3 reported `CORRUPTED` with the right chunk and no
false alarm.

| Workload | Data | Chunks | Backup | L3 check | Highest memory of L3 |
|---|---|---|---|---|---|
| 100 files of 1 MiB | 100 MiB | 168 | 1.8 s | 1.0 s | 38 MiB |
| 1,000 files of 1 MiB | 1,000 MiB | 1,638 | 15.9 s | 7.5 s | 49 MiB |
| One file of 4 GiB | 4,096 MiB | 4,115 | 34.0 s | 14.4 s | 44 MiB |
| 10,000 files of 4 KiB | 39 MiB | 10,000 | 84.4 s | 39.2 s | 103 MiB |
| 140 files, 0 bytes to 10 MiB | 322 MiB | 411 | 4.2 s | 1.9 s | 40 MiB |
| 10,000 chunks of 100 KiB | 977 MiB | 10,000 | 89.5 s | 41.2 s | 102 MiB |

- The memory of L3 follows the number of files, not the amount of data.
- The backup of the 4 GiB file showed 3.1 GiB of memory. That is the file mapped by FastCDC, as explained in Sprint 6; the system can take it back.
- The files were read just before the check, so they mostly came from memory. Reading from a cold disk will be slower.
- Custom workloads keep to the limits of the server, and the disk space is checked first.
- These tests write up to 13 GB, so `pytest` skips them unless `LAB_HEAVY_TESTS=1` is set.

### Benchmark

100 trials, seed 42, all fault classes F1 to F10 (6 or 7 times each), 34 healthy
backups, commit `cff72e66e100`, 174 seconds:

| | Timestamp only | Timestamp and size | L3 |
|---|---|---|---|
| Damaged backups found | 19 of 66 (28.8%) | 33 of 66 (50.0%) | 66 of 66 (100%) |
| 95% interval of the detection rate | 19.3% to 40.6% | 38.3% to 61.7% | 94.5% to 100% |
| False alarms on healthy backups | 0 of 34 | 0 of 34 | 0 of 34 |
| F1 score | 0.447 | 0.667 | 1.000 |
| Exact status named | does not name it | does not name it | 100 of 100 |
| Median time, 6 small files | 2.6 ms | 2.4 ms | 495 ms |
| 95th percentile of time | 3.8 ms | 3.7 ms | 563 ms |

- "100%" means all of these 66, not every possible damage; the interval says so.
- The rates depend on the mix of damage. With silent damage only, both timestamp checks find nothing, by design.
- L3 is far slower, because it reads everything. Its time includes starting Python; the timestamp checks run inside the server, so their memory is not measured.
- A check without an answer is counted as inconclusive, never as healthy. A trial that breaks is listed and is in no figure. A figure that would divide by zero is "undefined".
- F11 (restore), L1, L2 and the sampling chart are not there, because those features are not built.
- The JSON and CSV files contain every trial, the seed, the commit, and the versions of Python, the system and the packages, but no name of the computer or its user.

Tests: 360 for the Lab, 482 existing ones, all passing on Windows, and 6 heavy
ones that are skipped by default (all passed once here). On Linux all pass too,
except 13 tests of Windows-only behaviour, which are skipped.

Files: `job.py`, `stress.py`, `benchmark.py`, `metrics.py`, the pages
`stress.html` and `benchmark.html` with their scripts; edge cases, visitors, views
and `app.py` extended.
