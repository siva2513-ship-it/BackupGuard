# BackupGuard: Software Requirements Specification

**Version:** 1.0 | **Date:** 2026-12-29
**Team:** Hustlrs, ABH26-CLD-G14 | **Project:** Silent-Corruption Backup Verifier | **Level:** Gold
**Status:** Requirements complete. Nothing has been implemented or measured.

---

## 1. Introduction and Purpose

### 1.1 Purpose

This document states what BackupGuard must do and how each requirement is accepted. It is written for the developers, testers and evaluators. It owns the requirement IDs (FR, NFR, SYS, UI, DR), the acceptance criteria (AC) and the traceability matrix.

### 1.2 Scope

BackupGuard backs up a folder to Amazon S3 or a local directory, verifies the backup at three levels, tests restores, and measures its own detection with injected faults. Scope limits are in `PRD.md` sections 6 and 7.

### 1.3 Source of requirements

The official statement in `actual_Problem_statement.md.txt` overrides every other document. Requirement IDs FR-01 to FR-18 and criteria AC-01 to AC-09 keep the numbers and meaning they had in PRD version 2.1. AC-10 to AC-25 are taken from the existing metrics, test plan and security design, which had no IDs before.

### 1.4 Terms

| Term | Meaning |
|---|---|
| Dataset | One source folder and its backup store or stores |
| Store | An S3 bucket or a local directory that holds backups |
| Replica | The copy of a dataset in one store |
| Manifest | The signed record of every file, its hash and its chunks |
| Chunk | A FastCDC piece of a file, with offset, length and SHA-256 |
| Pointer | `latest.json`, the signed local record of the newest manifest |
| Silent fault | Bytes change; size, time and version do not |
| Sandbox | A generated directory with a marker, the only place faults may be injected |

### 1.5 Priorities

**P0** required for Gold, **P1** required for the product demo.

## 2. Functional Requirements

### 2.1 Protect

| ID | Requirement | Priority |
|---|---|---|
| FR-01 | Register a dataset: one source folder and one backup store, either S3 or a local directory | P0 (second replica P1) |
| FR-02 | Compute SHA-256 for every file and every FastCDC chunk, with offset and length | P0 |
| FR-03 | Write a versioned, HMAC-SHA256-signed manifest, chained to the previous one | P0 |
| FR-04 | Mark a file protected only after the upload is confirmed with a checksum; never overwrite an earlier backup version | P0 |

### 2.2 Verify

| ID | Requirement | Priority |
|---|---|---|
| FR-05 | L1 completeness: report unprotected, outdated, missing, stale and orphaned files without downloading unchanged objects | P0 |
| FR-06 | L2 audit: range-read a random 3% of chunks; rotate so every chunk is eventually checked | P0 |
| FR-07 | L3 deep verify: whole-file and all-chunk hashes, naming the damaged chunks | P0 (source re-hash P1) |
| FR-08 | Restore test: rebuild sampled files with their relative paths in an empty directory and hash them; cold restore using only the store and the key | P0 |
| FR-09 | Escalate an L2 failure to L3 for the affected file | P0 |
| FR-10 | Report "could not check" (unreachable, denied, unstable) separately from "found damaged" | P0 |
| FR-11 | Run L1, L2 and L3 on a schedule that survives application restarts | P0 |

### 2.3 Evaluate

| ID | Requirement | Priority |
|---|---|---|
| FR-12 | Inject faults: bit flip, zeroed block, truncation, deletion, stale replacement, manifest tampering and rollback | P0 |
| FR-13 | Ablation: add-one and leave-one-out runs for each component against a timestamp-only baseline | P0 |
| FR-14 | Stress tests: densities 0.1/1/5/10%, concurrent modification, network interruption, store unavailable, manifest corruption | P0 |
| FR-15 | Export detection rate, false positive and false negative rates, time and bytes to CSV and JSON | P0 |
| FR-16 | Re-run everything from a seed with one command | P0 |

### 2.4 Use

| ID | Requirement | Priority |
|---|---|---|
| FR-17 | Dashboard: Overview, Storage, Verification, Audit History, Experiments | P1 |
| FR-18 | Each problem shows the file, the reason, the last time it verified, and a suggested action | P1 |

### 2.5 System rules

These hold for every function.

