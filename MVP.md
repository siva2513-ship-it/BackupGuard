# BackupGuard: Minimum Viable Product

**Version:** 2.2 | **Date:** 2026-12-29
**Plan:** 24 working hours over two days, inside the 48-hour challenge
**Status:** Hours 1–6 built; see `BUILD_STATUS.md`.

`SRS.md` defines the requirement (FR, NFR) and acceptance (AC) IDs. `ARCHITECTURE.md` defines the design.

---

## 1. MVP Overview

The MVP is a local application that backs up a folder, verifies the backup at three levels, restores it, and produces the evidence the Gold baseline asks for.

The official Gold baseline asks for **ablation, stress testing and reproducible metrics**. So:

- Build the CLI and verification core first; the web UI comes last.
- Develop against a local directory store; add S3 behind the same interface.
- Have the fault injector working at the start of Day 2, so there are numbers early.
- Every block ends with a test that passes. Do not start the next block without it.


## 2. Core Problem Being Addressed

Creators, designers and researchers learn that a backup was incomplete, outdated or silently corrupted only after the primary disk fails. Upload timestamps do not show content damage and do not test a restore. The MVP must show, with injected faults, how much more it detects than a timestamp-only check.

## 3. Essential Features

| Feature | Requirements | Built in hours |
|---|---|---|
| Storage interface with local and S3 stores | FR-01 | 2–3, 9 |
| SHA-256 and FastCDC fingerprints | FR-02 | 4 |
| Signed, chained manifest | FR-03 | 5–6 |
| Versioned backup with commit check | FR-04 | 7–8 |
| L1 completeness and classification | FR-05, FR-10 | 10 |
| L3 deep check, restore test, cold restore | FR-07, FR-08 | 11 |
| L2 rotating audit and escalation | FR-06, FR-09 | 12 |
| Fault injection | FR-12 | 13–14 |
| Ablation against the timestamp baseline | FR-13 | 15–16 |
| Density sweep and stress tests | FR-14 | 17–18 |
| CSV and JSON metrics, one-command rerun | FR-15, FR-16 | 19 |
| Scheduler | FR-11 | 20 |
| Five-page dashboard (P1) | FR-17, FR-18 | 21–22 |

The second replica (part of FR-01) and the L3 source re-hash (part of FR-07) are P1 and are the first items to cut.

## 4. User Workflow

1. **Set up:** install, create the signing key, save a copy of it off this computer.
2. **Register:** choose a source folder and a store (S3 or a local directory).
3. **Back up:** files are copied to a new version folder and the manifest is signed.
4. **Leave it running:** L1, L2 and L3 run on schedule. L2 failures escalate to L3.
5. **Look at the result:** each problem shows the file, the reason, when it last verified, and what to do.
6. **Act:** run a backup, or `backup ID --force-file PATH` when the store copy is damaged and the source is healthy.
7. **Recover:** restore to an empty folder; after a disk failure, use cold restore with the store and the saved key.

**Evaluator:** run `python -m backupguard benchmark --seed 42` and read the CSV and JSON files.

**Demo (about 4 minutes)**

1. Back up a folder; show the signed manifest.
2. Add a file without backing it up: `UNPROTECTED`.
3. Silently flip one byte in a sandbox backup file and put its old time back: the timestamp check says fine, L3 says `CORRUPTED` with the chunk and byte range.
4. Put back an older version: `STALE`.
5. Edit the manifest: `MANIFEST_INVALID`.
6. Disconnect the store: `UNREACHABLE`, nothing marked corrupted.
7. "The laptop is gone": cold restore from the store and the key.
8. Show the ablation table and density curve. Say plainly that one bad chunk in 10,000 is rarely caught by a single sample run, and how rotation covers it.

## 5. Technology Stack

Python 3.11+, FastAPI, Jinja2, Bootstrap (served locally), `boto3`, `fastcdc`, `hashlib`, `hmac`, APScheduler, `filelock`, `pyyaml`, JSON state files, `pytest`, `moto`. The reasons are in `ARCHITECTURE.md` section 14, and pinned versions in `10_Appendix_API_Reference.md` section 8. There is no database.

