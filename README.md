# Auto-Compact Idle Sessions (`agy-auto-compact`)

An Antigravity (`agy`) plugin and sidecar that automatically compacts idle conversations while their prompt cache is still warm. When you come back to a thread later, active context is already trimmed down to ~25k tokens with a short "where we left off" summary waiting at the bottom.

- **Zero dependencies:** pure Python 3.12+ standard library (no virtualenv or `pip install`).
- **Installs as an Antigravity plugin:** bundles both the background sidecar and a companion skill.
- **Measures your own cache curve:** includes a metadata-only `stats` command to calibrate idle timing from your local transcripts.
- **Fail-closed safety:** skips scheduled sidecars, subagents, and already-cold threads, verifies every `CHECKPOINT`, and halts via a circuit breaker if anything stops working.

---

## How it works

`agy-auto-compact` runs as a local Antigravity sidecar, polling every 60 seconds for top-level, non-archived conversations that are currently idle and checking their `transcript.jsonl` metadata. When a session qualifies, it triggers Antigravity's `/compact` command without overriding the model (so compaction stays on the session's active model and hits the warm cache) and asks for a 5–8 bullet handoff summary covering the current goal, completed work and key paths, open decisions or blockers, and the next step.

Every poll cycle enforces the following bounds:

- **Warm-window age cap:** Only conversations idle between `AUTO_COMPACT_IDLE_MINUTES` (default `25m`) and `AUTO_COMPACT_MAX_AGE_HOURS` (default `2h`) qualify. Once a session's cache has already expired, compacting it ahead of time spends fresh uncached tokens on a thread you might never reopen.
- **Minimum context threshold:** Skips anything under `AUTO_COMPACT_MIN_TOKENS` (`40,000` active context tokens).
- **Automatic scheduled-sidecar exclusion:** Skips subagents, archived threads, and automation-tagged conversations (`scheduled`, `automation`, `sidecar`, `cron`, `routine`, `no-auto-compact`). Because Antigravity does not tag scheduled sidecar conversations in `ListConversations`, the daemon also reads your installed sidecar manifests (`~/.gemini/config/sidecars/*/sidecar.json` and plugin sidecars) and skips any conversation whose opening prompt matches a scheduled job. Add extra prompt substrings with `AUTO_COMPACT_SKIP_MARKERS` or `AUTO_COMPACT_SKIP_MARKERS_FILE`.
- **Once per idle pause:** Skips any thread that already has a `CHECKPOINT` step at or after the latest `USER_INPUT` step.
- **Post-trigger verification and circuit breaker:** Waits up to 180s for `RUN_STATE_IDLE`, re-scans `transcript.jsonl` to confirm a new `CHECKPOINT` step appeared, and logs token and cache telemetry to `cache_stats.jsonl`. If no compaction step appears and active context fails to drop, it writes `circuit_breaker_tripped: true` to `state.json` and halts all further triggers until you inspect and run `reset-breaker`.

---

## Why auto-compact?

An active Antigravity session easily grows to 150k–350k tokens once file reads and tool outputs pile up. While you are actively messaging, the model provider keeps a temporary prompt cache (KV cache) warm so follow-up turns read almost all of that prefix at a steep discount.

Step away for a meeting, switch tabs, or close your laptop, and that cache typically expires within 10–45 minutes depending on the model and server load. Reopening the conversation later means:

- paying full uncached prefill on the entire 150k–350k token history on your first turn back, and
- scrolling through old tool calls to remember what finished and what was still open.

Antigravity's built-in `/compact` solves both when you run it before the cache expires: compaction reads the history warm, brings active context down to roughly 20k–30k tokens, and leaves a crisp handoff summary. Most people never remember to run `/compact` before leaving a tab idle.

Other agent harnesses have adopted similar idle-compaction patterns to keep long-running threads cheap to resume, and `agy-auto-compact` brings that workflow to Antigravity as a lightweight local sidecar.

---

## Quick start

### Install as an Antigravity plugin

```bash
# Install directly from GitHub
agy plugin install https://github.com/cuevasclemente/agy-auto-compact

# Optional: validate directly against GitHub first
agy plugin validate --strict https://github.com/cuevasclemente/agy-auto-compact
```

That registers both the background sidecar (`sidecars/auto-compact/sidecar.json`) and a companion skill (`skills/auto-compact/SKILL.md`) for inspecting stats, running dry-runs, or resetting the circuit breaker from inside Antigravity.

### See your own prompt-cache cliff

Prompt-cache TTLs vary by model family and load. Before tweaking thresholds, scan your local transcripts to see where your own cache hit rate drops off:

```bash
python3 scripts/agy-auto-compact stats
```

`stats` reads only timestamps, step types, model names, and token counts from `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl` (it never prints or retains message text) and prints your observed hit rate (`cache_read_tokens / (input_tokens + cache_read_tokens)`) by inter-call gap:

```text
bucket          n   median     mean  warm>=50%   cold<10%
<1m          7708    0.972    0.925      97.9%       0.9%
5-10m         150    0.955    0.639      66.7%      33.3%
20-30m         25    0.956    0.585      60.0%      40.0%
30-45m         27    0.000    0.281      29.6%      70.4%
60-90m         19    0.000    0.099      10.5%      89.5%
4-8h           12    0.000    0.000       0.0%     100.0%
```

In practice, different models also cool down at different speeds (for example, `gemini-4-hydrogen-*` tends to evict much sooner than `gemini-4-neon-*` or `gemini-4-carbon-*`). You can pair a baseline `AUTO_COMPACT_IDLE_MINUTES` with per-model overrides using longest-prefix matching:

```text
AUTO_COMPACT_IDLE_MINUTES="25"
AUTO_COMPACT_MODEL_IDLE_MINUTES="gemini-4-hydrogen:10,gemini-4-neon:15"
```

---

## Under the hood (and compatibility note)

Antigravity's `agentapi send-message --as-user "<id>" "/compact ..."` currently treats `/compact` as plain user text instead of running the system slash command. To produce a real `CHECKPOINT` compaction, `agy-auto-compact` calls the local language server's internal Connect/HTTP JSON endpoint:

```text
POST http://$ANTIGRAVITY_LS_ADDRESS/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage
```

with a structured `SlashCommandScopeItem` (`{"name": "compact", "type": "SLASH_COMMAND_TYPE_SYSTEM"}`), authenticated strictly with the `$ANTIGRAVITY_CSRF_TOKEN` injected into the sidecar's environment.

Everything stays local to the Antigravity sidecar runtime (no OAuth token extraction and no external proxying). Because `exa.language_server_pb` is an internal RPC, a future Antigravity update could change its payload shape; if that happens, the circuit breaker trips on the first unverified run so no other conversations are touched.

---

## Standalone sidecar setup

If you prefer a standalone sidecar instead of installing the plugin, create `~/.gemini/config/sidecars/auto-compact/sidecar.json`:

```json
{
  "command": "python3",
  "args": ["/path/to/agy-auto-compact/scripts/agy-auto-compact", "run"],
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

## CLI reference

```bash
# Empirical cache-decay report, compaction telemetry, and circuit-breaker status
python3 scripts/agy-auto-compact stats

# Single dry-run pass (requires ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN)
python3 scripts/agy-auto-compact once --dry-run

# Live canary test on a single conversation ID
python3 scripts/agy-auto-compact once --only-conversation-id <conversation-id>

# Reset a tripped circuit breaker after inspecting the cause
python3 scripts/agy-auto-compact reset-breaker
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

## Development

```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
