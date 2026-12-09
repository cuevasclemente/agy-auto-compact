# agy-auto-compact

`agy-auto-compact` is a zero-dependency Antigravity plugin and sidecar that compacts idle conversations while their prompt cache is still warm.

## The problem with idle Antigravity conversations

During an active Antigravity session, conversation history grows quickly as tool outputs, file reads, and follow-up turns accumulate to 100k–400k tokens. While you are actively sending messages, the model provider keeps a temporary prompt cache (KV cache) for that conversation prefix. Each new turn reads most of the existing history from that warm cache instead of reprocessing it from scratch.

When you stop messaging in a conversation for roughly 10 to 45 minutes (the exact window depends on the model and current server load), the provider evicts that prompt cache. Returning to the same conversation hours or days later creates two kinds of friction:

- **Cold context re-prefill:** Your next message pays full uncached input processing on the entire 100k–400k token history.
- **Lost working state:** You often have to scroll through old tool calls and turns to reconstruct what finished, what remained open, and what the next step was.

Antigravity's built-in `/compact` command solves both issues. Running `/compact` while the cache is still warm lets the compaction step read the existing context from cache, shrinks active context down to roughly 20k–30k tokens, and leaves a short summary at the bottom of the thread. In day-to-day work, people rarely remember to run `/compact` every time they pause a task or switch to another window.

## How it works

`agy-auto-compact` runs as a lightweight background sidecar using only Python's standard library (Python 3.12+). On each poll cycle (every 60 seconds by default), it queries your local Antigravity language server for top-level, non-archived conversations that are currently idle and checks their local `transcript.jsonl` metadata.

When a conversation passes all eligibility checks, the sidecar triggers Antigravity's `/compact` command with instructions to write a 5–8 bullet handoff summary covering the current goal, completed work and key paths, open decisions or blockers, and the next step. It omits any model override so compaction runs on the conversation's active model and hits the warm prompt cache.

After sending `/compact`, the daemon polls `GetConversation` (up to 180 seconds) until the turn returns to `RUN_STATE_IDLE`, then re-scans `transcript.jsonl` to confirm that a real `CHECKPOINT` step appeared and records the compaction's cache hit rate and token reduction in `cache_stats.jsonl`.

## Safeguards and routine-session filtering

Automatic background triggers need strict boundaries so they stay out of the way of active work and automated jobs. `agy-auto-compact` enforces five guards on every cycle:

- **Warm-window age cap:** By default, the daemon only considers conversations idle between `AUTO_COMPACT_IDLE_MINUTES` (25 minutes) and `AUTO_COMPACT_MAX_AGE_HOURS` (2 hours). Compacting a conversation whose cache has already expired spends fresh uncached tokens on a session you may never reopen, so enabling or restarting the sidecar leaves older cold sessions alone.
- **Minimum context threshold:** Conversations below `AUTO_COMPACT_MIN_TOKENS` (40,000 active context tokens) are skipped because compacting small threads saves little.
- **No double-compaction:** Once a `CHECKPOINT` step exists at or after the latest `USER_INPUT` step, the conversation is skipped until you send a new message.
- **Automatic exclusion of scheduled sidecars and subagents:** Subagents, archived threads, and conversations tagged `scheduled`, `automation`, `sidecar`, `cron`, `routine`, or `no-auto-compact` are skipped automatically. Because Antigravity does not tag scheduled sidecar conversations in `ListConversations`, the daemon also scans your installed sidecar manifests (`~/.gemini/config/sidecars/*/sidecar.json` and plugin sidecars) and skips any conversation whose opening prompt matches a scheduled sidecar. You can add extra prompt substrings via `AUTO_COMPACT_SKIP_MARKERS` or `AUTO_COMPACT_SKIP_MARKERS_FILE`.
- **Fail-closed circuit breaker:** If a triggered compaction finishes without producing a new `CHECKPOINT` step and without reducing active context tokens, the daemon writes `circuit_breaker_tripped: true` to `state.json` and halts all further triggers until you inspect the logs and run `reset-breaker`.

## Measuring your own cache window

Prompt-cache eviction windows vary by model family and server load. In local testing across Gemini 4 models, faster-evicting models (such as `gemini-4-hydrogen-*`) dropped out of cache sooner than `gemini-4-neon-*` and `gemini-4-carbon-*`.

Before tuning your thresholds, run the built-in metadata scanner:

```bash
python3 bin/agy-auto-compact stats
```