## 6. Implementation Plan

### 6.1 Before hour 1

- [ ] Python 3.11 or later, Git
- [ ] A repository in a **short path** such as `C:\bg`. Windows' 260-character path limit breaks some package installs in deep folders
- [ ] S3 bucket with **versioning enabled** and Block Public Access on
- [ ] IAM user with the policy in `ARCHITECTURE.md` section 12
- [ ] A billing alert on the AWS account
- [ ] Packages installed and imported on the **demo machine**

**FastCDC on this machine (checked 2026-12-29).** `fastcdc` 1.7.0 and `pyfastcdc` 0.3.2 both install, but Windows Application Control blocks their compiled modules, so both fall back to pure Python. The results are still valid FastCDC chunks. A 16 MB test ran at about 8 MiB/s, which means about 20 seconds for the 160 MB benchmark dataset and a little over 2 minutes for a 1 GB file. Plan for that; do not turn off the security policy. On a machine that allows the compiled module, chunking is faster.

`.env` (never committed):

```env
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
AWS_DEFAULT_REGION=
HMAC_KEY_ID=k1
HMAC_KEY_B64=
```

Generate the key and save a copy off this machine:
`python -c "import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())"`

`requirements.txt` is in `10_Appendix_API_Reference.md`, section 8.

### 6.2 Day 1: verification core

| Hours | Build | Done when |
|---|---|---|
| 1 | Repo, layout, config, status model, `.gitignore` | `pytest` runs |
| 2–3 | Storage interface, `LocalDirStore` with marker file, scanner | Put, head, range read and list tests pass; a missing marker gives `UNREACHABLE` |
| 4 | SHA-256, FastCDC | Chunks cover each file exactly; same input gives same output; empty and tiny files work |
| 5–6 | Manifest, HMAC, version chain, pointer, atomic writes | Edited, truncated, foreign and old manifests are rejected |
| 7–8 | Backup with staged copies, versioned keys, commit check and `--force-file` | A sample folder backs up twice; the first version is still intact |
| 9 | `S3Store` (tested with `moto`, then once on real S3) | Same storage tests pass |
| 10 | Classifier, L1 completeness table, YAML rules | Unprotected, outdated, missing, stale each reported |
| 11 | L3 deep verify, restore test, cold restore | Flipped byte gives `CORRUPTED`; restore works with `state/` moved away |
| 12 | L2 rotating audit and escalation | A full cycle reads every chunk once |

**Day 1 gate:** back up, damage, verify and restore work from the command line.

### 6.3 Day 2: evidence, then product

| Hours | Build | Done when |
|---|---|---|
| 13–14 | Seeded dataset generator, `FaultyStore`, fault classes F1 to F11, injector log | Same seed gives the same faults |
| 15–16 | Ablation runner and timestamp baseline (E1, E3, E5) | CSV shows add-one and leave-one-out |
| 17–18 | Chunking comparison, density sweep, stress cases (E2, E4, E7) | Every row of `ARCHITECTURE.md` section 17.5 has a result |
| 19 | Metrics report with intervals; one-command run; scale run (E6) | A second clean run gives the same detection counts |
| 20 | Scheduler tick, job lock and log | Restarting the application does not lose an overdue job |
| 21–22 | Five dashboard pages | Register, verify and read results without the CLI |
| 23 | README, demo script, result charts | A fresh clone runs by following the README |
| 24 | Buffer: critical fixes only | Demo rehearsed twice |

**Benchmark speed.** Time one small run first, then set the trial counts. Inject about 10 faults into separate files per trial, so 20 trials give 200 faults. Run the density sweep against `FaultyStore` in memory. Provide a quick profile for the demo and a full profile for the report, and label every result with its profile.

### 6.4 Build notes by module

A module is done when its tests pass, it uses the shared status model, and it can be run from the CLI.

#### M1 Storage — hours 2–3 and 9

