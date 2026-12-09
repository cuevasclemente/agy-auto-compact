---
name: auto-compact
description: Inspect agy-auto-compact cache-decay statistics, run dry-run eligibility checks, tune per-model idle thresholds, or reset a tripped circuit breaker. Use when the user asks about auto-compaction telemetry, prompt-cache decay, or why an idle conversation was or wasn't compacted.
---

# Auto-Compact Idle Sessions (`agy-auto-compact`)

This plugin ships a zero-dependency Python sidecar (`sidecars/auto-compact/sidecar.json`) that automatically compacts idle Antigravity conversations before KV prompt-cache eviction.

## Common Operations

Resolve the launcher relative to this plugin (`scripts/agy-auto-compact` alongside this skill's plugin root, or `agy-auto-compact` if installed on `PATH`):

1. **Inspect empirical cache-decay stats & recent compactions (metadata-only, never prints transcript text):**
   ```bash
   python3 "${PLUGIN_ROOT}/scripts/agy-auto-compact" stats
   ```
2. **Run a dry-run eligibility check:**
   ```bash
   python3 "${PLUGIN_ROOT}/scripts/agy-auto-compact" once --dry-run
   ```
3. **Test a single canary conversation:**
   ```bash
   python3 "${PLUGIN_ROOT}/scripts/agy-auto-compact" once --only-conversation-id "<conversation-id>"
   ```
4. **Reset a tripped circuit breaker** (after inspecting `stats` / `cache_stats.jsonl` to confirm why compaction did not produce a `CHECKPOINT` step):
   ```bash
   python3 "${PLUGIN_ROOT}/scripts/agy-auto-compact" reset-breaker
   ```

## Key Environment Settings

- `AUTO_COMPACT_IDLE_MINUTES` (default `25`): baseline idle minutes before compacting.
- `AUTO_COMPACT_MODEL_IDLE_MINUTES`: optional comma-separated `model_prefix:minutes` overrides (e.g. `gemini-4-hydrogen:10,gemini-4-neon:15`).
- `AUTO_COMPACT_MIN_TOKENS` (default `40000`): minimum active context tokens to trigger compaction.
- `AUTO_COMPACT_MAX_AGE_HOURS` (default `2.0`): maximum idle age so old cold conversations are never retroactively compacted.
- `AUTO_COMPACT_SKIP_MARKERS` / `AUTO_COMPACT_SKIP_MARKERS_FILE`: optional extra prompt substrings to skip on top of automatic scheduled-sidecar discovery.
