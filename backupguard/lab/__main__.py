"""Start the Lab: ``python -m backupguard.lab``. Settings are in web/settings.py."""

import sys

import uvicorn

from .sandbox import LabError
from .web.app import create_app
from .web.settings import Settings


def main() -> int:
    try:
        settings = Settings.from_environment()
    except LabError as exc:
        print(f"backupguard lab: {exc}", file=sys.stderr)
        return 2
    print(f"BackupGuard Lab: http://{settings.host}:{settings.port}  (Ctrl+C to stop)", flush=True)
    # One process only: experiments are kept in its memory.
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level="warning",
        server_header=False,
        timeout_graceful_shutdown=3,  # open pages keep a connection
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