| ID | Rule |
|---|---|
| SYS-01 | Verify the manifest before every run; never re-sign one to clear an error |
| SYS-02 | Never report an unreachable store as missing or corrupted files |
| SYS-03 | Never show partial evidence as `VERIFIED` |
| SYS-04 | Never overwrite or delete a backup object |
| SYS-05 | Never inject faults outside the generated sandbox |
| SYS-06 | Never store credentials or keys in `state/`, manifests, logs or Git |
| SYS-07 | Count every byte read from a store |

### 2.6 Statuses

| Group | Statuses |
|---|---|
| Healthy | `VERIFIED` |
| Partial evidence | `METADATA_OK`, `SAMPLE_PASSED` |
| Damaged or incomplete | `CORRUPTED`, `CONTENT_MISMATCH`, `MISSING`, `STALE`, `UNPROTECTED`, `OUTDATED`, `RESTORE_FAILED` |
| Trust failure | `MANIFEST_INVALID`, `MANIFEST_ROLLBACK` |
| Could not check | `UNREACHABLE`, `PERMISSION_DENIED`, `UNSTABLE_FILE`, `NOT_VERIFIED` |
| Information | `SOURCE_DELETED`, `ORPHANED` |

`OUTDATED` means the source is newer than the backup. `STALE` means the store holds an older version than the manifest says. The full rules are in `ARCHITECTURE.md` section 13.2.

## 3. Non-Functional Requirements

| ID | Area | Requirement | How it is checked |
|---|---|---|---|
| NFR-01 | Safety | Verification never modifies source or backup data | AC-20 |
| NFR-02 | Safety | Fault injection runs only in a generated, marked sandbox | AC-15 |
| NFR-03 | Security | The server binds to 127.0.0.1 only and checks the request host | AC-21 |
| NFR-04 | Security | Requests from other websites are rejected; file names are escaped in every page | AC-21 |
| NFR-05 | Security | Credentials and keys exist only in `.env`; never in state, manifests, logs or Git | AC-21 |
| NFR-06 | Security | Restore rejects paths that escape the target | AC-22 |
| NFR-07 | Security | The S3 identity can list, read and write under `backups/` and cannot delete | Review of the IAM policy; real S3 smoke test |
| NFR-08 | Recovery | The user is told to keep the signing key off the protected machine; cold restore is tested | AC-08 |
| NFR-09 | Reliability | State files are written atomically | AC-20 |
| NFR-10 | Reliability | Failed reads are retried 3 times with backoff, then reported; permission errors are not retried | AC-07, AC-13 |
| NFR-11 | Reliability | One job per dataset at a time, across CLI and server | AC-14 |
| NFR-12 | Cost | Each run records bytes read; the dashboard shows the estimated monthly transfer; L2 averages about 3% of dataset bytes per run | AC-11, AC-18 |
| NFR-13 | Performance | L1 on 1,000 files finishes in under 60 s on the demo machine and S3 region | AC-24 |
| NFR-14 | Performance | Files are hashed in blocks and never loaded whole into memory | Code review; peak memory in E6 |
| NFR-15 | Scale | Up to 10,000 files with a single worker | E6 results, or a statement that the row was not run |
| NFR-16 | Portability | Windows, macOS and Linux with Python 3.11+ | Test suite on the demo machine; other systems stated as untested unless run |
| NFR-17 | Reproducibility | The same seed gives the same dataset, faults and detection counts | AC-09 |
| NFR-18 | Honesty | Partial evidence is never shown as `VERIFIED`; "could not check" is never shown as damaged or healthy | AC-07, AC-18 |

## 4. System Requirements (Hardware and Software)

### 4.1 Hardware

| Item | Requirement |
|---|---|
| Computer | One laptop or desktop that holds the source folder |
| Memory and CPU | No minimum has been set. Peak memory and throughput will be measured in experiment E6 |
| Free disk space | At least the size of the largest file, for staging, plus manifests and audit records |
| Backup target | An external drive or other directory, preferably on a different physical volume from the source, or an S3 bucket |
| Network | Needed only for Amazon S3. The core works offline with a local store |

### 4.2 Software

| Item | Requirement |
|---|---|
| Operating system | Windows, macOS or Linux |
| Python | 3.11 or later |
| Packages | As pinned in `10_Appendix_API_Reference.md` section 8 |
| Browser | A current web browser, for the dashboard |
| Git | For the repository and for recording the commit in benchmark results |
| Amazon S3, if used | A bucket with versioning enabled and Block Public Access on; an IAM identity with the policy in `ARCHITECTURE.md` section 12 |

