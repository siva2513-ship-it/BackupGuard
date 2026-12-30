"""Settings from the environment or a ``.env`` file in the current folder."""

from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = ".env"


class ConfigError(Exception):
    """A setting is missing or ``.env`` cannot be read."""


def _read_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")  # Windows editors may add a BOM
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {path} as UTF-8 text") from exc
    values = {}
    for line in text.splitlines():
        name, separator, value = line.partition("=")
        if separator and not name.lstrip().startswith("#"):
            values[name.strip()] = value.strip().strip("\"'")
    return values


def load_signing_key() -> tuple[str, str]:
    """Return ``(key_id, key_b64)``. Environment variables win over ``.env``."""
    settings = {**_read_env_file(Path(ENV_FILE)), **os.environ}
    key = settings.get("HMAC_KEY_B64")
    if not key:
        raise ConfigError(f"HMAC_KEY_B64 is not set in the environment or {ENV_FILE}")
    return settings.get("HMAC_KEY_ID") or "k1", key
