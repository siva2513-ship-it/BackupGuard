# Build Status — BackupGuard

Snapshot of what is implemented as of this commit.

## Implemented

| MVP Block | Status | Files |
|-----------|--------|-------|
| Hour 1: Repo, layout, CLI skeleton | Partial: `.env` config and key loading not built | `backupguard/__init__.py`, `__main__.py`, `cli.py` |
| Hours 2–3: Storage interface (`LocalDirStore`) | Partial: file scanner not built | `backupguard/storage.py` |
| Hour 4: SHA-256 + FastCDC chunking | Done | `backupguard/hashing.py` |
| Hours 5–6: Manifest, HMAC signing, pointer | Done | `backupguard/manifest.py` |

### `backupguard/storage.py`
- Abstract `Store` interface (put, head, list, get, get_range, info)
- `LocalDirStore` with marker file (`.backupguard-store.json`), random store ID
- Atomic writes: temp file → fsync → size check → os.rename
- Version ID from `mtime_ns`; never overwrites existing objects
- `UNREACHABLE` when the marker is missing, invalid, or belongs to another store; every operation checks it
- Errors are `StoreError` subclasses carrying the status to report (`UNREACHABLE`, `PERMISSION_DENIED`, `MISSING`)
- Object paths that leave the store, are not canonical `a/b/c`, or that Windows cannot store are rejected
- Paths longer than 260 characters work on Windows, for store, source and manifest files
- Names starting with `.backupguard-tmp-` are refused, because `list()` skips them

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
| `tests/test_storage.py` | 65 | Passing |
| **Total** | **286** | **All passing** |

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

- File scanner, dataset registration, and loading the signing key from `.env` (hours 1–3)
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