On Windows, install in a short path such as `C:\bg`, because of the 260-character path limit.

### 4.3 External interfaces

| Interface | Reference |
|---|---|
| JSON API on `http://127.0.0.1:8000` | `10_Appendix_API_Reference.md` sections 1 to 6 |
| Command line and exit codes | `10_Appendix_API_Reference.md` section 7 |
| Amazon S3 through `boto3` | `ARCHITECTURE.md` section 10.2 |

## 5. User Interface Requirements

### 5.1 Pages (FR-17)

| ID | Page | Must show |
|---|---|---|
| UI-01 | Overview | Health of each dataset, worst problem first, last check of each level, estimated monthly transfer |
| UI-02 | Storage | Register a dataset; list stores and whether they are reachable; reminder to save the signing key elsewhere |
| UI-03 | Verification | Start a backup or L1, L2, L3; job progress; next scheduled runs |
| UI-04 | Audit History | Past runs with status, time, duration and bytes read; per-file findings |
| UI-05 | Experiments | Start the benchmark on the sandbox dataset; view and download results |

### 5.2 Behaviour

| ID | Requirement |
|---|---|
| UI-06 | Each problem shows the file, the reason, the last time it verified, and a suggested action (FR-18) |
| UI-07 | Status wording follows section 5.3 |
| UI-08 | Long operations return at once and the page follows the job |
| UI-09 | Pages work without internet access; Bootstrap is served locally |
| UI-10 | No page or API accepts a path to damage |

Restore, cold restore and `--force-file` are available from the command line only.

### 5.3 Wording rules

| Status | Say | Never say |
|---|---|---|
| `METADATA_OK` | "Present, content not checked" | "Verified" |
| `SAMPLE_PASSED` | "Sampled parts are intact" | "Safe" or "Verified" |
| `VERIFIED` | "Intact when checked on {time}" | "Guaranteed" |
| `UNREACHABLE` | "Could not check" | "Corrupted" or "Missing" |
| `CORRUPTED` | "Damaged. Do not delete your original or other copies" | "Repaired" |

## 6. Database and Data Storage Requirements

**There is no database.** The existing design stores everything in files, and this specification keeps it that way.

| ID | Requirement |
|---|---|
| DR-01 | Backup data is stored at `backups/{dataset_id}/data/v000003/{relative_path}`; each run writes new and changed files under its own version folder. A version number is never reused, even after an interrupted run |
| DR-02 | Manifests are stored at `backups/{dataset_id}/manifests/v000003.json`, with a copy in `state/manifests/` |
| DR-03 | A manifest records path, size, time, SHA-256, chunks and replicas for each file, plus version, previous manifest hash and HMAC-SHA256 tag |
| DR-04 | Local state is kept in JSON files under `state/{datasets,manifests,jobs,audits,coverage,benchmarks,locks}/` |
| DR-05 | State writes use a temporary file, `fsync` and `os.replace` |
| DR-06 | Audit records are written once and never edited. They are a log, not tamper-proof evidence |
| DR-07 | Each local store holds a marker file, `.backupguard-store.json`, with a random store ID |
| DR-08 | `dataset_id` matches `^[a-z0-9][a-z0-9-]{0,62}$` |
| DR-09 | Old versions are kept until the user removes them |
| DR-10 | Benchmark output is written to `state/benchmarks/{run_id}/` in the formats of `07_Testing_and_Evaluation.md` section 5 |

The manifest format and signing rules are in `ARCHITECTURE.md` section 9, and the store layout and backends in section 10.

## 7. Constraints and Assumptions

### 7.1 Constraints

- The prototype must be built inside the 48-hour challenge; the plan uses 24 working hours.
- The technology stack in `ARCHITECTURE.md` section 14 is fixed.
- One user, one machine, one server process.
- On the demo machine, Windows blocks the compiled FastCDC module, so chunking runs in pure Python at about 8 MiB/s (one small early test). The security policy must not be turned off.
- S3 does not provide a full-object SHA-256 for multipart uploads, so BackupGuard keeps its own hashes.
- Checks run only while the application is running.

### 7.2 Assumptions

| Assumption | If it is wrong |
|---|---|
| The source is healthy when it is first registered | Damaged content is recorded as correct |
| The user saves the signing key off the machine | Files still restore; integrity can no longer be proven |
| The key is not known to an attacker | False manifests could be signed |
| Sampled chunks are chosen uniformly | The detection formula does not hold |
| The chunk set is unchanged and readable during a rotation | The rotation bounds do not hold |
| A synced cloud folder's local copy reflects the user's data | The provider's copy is not checked |

