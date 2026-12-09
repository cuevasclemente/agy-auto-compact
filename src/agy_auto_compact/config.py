"""Environment-driven configuration for agy-auto-compact."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_IDLE_MINUTES = 25.0
FALLBACK_IDLE_MINUTES = 45
DEFAULT_MIN_TOKENS = 40_000
# Conversations idle longer than ~2h are almost always already evicted from KV cache;
# bounding max age avoids wasting fresh uncached tokens on old cold sessions upon enablement.
DEFAULT_MAX_AGE_HOURS = 2.0
DEFAULT_POLL_SECONDS = 60.0
DEFAULT_VERIFY_TIMEOUT_SECONDS = 180.0
DEFAULT_VERIFY_POLL_SECONDS = 3.0
DEFAULT_COOLDOWN_MINUTES = 60.0

COMPACT_PROMPT = (
    "/compact Summarize where we left off in 5-8 concise bullets "
    "(current goal, completed work & key paths, open decisions/blockers, "
    "and next step), then stop and wait for my next message."
)


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(raw: str | None, default: int, *, minimum: int = 0) -> int:
    if raw is None or raw.strip() == "":
        return default
    val = int(raw.strip())
    if val < minimum:
        raise ValueError(f"Expected integer >= {minimum}, got {val}")
    return val


def _parse_float(raw: str | None, default: float, *, minimum: float = 0.0) -> float:
    if raw is None or raw.strip() == "":
        return default
    val = float(raw.strip())
    if val < minimum:
        raise ValueError(f"Expected float >= {minimum}, got {val}")
    return val


def parse_model_idle_overrides(raw: str | None) -> tuple[tuple[str, float], ...]:
    """Parse `prefix:minutes,prefix2:minutes` into sorted (longest-prefix-first) rules."""
    if not raw or not raw.strip():
        return ()
    parsed: list[tuple[str, float]] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(
                f"Invalid AUTO_COMPACT_MODEL_IDLE_MINUTES entry {item!r}; expected 'model_prefix:minutes'"
            )
        prefix, val_str = item.rsplit(":", 1)
        clean_prefix = prefix.strip().lower()
        minutes = float(val_str.strip())
        if not clean_prefix or minutes < 0:
            raise ValueError(f"Invalid model idle override: {item!r}")
        parsed.append((clean_prefix, minutes))
    # Sort longest prefix first so more specific slugs beat broad family prefixes.
    parsed.sort(key=lambda pair: -len(pair[0]))
    return tuple(parsed)


def parse_extra_skip_markers(
    raw: str | None, *, markers_file: Path | None = None
) -> tuple[str, ...]:
    """Parse optional extra prompt skip markers from env and/or newline-delimited file."""
    markers: list[str] = []
    if raw and raw.strip():
        for part in raw.replace("\n", ",").split(","):
            s = part.strip()
            if s and s not in markers:
                markers.append(s)
    if markers_file is not None and markers_file.is_file():
        try:
            for line in markers_file.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and s not in markers:
                    markers.append(s)
        except OSError:
            pass
    return tuple(markers)


@dataclass(frozen=True, slots=True)
class AutoCompactConfig:
    """Runtime settings for the auto-compact daemon."""

    idle_minutes: float = DEFAULT_IDLE_MINUTES
    model_idle_minutes: tuple[tuple[str, float], ...] = ()
    min_tokens: int = DEFAULT_MIN_TOKENS
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS
    poll_seconds: float = DEFAULT_POLL_SECONDS
    dry_run: bool = False
    only_conversation_id: str | None = None
    brain_root: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "brain")
    config_root: Path = field(default_factory=lambda: Path.home() / ".gemini" / "config")
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local" / "state" / "agy-auto-compact")
    agentapi_bin: Path = field(default_factory=lambda: Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")
    ls_address: str | None = None
    csrf_token: str | None = None
    verify_timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS
    verify_poll_seconds: float = DEFAULT_VERIFY_POLL_SECONDS
    cooldown_minutes: float = DEFAULT_COOLDOWN_MINUTES
    auto_discover_sidecars: bool = True
    extra_skip_markers: tuple[str, ...] = ()
    compact_prompt: str = COMPACT_PROMPT

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def cache_stats_file(self) -> Path:
        return self.state_dir / "cache_stats.jsonl"

    def idle_minutes_for_model(self, model: str | None) -> float:
        """Return effective idle threshold in minutes for the given model slug."""
        if model and self.model_idle_minutes:
            low = model.strip().lower()
            for prefix, minutes in self.model_idle_minutes:
                if low.startswith(prefix) or prefix in low:
                    return minutes
        return self.idle_minutes

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AutoCompactConfig:
        source = os.environ if env is None else env
        app_data = source.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
        default_brain = (
            Path(app_data) / "brain"
            if app_data
            else Path.home() / ".gemini" / "antigravity" / "brain"
        )
        brain_raw = source.get("AUTO_COMPACT_BRAIN_ROOT", "").strip()
        config_raw = source.get("AUTO_COMPACT_CONFIG_DIR", "").strip()
        state_raw = source.get("AUTO_COMPACT_STATE_DIR", "").strip()
        agentapi_raw = source.get("AUTO_COMPACT_AGENTAPI_BIN", "").strip()
        only_id = source.get("AUTO_COMPACT_ONLY_CONVERSATION_ID", "").strip() or None
        ls_address = source.get("ANTIGRAVITY_LS_ADDRESS", "").strip() or None
        csrf_token = source.get("ANTIGRAVITY_CSRF_TOKEN", "").strip() or None
        markers_file_raw = source.get("AUTO_COMPACT_SKIP_MARKERS_FILE", "").strip()
        markers_file = Path(markers_file_raw).expanduser() if markers_file_raw else None

        return cls(
            idle_minutes=_parse_float(
                source.get("AUTO_COMPACT_IDLE_MINUTES"),
                DEFAULT_IDLE_MINUTES,
                minimum=0.0,
            ),
            model_idle_minutes=parse_model_idle_overrides(
                source.get("AUTO_COMPACT_MODEL_IDLE_MINUTES")
            ),
            min_tokens=_parse_int(
                source.get("AUTO_COMPACT_MIN_TOKENS"),
                DEFAULT_MIN_TOKENS,
                minimum=0,
            ),
            max_age_hours=_parse_float(
                source.get("AUTO_COMPACT_MAX_AGE_HOURS"),
                DEFAULT_MAX_AGE_HOURS,
                minimum=0.1,
            ),
            poll_seconds=_parse_float(
                source.get("AUTO_COMPACT_POLL_SECONDS"),
                DEFAULT_POLL_SECONDS,
                minimum=1.0,
            ),
            dry_run=_parse_bool(source.get("AUTO_COMPACT_DRY_RUN"), default=False),
            only_conversation_id=only_id,
            brain_root=Path(brain_raw).expanduser() if brain_raw else default_brain,
            config_root=(
                Path(config_raw).expanduser()
                if config_raw
                else Path.home() / ".gemini" / "config"
            ),
            state_dir=(
                Path(state_raw).expanduser()
                if state_raw
                else Path.home() / ".local" / "state" / "agy-auto-compact"
            ),
            agentapi_bin=(
                Path(agentapi_raw).expanduser()
                if agentapi_raw
                else Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
            ),
            ls_address=ls_address,
            csrf_token=csrf_token,
            verify_timeout_seconds=_parse_float(
                source.get("AUTO_COMPACT_VERIFY_TIMEOUT_SECONDS"),
                DEFAULT_VERIFY_TIMEOUT_SECONDS,
                minimum=1.0,
            ),
            verify_poll_seconds=_parse_float(
                source.get("AUTO_COMPACT_VERIFY_POLL_SECONDS"),
                DEFAULT_VERIFY_POLL_SECONDS,
                minimum=0.1,
            ),
            cooldown_minutes=_parse_float(
                source.get("AUTO_COMPACT_COOLDOWN_MINUTES"),
                DEFAULT_COOLDOWN_MINUTES,
                minimum=0.0,
            ),
            auto_discover_sidecars=_parse_bool(
                source.get("AUTO_COMPACT_AUTO_DISCOVER_SIDECARS"), default=True
            ),
            extra_skip_markers=parse_extra_skip_markers(
                source.get("AUTO_COMPACT_SKIP_MARKERS"),
                markers_file=markers_file,
            ),
        )
