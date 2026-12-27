import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    """Read KEY=value lines. Real environment variables always win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _number(name: str, default, cast):
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return cast(raw)
    except ValueError:
        print(f"[config] {name}={raw!r} is not a number, using {default}")
        return default


def _float(name: str, default: float) -> float:
    return _number(name, default, float)


def _int(name: str, default: int) -> int:
    return _number(name, default, int)


load_env_file(ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    cpu_threshold: float = _float("LDD_CPU_THRESHOLD", 85.0)
    memory_threshold: float = _float("LDD_MEMORY_THRESHOLD", 85.0)
    disk_threshold: float = _float("LDD_DISK_THRESHOLD", 90.0)
    # A resource only "recovers" once it is this far below its threshold, so a
    # value hovering on the line does not produce an alert every few seconds.
    recovery_margin: float = _float("LDD_RECOVERY_MARGIN", 5.0)
    interval_seconds: int = max(1, _int("LDD_INTERVAL_SECONDS", 5))
    metrics_max_mb: int = _int("LDD_METRICS_MAX_MB", 20)
    incidents_max_mb: int = _int("LDD_INCIDENTS_MAX_MB", 10)
    forensic_cooldown_seconds: int = _int("LDD_FORENSIC_COOLDOWN_SECONDS", 20)
    forensic_max_files: int = _int("LDD_FORENSIC_MAX_FILES", 100)
    monitored_service: str = os.getenv("LDD_MONITORED_SERVICE") or "nginx"
    monitored_port: int = _int("LDD_MONITORED_PORT", 80)
    alert_webhook: str = os.getenv("LDD_ALERT_WEBHOOK", "")
    password: str = os.getenv("LDD_PASSWORD", "")

    @property
    def stale_after_seconds(self) -> int:
        """No reading for this long means the agent itself has stopped."""
        return max(30, self.interval_seconds * 4)


settings = Settings()
