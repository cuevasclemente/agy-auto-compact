"""Idle auto-compaction daemon loop, eligibility checks, verification, and circuit breaker."""

from __future__ import annotations

import logging
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from agy_auto_compact.config import AutoCompactConfig
from agy_auto_compact.rpc import CascadeCompactTrigger, ConversationServiceClient, RpcError
from agy_auto_compact.scanner import (
    TranscriptAnalysis,
    analyze_transcript,
    collect_routine_markers,
    matches_routine_marker,
    parse_iso_timestamp,
)
from agy_auto_compact.state import StateStore, utc_now_iso

logger = logging.getLogger("agy_auto_compact")

SKIP_TAG_TOKENS: tuple[str, ...] = (
    "scheduled",
    "automation",
    "sidecar",
    "cron",
    "routine",
    "auto-compact",
    "no-auto-compact",
    "no_auto_compact",
)


class ConversationClientProtocol(Protocol):
    def list_conversations(
        self,
        *,
        page_size: int = 100,
        include_archived: bool = False,
        parent_conversation_id: str = "",
        max_pages: int = 10,
    ) -> list[dict[str, Any]]: ...

    def get_conversation(self, conversation_id: str) -> dict[str, Any]: ...


class TriggerProtocol(Protocol):
    def send_compact(self, conversation_id: str, prompt: str) -> str: ...


@dataclass(frozen=True, slots=True)
class ConversationDecision:
    """Outcome for a single evaluated conversation in one poll pass."""

    conversation_id: str
    action: str  # "skipped" | "dry_run_eligible" | "compacted" | "breaker_tripped" | "error"
    reason: str
    idle_minutes: float | None = None
    active_context_tokens: int | None = None
    after_context_tokens: int | None = None
    model: str | None = None
    checkpoint_cache_hit_rate: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "action": self.action,
            "reason": self.reason,
            "idle_minutes": round(self.idle_minutes, 2) if self.idle_minutes is not None else None,
            "active_context_tokens": self.active_context_tokens,
            "after_context_tokens": self.after_context_tokens,
            "model": self.model,
            "checkpoint_cache_hit_rate": (
                round(self.checkpoint_cache_hit_rate, 4)
                if self.checkpoint_cache_hit_rate is not None
                else None
            ),
        }


@dataclass(slots=True)
class PollSummary:
    """Summary of one poll cycle."""

    checked: int = 0
    eligible: int = 0
    compacted: int = 0
    skipped: int = 0
    errors: int = 0
    circuit_breaker_tripped: bool = False
    breaker_reason: str | None = None
    decisions: list[ConversationDecision] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "eligible": self.eligible,
            "compacted": self.compacted,
            "skipped": self.skipped,
            "errors": self.errors,
            "circuit_breaker_tripped": self.circuit_breaker_tripped,
            "breaker_reason": self.breaker_reason,
            "decisions": [d.to_dict() for d in self.decisions],
        }


def _extract_tags(conv: dict[str, Any]) -> list[str]:
    tags: list[str] = []
    for section in ("metadata", "annotations"):
        sec = conv.get(section)
        if isinstance(sec, dict) and isinstance(sec.get("tags"), list):
            for t in sec["tags"]:
                if isinstance(t, str) and t.strip():
                    tags.append(t.strip())
    return tags


def _has_skip_tag(tags: list[str]) -> str | None:
    for tag in tags:
        low = tag.lower()
        for token in SKIP_TAG_TOKENS:
            if token in low:
                return tag
    return None


def _is_subagent(conv: dict[str, Any], conv_id: str) -> bool:
    meta = conv.get("metadata")
    if not isinstance(meta, dict):
        return False
    parent = str(meta.get("parentConversationId") or "").strip()
    if parent:
        return True
    root = str(meta.get("rootConversationId") or "").strip()
    if root and root != conv_id:
        return True
    return False


def _is_archived(conv: dict[str, Any]) -> bool:
    ann = conv.get("annotations")
    return isinstance(ann, dict) and bool(ann.get("archived", False))


