# BackupGuard: Product Requirements Document

**Version:** 2.2 | **Date:** 2026-12-29
**Team:** Hustlrs, ABH26-CLD-G14 | **Set:** 4 | **Track:** DevOps in Creator Workflows | **Level:** Gold (500 points)
**Project:** Silent-Corruption Backup Verifier
**Status:** Design complete. Nothing has been implemented and no result has been measured.

This document owns the product goals, scope and success metrics. `SRS.md` owns the detailed requirements and acceptance criteria, `ARCHITECTURE.md` the design, and `MVP.md` the build plan.

---

## 1. Product Overview

BackupGuard backs up a folder to Amazon S3 or a local drive and then keeps checking the backup automatically. It compares three things: the source folder, a signed manifest of SHA-256 fingerprints, and what is actually in the store.

| Level | Default | What it does | What a pass means |
|---|---|---|---|
| L1 Consistency | Every 30 minutes | Compares names, sizes, times and versions; checks the manifest signature | Nothing is missing or visibly changed (`METADATA_OK`) |
| L2 Random audit | Daily | Reads a random 3% of chunks, rotating until all are covered | Those chunks are intact (`SAMPLE_PASSED`) |
| L3 Deep check | Every 30 days, on escalation, on demand | Reads and hashes everything; restores sample files | Content was intact at that time (`VERIFIED`) |

If L2 finds a problem, L3 runs on that file. A cold restore rebuilds the data using only the backup and the saved key, as would be needed after a disk failure.

## 2. Problem Statement

### 2.1 Official statement

Quoted from `actual_Problem_statement.md.txt`, which overrides every other document:

> **Problem Statement:** Silent-Corruption Backup Verifier
> **Domain:** DevOps in Creator Workflows
> **Difficulty:** Gold
>
> **Real-World Scenario:** Digital creators, designers, and researchers store irreplaceable project files across laptops, drives, and cloud folders, only discovering that backups were incomplete, outdated, or silently corrupted after a primary disk fails.
>
> **Research Gap:** Basic file-sync status icons confirm upload timestamps but rarely perform end-to-end integrity verification, bit-rot detection, or restore-readiness checks across distributed stores.
>
> **48-Hour Challenge & Evaluation Baseline:** Build an automated backup-completeness and cryptographic integrity-verification prototype tested with injected corruption/staleness faults, benchmarked against timestamp-only checks on silent-fault detection rate. Gold Baseline: Include quantitative ablation benchmarks, stress-testing under edge-case failure modes, and reproducible evaluation metrics.

### 2.2 What goes wrong in practice

| Failure | Why a sync icon misses it |
|---|---|
| **Incomplete:** a file was never copied | The icon describes files the tool knows about |
| **Outdated:** the source changed after the last backup | A recent sync of other files looks healthy |
| **Stale:** an older version replaced the backup | The replacement has a new timestamp |
| **Corrupted:** bytes changed on disk, size and time did not | Nothing visible changed |
| **Not restorable:** names collide, paths are too long, the key is lost | Nobody tried a restore |

**Evidence that silent corruption is real.** A field study of 1.53 million production disk drives recorded more than 400,000 checksum mismatches over 41 months, affecting 0.86% of nearline and 0.065% of enterprise drives (Bairavasundaram et al., *An Analysis of Data Corruption in the Storage Stack*, USENIX FAST 2008). It covers enterprise storage, not creator laptops, so it does not tell us how often our users meet the problem.

### 2.3 Existing approaches

Behaviour differs between products and settings, so these are typical gaps, not claims about every product.

| Approach | Typically checks | Typical gap |
|---|---|---|
| File-sync status | Name, size, time, sync state | Independent content check after upload; restore test |
| Backup software with checksums | Data when written, and on demand if a check is scheduled | Checks are often optional or not run |
| Git | Content hashes for every object | Impractical for large media; not a backup by itself |
| Cloud object storage | Upload checksums and internal durability | Knows nothing about the source folder, outdated copies or other drives |

### 2.4 What is official and what is our choice

The statement does not name algorithms, papers, damage densities or statistical tests. These are our choices: SHA-256, FastCDC chunks, consistency rules, random auditing, restore tests, damage densities of 0.1, 1, 5 and 10%, and the stress cases in `ARCHITECTURE.md` section 17.5. Do not present them as official requirements.

## 3. Objectives and Goals

**BackupGuard answers four questions about a backup:**

