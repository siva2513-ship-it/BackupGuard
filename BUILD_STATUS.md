# Build Status — BackupGuard

Snapshot of what is implemented as of this commit.

## Implemented

| MVP Block | Status | Files |
|-----------|--------|-------|
| Hour 1: Repo, layout, config, CLI skeleton | Done | `backupguard/__init__.py`, `__main__.py`, `cli.py`, `config.py` |
| Hours 2-3: Storage interface (`LocalDirStore`) | Done | `backupguard/storage.py` |
| Hour 4: SHA-256 + FastCDC chunking | Done | `backupguard/hashing.py` |
| Hours 5–6: Manifest, HMAC signing, pointer | Done | `backupguard/manifest.py` |
| Hours 7–8: Backup command | Done (local folder or S3) | `backupguard/backup.py` |
| Hour 9: `S3Store` | Done | `backupguard/storage_s3.py` |
| Hour 11: L3 deep verify | Partial: L3 done for local folders and S3, restore not built | `backupguard/verify.py` |

### `backupguard/storage.py`
- Abstract `Store` interface (put, head, list, get, get_range, info)
- `LocalDirStore` with marker file (`.backupguard-store.json`), random store ID
- Links and junctions inside the store are refused
- Atomic writes: temp file → fsync → size check → os.rename
- Version ID from `mtime_ns`; never overwrites existing objects
- `UNREACHABLE` when the marker is missing, invalid, or belongs to another store; every operation checks it
- Errors are `StoreError` subclasses carrying the status to report (`UNREACHABLE`, `PERMISSION_DENIED`, `MISSING`)
- Object paths that leave the store, are not canonical `a/b/c`, or that Windows cannot store are rejected
- Paths longer than 260 characters work on Windows, for store, source and manifest files
- Names starting with `.backupguard-tmp-` are refused, because `list()` skips them

### `backupguard/storage_s3.py`
- `S3Store`: same interface and path rules as `LocalDirStore`; the bucket must have versioning enabled
- `backup SOURCE s3://BUCKET` stores data and manifests there. S3 has no `latest.json`, because objects are never replaced; the signed pointer in `state/` records the approved version
- Uploads are streamed with a SHA-256 checksum and `IfNoneMatch="*"`, so S3 refuses to overwrite; at most 5 GiB per file
- Timeouts and missing buckets are `UNREACHABLE`; refused or missing credentials are `PERMISSION_DENIED`
- Credentials come from the standard AWS locations (`~/.aws/credentials`), never from the project
- Checked by hand on a real versioned bucket on 2026-12-30: upload, full, partial and by-version reads, listing, and refused overwrite; the IAM policy blocked deletes and unconditional uploads

### `backupguard/hashing.py` (FR-02 — complete)
- `sha256_file()` — streamed in 1 MiB blocks, never loads whole file
- `chunk_file()` — FastCDC content-defined chunks with per-chunk SHA-256; returns `(chunks, algorithm, fallback_reason)`
- **Default chunk sizes: 256 KiB min / 1 MiB avg / 4 MiB max** (changed from 4 KiB / 16 KiB / 64 KiB)
- **Evaluation config retained**: 4 KiB / 16 KiB / 64 KiB for AC-25 density sweep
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
- `verify_chain()` — versions must increase (interrupted numbers are skipped, DR-01), full hash-chain verification
- Each file's `replicas` list records `store`, `key`, `version_id` and `size` for every stored copy
- `sign_pointer()` / `verify_pointer()` — authenticated `latest.json` with HMAC
- `write_manifest()` — atomic write to `v{NNNNNN}.json`, never overwrites existing
- `ManifestStore.publish()` — verified publication with chain validation, chunk coverage
  check, pointer regression protection, file locking
- `ManifestStore.approve()` — approve a candidate as trusted baseline
- `ManifestStore.read_manifest()` / `read_latest_manifest()` — verified reads with
  pointer-to-manifest hash comparison
