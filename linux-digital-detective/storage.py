import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KEEP_ARCHIVES = 5


def _archives(path: Path) -> list[Path]:
    return sorted((path.parent / "archive").glob(f"{path.stem}-*{path.suffix}"))


def _rotate_if_needed(path: Path, max_mb: int) -> None:
    if not path.exists() or path.stat().st_size < max_mb * 1024 * 1024:
        return

    archive = path.parent / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path.rename(archive / f"{path.stem}-{stamp}{path.suffix}")
    for old in _archives(path)[:-KEEP_ARCHIVES]:
        old.unlink(missing_ok=True)


def append_jsonl(path: Path, payload: dict[str, Any], max_mb: int = 20) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_if_needed(path, max_mb)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, separators=(",", ":")) + "\n")


def _tail(path: Path, limit: int) -> list[str]:
    """Last lines of a file, without reading the whole file."""
    try:
        with path.open("rb") as handle:
            position = handle.seek(0, 2)
            data = b""
            while position > 0 and data.count(b"\n") <= limit:
                step = min(65536, position)
                position -= step
                handle.seek(position)
                data = handle.read(step) + data
    except FileNotFoundError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()[-limit:]


def read_jsonl(path: Path, limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 5000))
    lines = _tail(path, limit)
    if len(lines) < limit:  # just rotated: continue into the newest archive
        archives = _archives(path)
        if archives:
            lines = _tail(archives[-1], limit - len(lines)) + lines

    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows
