"""CLI entrypoint for agy-auto-compact."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

from agy_auto_compact.config import AutoCompactConfig
from agy_auto_compact.daemon import AutoCompactDaemon
from agy_auto_compact.rpc import RpcError
from agy_auto_compact.scanner import summarize_cache_decay
from agy_auto_compact.state import StateStore


def _configure_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _format_stats_report(scan: dict, state_dict: dict, recent_runs: list[dict]) -> str:
    lines: list[str] = [
        f"Brain root: {scan['brain_root']}",
        f"Transcripts scanned: {scan['transcripts_scanned']} "
        f"(total_steps={scan['total_steps']}, parse_errors={scan['parse_errors']})",
        f"Peak context >=40k: {scan['conversations_peak_ge_40k']} | "
        f">=100k: {scan['conversations_peak_ge_100k']}",
        f"Compaction step types observed: {', '.join(scan['compaction_step_types_observed']) or 'none'}",
        f"Recommended idle threshold: {scan['recommended_idle_minutes']}m "
        f"({scan['calibration_note']})",
        "",
        "Empirical cache hit rate by inter-call gap (same model, >=10k prompt tokens):",
        f"{'bucket':<10} {'n':>6} {'median':>8} {'mean':>8} {'warm>=50%':>10} {'cold<10%':>10}",
    ]
    for b in scan["buckets"]:
        if b["count"] == 0:
            lines.append(f"{b['bucket']:<10} {0:>6}")
        else:
            lines.append(
                f"{b['bucket']:<10} {b['count']:>6} "
                f"{b['median_hit_rate']:>8.3f} {b['mean_hit_rate']:>8.3f} "
                f"{b['warm_rate_ge_50']:>9.1%} {b['cold_rate_lt_10']:>9.1%}"
            )

    lines.extend(
        [
            "",
            "Daemon state:",
            f"  circuit_breaker_tripped: {state_dict['circuit_breaker_tripped']}",
            f"  compacted_total: {state_dict['compacted_total']}",
        ]
    )
    if state_dict.get("breaker_reason"):
        lines.append(f"  breaker_reason: {state_dict['breaker_reason']}")
    if recent_runs:
        lines.append(f"  recent_compactions_logged: {len(recent_runs)}")
        last = recent_runs[-1]
        lines.append(
            f"  latest: {last.get('timestamp')} conv={last.get('conversation_id')} "
            f"{last.get('before_tokens')}->{last.get('after_tokens')} "
            f"hit={last.get('checkpoint_cache_hit_rate')} ok={last.get('verified_ok')}"
        )
    else:
        lines.append("  recent_compactions_logged: 0")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-auto-compact",
        description="Standalone idle auto-compaction sidecar for Antigravity App conversations.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="Run the continuous polling sidecar daemon")

    p_once = sub.add_parser("once", help="Run a single poll pass and exit")
    p_once.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate eligibility without sending /compact messages",
    )
    p_once.add_argument(
        "--only-conversation-id",
        type=str,
        default=None,
        help="Optional canary filter: inspect only this conversation ID",
    )
    p_once.add_argument("--json", action="store_true", help="Output poll summary as JSON")

    p_stats = sub.add_parser(
        "stats", help="Scan transcript metadata for cache decay and show daemon telemetry"
    )
    p_stats.add_argument(
        "--brain-root",
        type=Path,
        default=None,
        help="Override Antigravity brain root directory",
    )
    p_stats.add_argument("--json", action="store_true", help="Output stats as JSON")

    sub.add_parser("reset-breaker", help="Clear a tripped circuit breaker in state.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.verbose)

    config = AutoCompactConfig.from_env()

    if args.command == "stats":
        brain_root = args.brain_root.expanduser() if args.brain_root else config.brain_root
        scan = summarize_cache_decay(brain_root)
        store = StateStore(config.state_dir)
        state = store.load()
        recent = store.read_cache_stats(limit=50)
        if args.json:
            print(
                json.dumps(
                    {
                        "cache_decay": scan,
                        "state": state.to_dict(),
                        "recent_compactions": recent,
                    },
                    indent=2,
                )
            )
        else:
            print(_format_stats_report(scan, state.to_dict(), recent))
        return 0

    if args.command == "reset-breaker":
        store = StateStore(config.state_dir)
        state = store.reset_breaker()
        print(
            f"Circuit breaker reset (state_file={store.state_file}, "
            f"circuit_breaker_tripped={state.circuit_breaker_tripped})."
        )
        return 0

    if args.command == "once":
        if args.only_conversation_id:
            config = replace(config, only_conversation_id=args.only_conversation_id)
        dry_run = True if args.dry_run else config.dry_run
        daemon = AutoCompactDaemon(config)
        try:
            summary = daemon.run_once(dry_run=dry_run)
        except RpcError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(summary.to_dict(), indent=2))
        else:
            print(
                f"once (dry_run={dry_run}): checked={summary.checked} "
                f"eligible={summary.eligible} compacted={summary.compacted} "
                f"skipped={summary.skipped} errors={summary.errors} "
                f"breaker={summary.circuit_breaker_tripped}"
            )
            for d in summary.decisions:
                if d.action != "skipped" or args.verbose:
                    print(
                        f"  [{d.action}] {d.conversation_id} reason={d.reason} "
                        f"idle_min={d.idle_minutes} tokens={d.active_context_tokens} "
                        f"model={d.model}"
                    )
        return 1 if summary.circuit_breaker_tripped else 0

    if args.command == "run":
        daemon = AutoCompactDaemon(config)
        return daemon.run_forever()

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