- Strict JSON parsing (`_loads_strict`) rejects duplicate keys, truncated files, and unknown or non-canonical fields
- Errors carry the status to report (`MANIFEST_INVALID`, `MANIFEST_ROLLBACK`)
- Key resolution directly from `KeyStore` (no caller-supplied key material)
- Chunk coverage validation with max_size enforcement before publication
- Path normalization rejects absolute, Windows drive, and traversal paths
- Custom exceptions: `ManifestInvalid`, `ManifestUnknownKey`, `ManifestInvalidKey`,
  `ManifestForeignDataset`, `ManifestRollback`, `ManifestMissingPointer`,
  `ManifestChainError`, `ManifestApprovalError`

### `backupguard/backup.py` (FR-04, local stores)
- Checks the store's manifests against `state/manifests/` before copying; damage or rollback exits with code 3
- Version number is above every manifest and data folder, so interrupted numbers are never reused
- Unchanged files (same size and time, copy still present) are not read or copied again
- Files are staged, hashed, stored and read back in 1 MiB blocks
- A locked, changing or unreadable file is reported and keeps its earlier entry; the rest are backed up (exit code 1)
- A file whose content changed while its size and time did not is reported, not copied
- `--force-file` copies one file again after checking it against its recorded hash
- Links and junctions are skipped; a store or `state/` inside the source is refused
- `state/datasets/` records each dataset's source and store; a different source or store is refused
- One backup per dataset at a time (`state/locks/`)
- An old or missing store pointer is `MANIFEST_ROLLBACK`; files removed from the source are reported as `SOURCE_DELETED`
- The signing key comes from the environment or `.env` (`config.py`)
- Run it from the same folder each time: `state/` and `.env` are looked up there

### `backupguard/verify.py` (FR-07)
- `python -m backupguard verify DATASET --level L3` reads every stored file and names damaged chunks and byte ranges
- Compares source, manifest and store: `UNPROTECTED`, `OUTDATED`, `SOURCE_DELETED` and `ORPHANED` are reported too, and the result separates "stored copies" from "source coverage"
- Checks the approved manifest; a newer one left by an interrupted backup is reported, never used silently
- Shows how many source files have an intact, up-to-date copy; `--strict` exits with 2 if the source is not available
- On S3, a replaced or deleted object is reported with whether the recorded version can still be recovered
- `VERIFIED` needs the whole-file hash and every chunk hash to match
- On S3, each file is one streamed download of a fixed object version
- Run on a real bucket on 2026-12-30: two backups and five L3 checks of 4 to 5 small files gave the expected results. The bit flip there was made in the downloaded data, because the IAM policy blocks changing stored objects
- Checked by hand on the same day with real changes made in the AWS console: a replaced object was `CONTENT_MISMATCH`, a deleted one `MISSING`, a new source file `UNPROTECTED`, and the untouched file `VERIFIED`
- Uses the local manifest copy if the store's copy is damaged or rolled back, and reports it
- Re-hashes the source, so a silently damaged original is reported and never suggested as the repair
- Never deletes or repairs: for a healthy original it prints the `backup --force-file` command that stores a fresh copy
- Unplugged store is `UNREACHABLE`, with no file marked damaged; each run is logged in `state/audits/`
- Measured on 2026-12-30 with 20 generated files, seed 42: 200 of 200 silent bit flips found in the right chunk (size and time check: 0 of 200), 0 false alarms in 400 healthy checks

### `backupguard/status.py`
- Shared status model (SRS.md section 2.6): `VERIFIED`, `METADATA_OK`, `SAMPLE_PASSED`, `CORRUPTED`, `MISSING`, `STALE`, `UNPROTECTED`, `OUTDATED`, `UNREACHABLE`, etc.
- `Finding` dataclass with status helpers (`is_healthy`, `is_damaged`, `is_could_not_check`, etc.)

## Tests

| Suite | Tests | Status |
|-------|-------|--------|
| `tests/test_cli.py` | 4 | Passing |
| `tests/test_hashing.py` | 83 | Passing |
| `tests/test_manifest.py` | 113 | Passing |
| `tests/test_status.py` | 21 | Passing |
| `tests/test_storage.py` | 69 | Passing |
| `tests/test_backup.py` | 71 | Passing |
| `tests/test_storage_s3.py` | 44 | Passing (`moto`) |
| `tests/test_verify.py` | 53 | Passing |
| `tests/test_s3_end_to_end.py` | 24 | Passing (`moto`) |
| **Total** | **482** | **All passing** |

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