The `stats` command reads only timestamps, model names, step types, and token counts from your local `transcript.jsonl` files. It never prints or retains conversation text. It outputs your observed cache hit rate (`cache_read_tokens / (input_tokens + cache_read_tokens)`) bucketed by inter-call gap, a recommended baseline idle threshold, and any recorded compaction telemetry from `cache_stats.jsonl`.

You can pair a baseline `AUTO_COMPACT_IDLE_MINUTES` with per-model overrides using `AUTO_COMPACT_MODEL_IDLE_MINUTES` (longest prefix wins), for example:

```text
AUTO_COMPACT_MODEL_IDLE_MINUTES="gemini-4-hydrogen:10,gemini-4-neon:15"
```

## Local RPC dependency and compatibility

Antigravity's `agentapi send-message --as-user "<id>" "/compact ..."` currently passes `/compact` as literal user text rather than invoking the system slash command. To trigger an actual `CHECKPOINT` compaction, `agy-auto-compact` calls the local language server's internal Connect/HTTP JSON endpoint:

```text
POST http://$ANTIGRAVITY_LS_ADDRESS/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage
```

with a structured `SlashCommandScopeItem` (`{"name": "compact", "type": "SLASH_COMMAND_TYPE_SYSTEM"}`), authenticated strictly using the `$ANTIGRAVITY_CSRF_TOKEN` that Antigravity injects into the sidecar environment.

Everything stays local to the Antigravity sidecar runtime (no OAuth credential extraction and no external proxying). Because `exa.language_server_pb` is an internal language-server RPC, a future Antigravity release could change its schema. If an update ever breaks compaction dispatch, the circuit breaker trips on the first unverified attempt and stops further triggers.

## Installation

### Antigravity plugin (recommended)

Because the sidecar uses only Python's standard library, installing it as an Antigravity plugin requires no virtualenv or package installation.

```bash
# Validate the plugin directly against GitHub
agy plugin validate --strict https://github.com/cuevasclemente/agy-auto-compact

# Clone and install locally
git clone https://github.com/cuevasclemente/agy-auto-compact.git
agy plugin install ./agy-auto-compact
```

The plugin bundles both the background sidecar (`sidecars/auto-compact/sidecar.json`) and a companion skill (`skills/auto-compact/SKILL.md`) for checking stats, running dry-runs, and resetting the circuit breaker from inside Antigravity.

### Standalone sidecar

If you prefer to manage the sidecar outside the plugin system, create `~/.gemini/config/sidecars/auto-compact/sidecar.json`:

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

## CLI commands

```bash
# Measure local cache-decay curves and inspect compaction telemetry + breaker state
python3 bin/agy-auto-compact stats

# Run one dry-run evaluation pass (requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN)
python3 bin/agy-auto-compact once --dry-run

# Test live compaction on a single canary conversation
python3 bin/agy-auto-compact once --only-conversation-id <conversation-id>

# Clear a tripped circuit breaker after inspecting the cause
python3 bin/agy-auto-compact reset-breaker
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTO_COMPACT_IDLE_MINUTES` | `25` | Baseline idle minutes before compacting |
| `AUTO_COMPACT_MODEL_IDLE_MINUTES` | *(unset)* | Comma-separated `prefix:minutes` overrides (longest prefix wins) |
| `AUTO_COMPACT_MIN_TOKENS` | `40000` | Minimum active context tokens required to compact |
| `AUTO_COMPACT_MAX_AGE_HOURS` | `2.0` | Maximum idle age in hours to avoid compacting already-cold sessions |
| `AUTO_COMPACT_POLL_SECONDS` | `60` | Polling interval in `run` mode |
| `AUTO_COMPACT_DRY_RUN` | `0` | Set `1` to evaluate eligibility without triggering compaction |
| `AUTO_COMPACT_ONLY_CONVERSATION_ID` | *(unset)* | Optional canary filter restricting triggers to one conversation ID |
| `AUTO_COMPACT_AUTO_DISCOVER_SIDECARS` | `1` | Automatically skip prompts matching installed scheduled sidecar manifests |
| `AUTO_COMPACT_SKIP_MARKERS` | *(unset)* | Optional comma/newline-separated extra prompt substrings to skip |
| `AUTO_COMPACT_SKIP_MARKERS_FILE` | *(unset)* | Optional newline-delimited file of extra prompt substrings to skip |
| `AUTO_COMPACT_STATE_DIR` | `~/.local/state/agy-auto-compact` | Directory for `state.json` and `cache_stats.jsonl` |

## Development and tests

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
