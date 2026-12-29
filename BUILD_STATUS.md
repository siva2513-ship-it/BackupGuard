# Build Status — BackupGuard

Snapshot of what is implemented as of this commit.

## Implemented

| MVP Block | Status | Files |
|-----------|--------|-------|
| Hour 1: Repo, layout, config, CLI skeleton | Done | `backupguard/__init__.py`, `__main__.py`, `cli.py` |
| Hours 2–3: Storage interface (`LocalDirStore`) | Done | `backupguard/storage.py` |
| Hour 4: SHA-256 + FastCDC chunking | Done | `backupguard/hashing.py` |

### `backupguard/storage.py`
- Abstract `Store` interface (put, head, list, get, get_range, info)
- `LocalDirStore` with marker file (`.backupguard-store.json`), random store ID
- Atomic writes: temp file → fsync → os.replace
- Version ID from `mtime_ns`; never overwrites existing objects
- `UNREACHABLE` when marker is missing

### `backupguard/hashing.py`
- `sha256_file()` — streamed in 1 MiB blocks, never loads whole file
- `chunk_file()` — FastCDC content-defined chunks with per-chunk SHA-256
- Falls back to fixed-size blocks if FastCDC is unavailable/blocked
- Empty files handled before chunking
- `chunks_cover_file()` — validates chunks start at 0, no gaps, end at file size

### `backupguard/status.py`
- Shared status model (SRS.md section 2.6): `VERIFIED`, `METADATA_OK`, `SAMPLE_PASSED`, `CORRUPTED`, `MISSING`, `STALE`, `UNPROTECTED`, `OUTDATED`, `UNREACHABLE`, etc.
- `Finding` dataclass with status helpers (`is_healthy`, `is_damaged`, `is_could_not_check`, etc.)

## Tests

| Suite | Tests | Status |
|-------|-------|--------|
| `tests/test_storage.py` | 7 | Passing |
| `tests/test_hashing.py` | 9 | Passing |
| **Total** | **16** | **All passing** |

Run with: `python -m pytest tests/`

## Not yet implemented

- Manifest, HMAC signing, version chain, pointer (MVP hours 5–6)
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

Hours 5–6: `backupguard/manifest.py` — versioned, HMAC-SHA256-signed manifest chained to previous, plus `latest.json` pointer, with atomic writes.