| Question | Check |
|---|---|
| Is everything there? | Completeness: source folder vs manifest vs store |
| Is it current? | Outdated and stale detection |
| Is it intact? | SHA-256 per file and per content-defined chunk |
| Can I get it back? | Restore test into an empty directory, including without the original machine's state |

| ID | Goal | Official wording it serves |
|---|---|---|
| G-1 | Find files that are missing, outdated, stale or never backed up | "backup-completeness" |
| G-2 | Find silent damage and name the damaged chunk | "cryptographic integrity-verification", "bit-rot detection" |
| G-3 | Show that a restore works, even without the original computer | "restore-readiness checks" |
| G-4 | Do this automatically on S3 and local drives | "automated", "across distributed stores" |
| G-5 | Compare detection with timestamp-only checks under injected faults | "benchmarked against timestamp-only checks on silent-fault detection rate" |
| G-6 | Produce ablation, stress and reproducible results | "Gold Baseline" |

## 4. Target Audience

| User | Situation | Needs |
|---|---|---|
| Video or design creator | Large media on a laptop and an external drive or cloud folder | A plain answer: safe or not, and which files |
| Researcher | Datasets that must stay unchanged | Evidence: audit history and reproducible numbers |
| Hackathon evaluator | Judging the Gold baseline | One command that reproduces every metric |
| Studio or research lab | Shared work that must be recoverable | Reports of what was checked, when, and what failed |

Studios and labs are served by the same single-user tool in the MVP. Team features are future work.

**User stories**

| ID | As a backup owner, I want to… | Requirements | Priority |
|---|---|---|---|
| US-01 | Register a source folder and an S3 bucket or local drive | FR-01 | P0 |
| US-02 | Back it up with a signed manifest, without losing earlier versions | FR-02, FR-03, FR-04 | P0 |
| US-03 | See quickly which files are missing, outdated or never backed up | FR-05 | P0 |
| US-04 | Have small random checks run without downloading everything | FR-06, FR-09 | P0 |
| US-05 | Run a full check that names the damaged part | FR-07 | P0 |
| US-06 | Know that I can restore, even if this computer is lost | FR-08 | P0 |
| US-07 | Have checks run automatically | FR-11 | P0 |
| US-08 | Tell "damaged" from "could not check" | FR-10 | P0 |
| US-09 | See status, history and suggested actions in a dashboard | FR-17, FR-18 | P1 |

| ID | As an evaluator, I want to… | Requirements | Priority |
|---|---|---|---|
| US-10 | Inject known faults safely and see them detected | FR-12 | P0 |
| US-11 | Compare every configuration with timestamp-only checks | FR-13 | P0 |
| US-12 | See behaviour under failure conditions | FR-14 | P0 |
| US-13 | Reproduce all numbers with one command | FR-15, FR-16 | P0 |

US-10 to US-13 are P0 because the Gold baseline requires them.

## 5. Key Features and Functionalities

| Feature | What the user gets | Requirements | Priority |
|---|---|---|---|
| Versioned backup | Copies on S3 or a local directory; earlier versions are never overwritten | FR-01, FR-04 | P0 (second replica P1) |
| Fingerprints and signed manifest | SHA-256 per file and per FastCDC chunk; HMAC-SHA256 signature and version chain | FR-02, FR-03 | P0 |
| L1 completeness check | Unprotected, outdated, missing, stale and orphaned files | FR-05 | P0 |
| L2 rotating random audit | Early detection of silent damage at a known cost; failures escalate to L3 | FR-06, FR-09 | P0 |
| L3 deep check | The damaged file, chunk and byte range | FR-07 | P0 (source re-hash P1) |
| Restore test and cold restore | Evidence that files can be recovered | FR-08 | P0 |
| Honest statuses | "Could not check" kept apart from "damaged" | FR-10 | P0 |
| Automatic scheduling | Checks that survive restarts | FR-11 | P0 |
| Evaluation suite | Fault injection, ablation, stress tests, exports, one-command rerun | FR-12 to FR-16 | P0 |
| Dashboard | Five pages; reason and suggested action for each problem | FR-17, FR-18 | P1 |

**P0** is required for Gold, **P1** for the product demo.

**What makes it different**

- Finds files that were **never backed up**, not only damaged ones.
- Names the damaged chunk and byte range.
- Separates "damaged" from "could not check".
- Never overwrites an earlier good backup.
- States what each check does and does not prove.

## 6. Scope of the Product

One user on one computer. Each dataset has one source folder; there can be several datasets, each with one or two replicas. Stores are Amazon S3 or a local directory, such as an external drive or a synced cloud folder. The MVP detects and reports problems and restores to an empty folder. It targets up to 10,000 files with a single worker.

