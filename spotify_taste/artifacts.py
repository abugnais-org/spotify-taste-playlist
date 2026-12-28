import json
import os
from datetime import datetime, timezone
from pathlib import Path


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def create_run_dir(base_dir: Path) -> Path:
    """Create a unique per-run artifacts directory under base_dir."""
    base = Path(base_dir)
    base_existed = base.exists()
    base.mkdir(parents=True, exist_ok=True)
    if not base_existed:
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_name = f"{stamp}-{os.getpid()}"
    candidate = base / base_name
    suffix = 2
    while candidate.exists():
        candidate = base / f"{base_name}-{suffix}"
        suffix += 1
    candidate.mkdir(mode=0o700, parents=True)
    try:
        os.chmod(candidate, 0o700)
    except OSError:
        pass
    return candidate


class RunRecorder:
    """Writes exact prompts, per-round suggestion outcomes, and run metadata."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        self._rounds: list[dict] = []

    def record_round(self, event: dict) -> None:
        prompts_dir = self.run_dir / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(prompts_dir, 0o700)
        except OSError:
            pass
        _write_private(prompts_dir / f"round-{event['round']}.txt", event["prompt"])
        self._rounds.append({k: v for k, v in event.items() if k != "prompt"})
        _write_private(self.run_dir / "suggestions.json", json.dumps(self._rounds, indent=2))

    def write_metadata(self, metadata: dict) -> None:
        _write_private(self.run_dir / "metadata.json", json.dumps(metadata, indent=2))
