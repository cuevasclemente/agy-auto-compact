# `agy-auto-compact`

A zero-dependency, stdlib-only Antigravity plugin and sidecar that automatically compacts idle Antigravity conversations **before KV prompt-cache eviction**, leaving a concise 5–8 bullet "where we left off" summary so revisiting a conversation hours or days later starts light instead of re-prefilling 100k–400k cold tokens.

## Features

- **Zero runtime dependencies:** pure Python 3.12+ standard library—runs directly from the plugin directory with no virtualenv or `pip install`.
- **Empirical cache-decay scanner (`stats`):** scans local `transcript.jsonl` metadata (never reading or outputting message text) to measure your real `cache_read_tokens / (input_tokens + cache_read_tokens)` curve by inter-call gap and model.
- **Per-model idle thresholds:** supports `AUTO_COMPACT_MODEL_IDLE_MINUTES` (e.g. `gemini-4-hydrogen:10,gemini-4-neon:15`) alongside the baseline `AUTO_COMPACT_IDLE_MINUTES=25` so faster-evicting models compact while still warm.
- **Systematic routine-session exclusion:** automatically inspects installed scheduled sidecar manifests (`~/.gemini/config/sidecars/*/sidecar.json` and plugin sidecars) to skip scheduled/automated conversations without hardcoding prompt names—plus skips subagents, archived conversations, and automation tags (`scheduled`, `automation`, `sidecar`, `cron`, `routine`, `no-auto-compact`).
- **Cold-session protection (`AUTO_COMPACT_MAX_AGE_HOURS=2`):** never retroactively compacts old already-cold sessions when enabled or restarted.
- **No double-compaction & model preservation:** skips conversations already compacted since the last `USER_INPUT` step, and sends `/compact` without a model override so compaction stays on the session's active model and hits its warm KV cache.
- **Post-trigger `CHECKPOINT` verification & fail-closed circuit breaker:** polls `GetConversation` up to 180s for `RUN_STATE_IDLE`, re-scans `transcript.jsonl` to confirm a real `CHECKPOINT` step appeared, logs cache hit telemetry to `cache_stats.jsonl`, and trips `circuit_breaker_tripped = true` immediately if compaction ever fails to reduce context.

## Important Technical Caveat (Internal RPC)

Because `agentapi send-message --as-user "<id>" "/compact ..."` currently treats `/compact` as literal user text rather than expanding the system slash command, `agy-auto-compact` triggers on-demand compaction via the local Antigravity language server's internal Connect/HTTP JSON RPC:

```
POST http://$ANTIGRAVITY_LS_ADDRESS/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage
```

passing a structured `SlashCommandScopeItem` (`{"name": "compact", "type": "SLASH_COMMAND_TYPE_SYSTEM"}`) authenticated strictly with the sidecar's own injected `$ANTIGRAVITY_CSRF_TOKEN`.

- It runs 100% locally as an Antigravity sidecar (no OAuth token extraction, no external proxying).
- Because `exa.language_server_pb` is an internal RPC, a future Antigravity update could change its schema. If that ever happens, the built-in circuit breaker halts after the first unverified attempt so no further conversations are touched.

## Installation

### Option 1: Install as an Antigravity Plugin (Recommended)

```bash
# Validate directly against GitHub before installing
agy plugin validate --strict https://github.com/cuevasclemente/agy-auto-compact

# Clone and install locally
git clone https://github.com/cuevasclemente/agy-auto-compact.git
agy plugin install ./agy-auto-compact
```

### Option 2: Standalone Sidecar

Create `~/.gemini/config/sidecars/auto-compact/sidecar.json`:

```json
{
  "command": "python3",
  "args": ["/path/to/agy-auto-compact/bin/agy-auto-compact", "run"],
  "env": {
    "AUTO_COMPACT_IDLE_MINUTES": "25",
    "AUTO_COMPACT_MAX_AGE_HOURS": "2",
    "AUTO_COMPACT_MODEL_IDLE_MINUTES": "gemini-4-hydrogen:10,gemini-4-neon:15"
  },
  "restart_policy": "always",
  "display_name": "Auto-Compact Idle Sessions",
  "description": "Auto-compacts idle Antigravity conversations before KV prompt-cache eviction."
}
```

## Configuration (Environment Variables)

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTO_COMPACT_IDLE_MINUTES` | `25` | Baseline idle minutes before compacting |
| `AUTO_COMPACT_MODEL_IDLE_MINUTES` | *(unset)* | Optional `prefix:minutes` overrides (e.g. `gemini-4-hydrogen:10,gemini-4-neon:15`) |
| `AUTO_COMPACT_MIN_TOKENS` | `40000` | Minimum `active_context_tokens` to trigger |
| `AUTO_COMPACT_MAX_AGE_HOURS` | `2.0` | Skip conversations idle longer than this (avoids wasting uncached tokens on cold sessions) |
| `AUTO_COMPACT_POLL_SECONDS` | `60` | Poll interval in `run` mode |
| `AUTO_COMPACT_DRY_RUN` | `0` | Set `1` to evaluate without sending `/compact` |
| `AUTO_COMPACT_ONLY_CONVERSATION_ID` | *(unset)* | Optional canary filter to target one conversation ID |
| `AUTO_COMPACT_AUTO_DISCOVER_SIDECARS` | `1` | Automatically skip prompts matching installed scheduled sidecar manifests |
| `AUTO_COMPACT_SKIP_MARKERS` | *(unset)* | Optional comma/newline-separated extra prompt substrings to skip |
| `AUTO_COMPACT_SKIP_MARKERS_FILE` | *(unset)* | Optional newline-delimited file of extra prompt substrings to skip |
| `AUTO_COMPACT_STATE_DIR` | `~/.local/state/agy-auto-compact` | Directory for `state.json` and `cache_stats.jsonl` |

## CLI Usage

```bash
# Empirical cache-decay report + compaction telemetry + breaker state
python3 bin/agy-auto-compact stats

# Single dry-run pass (requires ANTIGRAVITY_LS_ADDRESS + ANTIGRAVITY_CSRF_TOKEN)
python3 bin/agy-auto-compact once --dry-run

# Single-conversation canary test
python3 bin/agy-auto-compact once --only-conversation-id <conversation-id>

# Reset circuit breaker after investigating any failure
python3 bin/agy-auto-compact reset-breaker
```

## Development & Tests

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
