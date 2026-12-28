import json
import os
from datetime import datetime, timezone
from pathlib import Path


def create_run_dir(base_dir: Path) -> Path:
    """Create a unique per-run artifacts directory under base_dir."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_name = f"{stamp}-{os.getpid()}"
    candidate = Path(base_dir) / base_name
    suffix = 2
    while candidate.exists():
        candidate = Path(base_dir) / f"{base_name}-{suffix}"
        suffix += 1
    candidate.mkdir(parents=True)
    return candidate


class RunRecorder:
    """Writes exact prompts, per-round suggestion outcomes, and run metadata."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        self._rounds: list[dict] = []

    def record_round(self, event: dict) -> None:
        prompts_dir = self.run_dir / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        (prompts_dir / f"round-{event['round']}.txt").write_text(
            event["prompt"], encoding="utf-8"
        )
        self._rounds.append({k: v for k, v in event.items() if k != "prompt"})
        (self.run_dir / "suggestions.json").write_text(
            json.dumps(self._rounds, indent=2), encoding="utf-8"
        )

    def write_metadata(self, metadata: dict) -> None:
        (self.run_dir / "metadata.json").write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
