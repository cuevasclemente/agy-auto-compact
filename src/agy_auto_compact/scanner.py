"""Read-only transcript analyzer, dynamic sidecar prompt discovery, and cache-decay scanner.

Never extracts or prints user/assistant message text in aggregate stats.
"""

from __future__ import annotations

import datetime as dt
import json
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from agy_auto_compact.config import FALLBACK_IDLE_MINUTES

# Real compaction step type observed in Antigravity transcripts is CHECKPOINT.
# Additional names are included defensively for forward compatibility.
COMPACTION_STEP_TYPES: frozenset[str] = frozenset(
    {
        "CHECKPOINT",
        "COMPACTION",
        "CONTEXT_COMPACTION",
        "SUMMARIZATION",
    }
)

# Generic self-markers only — scheduled sidecar prompts are discovered dynamically
# from installed sidecar manifests (~/.gemini/config/sidecars/ and plugins/*/sidecars/).
BASE_ROUTINE_MARKERS: tuple[str, ...] = (
    "agy-auto-compact",
    "[auto-compact]",
)

GAP_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("<1m", 0.0, 1.0),
    ("1-2m", 1.0, 2.0),
    ("2-5m", 2.0, 5.0),
    ("5-10m", 5.0, 10.0),
    ("10-15m", 10.0, 15.0),
    ("15-20m", 15.0, 20.0),
    ("20-30m", 20.0, 30.0),
    ("30-45m", 30.0, 45.0),
    ("45-60m", 45.0, 60.0),
    ("60-90m", 60.0, 90.0),
    ("90-120m", 90.0, 120.0),
    ("2-4h", 120.0, 240.0),
    ("4-8h", 240.0, 480.0),
    ("8-24h", 480.0, 1440.0),
    (">=24h", 1440.0, float("inf")),
)


def parse_iso_timestamp(raw: Any) -> float | None:
    """Parse an RFC 3339 / ISO-8601 timestamp into UTC epoch seconds."""
    if not raw or not isinstance(raw, str):
        return None
    clean = raw.strip()
    if not clean:
        return None
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(clean)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def is_compaction_step_type(step_type: str) -> bool:
    """Return True if a transcript step type represents context compaction."""
    upper = step_type.upper()
    if upper in COMPACTION_STEP_TYPES:
        return True
    return "CHECKPOINT" in upper or "COMPACT" in upper


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _extract_schedule_markers_from_manifest(data: dict[str, Any]) -> list[str]:
    """Extract opening prompt prefixes and titles from a scheduled sidecar manifest."""
    if not isinstance(data, dict):
        return []
    args = data.get("args")
    if not isinstance(args, list):
        return []

    str_args = [str(a) for a in args if isinstance(a, str)]
    is_schedule = str(data.get("builtin") or "").strip().lower() == "schedule"
    has_new_conv = "new-conversation" in str_args
    if not (is_schedule or has_new_conv):
        return []

    markers: list[str] = []

    # Locate the slice after `new-conversation` (or after the cron expression for schedule).
    start_idx = 0
    if has_new_conv:
        start_idx = str_args.index("new-conversation") + 1
    elif is_schedule and len(str_args) >= 2:
        start_idx = 1

    rest = str_args[start_idx:]
    prompt_candidates: list[str] = []
    i = 0
    after_double_dash = False
    while i < len(rest):
        tok = rest[i]
        if not after_double_dash:
            if tok == "--":
                after_double_dash = True
                i += 1
                continue
            if tok.startswith("--title="):
                title = tok.split("=", 1)[1].strip()
                if len(title) >= 8:
                    markers.append(title[:120])
                i += 1
                continue
            if tok == "--title" and i + 1 < len(rest):
                title = rest[i + 1].strip()
                if len(title) >= 8:
                    markers.append(title[:120])
                i += 2
                continue
            if tok.startswith("--"):
                if "=" not in tok and i + 1 < len(rest) and not rest[i + 1].startswith("-"):
                    i += 2
                else:
                    i += 1
                continue
        prompt_candidates.append(tok)
        i += 1

    if prompt_candidates:
        full_prompt = " ".join(prompt_candidates).strip()
        # Use both the first non-empty line (up to 120 chars) and raw prefix (up to 120 chars)
        # so multi-line markdown headings or inline instructions both match reliably.
        first_line = next((ln.strip() for ln in full_prompt.splitlines() if ln.strip()), "")
        for cand in (first_line[:120], full_prompt[:120]):
            if len(cand) >= 12 and cand not in markers:
                markers.append(cand)

    display_name = str(data.get("display_name") or "").strip()
    if len(display_name) >= 8 and display_name not in markers:
        markers.append(display_name[:120])

    return markers


