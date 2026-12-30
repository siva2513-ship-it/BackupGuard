"""Start the web app: ``python -m backupguard.lab``. Settings are in web/settings.py."""

import socket
import sys
import threading
import webbrowser

import uvicorn

from .sandbox import LabError
from .web.app import create_app
from .web.settings import Settings


def main() -> int:
    try:
        settings = Settings.from_environment()
        with socket.socket() as probe:
            if probe.connect_ex((settings.host, settings.port)) == 0:
                raise LabError(
                    f"something already answers at http://{settings.host}:{settings.port}. If it is "
                    "BackupGuard, use that window; otherwise set LAB_PORT to another number"
                )
        app = create_app(settings)
    except LabError as exc:
        print(f"BackupGuard: {exc}", file=sys.stderr)
        return 2
    address = f"http://{settings.host}:{settings.port}"
    print(f"BackupGuard: {address}  (Ctrl+C to stop)", flush=True)
    if settings.open_browser:
        timer = threading.Timer(1.5, webbrowser.open, [address])
        timer.daemon = True
        timer.start()
    # One process only: experiments are kept in its memory.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        server_header=False,
        timeout_graceful_shutdown=3,  # open pages keep a connection
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
