# Hermes Self-Improvement Plugin for Antigravity

Brings Hermes Agent's self-improvement architecture natively to Antigravity:

- **Frozen Session-Start Bounded Memory (`SessionStart` hook):** Loads `memory/MEMORY.md` (2,200-char cap) and `memory/USER.md` (1,375-char cap) once at session startup with capacity headers, keeping prefix caching intact across turns.
- **Cadenced Post-Turn Reflection (`Stop` hook):** Tracks Hermes's exact review counters (`skill_nudge_interval: 15` tool iterations, `memory_nudge_interval: 10` user turns) by inspecting the conversation transcript only at turn completion (zero per-tool overhead), updates skill usage telemetry, and triggers a single loop-safe review pass when thresholds fire.
- **Safe Bounded Memory CLI (`scripts/memory_store.py`):** Enforces `§` entry delimiters, hard character caps, atomic locked writes, drift protection with `.bak` backups, typography-folded tolerant matching, and prompt-injection scanning.
- **Skill Linter, Curator & Audit Ledger (`scripts/skill_curator.py`):** Structural/convention linting (≤ 60-char description, ≤ 24 KB Antigravity preload cap, dangling links, incident-log detection), usage/staleness tracking (`active → stale → archived`), recoverable archival, content-addressed rollback ledger, full snapshots, pin/lock controls, and cross-harness drift checks against Hermes, `.agents`, and Claude Code.
- **Always-On Operating Rules (`rules/AGENTS.md`):** Directness, verification discipline, three-layer routing (skills first, bounded memory second), and the hard Do-Not-Capture filter.

## Quick Commands

```fish
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py status
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py show
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py lint --all
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py status
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py sync-check
```

Tune thresholds or toggle automatic post-turn review in `config.json`.