## 8. Acceptance Criteria

A criterion passes only on real output. Expected values below are targets.

| ID | Criterion | Requirements | Method |
|---|---|---|---|
| AC-01 | Registering and backing up a folder produces a signed manifest and backup files, shown once on S3 and once on a local store | FR-01, FR-02, FR-03 | End-to-end test; real S3 smoke test |
| AC-02 | Adding a source file without backing it up reports `UNPROTECTED`; editing a backed-up source file reports `OUTDATED` | FR-05 | End-to-end test |
| AC-03 | Deleting a backup object reports `MISSING`, for at least 50 of 50 deletions | FR-05 | E1, F4 |
| AC-04 | Replacing an object with an earlier version reports `STALE`, for at least 50 of 50 visible replacements | FR-05 | E1, F5 |
| AC-05 | A silent bit flip that leaves size and metadata unchanged passes the timestamp check and fails L3 as `CORRUPTED`, naming the chunk | FR-07 | End-to-end test |
| AC-06 | Editing or rolling back the manifest reports `MANIFEST_INVALID` or `MANIFEST_ROLLBACK`, for every manifest fault case | FR-03 | E1, F9 and F10 |
| AC-07 | Disconnecting the store reports `UNREACHABLE`, with no file marked corrupted or missing | FR-10 | E7 |
| AC-08 | With the source folder and `state/` unavailable, `restore --cold` rebuilds the dataset and every hash matches | FR-08 | Cold restore test |
| AC-09 | `python -m backupguard benchmark --seed 42` regenerates the CSV and JSON results; detection counts match between two runs (timings will vary) | FR-15, FR-16 | Two runs |
| AC-10 | L3 detects 200 of 200 injected silent bit flips, each with the correct chunk ID and byte range; 0 false positives in at least 400 checks of healthy files | FR-02, FR-07 | E1, F1 |
| AC-11 | One L2 cycle reads every chunk exactly once in ceil(N/k) runs; unread chunks stay queued; bytes read are recorded | FR-06 | Unit test |
| AC-12 | A chunk mismatch in L2 starts L3 for that file, recorded with trigger `escalation` | FR-09 | Integration test |
| AC-13 | A 403 gives `PERMISSION_DENIED` without retry; a file changing during backup gives `UNSTABLE_FILE` and is not falsely protected | FR-10, FR-14 | E7 |
| AC-14 | After a restart, an overdue L1, L2 or L3 job starts by itself; an interrupted job becomes `INTERRUPTED` and due again; a second job on the same dataset is refused | FR-11 | Restart and lock tests |
| AC-15 | The injector refuses a directory without the sandbox marker, applies every fault class F1 to F11, logs each fault, and gives the same faults for the same seed; silent faults leave size, time and version unchanged | FR-12 | Unit test; `faults.jsonl` |
| AC-16 | `ablation.csv` contains C0 to C6 and five leave-one-out configurations, with counts and 95% intervals for every fault class. F11 is measured by restoring the whole sandbox | FR-13 | File check |
| AC-17 | `stress.csv` contains every row of `ARCHITECTURE.md` section 17.5 with the expected status observed | FR-14 | E7 |
| AC-18 | All five pages load and show the content in section 5.1; no `METADATA_OK` or `SAMPLE_PASSED` file is described as verified | FR-17 | Web test and walkthrough |
| AC-19 | Every finding shows the file, reason, last verified time and suggested action | FR-18 | Web test |
| AC-20 | A second backup and any verification leave first-version objects byte-identical; killing a backup before signing leaves the previous manifest valid, and the next backup uses a higher version number and leaves the interrupted files byte-identical | FR-04 | Integration test |
| AC-21 | A wrong `Host` gives 400, a foreign `Origin` 403, a non-JSON body 415; a file name containing HTML is shown as text; a search of state, manifests and logs finds no key or credential | NFR-03 to NFR-05 | Web and unit tests |
| AC-22 | Restore rejects `..`, absolute paths, drive letters, reserved names and non-empty targets; name collisions and over-long paths give `RESTORE_FAILED` | FR-08, NFR-06 | Unit test |
| AC-23 | Chunks cover each file exactly once with no gaps, and the same input gives the same chunks, including empty, one-byte, minimum-size and larger-than-maximum files | FR-02 | Unit test |
| AC-24 | L1 on 1,000 files finishes in under 60 s | NFR-13 | Timed on the demo machine and S3 region |
| AC-25 | `density.csv` reports observed and theoretical detection at 0.1, 1, 5 and 10% of chunks; for 300 of 10,000 chunks at 1%, the 95% interval over at least 1,000 trials contains 95.3% | FR-06, FR-14 | E4 |

