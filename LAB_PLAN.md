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
| The audit lists damaged chunks, not healthy ones | A chunk turns green only when the audit says its whole file is `VERIFIED` |
| Chunks average 1 MiB and the backup command has no setting for it | 10,000 chunks come from 10,000 small files |
| Permission and connection faults depend on the computer | Simulated store errors in the Lab's own process, labelled as simulated |

## Sprints

| Sprint | Content | Status |
|---|---|---|
| 1 | Sandbox, dataset generation, real backup with a clean L3 control | Done |
| 2 | Fault injection, separate fault record, timestamp baselines | |
| 3 | L3 results compared with the fault record | |
| 4 | Web page and live controls | |
| 5 | Chunk map and bit view | |
| 6 | Live progress, CPU and memory | |
| 7 | 30 edge cases | |
| 8 | Stress tests and benchmark | |
| 9 | Regression run, polish, setup and demo guide | |

## Open decision

`ARCHITECTURE.md` section 14 and `requirements.txt` name FastAPI; the Lab
request names Flask. This matters from Sprint 4.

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
