"""Atomic persistent state and cache_stats.jsonl telemetry writer."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def utc_now_iso(now: float | None = None) -> str:
    ts = dt.datetime.now(tz=dt.timezone.utc) if now is None else dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class DaemonState:
    """Persistent state stored in state.json."""

    circuit_breaker_tripped: bool = False
    breaker_reason: str | None = None
    breaker_tripped_at: str | None = None
    breaker_conversation_id: str | None = None
    last_attempt_at: dict[str, float] = field(default_factory=dict)
    compacted_total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "breaker_reason": self.breaker_reason,
            "breaker_tripped_at": self.breaker_tripped_at,
            "breaker_conversation_id": self.breaker_conversation_id,
            "last_attempt_at": self.last_attempt_at,
            "compacted_total": self.compacted_total,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DaemonState:
        raw_attempts = data.get("last_attempt_at")
        attempts: dict[str, float] = {}
        if isinstance(raw_attempts, dict):
            for k, v in raw_attempts.items():
                try:
                    attempts[str(k)] = float(v)
                except (TypeError, ValueError):
                    continue
        return cls(
            circuit_breaker_tripped=bool(data.get("circuit_breaker_tripped", False)),
            breaker_reason=data.get("breaker_reason") if isinstance(data.get("breaker_reason"), str) else None,
            breaker_tripped_at=data.get("breaker_tripped_at") if isinstance(data.get("breaker_tripped_at"), str) else None,
            breaker_conversation_id=data.get("breaker_conversation_id") if isinstance(data.get("breaker_conversation_id"), str) else None,
            last_attempt_at=attempts,
            compacted_total=int(data.get("compacted_total") or 0),
        )


class StateStore:
    """Manages state.json and cache_stats.jsonl under state_dir."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.state_file = state_dir / "state.json"
        self.cache_stats_file = state_dir / "cache_stats.jsonl"

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass

    def load(self) -> DaemonState:
        if not self.state_file.is_file():
            return DaemonState()
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return DaemonState()
        if not isinstance(raw, dict):
            return DaemonState()
        return DaemonState.from_dict(raw)

    def save(self, state: DaemonState) -> None:
        self._ensure_dir()
        payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".state.", suffix=".tmp", dir=str(self.state_dir)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.state_file)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def reset_breaker(self) -> DaemonState:
        state = self.load()
        state.circuit_breaker_tripped = False
        state.breaker_reason = None
        state.breaker_tripped_at = None
        state.breaker_conversation_id = None
        self.save(state)
        return state

    def append_cache_stat(self, record: dict[str, Any]) -> None:
        self._ensure_dir()
        line = json.dumps(record, sort_keys=True) + "\n"
        with self.cache_stats_file.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        try:
            os.chmod(self.cache_stats_file, 0o600)
        except OSError:
            pass

    def read_cache_stats(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.cache_stats_file.is_file():
            return []
        records: list[dict[str, Any]] = []
        try:
            with self.cache_stats_file.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict):
                            records.append(obj)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        return records[-limit:] if limit > 0 else records