An interval can miss the theoretical value by chance. If AC-25 misses, investigate with a new seed and report both runs.

The P1 parts of FR-01 (second replica) and FR-07 (source re-hash) are accepted, if built, by backing up one dataset to two stores, and by changing a source file silently and seeing `OUTDATED` with reason `source_changed_silently`.

## 9. Traceability

### 9.1 Problem statement to evidence

| Official wording | Requirement | Design (ARCHITECTURE) | Test or experiment | Evidence to produce |
|---|---|---|---|---|
| "automated" | FR-11 | 11.2 | Restart and overdue-job test | Audit history from scheduled runs |
| "backup-completeness" | FR-05 | 6.3 | E1, E3 on F4, F7 | Detection table |
| "cryptographic integrity-verification" | FR-02, FR-03, FR-07 | 9, 6.1, 6.5 | E1 on F1, F2, F9, F10 | Detection table |
| "injected corruption/staleness faults" | FR-12 | 17.1, 17.2 | F1, F2, F5, F8 | Injector log |
| "benchmarked against timestamp-only checks on silent-fault detection rate" | FR-13 | 17.3 (C0) | E1 | C0 beside C1 to C6 |
| "bit-rot detection" | FR-06, FR-07 | 6.4, 6.5 | E1, E4 | Density curve |
| "restore-readiness checks" | FR-08 | 7 | E5, cold restore | Restore report |
| "across distributed stores" | FR-01 | 3.3, 10 | Same storage tests on S3 and local | Test report |
| "quantitative ablation benchmarks" | FR-13 | 17.3 | E1 to E5 | Add-one and leave-one-out tables |
| "stress-testing under edge-case failure modes" | FR-14 | 17.5 | E7 | Stress table |
| "reproducible evaluation metrics" | FR-15, FR-16 | 17.6 | Two runs, one seed | CSV, JSON, matching counts |

### 9.2 Gold gate

The project meets the Gold baseline only when all of these exist as real output:

- [ ] `ablation.csv` with C0 to C6 and five leave-one-out rows
- [ ] `density.csv` with observed and theoretical detection at 0.1, 1, 5 and 10%
- [ ] `stress.csv` with every row of `ARCHITECTURE.md` section 17.5
- [ ] `summary.json` with seed, commit, versions, counts and intervals
- [ ] A second run with the same seed and identical detection counts

### 9.3 Requirement to design, plan and test

| Requirement | Priority | `ARCHITECTURE.md` section | `MVP.md` hours | Acceptance |
|---|---|---|---|---|
| FR-01 | P0, second replica P1 | 3.3, 10 | 2–3, 9 | AC-01 |
| FR-02 | P0 | 5, 8, 9.1 | 4 | AC-01, AC-10, AC-23 |
| FR-03 | P0 | 9 | 5–6 | AC-01, AC-06 |
| FR-04 | P0 | 5, 10.1 | 7–8 | AC-20 |
| FR-05 | P0 | 6.2, 6.3 | 10 | AC-02, AC-03, AC-04 |
| FR-06 | P0 | 6.4 | 12 | AC-11, AC-25 |
| FR-07 | P0, source re-hash P1 | 6.5 | 11 | AC-05, AC-10 |
| FR-08 | P0 | 7 | 11 | AC-08, AC-22 |
| FR-09 | P0 | 6.4 | 12 | AC-12 |
| FR-10 | P0 | 13.1, 13.2 | 10 | AC-07, AC-13 |
| FR-11 | P0 | 11.2 | 20 | AC-14 |
| FR-12 | P0 | 17.1, 17.2 | 13–14 | AC-15 |
| FR-13 | P0 | 17.3 | 15–16 | AC-16 |
| FR-14 | P0 | 17.5 | 17–18 | AC-13, AC-17, AC-25 |
| FR-15 | P0 | 17.6 | 19 | AC-09 |
| FR-16 | P0 | 17.6 | 19 | AC-09 |
| FR-17 | P1 | Appendix A | 21–22 | AC-18 |
| FR-18 | P1 | Appendix A, 13.2 | 21–22 | AC-19 |
