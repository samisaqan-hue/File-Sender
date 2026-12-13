"""Configuration for image-drop.

All values can be overridden with environment variables (useful for tests),
but the defaults are what you want for normal use.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_opt_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_opt_str(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    """Runtime settings. Mutate a copy for tests; don't mutate the defaults."""

    host: str = "0.0.0.0"
    port: int = 8000

    # Second, encrypted address. iPhones only let secure pages hand pictures to
    # the Photos app. 0 turns it off.
    https_port: int = 8443
    cert_dir: Path = BASE_DIR / "certs"

    base_dir: Path = BASE_DIR
    storage_dir: Path = BASE_DIR / "storage"
    db_path: Path = BASE_DIR / "image-drop.db"

    # When set, this PIN is used instead of a random 6-digit one.
    pin_override: str | None = None

    # Advertised host in the QR/URL (when LAN auto-detection picks the wrong
    # interface, e.g. a VPN adapter). Empty = auto-detect.
    advertised_host: str | None = None

    # Seconds an incoming transfer waits (pending or accepted) before expiring.
    transfer_timeout: float = 600.0

    # A device is "online" if it polled within this many seconds. Browsers slow
    # background tabs to one poll per minute, so this must stay above 60.
    online_window: float = 75.0

    # Background maintenance tick interval, seconds.
    cleanup_interval: float = 20.0

    # Unreferenced staging files newer than this are left alone (protects
    # in-progress uploads from the periodic sweep).
    sweep_grace: float = 3600.0

    # Optional hard per-file limit in bytes (None = unlimited).
    max_file_size: int | None = None

    # Keep at least this much free disk space on the staging drive.
    reserve_bytes: int = 100 * 1024 * 1024

    # PIN brute-force throttling: N failures per window per client IP.
    join_attempts: int = 5
    join_window: float = 60.0

    cookie_name: str = "imagedrop_device"
    cookie_max_age: int = 30 * 24 * 3600

    max_name_length: int = 40
    max_message_length: int = 280
    max_recipients: int = 50

    # Print the startup banner (PIN, URLs, QR). Off in tests.
    banner: bool = True

    # Refuse to start (before touching the DB) when the port is busy. Off in
    # tests, which never bind a real socket.
    preflight_bind: bool = True

    def __post_init__(self) -> None:
        self.storage_dir = Path(self.storage_dir)
        self.db_path = Path(self.db_path)
        self.cert_dir = Path(self.cert_dir)


def load_settings() -> Settings:
    """Load settings with optional IMAGEDROP_* environment overrides."""
    settings = Settings()

    settings.host = _env_opt_str("IMAGEDROP_HOST") or settings.host
    settings.port = _env_int("IMAGEDROP_PORT", settings.port)
    settings.https_port = _env_int("IMAGEDROP_HTTPS_PORT", settings.https_port)

    storage = _env_opt_str("IMAGEDROP_STORAGE_DIR")
    if storage:
        settings.storage_dir = Path(storage)
    db = _env_opt_str("IMAGEDROP_DB_PATH")
    if db:
        settings.db_path = Path(db)

    settings.pin_override = _env_opt_str("IMAGEDROP_PIN")
    if settings.pin_override and not re.fullmatch(
        r"[0-9]{4,6}", settings.pin_override
    ):
        # The join form only accepts up to 6 digits.
        raise ValueError("IMAGEDROP_PIN must be 4 to 6 digits.")
    settings.advertised_host = _env_opt_str("IMAGEDROP_ADVERTISED_HOST")
    settings.transfer_timeout = _env_float(
        "IMAGEDROP_TRANSFER_TIMEOUT", settings.transfer_timeout
    )
    settings.online_window = _env_float(
        "IMAGEDROP_ONLINE_WINDOW", settings.online_window
    )
    settings.cleanup_interval = _env_float(
        "IMAGEDROP_CLEANUP_INTERVAL", settings.cleanup_interval
    )
    settings.sweep_grace = _env_float("IMAGEDROP_SWEEP_GRACE", settings.sweep_grace)
    settings.max_file_size = _env_opt_int("IMAGEDROP_MAX_FILE_SIZE")
    settings.reserve_bytes = _env_int(
        "IMAGEDROP_RESERVE_BYTES", settings.reserve_bytes
    )
    settings.banner = _env_bool("IMAGEDROP_BANNER", settings.banner)

    return settings
