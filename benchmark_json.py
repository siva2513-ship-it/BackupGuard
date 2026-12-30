"""Benchmark: compact JSON vs indented JSON persistence."""
import json
import os
import shutil
import tempfile
import time
from pathlib import Path


def write_json(path: Path, data: dict, **format_options) -> None:
    """Write and fsync, so both formats are timed doing the same work."""
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, **format_options)
        fh.flush()
        os.fsync(fh.fileno())


def benchmark_json_formatting(tmp_path: Path) -> dict:
    data = {
        "schema_version": 1,
        "dataset_id": "ds-bench",
        "manifest_version": 1,
        "previous_manifest_hash": None,
        "hmac_key_id": "k1",
        "hmac_tag": "a" * 64,
        "files": {
            f"file_{i}.txt": {
                "path": f"file_{i}.txt",
                "size": 1024,
                "mtime_ns": 1234567890,
                "sha256": "b" * 64,
                "chunks": [
                    {"offset": 0, "length": 1024, "sha256": "c" * 64}
                ],
                "replicas": [],
                "chunking_algorithm": "FASTCDC",
                "chunking_version": "1.7.0",
                "fallback_reason": None,
                "min_size": 4096,
                "avg_size": 16384,
                "max_size": 65536,
            }
            for i in range(1000)
        },
    }

    # Compact JSON
    compact_path = tmp_path / "compact.json"
    start = time.perf_counter()
    for _ in range(10):
        write_json(compact_path, data, separators=(",", ":"))
    compact_write_time = (time.perf_counter() - start) / 10

    start = time.perf_counter()
    for _ in range(10):
        json.loads(compact_path.read_text(encoding="utf-8"))
    compact_read_time = (time.perf_counter() - start) / 10

    compact_size = compact_path.stat().st_size

    # Formatted JSON (indent=2)
    formatted_path = tmp_path / "formatted.json"
    start = time.perf_counter()
    for _ in range(10):
        write_json(formatted_path, data, indent=2)
    formatted_write_time = (time.perf_counter() - start) / 10

    start = time.perf_counter()
    for _ in range(10):
        json.loads(formatted_path.read_text(encoding="utf-8"))
    formatted_read_time = (time.perf_counter() - start) / 10

    formatted_size = formatted_path.stat().st_size

    return {
        "compact_write_ms": compact_write_time * 1000,
        "compact_read_ms": compact_read_time * 1000,
        "compact_size_bytes": compact_size,
        "formatted_write_ms": formatted_write_time * 1000,
        "formatted_read_ms": formatted_read_time * 1000,
        "formatted_size_bytes": formatted_size,
    }


if __name__ == "__main__":
    tmp = Path(tempfile.mkdtemp(prefix="bg-bench-"))
    try:
        results = benchmark_json_formatting(tmp)
        print("JSON formatting benchmark (1000 files, 10 iterations):")
        print(f"  Compact write: {results['compact_write_ms']:.2f} ms")
        print(f"  Compact read:  {results['compact_read_ms']:.2f} ms")
        print(f"  Compact size:  {results['compact_size_bytes']:,} bytes")
        print(f"  Formatted write: {results['formatted_write_ms']:.2f} ms")
        print(f"  Formatted read:  {results['formatted_read_ms']:.2f} ms")
        print(f"  Formatted size:  {results['formatted_size_bytes']:,} bytes")
        reduction = 100 - results['compact_size_bytes'] / results['formatted_size_bytes'] * 100
        print(f"  Size reduction: {reduction:.1f}%")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