### Manifest test coverage (FR-03 acceptance checklist)

| Check | Covered |
|-------|---------|
| Publish and read manifest v1 | ✅ |
| Publish and read manifest v2 | ✅ |
| Publish and read manifest v3 | ✅ |
| Accept skipped versions; reject duplicate, lower and deleted ones | ✅ |
| Record and validate replica details | ✅ |
| Reject broken hash chains | ✅ |
| Reject pointer-to-manifest hash mismatch | ✅ |
| Reject unknown and mismatched keys | ✅ |
| Reject malformed JSON and duplicate keys | ✅ |
| Reject Windows absolute paths and path traversal | ✅ |
| Reject duplicate normalized paths | ✅ |
| Reject invalid chunk coverage | ✅ |
| Preserve all FR-02 metadata | ✅ |
| Approve a previously generated candidate | ✅ |
| Prevent unapproved baseline publication | ✅ |
| Prevent concurrent pointer regression | ✅ |
| Recover safely after interrupted publication | ✅ (atomic writes) |
| Detect rollback against separately trusted state | ✅ |
| Strict schema validation (no type coercion) | ✅ |
| Historical manifest chunk coverage validated | ✅ |
| Pointer verified against referenced manifest | ✅ |
| Key resolved from KeyStore (not caller-supplied) | ✅ |

Run with: `python -m pytest tests/`

## Benchmark results

### JSON persistence: compact vs formatted (1000 files, 10 iterations)

| Metric | Compact JSON | Formatted JSON (indent=2) |
|--------|-------------|--------------------------|
| Write time (with fsync) | 21.90 ms | 25.96 ms |
| Read time | 3.07 ms | 3.45 ms |
| File size | 407,982 bytes | 596,023 bytes |
| Size reduction | 31.5% | — |

HMAC signing and manifest hash-chain calculation use the same canonical compact JSON serialization (`separators=(",", ":")`), so changing on-disk persistence format does not affect signature verification or hash-chain integrity.

### Chunking configuration comparison

FastCDC on seeded random data (`python benchmark_chunking.py --seed 42`), one file per row. Timings vary between runs.

| File | Chunk sizes | Chunks | Time (s) | Manifest (KiB) | Audit chunks | Audit read (MiB) | Audit read (%) | Mean chunk (KiB) |
|---|---|---|---|---|---|---|---|---|
| 10 MiB | 4/16/64 KiB (AC-25) | 647 | 0.04 | 69.8 | 20 | 0.31 | 3.08 | 16 |
| 10 MiB | 256 KiB/1/4 MiB (default) | 11 | 0.03 | 1.7 | 1 | 0.92 | 9.20 | 931 |
| 10 MiB | 1/4/16 MiB | 4 | 0.03 | 0.9 | 1 | 2.52 | 25.16 | 2560 |
| 256 MiB | 4/16/64 KiB (AC-25) | 16244 | 0.74 | 1768.1 | 488 | 7.70 | 3.01 | 16 |
| 256 MiB | 256 KiB/1/4 MiB (default) | 269 | 0.59 | 30.2 | 9 | 8.65 | 3.38 | 975 |
| 256 MiB | 1/4/16 MiB | 67 | 0.61 | 7.9 | 3 | 11.61 | 4.53 | 3913 |

**Trade-off**: Larger chunks shrink the manifest but localize damage less precisely. An L2 run reads about 3% of the data at any chunk size once a dataset has many chunks; small datasets read more because at least one whole chunk is sampled.

## Not yet implemented

- `register` command: `backup` takes the source and store paths each time
- Warning when the store is on the same drive as the source
- The rest of the real-S3 smoke test: L1, L2 and restore (backup and L3 are done)
- L1 classifier (hour 10)
- Restore test and cold restore (hour 11)
- L2 rotating audit and escalation (hour 12)
- Fault injection, ablation, density, stress (hours 13–18)
- Metrics report, one-command benchmark (hour 19)
- Scheduler (hour 20)
- Five-page dashboard (hours 21–22)

## Specs retained

`PRD.md`, `SRS.md`, `MVP.md`, `README.md` — product and build requirements only.

## Next step

Hour 11: restore and cold restore on a local store, then fault injection and the timestamp baseline.