## 7. In-Scope and Out-of-Scope Features

| In scope | Out of scope |
|---|---|
| S3 and local-directory backup and verification | Automatic repair |
| Signed, versioned manifests | Retention rules and re-verification of older versions |
| L1, L2, L3, restore test, cold restore | Client-side encryption |
| Local scheduler | Cloud deployment |
| Five-page local web dashboard, CLI | Multi-user login, native or mobile apps, a React frontend |
| Fault injection, ablation, stress tests, reproducible benchmark CLI | Deduplication |

**Possible later work,** not approved for the MVP:

| Item | Priority |
|---|---|
| Repair from a healthy replica | High |
| Login, user isolation and a database, before any hosted version | High |
| Retention rules and checks of older versions | Medium |
| S3 Object Lock for manifests and data | Medium |
| Client-side encryption | Medium |
| Chunk-level deduplication | Low |

A paid team plan (several computers, shared reports, support) is an untested assumption from the pitch. There are no customers or revenue.

## 8. Success Metrics

These are targets. No result has been measured yet.

| Metric | Target | How measured |
|---|---|---|
| L3 detection of silent bit flips | 100% | At least 200 injected faults |
| L1 detection of deleted objects and visible stale replacements | 100% | At least 50 of each |
| Manifest tampering and rollback detection | 100% | Every manifest fault case |
| False positives on healthy files | 0 observed in at least 400 checks (95% upper bound below 1%) | Clean runs |
| L2 detection, 100 bad of 10,000 chunks, 300 sampled | The 95% confidence interval contains the theoretical 95.3% | At least 1,000 seeded trials |
| L2 transfer per run | About 3% of dataset bytes on average; actual bytes reported | Bytes counter over a full cycle |
| Rotating coverage | Every chunk read once per cycle of ceil(N/k) runs | Unit test |
| Localization | Correct chunk ID and byte range for every detected chunk fault | Injector ground truth |
| L1 on 1,000 files | Under 60 s | Timed on the demo machine and S3 region |

A pass rule of "at least 95% observed" would be wrong for the L2 row: with a true rate of 95.3%, correct code would fail it in roughly 3 of 10 experiments of 1,000 trials.

### What sampling can and cannot promise

10,000 chunks, sampled uniformly without replacement:

| Corrupted chunks | Detection with 300 samples | Samples needed for 95% |
|---|---|---|
| 1 (0.01%) | 3.0% | 9,500 |
| 10 (0.1%) | 26.3% | 2,588 |
| 100 (1%) | 95.3% | 294 |
| 500 (5%) | ~100% | 59 |
| 1,000 (10%) | ~100% | 29 |

Rotation and scheduled L3 are what cover rare damage. The UI must show `SAMPLE_PASSED` as partial evidence, never as verified.

**How to read the numbers in these documents**

| Kind | Examples | Status |
|---|---|---|
| Calculated | 95.3% detection, 34-run rotation, 1.9 TB per 30 days, S3 cost | Checked by calculation; not measured |
| Target | Every value in the metrics table | Not yet tested |
| Measured | FastCDC at about 8 MiB/s in a 16 MB test on the demo machine | One small early check, not a benchmark |
| Published | Figures from the cited papers | Results of their authors, not ours |

## 9. Product Limitations

- Damage present before registration is trusted.
- Sampling gives probability, not proof.
- HMAC does not protect against an attacker who holds the key.
- Backups are not encrypted by BackupGuard.
- Only the newest manifest's files are checked. Older versions are kept but not re-verified.
- A synced cloud folder is checked as the local copy sees it. That does not prove the provider's copy is intact, and "online-only" files are downloaded when read.
- Reading a local drive soon after writing may be served from the operating system's cache. Unplug and reconnect an external drive before a check that must test the media.
- S3 is designed for very high durability, so bit rot there is unlikely. The likelier S3 failures are bad uploads, overwrites, deletions and outdated copies. Local and external drives are where bit rot matters more.
- Scheduled checks run only while the application is running; overdue checks run at the next start.
- Rotation reads every chunk within 34 daily runs, or up to 67 for damage that appears just after its chunk was read, unless L3 finds it first.
- The restore test covers up to 3 files per L3 run. Only a full cold restore tests everything.
- This is not the PDP protocol: the store sends us the sampled chunks.
- If the signing key is lost, files still restore but their integrity can no longer be proven.
- No automatic repair or retention. Old versions keep using space until the user removes them.

Project risks and wording rules for the jury are in `09_Risk_and_Limitations.md`.