def _run_state(conv: dict[str, Any]) -> str:
    st = conv.get("state")
    if isinstance(st, dict):
        return str(st.get("runState") or "")
    return ""


def _update_timestamp(conv: dict[str, Any]) -> float | None:
    st = conv.get("state")
    if isinstance(st, dict):
        ts = parse_iso_timestamp(st.get("updateTime"))
        if ts is not None:
            return ts
    meta = conv.get("metadata")
    if isinstance(meta, dict):
        return parse_iso_timestamp(meta.get("createTime"))
    return None


def _title_or_summary(conv: dict[str, Any]) -> str:
    parts: list[str] = []
    ann = conv.get("annotations")
    if isinstance(ann, dict) and isinstance(ann.get("title"), str):
        parts.append(ann["title"])
    st = conv.get("state")
    if isinstance(st, dict) and isinstance(st.get("summary"), str):
        parts.append(st["summary"])
    return " | ".join(parts)


class AutoCompactDaemon:
    """Polls Antigravity conversations and compacts idle sessions before KV cache eviction."""

    def __init__(
        self,
        config: AutoCompactConfig,
        *,
        rpc_client: ConversationClientProtocol | None = None,
        trigger: TriggerProtocol | None = None,
        state_store: StateStore | None = None,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.rpc = rpc_client or ConversationServiceClient(
            config.ls_address, config.csrf_token
        )
        self.trigger = trigger or CascadeCompactTrigger(
            config.ls_address, config.csrf_token
        )
        self.store = state_store or StateStore(config.state_dir)
        self._clock = clock
        self._sleep = sleeper
        self._stop_requested = False

    def transcript_path(self, conversation_id: str) -> Path:
        return (
            self.config.brain_root
            / conversation_id
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )

    def _evaluate_candidate(
        self,
        conv: dict[str, Any],
        *,
        now: float,
        last_attempt_at: dict[str, float],
        routine_markers: tuple[str, ...],
    ) -> tuple[ConversationDecision | None, TranscriptAnalysis | None, float | None, float | None]:
        """Return (skip_decision, analysis, idle_minutes, rpc_update_ts).

        If skip_decision is None, the conversation is eligible for fresh GetConversation check.
        """
        conv_id = str(conv.get("id") or "").strip()
        if not conv_id:
            return (
                ConversationDecision(
                    conversation_id="<missing>", action="skipped", reason="missing_id"
                ),
                None,
                None,
                None,
            )

        if self.config.only_conversation_id and conv_id != self.config.only_conversation_id:
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="canary_filtered"
                ),
                None,
                None,
                None,
            )

        if _is_subagent(conv, conv_id):
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="subagent"
                ),
                None,
                None,
                None,
            )

        if _is_archived(conv):
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="archived"
                ),
                None,
                None,
                None,
            )

        skip_tag = _has_skip_tag(_extract_tags(conv))
        if skip_tag is not None:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason=f"automation_tag:{skip_tag}",
                ),
                None,
                None,
                None,
            )

        if matches_routine_marker(_title_or_summary(conv), routine_markers):
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="routine_title"
                ),
                None,
                None,
                None,
            )

        rstate = _run_state(conv)
        if rstate != "RUN_STATE_IDLE":
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason=f"not_idle:{rstate or 'unknown'}",
                ),
                None,
                None,
                None,
            )

        prev_attempt = last_attempt_at.get(conv_id)
        if prev_attempt is not None and (now - prev_attempt) < self.config.cooldown_minutes * 60.0:
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="cooldown"
                ),
                None,
                None,
                None,
            )

        rpc_ts = _update_timestamp(conv)
        tpath = self.transcript_path(conv_id)
        analysis = analyze_transcript(tpath, routine_markers=routine_markers)
        if not analysis.exists:
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="no_transcript"
                ),
                analysis,
                None,
                rpc_ts,
            )

        timestamps = [t for t in (rpc_ts, analysis.last_step_at) if t is not None]
        if not timestamps:
            return (
                ConversationDecision(
                    conversation_id=conv_id, action="skipped", reason="no_timestamp"
                ),
                analysis,
                None,
                rpc_ts,
            )
        last_activity = max(timestamps)
        idle_seconds = max(0.0, now - last_activity)
        idle_minutes = idle_seconds / 60.0
        idle_hours = idle_seconds / 3600.0
        effective_idle_minutes = self.config.idle_minutes_for_model(analysis.last_model)

        if idle_minutes < effective_idle_minutes:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason="idle_too_short",
                    idle_minutes=idle_minutes,
                    active_context_tokens=analysis.active_context_tokens,
                    model=analysis.last_model,
                ),
                analysis,
                idle_minutes,
                rpc_ts,
            )

        if idle_hours > self.config.max_age_hours:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason="exceeds_max_age",
                    idle_minutes=idle_minutes,
                    active_context_tokens=analysis.active_context_tokens,
                    model=analysis.last_model,
                ),
                analysis,
                idle_minutes,
                rpc_ts,
            )

        if analysis.is_routine:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason="routine_session",
                    idle_minutes=idle_minutes,
                    active_context_tokens=analysis.active_context_tokens,
                    model=analysis.last_model,
                ),
                analysis,
                idle_minutes,
                rpc_ts,
            )

        if analysis.already_compacted_since_last_user:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason="already_compacted",
                    idle_minutes=idle_minutes,
                    active_context_tokens=analysis.active_context_tokens,
                    model=analysis.last_model,
                ),
                analysis,
                idle_minutes,
                rpc_ts,
            )

        if analysis.active_context_tokens < self.config.min_tokens:
            return (
                ConversationDecision(
                    conversation_id=conv_id,
                    action="skipped",
                    reason="below_min_tokens",
                    idle_minutes=idle_minutes,
                    active_context_tokens=analysis.active_context_tokens,
                    model=analysis.last_model,
                ),
                analysis,
                idle_minutes,
                rpc_ts,
            )

        return None, analysis, idle_minutes, rpc_ts

    def _wait_for_completion(
        self,
        conv_id: str,
        before: TranscriptAnalysis,
    ) -> tuple[str, float]:
        """Poll GetConversation until RUN_STATE_IDLE (up to verify_timeout_seconds)."""
        start = self._clock()
        deadline = start + self.config.verify_timeout_seconds
        saw_running = False
        final_state = "UNKNOWN"
        grace_seconds = min(10.0, self.config.verify_timeout_seconds / 4.0)

        while True:
            self._sleep(self.config.verify_poll_seconds)
            elapsed = self._clock() - start
            try:
                fresh = self.rpc.get_conversation(conv_id)
                final_state = _run_state(fresh) or "UNKNOWN"
            except RpcError as exc:
                logger.warning("GetConversation poll failed for %s: %s", conv_id, exc)
                if self._clock() >= deadline:
                    return final_state, elapsed
                continue

            if final_state != "RUN_STATE_IDLE":
                saw_running = True
            else:
                cur = analyze_transcript(before.path)
                step_advanced = (
                    cur.last_step_index is not None
                    and (
                        before.last_step_index is None
                        or cur.last_step_index > before.last_step_index
                    )
                )
                if saw_running or step_advanced or elapsed >= grace_seconds:
                    return final_state, elapsed

            if self._clock() >= deadline:
                return final_state, elapsed

    def run_once(self, *, dry_run: bool | None = None) -> PollSummary:
        """Execute a single poll & auto-compaction cycle."""
        effective_dry_run = self.config.dry_run if dry_run is None else dry_run
        state = self.store.load()
        summary = PollSummary(
            circuit_breaker_tripped=state.circuit_breaker_tripped,
            breaker_reason=state.breaker_reason,
        )

        if state.circuit_breaker_tripped and not effective_dry_run:
            logger.error(
                "Circuit breaker is TRIPPED (%s). Run `agy-auto-compact reset-breaker` after inspecting.",
                state.breaker_reason or "unknown reason",
            )
            return summary

        conversations = self.rpc.list_conversations(
            page_size=100,
            include_archived=False,
            parent_conversation_id="",
        )
        routine_markers = collect_routine_markers(
            config_root=self.config.config_root,
            auto_discover=self.config.auto_discover_sidecars,
            extra_markers=self.config.extra_skip_markers,
        )
        now = self._clock()

        for conv in conversations:
            summary.checked += 1
            skip_decision, before, idle_minutes, listed_ts = self._evaluate_candidate(
                conv,
                now=now,
                last_attempt_at=state.last_attempt_at,
                routine_markers=routine_markers,
            )
            if skip_decision is not None:
                summary.skipped += 1
                summary.decisions.append(skip_decision)
                continue

            assert before is not None and idle_minutes is not None
            conv_id = str(conv["id"])

            # Fresh GetConversation re-verification to avoid TOCTOU races.
            try:
                fresh = self.rpc.get_conversation(conv_id)
            except RpcError as exc:
                summary.errors += 1
                summary.decisions.append(
                    ConversationDecision(
                        conversation_id=conv_id,
                        action="error",
                        reason=f"get_conversation_failed:{exc}",
                        idle_minutes=idle_minutes,
                        active_context_tokens=before.active_context_tokens,
                        model=before.last_model,
                    )
                )
                continue

            fresh_state = _run_state(fresh)
            fresh_ts = _update_timestamp(fresh)
            if (
                fresh_state != "RUN_STATE_IDLE"
                or _is_archived(fresh)
                or (listed_ts is not None and fresh_ts is not None and fresh_ts > listed_ts)
            ):
                summary.skipped += 1
                summary.decisions.append(
                    ConversationDecision(
                        conversation_id=conv_id,
                        action="skipped",
                        reason=f"changed_before_trigger:{fresh_state}",
                        idle_minutes=idle_minutes,
                        active_context_tokens=before.active_context_tokens,
                        model=before.last_model,
                    )
                )
                continue

            summary.eligible += 1
            if effective_dry_run:
                summary.decisions.append(
                    ConversationDecision(
                        conversation_id=conv_id,
                        action="dry_run_eligible",
                        reason="eligible",
                        idle_minutes=idle_minutes,
                        active_context_tokens=before.active_context_tokens,
                        model=before.last_model,
                    )
                )
                continue

            # Live trigger: record attempt timestamp first so restarts cannot double-fire.
            state.last_attempt_at[conv_id] = self._clock()
            self.store.save(state)

            logger.info(
                "Triggering auto-compact for %s (idle=%.1fm, tokens=%d, model=%s)",
                conv_id,
                idle_minutes,
                before.active_context_tokens,
                before.last_model or "unknown",
            )
            try:
                self.trigger.send_compact(conv_id, self.config.compact_prompt)
            except RpcError as exc:
                summary.errors += 1
                logger.error("Failed to send /compact to %s: %s", conv_id, exc)
                summary.decisions.append(
                    ConversationDecision(
                        conversation_id=conv_id,
                        action="error",
                        reason=f"send_compact_failed:{exc}",
                        idle_minutes=idle_minutes,
                        active_context_tokens=before.active_context_tokens,
                        model=before.last_model,
                    )
                )
                continue

            final_run_state, elapsed = self._wait_for_completion(conv_id, before)
            after = analyze_transcript(before.path)

            compaction_appeared = after.last_compaction_step_index is not None and (
                before.last_compaction_step_index is None
                or after.last_compaction_step_index > before.last_compaction_step_index
            )
            breaker_tripped = (
                not compaction_appeared
                and after.active_context_tokens >= before.active_context_tokens
            )

            ckpt = after.last_compaction if compaction_appeared else None
            hit_rate = ckpt.cache_hit_rate if ckpt is not None else None
            telemetry_record = {
                "timestamp": utc_now_iso(self._clock()),
                "conversation_id": conv_id,
                "model": after.last_model or before.last_model,
                "idle_minutes": round(idle_minutes, 2),
                "before_tokens": before.active_context_tokens,
                "after_tokens": after.active_context_tokens,
                "before_compaction_step_index": before.last_compaction_step_index,
                "after_compaction_step_index": after.last_compaction_step_index,
                "compaction_appeared": compaction_appeared,
                "checkpoint_input_tokens": ckpt.input_tokens if ckpt is not None else None,
                "checkpoint_cache_read_tokens": (
                    ckpt.cache_read_tokens if ckpt is not None else None
                ),
                "checkpoint_output_tokens": ckpt.output_tokens if ckpt is not None else None,
                "checkpoint_cache_hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
                "elapsed_seconds": round(elapsed, 2),
                "final_run_state": final_run_state,
                "verified_ok": not breaker_tripped,
                "circuit_breaker_tripped": breaker_tripped,
            }
            self.store.append_cache_stat(telemetry_record)

            if breaker_tripped:
                reason = (
                    f"No compaction step appeared for {conv_id} and active_context_tokens "
                    f"did not drop ({before.active_context_tokens} -> {after.active_context_tokens}, "
                    f"final_run_state={final_run_state})"
                )
                state.circuit_breaker_tripped = True
                state.breaker_reason = reason
                state.breaker_tripped_at = utc_now_iso(self._clock())
                state.breaker_conversation_id = conv_id
                self.store.save(state)
                summary.circuit_breaker_tripped = True
                summary.breaker_reason = reason
                summary.decisions.append(
                    ConversationDecision(
                        conversation_id=conv_id,
                        action="breaker_tripped",
                        reason=reason,
                        idle_minutes=idle_minutes,
                        active_context_tokens=before.active_context_tokens,
                        after_context_tokens=after.active_context_tokens,
                        model=after.last_model or before.last_model,
                    )
                )
                logger.error("TRIPPING CIRCUIT BREAKER: %s", reason)
                break

            state.compacted_total += 1
            self.store.save(state)
            summary.compacted += 1
            summary.decisions.append(
                ConversationDecision(
                    conversation_id=conv_id,
                    action="compacted",
                    reason="verified_checkpoint" if compaction_appeared else "context_shrank",
                    idle_minutes=idle_minutes,
                    active_context_tokens=before.active_context_tokens,
                    after_context_tokens=after.active_context_tokens,
                    model=after.last_model or before.last_model,
                    checkpoint_cache_hit_rate=hit_rate,
                )
            )
            logger.info(
                "Compacted %s: %d -> %d tokens (checkpoint=%s, cache_hit=%s, elapsed=%.1fs)",
                conv_id,
                before.active_context_tokens,
                after.active_context_tokens,
                compaction_appeared,
                f"{hit_rate:.1%}" if hit_rate is not None else "n/a",
                elapsed,
            )

        return summary

    def run_forever(self) -> int:
        """Run the polling loop until SIGINT/SIGTERM."""
        self._stop_requested = False

        def _handle_signal(signum: int, _frame: Any) -> None:
            logger.info("Received signal %s; shutting down cleanly.", signum)
            self._stop_requested = True

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        logger.info(
            "Starting agy-auto-compact (idle=%sm, min_tokens=%d, max_age=%sh, poll=%ss, dry_run=%s, canary=%s)",
            self.config.idle_minutes,
            self.config.min_tokens,
            self.config.max_age_hours,
            self.config.poll_seconds,
            self.config.dry_run,
            self.config.only_conversation_id or "none",
        )

        while not self._stop_requested:
            try:
                summary = self.run_once()
                logger.info(
                    "Poll complete: checked=%d eligible=%d compacted=%d skipped=%d errors=%d breaker=%s",
                    summary.checked,
                    summary.eligible,
                    summary.compacted,
                    summary.skipped,
                    summary.errors,
                    summary.circuit_breaker_tripped,
                )
            except RpcError as exc:
                logger.warning("Poll cycle RPC error (will retry): %s", exc)
            except Exception:
                logger.exception("Unexpected error in poll cycle (will retry)")

            # Interruptible sleep in 1s slices.
            remaining = self.config.poll_seconds
            while remaining > 0 and not self._stop_requested:
                step = min(1.0, remaining)
                self._sleep(step)
                remaining -= step

        return 0