- Write one test suite and run it against `LocalDirStore` and `S3Store` (with `moto`).
- `LocalDirStore.put`: write a temporary file, `fsync`, `os.replace`, then read back `mtime_ns` as `version_id`.
- `S3Store.list`: paginate `list_object_versions`; keep `IsLatest` entries and ignore delete markers.
- `S3Store.put`: `upload_file` with `ExtraArgs={"ChecksumAlgorithm": "SHA256"}`, then `head_object` for the size and version ID.
- Convert every `botocore` and `OSError` exception to the mapping in `ARCHITECTURE.md` section 13.1 in **one** place.
- Turn on S3 bucket versioning and refuse to register a bucket without it.

#### M3 Integrity and M4 Chunking — hour 4

- Hash in 1 MiB blocks. Never load a whole file into memory.
- Call `fastcdc(path, min_size, avg_size, max_size)` and hash each chunk by offset and length.
- Handle the empty file before calling the chunker; `fastcdc` returns no chunks for it.
- Test: chunks start at 0, have no gaps, and end at the file size.

#### M2 Trust — hours 5–6

- One function builds the signed bytes; signing and verifying both use it.
- Test: edited field, truncated file, wrong key, unknown `key_id`, manifest from another dataset, older valid manifest, missing pointer.

#### Backup — hours 7–8

- Stage one file at a time, so disk use stays at one file.
- Re-check size and time after copying.
- Run the commit check, then sign, upload the manifest and update the pointer.
- Choose a version number above every one found in the pointer, `state/` and the stores (`ARCHITECTURE.md` section 5).
- Test: kill the process before signing; the previous manifest must still verify. Back up again; the interrupted files must be unchanged.

#### M5 Consistency — hour 10

- Write `classify()` first, then the L1 table around it.
- Test every row of the table, plus: store marker removed, source folder absent, rewritten object with the same content (checked once, then remembered).

#### Deep check and restore — hour 11

- Stream once and update the file hash and chunk hashes together.
- Restore into an empty folder only; apply the path rules in `ARCHITECTURE.md` section 7.4.
- Cold restore test: move `state/` and the source away, then restore and compare hashes.

#### M6 Audit — hour 12

- `random.SystemRandom().shuffle` for operation; accept an injected generator for the benchmark.
- Save the queue atomically after each run.
- Test: one cycle covers every chunk once; an unreadable chunk is retried in a later run.

#### M8 Evaluation — hours 13–19

- Generate the dataset from the seed into a new directory containing a sandbox marker. The injector refuses any directory without that marker.
- **Flip bits with a non-zero XOR**, so that each injected fault really changes the data.
- **Density means the share of chunks damaged**, not the share of bytes. Flipping 0.1% of bytes at random would damage almost every chunk.
- Log every fault: class, file, chunk, offset, seed.
- Call the production verifiers with components switched on or off. Do not write separate benchmark verifiers.
- Make the restore sample size a parameter; the benchmark restores the whole sandbox for F11.

#### M7 Automation — hour 20

- One APScheduler job, every minute, `max_instances=1`, `coalesce=True`. It starts whatever is overdue according to `state/`.
- Start the scheduler in the FastAPI lifespan handler. One process, no `--reload`.

#### M9 Web — hours 21–22

- Use `Jinja2Templates` with auto-escaping. Copy Bootstrap into `static/`.
- Add `TrustedHostMiddleware` and an `Origin` check on every `POST`.
- Long work returns 202 with a job ID; the page polls the job.

#### Finish — hours 23–24

- README, demo script, recording, critical fixes only.

## 7. Development Priorities

Order: CLI and verification core, then evidence, then the interface.

**If time runs short,** cut from the top:

1. Second replica per dataset
2. L3 source re-hash
3. Dashboard styling and charts
4. The 10,000-file and 1 GB rows of E6 (say that they were not run)
5. Experiments page (show the CLI and CSV)
6. Storage registration form (register from the CLI)

**Never cut:** manifest authentication, completeness check, L3, restore test, fault injection, ablation, stress tests, reproducible metrics, a working scheduler.

**Fallbacks**