def discover_sidecar_skip_markers(config_root: Path | None) -> tuple[str, ...]:
    """Systematically discover scheduled sidecar prompt markers from installed manifests.

    Scans:
    - `<config_root>/sidecars/*/sidecar.json`
    - `<config_root>/plugins/*/sidecars/*/sidecar.json`
    - `<config_root>/plugins/*/sidecars.json`
    """
    if config_root is None or not config_root.is_dir():
        return ()

    discovered: list[str] = []

    def _ingest_manifest_dict(obj: Any) -> None:
        if isinstance(obj, dict):
            # Support both single sidecar.json and map/list containers in sidecars.json.
            if "args" in obj or "builtin" in obj or "command" in obj:
                for m in _extract_schedule_markers_from_manifest(obj):
                    if m not in discovered:
                        discovered.append(m)
            for key in ("sidecars",):
                nested = obj.get(key)
                if isinstance(nested, list):
                    for item in nested:
                        _ingest_manifest_dict(item)
                elif isinstance(nested, dict):
                    for item in nested.values():
                        _ingest_manifest_dict(item)
        elif isinstance(obj, list):
            for item in obj:
                _ingest_manifest_dict(item)

    candidate_paths: list[Path] = []
    sidecars_dir = config_root / "sidecars"
    if sidecars_dir.is_dir():
        candidate_paths.extend(sorted(sidecars_dir.glob("*/sidecar.json")))

    plugins_dir = config_root / "plugins"
    if plugins_dir.is_dir():
        candidate_paths.extend(sorted(plugins_dir.glob("*/sidecars/*/sidecar.json")))
        candidate_paths.extend(sorted(plugins_dir.glob("*/sidecars.json")))

    for path in candidate_paths:
        try:
            raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        _ingest_manifest_dict(raw)

    return tuple(discovered)


def collect_routine_markers(
    *,
    config_root: Path | None = None,
    auto_discover: bool = True,
    extra_markers: Iterable[str] = (),
) -> tuple[str, ...]:
    """Combine base self-markers, dynamically discovered sidecar prompts, and user extras."""
    combined: list[str] = list(BASE_ROUTINE_MARKERS)
    if auto_discover:
        for m in discover_sidecar_skip_markers(config_root):
            if m not in combined:
                combined.append(m)
    for extra in extra_markers:
        s = extra.strip()
        if s and s not in combined:
            combined.append(s)
    return tuple(combined)


