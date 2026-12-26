import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int, low: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(low, int(raw))
    except ValueError:
        print(f"[config] {name}={raw!r} is not a whole number, using {default}")
        return default


def private_file(path: Path, make) -> str:
    """Read a secret kept in the data folder, creating it on first use."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as handle:
            handle.write(make())
    return path.read_text().strip()


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DD_DATA_DIR") or "data"))
    password: str = field(default_factory=lambda: os.getenv("DD_PASSWORD", ""))
    sample_seconds: int = field(default_factory=lambda: _int("DD_SAMPLE_SECONDS", 5))
    log_lines: int = field(default_factory=lambda: _int("DD_LOG_LINES", 200))
    keep_days: int = field(default_factory=lambda: _int("DD_KEEP_DAYS", 30))
    recovery_seconds: int = field(default_factory=lambda: _int("DD_RECOVERY_SECONDS", 60))
    webhook: str = field(default_factory=lambda: os.getenv("DD_ALERT_WEBHOOK", ""))
    telegram_token: str = field(default_factory=lambda: os.getenv("DD_TELEGRAM_BOT_TOKEN", ""))
    telegram_chat: str = field(default_factory=lambda: os.getenv("DD_TELEGRAM_CHAT_ID", ""))
    public_url: str = field(default_factory=lambda: os.getenv("DD_PUBLIC_URL", "").rstrip("/"))

    def __post_init__(self) -> None:
        self.key = private_file(self.data_dir / "secret.key", lambda: secrets.token_hex(32))
        if not self.password:
            self.password = private_file(
                self.data_dir / "password.txt", lambda: secrets.token_urlsafe(12)
            )
            print(f"[login] DD_PASSWORD is not set. Using this password: {self.password}")