| Problem | Fallback |
|---|---|
| Compiled FastCDC blocked or missing | The pure-Python mode of the same package, as above |
| FastCDC will not import at all | Fixed-size blocks, stated clearly; E2 then cannot show the content-defined result |
| No S3 access or network | Demo on `LocalDirStore`; S3 code shown through `moto` tests, and described that way |
| APScheduler unstable | A simple timer loop calling the same tick function |
| Benchmark too slow | Fewer trials; report the wider intervals |

## 8. Testing and Validation Strategy

| Layer | Purpose | Tool |
|---|---|---|
| Unit | Hashing, chunking, signing, classification, sampling | `pytest` |
| Storage contract | Same tests on `LocalDirStore` and `S3Store` | `pytest`, `moto` |
| End to end | Back up, damage, verify, restore | `pytest` |
| Real S3 smoke test | One backup, L1, L2, L3 and restore | Manual, separate test bucket |
| Benchmark and stress | E1 to E7 | `python -m backupguard benchmark` |

`moto` imitates the S3 API. It does not prove real timing, durability or IAM behaviour, so the smoke test is required.

**Known `moto` trap (seen in 5.2.7):** if an object is written and deleted within the same clock tick, `list_object_versions` can still mark the old version as `IsLatest`, so a deleted file looks present. In tests, wait briefly between the write and the delete. The S3 documentation shows the delete marker as the latest entry.

- Every block ends with a passing test before the next starts.
- **Injection rules:** work only in a marked sandbox; use a non-zero XOR; density means the share of damaged **chunks**; assert that silent faults leave size, time and version unchanged; verify a clean copy first; log every fault.
- **Experiments:** E1 to E7, with baseline C0, configurations C1 to C6 and five leave-one-out runs, as defined in `ARCHITECTURE.md` section 17.
- **Statistics:** report counts with 95% Wilson intervals. Do not require "at least 95% observed" for L2; require that the interval agrees with the theoretical 95.3%.

Required cases, procedures and output files are in `07_Testing_and_Evaluation.md`.

## 9. MVP Acceptance Criteria

The MVP is accepted when these criteria, defined in `SRS.md` section 8, pass:

| Gate | Criteria |
|---|---|
| **Day 1: core** | AC-01 to AC-08, AC-10 to AC-13, AC-20, AC-22, AC-23 |
| **Day 2: evidence (Gold)** | AC-09, AC-15 to AC-17, AC-25, and the Gold gate in `SRS.md` section 9.2 |
| **Day 2: automation and product** | AC-14, AC-18, AC-19, AC-21, AC-24 |

AC-10 needs the fault injector for its full count of 200; on Day 1 it is shown with one flipped byte.

**Deliverables**

- [ ] Repository with setup instructions and tests
- [ ] Working S3 and local-directory backup and verification
- [ ] `python -m backupguard benchmark --seed 42` producing CSV and JSON
- [ ] Ablation table, density curve against theory, stress results
- [ ] Cold restore demonstration
- [ ] Five-page dashboard
- [ ] Demo recording

**Completion checklist**

- [ ] Acceptance criteria AC-01 to AC-25 in `SRS.md` section 8 demonstrated
- [ ] Gold gate in `SRS.md` section 9.2 complete
- [ ] `.env` and `state/` ignored by Git; no secrets in history
- [ ] Every number in the slides comes from a file in `state/benchmarks/`

## 10. Out-of-Scope Features

Automatic repair, multi-user login, cloud deployment, client-side encryption, deduplication, retention rules, native or mobile apps, and a React frontend.

## 11. Known Limitations

- Damage present before registration is trusted.
- One 3% audit finds 1% damage with 95.3% probability (10,000 chunks) but a single bad chunk with only 3%. Rotation and L3 cover rare damage.
- HMAC does not help against someone who holds the key; a lost key means integrity can no longer be proven.
- Only the newest manifest's files are checked, and backups are not encrypted by BackupGuard.
- Checks run only while the application is running; overdue ones run at the next start.
- Pure-Python chunking runs at about 8 MiB/s on the demo machine. At that rate a first backup of 100 GB would spend over 3 hours on chunking alone (calculated).
- Real AWS access has not been tested yet.

The full list is in `PRD.md` section 9. Open design questions are in `DOCUMENTATION_AUDIT_REPORT.md` section 9.
