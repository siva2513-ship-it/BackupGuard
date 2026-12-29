# Build Status — BackupGuard

Snapshot of what is implemented as of this commit.

## Implemented

| MVP Block | Status | Files |
|-----------|--------|-------|
| Hour 1: Repo, layout, config, CLI skeleton | Done | `backupguard/__init__.py`, `__main__.py`, `cli.py` |
| Hours 2–3: Storage interface (`LocalDirStore`) | Done | `backupguard/storage.py` |
| Hour 4: SHA-256 + FastCDC chunking | Done | `backupguard/hashing.py` |
| Hours 5–6: Manifest, HMAC signing, pointer | Done | `backupguard/manifest.py` |

### `backupguard/storage.py`
- Abstract `Store` interface (put, head, list, get, get_range, info)
- `LocalDirStore` with marker file (`.backupguard-store.json`), random store ID
- Atomic writes: temp file → fsync → size check → os.rename
- Version ID from `mtime_ns`; never overwrites existing objects
- `UNREACHABLE` when the marker is missing, invalid, or belongs to another store; every operation checks it
- Errors are `StoreError` subclasses carrying the status to report (`UNREACHABLE`, `PERMISSION_DENIED`, `MISSING`)
- Object paths that leave the store or name the marker file are rejected

### `backupguard/hashing.py` (FR-02 — complete)
- `sha256_file()` — streamed in 1 MiB blocks, never loads whole file
- `chunk_file()` — FastCDC content-defined chunks with per-chunk SHA-256; returns `(chunks, algorithm, fallback_reason)`
- `require_fastcdc=True` raises `FastCDCUnavailableError` instead of silently falling back
- Empty files return `NOT_APPLICABLE` algorithm (no chunking executed)
- `fallback_reason` recorded on every fingerprint explaining why fixed-size was used
- `chunking_version` records installed FastCDC package version via `importlib.metadata`
- Concurrent modification detected via pre/post `stat` comparison (st_size, st_mtime_ns, st_ino, st_dev, st_ctime_ns)
- Incomplete chunk reads raise `UnstableFileError`
- Chunk boundaries validated against file size before reading
- `chunks_cover_file()` enforced inside `fingerprint_file()`; rejects negative offsets, zero-length chunks, negative lengths, boundaries exceeding file size
- Chunking parameters validated: `0 < min_size <= avg_size <= max_size`, plus the `fastcdc` package limits (min ≥ 64, avg ≥ 256, max ≥ 1024) when FastCDC is requested
- Whole-file and chunk hashes come from the same bytes in a single read
- Broad `except Exception` limited to the external FastCDC API call only

### `backupguard/manifest.py` (FR-03 — complete)
- `build_manifest()` — versioned manifest from fingerprints, signed with HMAC-SHA256
- `verify_manifest()` — signature verification, dataset id check, rollback protection
- `write_manifest()` — atomic write to `v{NNNNNN}.json`, never overwrites existing
- `write_pointer()` / `read_pointer()` — `latest.json` atomic pointer to newest manifest
- `manifest_hash()` — SHA-256 of canonical manifest JSON for chain integrity
- Custom exceptions: `ManifestInvalid`, `ManifestUnknownKey`, `ManifestForeignDataset`, `ManifestRollback`, `ManifestMissingPointer`

### `backupguard/status.py`
- Shared status model (SRS.md section 2.6): `VERIFIED`, `METADATA_OK`, `SAMPLE_PASSED`, `CORRUPTED`, `MISSING`, `STALE`, `UNPROTECTED`, `OUTDATED`, `UNREACHABLE`, etc.
- `Finding` dataclass with status helpers (`is_healthy`, `is_damaged`, `is_could_not_check`, etc.)

## Tests

| Suite | Tests | Status |
|-------|-------|--------|
| `tests/test_cli.py` | 3 | Passing |
| `tests/test_storage.py` | 47 | Passing |
| `tests/test_hashing.py` | 70 | Passing |
| `tests/test_manifest.py` | 14 | Passing |
| **Total** | **134** | **All passing** |

### Hashing test coverage (FR-02 acceptance checklist)

| Check | Covered |
|-------|---------|
| Empty file — correct SHA-256 and zero chunks | ✅ |
| Normal file — whole-file and chunk hashes correct | ✅ |
| Silent corruption — hash changes despite unchanged size/timestamp | ✅ |
| FastCDC unavailable — strict mode raises exception | ✅ |
| FastCDC execution failure — strict mode rejects fallback | ✅ |
| Fixed-size fallback — correct algorithm and reason recorded | ✅ |
| Explicit fixed-size selection (`use_fastcdc=False`) | ✅ |
| Concurrent modification — `UnstableFileError` raised | ✅ |
| Incomplete chunk read — `UnstableFileError` raised | ✅ |
| Invalid parameters (incl. non-integers, booleans) — `InvalidChunkParameterError` | ✅ |
| Conflicting config (`require_fastcdc=True` + `use_fastcdc=False`) — rejected | ✅ |
| Malformed boundaries — rejected before any chunk data read | ✅ |
| Max size enforced on every boundary before reading | ✅ |
| Chunk coverage — no gaps, overlaps, missing bytes | ✅ |
| File opened once for chunk reading (no per-chunk open) | ✅ |
| File reading errors not converted to FastCDC failures | ✅ |
| OSError/MemoryError/UnstableFileError propagate unchanged | ✅ |
| Validation before hashing — invalid params reject immediately | ✅ |
| Large file (~1 MiB) — no memory blowup | ✅ |
| Reproducibility — same file/config = identical fingerprints | ✅ |
| Manifest compatibility — JSON-serialisable fields | ✅ |

Run with: `python -m pytest tests/`

## Not yet implemented

- Backup command with staged copies and commit check (hours 7–8)
- `S3Store` (hour 9)
- L1 classifier (hour 10)
- L3 deep verify, restore test, cold restore (hour 11)
- L2 rotating audit and escalation (hour 12)
- Fault injection, ablation, density, stress (hours 13–18)
- Metrics report, one-command benchmark (hour 19)
- Scheduler (hour 20)
- Five-page dashboard (hours 21–22)

## Specs retained

`PRD.md`, `SRS.md`, `MVP.md`, `README.md` — product and build requirements only.

## Next step

Hours 7–8: `backupguard/backup.py` — backup command with staged copies, versioned keys, commit check, and `--force-file`. Sign manifest, upload it, update pointer.