def _extract_text_head(obj: dict[str, Any], limit: int = 4096) -> str:
    """Extract a bounded head string from a USER_INPUT step for routine-marker matching."""
    for key in ("content", "text", "prompt"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val[:limit]
        if isinstance(val, list):
            parts: list[str] = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                if sum(len(p) for p in parts) >= limit:
                    break
            if parts:
                return "\n".join(parts)[:limit]
    return ""


def matches_routine_marker(
    text: str, markers: Iterable[str] = BASE_ROUTINE_MARKERS
) -> bool:
    if not text:
        return False
    return any(marker in text for marker in markers)


@dataclass(frozen=True, slots=True)
class CompactionTelemetry:
    """Token accounting recorded on a CHECKPOINT / compaction step."""

    step_index: int
    input_tokens: int
    cache_read_tokens: int
    output_tokens: int
    created_at: float | None = None

    @property
    def total_prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens

    @property
    def cache_hit_rate(self) -> float | None:
        total = self.total_prompt_tokens
        if total <= 0:
            return None
        return self.cache_read_tokens / total


@dataclass(frozen=True, slots=True)
class TranscriptAnalysis:
    """Metadata-only summary of a single conversation transcript.jsonl."""

    path: Path
    exists: bool
    total_steps: int
    last_step_index: int | None
    last_user_step_index: int | None
    last_compaction_step_index: int | None
    compaction_count: int
    last_compaction: CompactionTelemetry | None
    active_context_tokens: int
    last_model: str | None
    last_step_at: float | None
    is_routine: bool
    last_planner_step_index: int | None = None
    last_planner_input_tokens: int = 0
    last_planner_cache_read_tokens: int = 0

    @property
    def already_compacted_since_last_user(self) -> bool:
        """True if a compaction step occurred at or after the latest USER_INPUT step."""
        if self.last_compaction_step_index is None:
            return False
        if self.last_user_step_index is None:
            return True
        return self.last_compaction_step_index >= self.last_user_step_index


def analyze_transcript(
    path: Path,
    *,
    routine_markers: Iterable[str] = BASE_ROUTINE_MARKERS,
) -> TranscriptAnalysis:
    """Analyze a single Antigravity transcript.jsonl without leaking text contents."""
    if not path.is_file():
        return TranscriptAnalysis(
            path=path,
            exists=False,
            total_steps=0,
            last_step_index=None,
            last_user_step_index=None,
            last_compaction_step_index=None,
            compaction_count=0,
            last_compaction=None,
            active_context_tokens=0,
            last_model=None,
            last_step_at=None,
            is_routine=False,
        )

    markers_tuple = tuple(routine_markers)
    total_steps = 0
    last_step_index: int | None = None
    last_user_step_index: int | None = None
    last_compaction_step_index: int | None = None
    compaction_count = 0
    last_compaction: CompactionTelemetry | None = None
    last_planner_step_index: int | None = None
    last_planner_total = 0
    last_planner_in = 0
    last_planner_cr = 0
    last_model: str | None = None
    last_step_at: float | None = None
    is_routine = False
    checked_first_user = False

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_num, raw_line in enumerate(fh):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            total_steps += 1
            step_idx = _safe_int(obj.get("step_index"), line_num)
            if last_step_index is None or step_idx > last_step_index:
                last_step_index = step_idx

            ts = parse_iso_timestamp(obj.get("created_at"))
            if ts is not None and (last_step_at is None or ts > last_step_at):
                last_step_at = ts

            stype = str(obj.get("type") or "")

            if stype == "USER_INPUT":
                if last_user_step_index is None or step_idx > last_user_step_index:
                    last_user_step_index = step_idx
                if not checked_first_user:
                    checked_first_user = True
                    head = _extract_text_head(obj)
                    if matches_routine_marker(head, markers_tuple):
                        is_routine = True

            elif is_compaction_step_type(stype):
                compaction_count += 1
                if last_compaction_step_index is None or step_idx >= last_compaction_step_index:
                    last_compaction_step_index = step_idx
                    last_compaction = CompactionTelemetry(
                        step_index=step_idx,
                        input_tokens=_safe_int(obj.get("input_tokens")),
                        cache_read_tokens=_safe_int(obj.get("cache_read_tokens")),
                        output_tokens=_safe_int(obj.get("output_tokens")),
                        created_at=ts,
                    )

            elif stype == "PLANNER_RESPONSE":
                model = str(obj.get("model") or "").strip()
                if model:
                    last_model = model
                inp = _safe_int(obj.get("input_tokens"))
                cr = _safe_int(obj.get("cache_read_tokens"))
                prompt_total = inp + cr
                if prompt_total > 0:
                    last_planner_step_index = step_idx
                    last_planner_total = prompt_total
                    last_planner_in = inp
                    last_planner_cr = cr

    if last_step_at is None:
        try:
            last_step_at = path.stat().st_mtime
        except OSError:
            last_step_at = None

    if (
        last_compaction is not None
        and (
            last_planner_step_index is None
            or last_compaction.step_index > last_planner_step_index
        )
    ):
        active_context_tokens = last_compaction.output_tokens
    else:
        active_context_tokens = last_planner_total

    return TranscriptAnalysis(
        path=path,
        exists=True,
        total_steps=total_steps,
        last_step_index=last_step_index,
        last_user_step_index=last_user_step_index,
        last_compaction_step_index=last_compaction_step_index,
        compaction_count=compaction_count,
        last_compaction=last_compaction,
        active_context_tokens=active_context_tokens,
        last_model=last_model,
        last_step_at=last_step_at,
        is_routine=is_routine,
        last_planner_step_index=last_planner_step_index,
        last_planner_input_tokens=last_planner_in,
        last_planner_cache_read_tokens=last_planner_cr,
    )


def _bucket_for_gap(gap_minutes: float) -> str:
    for name, lo, hi in GAP_BUCKETS:
        if lo <= gap_minutes < hi:
            return name
    return ">=24h"


def _recommend_idle_minutes(buckets: list[dict[str, Any]]) -> tuple[int, str]:
    """Recommend idle threshold before the observed warm-cache cliff (fallback 45m)."""
    by_name = {b["bucket"]: b for b in buckets}
    mid_samples = sum(
        by_name[name]["count"]
        for name in ("10-15m", "15-20m", "20-30m", "30-45m", "45-60m")
        if name in by_name
    )
    if mid_samples < 20:
        return (
            FALLBACK_IDLE_MINUTES,
            f"Sparse mid-gap data (n={mid_samples} in 10-60m); using fallback {FALLBACK_IDLE_MINUTES}m.",
        )

    candidate_windows = [
        ("20-30m", 15),
        ("30-45m", 25),
        ("45-60m", 40),
        ("60-90m", 50),
    ]
    for bname, rec in candidate_windows:
        info = by_name.get(bname)
        if info and info["count"] >= 10 and info["warm_rate_ge_50"] is not None:
            if info["warm_rate_ge_50"] < 0.40:
                return (
                    rec,
                    f"Warm cache rate drops to {info['warm_rate_ge_50']:.1%} in {bname} (n={info['count']}); recommend {rec}m.",
                )
    return (
        FALLBACK_IDLE_MINUTES,
        f"No sharp cliff below 60m with sufficient samples; using fallback {FALLBACK_IDLE_MINUTES}m.",
    )


def summarize_cache_decay(
    brain_root: Path, *, min_prompt_tokens: int = 10_000
) -> dict[str, Any]:
    """Scan all transcripts under brain_root and compute aggregate cache-decay statistics.

    Strictly metadata-only: never retains or returns message text or conversation IDs.
    """
    transcripts = (
        sorted(brain_root.glob("*/.system_generated/logs/transcript.jsonl"))
        if brain_root.is_dir()
        else []
    )
    step_type_counts: Counter[str] = Counter()
    step_type_convs: Counter[str] = Counter()
    bucket_hits: dict[str, list[float]] = defaultdict(list)
    model_bucket_hits: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    total_steps = 0
    parse_errors = 0
    convs_ge_40k = 0
    convs_ge_100k = 0

    for path in transcripts:
        seen_types: set[str] = set()
        prev_planner: tuple[float, str, int] | None = None
        peak_ctx = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    total_steps += 1
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        parse_errors += 1
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stype = str(obj.get("type") or "<missing>")
                    step_type_counts[stype] += 1
                    seen_types.add(stype)

                    if stype == "PLANNER_RESPONSE":
                        model = str(obj.get("model") or "").strip()
                        inp = _safe_int(obj.get("input_tokens"))
                        cr = _safe_int(obj.get("cache_read_tokens"))
                        total_prompt = inp + cr
                        if total_prompt > peak_ctx:
                            peak_ctx = total_prompt
                        ts = parse_iso_timestamp(obj.get("created_at"))
                        if (
                            prev_planner is not None
                            and ts is not None
                            and total_prompt >= min_prompt_tokens
                        ):
                            prev_ts, prev_model, _ = prev_planner
                            if model and model == prev_model and ts >= prev_ts:
                                gap_min = (ts - prev_ts) / 60.0
                                hit_rate = cr / total_prompt
                                b = _bucket_for_gap(gap_min)
                                bucket_hits[b].append(hit_rate)
                                model_bucket_hits[model][b].append(hit_rate)
                        if ts is not None and total_prompt > 0:
                            prev_planner = (ts, model, total_prompt)
        except OSError:
            continue

        for st in seen_types:
            step_type_convs[st] += 1
        if peak_ctx >= 40_000:
            convs_ge_40k += 1
        if peak_ctx >= 100_000:
            convs_ge_100k += 1

    buckets_out: list[dict[str, Any]] = []
    for name, _, _ in GAP_BUCKETS:
        vals = sorted(bucket_hits.get(name, []))
        n = len(vals)
        if n == 0:
            buckets_out.append(
                {
                    "bucket": name,
                    "count": 0,
                    "median_hit_rate": None,
                    "mean_hit_rate": None,
                    "p25_hit_rate": None,
                    "p75_hit_rate": None,
                    "warm_rate_ge_50": None,
                    "cold_rate_lt_10": None,
                }
            )
            continue
        buckets_out.append(
            {
                "bucket": name,
                "count": n,
                "median_hit_rate": round(statistics.median(vals), 4),
                "mean_hit_rate": round(statistics.fmean(vals), 4),
                "p25_hit_rate": round(vals[int(0.25 * (n - 1))], 4),
                "p75_hit_rate": round(vals[int(0.75 * (n - 1))], 4),
                "warm_rate_ge_50": round(sum(1 for v in vals if v >= 0.5) / n, 4),
                "cold_rate_lt_10": round(sum(1 for v in vals if v < 0.1) / n, 4),
            }
        )

    models_out: dict[str, dict[str, dict[str, Any]]] = {}
    top_models = sorted(
        (m for m, bm in model_bucket_hits.items() if sum(len(v) for v in bm.values()) >= 20),
        key=lambda m: -sum(len(v) for v in model_bucket_hits[m].values()),
    )[:8]
    for model in top_models:
        mb: dict[str, dict[str, Any]] = {}
        for name, _, _ in GAP_BUCKETS:
            vals = model_bucket_hits[model].get(name, [])
            if vals:
                mb[name] = {
                    "count": len(vals),
                    "median_hit_rate": round(statistics.median(vals), 4),
                    "warm_rate_ge_50": round(
                        sum(1 for v in vals if v >= 0.5) / len(vals), 4
                    ),
                }
        models_out[model] = mb

    rec_minutes, rec_reason = _recommend_idle_minutes(buckets_out)
    compaction_types = sorted(st for st in step_type_counts if is_compaction_step_type(st))

    return {
        "brain_root": str(brain_root),
        "transcripts_scanned": len(transcripts),
        "total_steps": total_steps,
        "parse_errors": parse_errors,
        "conversations_peak_ge_40k": convs_ge_40k,
        "conversations_peak_ge_100k": convs_ge_100k,
        "step_type_counts": dict(step_type_counts.most_common()),
        "step_type_conversations": dict(step_type_convs.most_common()),
        "compaction_step_types_observed": compaction_types,
        "buckets": buckets_out,
        "models": models_out,
        "recommended_idle_minutes": rec_minutes,
        "calibration_note": rec_reason,
    }
