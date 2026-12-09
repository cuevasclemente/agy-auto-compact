"""Unit tests for agy-auto-compact scanner, daemon, circuit breaker, and CLI."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from agy_auto_compact.cli import main as cli_main
from agy_auto_compact.config import (
    AutoCompactConfig,
    COMPACT_PROMPT,
    parse_model_idle_overrides,
)
from agy_auto_compact.daemon import AutoCompactDaemon
from agy_auto_compact.rpc import CascadeCompactTrigger
from agy_auto_compact.scanner import (
    analyze_transcript,
    collect_routine_markers,
    discover_sidecar_skip_markers,
    summarize_cache_decay,
)
from agy_auto_compact.state import StateStore


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _write_transcript(brain_root: Path, conv_id: str, steps: list[dict[str, Any]]) -> Path:
    path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for step in steps:
            fh.write(json.dumps(step) + "\n")
    return path


class FakeRpcClient:
    def __init__(
        self,
        listed: list[dict[str, Any]],
        get_responses: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.listed = listed
        self.get_responses = get_responses or {}
        self.get_calls: list[str] = []

    def list_conversations(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(self.listed)

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        self.get_calls.append(conversation_id)
        queue = self.get_responses.get(conversation_id)
        if queue:
            if len(queue) > 1:
                return queue.pop(0)
            return queue[0]
        for c in self.listed:
            if c.get("id") == conversation_id:
                return c
        raise AssertionError(f"Unexpected conversation_id {conversation_id}")


class FakeTrigger:
    def __init__(self, on_send: Any = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._on_send = on_send

    def send_compact(self, conversation_id: str, prompt: str) -> str:
        self.calls.append((conversation_id, prompt))
        if self._on_send is not None:
            self._on_send(conversation_id, prompt)
        return "ok"


def _conv(
    conv_id: str,
    *,
    update_epoch: float,
    run_state: str = "RUN_STATE_IDLE",
    archived: bool = False,
    parent_id: str = "",
    root_id: str | None = None,
    meta_tags: list[str] | None = None,
    ann_tags: list[str] | None = None,
    title: str = "Normal dev work",
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "createTime": _iso(update_epoch - 3600),
        "rootConversationId": root_id if root_id is not None else conv_id,
    }
    if parent_id:
        meta["parentConversationId"] = parent_id
    if meta_tags is not None:
        meta["tags"] = meta_tags
    ann: dict[str, Any] = {"title": title, "archived": archived}
    if ann_tags is not None:
        ann["tags"] = ann_tags
    return {
        "id": conv_id,
        "metadata": meta,
        "annotations": ann,
        "state": {
            "runState": run_state,
            "summary": title,
            "updateTime": _iso(update_epoch),
        },
    }


def test_cascade_compact_trigger_payload_uses_slash_command_scope_item() -> None:
    payload = CascadeCompactTrigger.build_payload("conv-xyz", COMPACT_PROMPT)
    assert payload["cascadeId"] == "conv-xyz"
    assert "cascadeConfig" not in payload
    assert "model" not in payload
    items = payload["items"]
    assert len(items) == 2
    assert items[0] == {
        "item": {
            "slashCommand": {
                "info": {
                    "name": "compact",
                    "type": "SLASH_COMMAND_TYPE_SYSTEM",
                }
            }
        }
    }
    assert items[1]["text"].startswith(" Summarize where we left off")
    assert "/compact" not in items[1]["text"]


def test_analyze_transcript_checkpoint_and_routine(tmp_path: Path) -> None:
    t0 = 1_796_000_000.0
    p = _write_transcript(
        tmp_path,
        "conv-waking",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(t0), "content": "Help refactor module X"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 10),
                "model": "gemini-4-neon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 55_000,
                "output_tokens": 800,
            },
            {
                "step_index": 2,
                "type": "CHECKPOINT",
                "created_at": _iso(t0 + 1200),
                "input_tokens": 2_000,
                "cache_read_tokens": 58_000,
                "output_tokens": 4_000,
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 1210),
                "model": "gemini-4-neon-high",
                "input_tokens": 12_000,
                "cache_read_tokens": 6_000,
                "output_tokens": 300,
            },
        ],
    )
    a = analyze_transcript(p)
    assert a.exists is True
    assert a.last_step_index == 3
    assert a.last_user_step_index == 0
    assert a.last_compaction_step_index == 2
    assert a.already_compacted_since_last_user is True
    assert a.active_context_tokens == 18_000
    assert a.last_model == "gemini-4-neon-high"
    assert a.is_routine is False
    assert a.last_compaction is not None
    assert a.last_compaction.cache_hit_rate == pytest.approx(58_000 / 60_000)

    # Routine session detected via dynamically discovered sidecar manifest markers
    config_root = tmp_path / "gemini-config"
    sched_dir = config_root / "sidecars" / "nightly-digest"
    sched_dir.mkdir(parents=True)
    (sched_dir / "sidecar.json").write_text(
        json.dumps(
            {
                "builtin": "schedule",
                "display_name": "Nightly Digest",
                "args": [
                    "0 3 * * *",
                    "agentapi",
                    "new-conversation",
                    "--model=gemini-4-carbon-high",
                    "--",
                    "Run the nightly digest job and summarize recent logs.",
                ],
            }
        ),
        encoding="utf-8",
    )
    plugin_sched = config_root / "plugins" / "ops-kit" / "sidecars" / "weekly-audit"
    plugin_sched.mkdir(parents=True)
    (plugin_sched / "sidecar.json").write_text(
        json.dumps(
            {
                "builtin": "schedule",
                "args": [
                    "0 4 * * 1",
                    "agentapi",
                    "new-conversation",
                    "--title=Weekly Ops Audit",
                    "Inspect server health metrics and open alerts.",
                ],
            }
        ),
        encoding="utf-8",
    )

    discovered = discover_sidecar_skip_markers(config_root)
    assert any("Run the nightly digest job" in m for m in discovered)
    assert "Weekly Ops Audit" in discovered
    assert any("Inspect server health metrics" in m for m in discovered)

    markers = collect_routine_markers(
        config_root=config_root,
        auto_discover=True,
        extra_markers=("Custom external cron marker",),
    )
    p_routine = _write_transcript(
        tmp_path,
        "conv-routine",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": _iso(t0),
                "content": "Run the nightly digest job and summarize recent logs.\nExtra details.",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 10),
                "model": "gemini-4-carbon-high",
                "input_tokens": 10_000,
                "cache_read_tokens": 60_000,
            },
        ],
    )
    assert analyze_transcript(p_routine, routine_markers=markers).is_routine is True


def test_per_model_idle_overrides_and_longest_prefix() -> None:
    rules = parse_model_idle_overrides(
        "gemini-4-hydrogen:10, gemini-4-hydrogen-medium:8, gemini-4-neon:15"
    )
    cfg = AutoCompactConfig(idle_minutes=25.0, model_idle_minutes=rules)
    assert cfg.idle_minutes_for_model("gemini-4-hydrogen-high") == 10.0
    assert cfg.idle_minutes_for_model("gemini-4-hydrogen-medium") == 8.0
    assert cfg.idle_minutes_for_model("gemini-4-neon-high") == 15.0
    assert cfg.idle_minutes_for_model("gemini-4-carbon-high") == 25.0
    assert cfg.idle_minutes_for_model(None) == 25.0


def test_summarize_cache_decay_metadata_only(tmp_path: Path) -> None:
    t0 = 1_796_000_000.0
    _write_transcript(
        tmp_path,
        "conv-a",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(t0), "content": "SECRET_PHRASE_NEVER_LEAK"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 10),
                "model": "gemini-4-neon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 45_000,
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 40),
                "model": "gemini-4-neon-high",
                "input_tokens": 1_000,
                "cache_read_tokens": 49_000,
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(t0 + 40 + 40 * 60),
                "model": "gemini-4-neon-high",
                "input_tokens": 50_000,
                "cache_read_tokens": 0,
            },
        ],
    )
    summary = summarize_cache_decay(tmp_path)
    serialized = json.dumps(summary)
    assert "SECRET_PHRASE_NEVER_LEAK" not in serialized
    assert "conv-a" not in serialized
    assert summary["transcripts_scanned"] == 1
    by_bucket = {b["bucket"]: b for b in summary["buckets"]}
    assert by_bucket["<1m"]["count"] == 1
    assert by_bucket["<1m"]["median_hit_rate"] == pytest.approx(0.98)
    assert by_bucket["30-45m"]["count"] == 1
    assert by_bucket["30-45m"]["median_hit_rate"] == pytest.approx(0.0)
    # Sparse mid-gap data -> falls back to 45m
    assert summary["recommended_idle_minutes"] == 45


def test_daemon_filters_and_dry_run(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    state_dir = tmp_path / "state"
    now = 1_796_100_000.0
    idle_30m = now - 30 * 60
    idle_5m = now - 5 * 60
    old_30h = now - 30 * 3600

    # Eligible waking session
    _write_transcript(
        brain,
        "c-eligible",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_30m - 60), "content": "Fix bug"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(idle_30m),
                "model": "gemini-4-neon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 60_000,
            },
        ],
    )
    # Already compacted since last user message
    _write_transcript(
        brain,
        "c-compacted",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_30m - 120), "content": "Work"},
            {"step_index": 1, "type": "CHECKPOINT", "created_at": _iso(idle_30m - 10), "input_tokens": 1000, "cache_read_tokens": 50000, "output_tokens": 5000},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": _iso(idle_30m), "model": "gemini-4-neon-high", "input_tokens": 45_000, "cache_read_tokens": 0},
        ],
    )
    # Below min tokens
    _write_transcript(
        brain,
        "c-small",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_30m - 60), "content": "Hi"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso(idle_30m), "model": "gemini-4-neon-high", "input_tokens": 15_000, "cache_read_tokens": 0},
        ],
    )
    # Too recent
    _write_transcript(
        brain,
        "c-recent",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_5m - 30), "content": "Active"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso(idle_5m), "model": "gemini-4-neon-high", "input_tokens": 60_000, "cache_read_tokens": 0},
        ],
    )
    # Too old (>24h)
    _write_transcript(
        brain,
        "c-old",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(old_30h - 30), "content": "Old"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso(old_30h), "model": "gemini-4-neon-high", "input_tokens": 80_000, "cache_read_tokens": 0},
        ],
    )
    # Routine session (auto-discovered from installed scheduled sidecar manifest)
    config_root = tmp_path / "gemini-config"
    sched_dir = config_root / "sidecars" / "monthly-check"
    sched_dir.mkdir(parents=True)
    (sched_dir / "sidecar.json").write_text(
        json.dumps(
            {
                "builtin": "schedule",
                "args": [
                    "0 8 1 * *",
                    "agentapi",
                    "new-conversation",
                    "--",
                    "Run monthly health checklist across services",
                ],
            }
        ),
        encoding="utf-8",
    )
    _write_transcript(
        brain,
        "c-routine",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": _iso(idle_30m - 60),
                "content": "Run monthly health checklist across services",
            },
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso(idle_30m), "model": "gemini-4-carbon-high", "input_tokens": 90_000, "cache_read_tokens": 0},
        ],
    )

    listed = [
        _conv("c-eligible", update_epoch=idle_30m),
        _conv("c-subagent", update_epoch=idle_30m, parent_id="c-eligible"),
        _conv("c-archived", update_epoch=idle_30m, archived=True),
        _conv("c-tagged", update_epoch=idle_30m, meta_tags=["scheduled"]),
        _conv("c-running", update_epoch=idle_30m, run_state="RUN_STATE_RUNNING"),
        _conv("c-compacted", update_epoch=idle_30m),
        _conv("c-small", update_epoch=idle_30m),
        _conv("c-recent", update_epoch=idle_5m),
        _conv("c-old", update_epoch=old_30h),
        _conv("c-routine", update_epoch=idle_30m),
    ]
    rpc = FakeRpcClient(listed)
    trigger = FakeTrigger()
    cfg = AutoCompactConfig(
        idle_minutes=25,
        min_tokens=40_000,
        max_age_hours=24.0,
        brain_root=brain,
        config_root=config_root,
        state_dir=state_dir,
    )
    daemon = AutoCompactDaemon(
        cfg, rpc_client=rpc, trigger=trigger, clock=lambda: now, sleeper=lambda _: None
    )
    summary = daemon.run_once(dry_run=True)

    assert summary.checked == len(listed)
    assert summary.eligible == 1
    assert summary.compacted == 0
    assert trigger.calls == []
    by_id = {d.conversation_id: d for d in summary.decisions}
    assert by_id["c-eligible"].action == "dry_run_eligible"
    assert by_id["c-subagent"].reason == "subagent"
    assert by_id["c-archived"].reason == "archived"
    assert by_id["c-tagged"].reason.startswith("automation_tag:")
    assert by_id["c-running"].reason == "not_idle:RUN_STATE_RUNNING"
    assert by_id["c-compacted"].reason == "already_compacted"
    assert by_id["c-small"].reason == "below_min_tokens"
    assert by_id["c-recent"].reason == "idle_too_short"
    assert by_id["c-old"].reason == "exceeds_max_age"
    assert by_id["c-routine"].reason == "routine_session"


def test_daemon_live_compaction_and_telemetry(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    state_dir = tmp_path / "state"
    now = 1_796_200_000.0
    idle_30m = now - 30 * 60

    tpath = _write_transcript(
        brain,
        "c-live",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_30m - 60), "content": "Implement feature"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(idle_30m),
                "model": "gemini-4-neon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 115_000,
            },
        ],
    )

    def simulate_compaction(_cid: str, _prompt: str) -> None:
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "created_at": _iso(now + 1), "content": COMPACT_PROMPT}) + "\n")
            fh.write(
                json.dumps(
                    {
                        "step_index": 3,
                        "type": "CHECKPOINT",
                        "created_at": _iso(now + 4),
                        "input_tokens": 2_000,
                        "cache_read_tokens": 118_000,
                        "output_tokens": 4_500,
                    }
                )
                + "\n"
            )
            fh.write(
                json.dumps(
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "created_at": _iso(now + 6),
                        "model": "gemini-4-neon-high",
                        "input_tokens": 18_000,
                        "cache_read_tokens": 4_000,
                    }
                )
                + "\n"
            )

    listed = [_conv("c-live", update_epoch=idle_30m)]
    rpc = FakeRpcClient(
        listed,
        get_responses={
            "c-live": [
                _conv("c-live", update_epoch=idle_30m, run_state="RUN_STATE_IDLE"),
                _conv("c-live", update_epoch=now + 2, run_state="RUN_STATE_RUNNING"),
                _conv("c-live", update_epoch=now + 6, run_state="RUN_STATE_IDLE"),
            ]
        },
    )
    trigger = FakeTrigger(on_send=simulate_compaction)
    t = [now]

    def fake_sleep(sec: float) -> None:
        t[0] += sec

    cfg = AutoCompactConfig(
        idle_minutes=25,
        min_tokens=40_000,
        brain_root=brain,
        state_dir=state_dir,
        verify_poll_seconds=1.0,
        verify_timeout_seconds=30.0,
    )
    daemon = AutoCompactDaemon(
        cfg, rpc_client=rpc, trigger=trigger, clock=lambda: t[0], sleeper=fake_sleep
    )
    summary = daemon.run_once(dry_run=False)

    assert summary.compacted == 1
    assert summary.circuit_breaker_tripped is False
    assert trigger.calls == [("c-live", COMPACT_PROMPT)]
    d = summary.decisions[0]
    assert d.action == "compacted"
    assert d.active_context_tokens == 120_000
    assert d.after_context_tokens == 22_000
    assert d.checkpoint_cache_hit_rate == pytest.approx(118_000 / 120_000)

    stats = StateStore(state_dir).read_cache_stats()
    assert len(stats) == 1
    assert stats[0]["verified_ok"] is True
    assert stats[0]["compaction_appeared"] is True
    assert stats[0]["checkpoint_cache_read_tokens"] == 118_000


def test_daemon_trips_circuit_breaker_and_reset(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    state_dir = tmp_path / "state"
    now = 1_796_300_000.0
    idle_30m = now - 30 * 60

    tpath = _write_transcript(
        brain,
        "c-broken",
        [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso(idle_30m - 60), "content": "Long chat"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso(idle_30m),
                "model": "gemini-4-neon-high",
                "input_tokens": 5_000,
                "cache_read_tokens": 95_000,
            },
        ],
    )

    def simulate_no_compaction(_cid: str, _prompt: str) -> None:
        # Appends a normal reply WITHOUT any CHECKPOINT and with higher tokens!
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": _iso(now + 3),
                        "model": "gemini-4-neon-high",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 95_000,
                    }
                )
                + "\n"
            )

    listed = [_conv("c-broken", update_epoch=idle_30m)]
    rpc = FakeRpcClient(listed)
    trigger = FakeTrigger(on_send=simulate_no_compaction)
    t = [now]

    cfg = AutoCompactConfig(
        idle_minutes=25,
        min_tokens=40_000,
        brain_root=brain,
        state_dir=state_dir,
        verify_poll_seconds=1.0,
        verify_timeout_seconds=10.0,
    )
    daemon = AutoCompactDaemon(
        cfg,
        rpc_client=rpc,
        trigger=trigger,
        clock=lambda: t[0],
        sleeper=lambda s: t.__setitem__(0, t[0] + s),
    )
    summary = daemon.run_once(dry_run=False)

    assert summary.circuit_breaker_tripped is True
    assert summary.compacted == 0
    assert summary.decisions[0].action == "breaker_tripped"

    store = StateStore(state_dir)
    assert store.load().circuit_breaker_tripped is True

    # Subsequent run_once refuses to trigger anything while breaker is tripped.
    trigger2 = FakeTrigger()
    daemon2 = AutoCompactDaemon(cfg, rpc_client=rpc, trigger=trigger2, clock=lambda: t[0])
    summary2 = daemon2.run_once(dry_run=False)
    assert summary2.circuit_breaker_tripped is True
    assert summary2.checked == 0
    assert trigger2.calls == []

    # Reset via CLI restores normal state.
    monkey = pytest.MonkeyPatch()
    monkey.setenv("AUTO_COMPACT_STATE_DIR", str(state_dir))
    try:
        rc = cli_main(["reset-breaker"])
    finally:
        monkey.undo()
    assert rc == 0
    assert store.load().circuit_breaker_tripped is False
