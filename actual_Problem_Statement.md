Problem Statement: Silent-Corruption Backup Verifier
Domain: DevOps in Creator Workflows
Difficulty: Gold
Real-World Scenario: Digital creators, designers, and researchers store irreplaceable project files across laptops, drives, and cloud folders, only discovering that backups were incomplete, outdated, or silently corrupted after a primary disk fails.
Research Gap: Basic file-sync status icons confirm upload timestamps but rarely perform end-to-end integrity verification, bit-rot detection, or restore-readiness checks across distributed stores.
48-Hour Challenge & Evaluation Baseline: Build an automated backup-completeness and cryptographic integrity-verification prototype tested with injected corruption/staleness faults, benchmarked against timestamp-only checks on silent-fault detection rate. Gold Baseline: Include quantitative ablation benchmarks, stress-testing under edge-case failure modes, and reproducible evaluation metrics.