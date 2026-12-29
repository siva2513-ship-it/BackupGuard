"""BackupGuard — Silent-Corruption Backup Verifier.

Backs up a folder to Amazon S3 or a local directory, then verifies the backup
at three levels (L1 metadata consistency, L2 rotating random chunk audit, L3
deep hash check), tests cold restores, and measures its own detection with
injected faults.
"""

__version__ = "0.1.0"
__project__ = "BackupGuard"
