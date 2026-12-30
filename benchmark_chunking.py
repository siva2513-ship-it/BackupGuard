"""Benchmark: chunk size comparison with FastCDC on seeded random data.

For each file size and chunk configuration, measures:
- Fingerprinting time (best of 3)
- Size of the signed manifest as written to disk
- Bytes read by one L2 audit run: k = max(1, ceil(3% of chunks)), chosen at
  random without replacement, averaged over many runs
- Localization: average bytes in a chunk, which is the range reported as
  damaged when one chunk fails

Run from the repository root: python benchmark_chunking.py [--seed 42]
"""

import argparse
import base64
import math
import random
import tempfile
import time
from pathlib import Path

from backupguard.hashing import fingerprint_file
from backupguard.manifest import KeyStore, build_manifest, write_manifest

KIB = 1024
MIB = 1024 * KIB
FILE_SIZES_MIB = (10, 256)
AUDIT_FRACTION = 0.03
AUDIT_RUNS = 1000
CONFIGS = (
    ("4/16/64 KiB (AC-25)", 4 * KIB, 16 * KIB, 64 * KIB),
    ("256 KiB/1/4 MiB (default)", 256 * KIB, MIB, 4 * MIB),
    ("1/4/16 MiB", MIB, 4 * MIB, 16 * MIB),
)


def write_random_file(path: Path, size_mib: int, rng: random.Random) -> None:
    with open(path, "wb") as fh:
        for _ in range(size_mib):
            fh.write(rng.randbytes(MIB))


def benchmark(path: Path, sizes: tuple[int, int, int], out: Path, seed: int) -> dict:
    times = []
    for _ in range(3):
        start = time.perf_counter()
        # require_fastcdc: fail rather than silently measure fixed-size chunks
        fp = fingerprint_file(path, *sizes, require_fastcdc=True)
        times.append(time.perf_counter() - start)

    keystore = KeyStore()
    keystore.add_key("bench", base64.b64encode(b"b" * 32).decode())
    manifest = build_manifest("bench", 1, None, "bench", {path.name: fp}, keystore)
    out.mkdir()
    manifest_bytes = write_manifest(out, manifest).stat().st_size

    lengths = [c.length for c in fp.chunks]
    k = max(1, math.ceil(AUDIT_FRACTION * len(lengths)))
    rng = random.Random(seed)
    audit = sum(sum(rng.sample(lengths, k)) for _ in range(AUDIT_RUNS)) / AUDIT_RUNS
    return {
        "chunks": len(lengths),
        "seconds": min(times),
        "manifest_bytes": manifest_bytes,
        "k": k,
        "audit_bytes": audit,
        "audit_percent": 100 * audit / fp.size,
        "mean_chunk": fp.size / len(lengths),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=42)
    seed = parser.parse_args().seed

    print("| File | Chunk sizes | Chunks | Time (s) | Manifest (KiB) | Audit chunks | Audit read (MiB) | Audit read (%) | Mean chunk (KiB) |")
    print("|---|---|---|---|---|---|---|---|---|")
    with tempfile.TemporaryDirectory(prefix="bg-chunk-bench-") as tmp:
        for size_mib in FILE_SIZES_MIB:
            path = Path(tmp, f"{size_mib}.bin")
            write_random_file(path, size_mib, random.Random(seed))
            for i, (name, *sizes) in enumerate(CONFIGS):
                r = benchmark(path, tuple(sizes), Path(tmp, f"m-{size_mib}-{i}"), seed)
                print(
                    f"| {size_mib} MiB | {name} | {r['chunks']} | {r['seconds']:.2f} "
                    f"| {r['manifest_bytes'] / KIB:.1f} | {r['k']} "
                    f"| {r['audit_bytes'] / MIB:.2f} | {r['audit_percent']:.2f} "
                    f"| {r['mean_chunk'] / KIB:.0f} |"
                )


if __name__ == "__main__":
    main()
