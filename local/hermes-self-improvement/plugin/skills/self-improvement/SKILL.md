---
name: self-improvement
description: Bounded memory, skill curation, linting, and review loop.
version: 1.0.0
author: frontstreet, Antigravity
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [self-improvement, memory, skills, curator, linter, hooks]
    related_skills: [harness-skill-sync, ai-harnesses-ecosystem, workstation-profile]
---

# Self-Improvement Skill

Operational runbook for Antigravity's Hermes-inspired self-improvement engine (`~/.gemini/config/plugins/hermes-self-improvement/`). Covers bounded `MEMORY.md`/`USER.md` updates, cadenced post-turn skill/memory reflection, class-level skill authoring and `/learn`-style distillation, linting, recoverable archival, audit ledger rollback, and cross-harness sync checks.

Architecture comparison with Hermes internals: [references/hermes-lessons.md](./references/hermes-lessons.md).

## When to Use

- Persisting a durable environment fact or user preference into Antigravity's bounded memory (`memory_store.py`).
- Authoring, updating, linting, or consolidating skills in `~/.gemini/config/skills/` after a complex session or user correction.
- Distilling a codebase, doc tree, or multi-step workflow into a lean `SKILL.md` + topical `references/` knowledge-base skill.
- Running skill hygiene: usage status, dry-run staleness prune, snapshot backups, recoverable archival, single-entry rollback, or cross-harness drift checks.
- Tuning or disabling the automatic `SessionStart` / `Stop` self-improvement hooks.
- Don't use for: syncing Hermes skills into Claude/Codex/CommandCode wholesale (use `harness-skill-sync` after checking drift here).

## Prerequisites

- Plugin root: `PLUGIN=~/.gemini/config/plugins/hermes-self-improvement`
- `python3` (stdlib only; uses `PyYAML` when available).
- Memory files live at `$PLUGIN/memory/{MEMORY.md,USER.md}` (isolated from `~/.hermes/memories/`).

## Quick Reference

```bash
# Bounded memory (MEMORY.md 2,200 chars, USER.md 1,375 chars)
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py status
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py show
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py validate
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py add --target memory --content "..."
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py patch --target user --old-text "..." --content "..."
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py batch --target memory --ops-json '[{"action":"remove","old_text":"..."},{"action":"add","content":"..."}]'

# Skill curator, linter, ledger, snapshots, sync-check
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py lint --all
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py status
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py sync-check
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py snapshot --reason "pre-consolidation"
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py prune --dry-run
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py archive <skill> --absorbed-into <umbrella>
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py restore <skill>
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py pin <skill>
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py lock <skill>
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py ledger --limit 20
python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py rollback --list
```

## Procedure

### 1. Decide the Right Storage Layer

1. **Task-specific workflow, pitfall, or style correction for a class of work → Skill (`~/.gemini/config/skills/<name>/SKILL.md`).**
2. **Cross-cutting fact applying to every session regardless of task → Bounded Memory (`memory_store.py`).**
   - `target=user` (`USER.md`): who the user is, preferences, style, timezone, subscriptions.
   - `target=memory` (`MEMORY.md`): environment/host/toolchain/path facts.
   - One fact goes to ONE store, never both. Write declarative facts, never imperative commands.
3. **Anything stale within a week, transient error, unresolved dead end, or negative tool claim → Save nothing.**
Done when the target layer is unambiguous and passes the Do-Not-Capture filter.

### 2. Update a Skill (Hermes Preference Order)

1. **Pick the earliest target that fits:** (a) a skill loaded in this session, (b) an existing class-level umbrella skill, (c) a topical support file under `references/<topic>.md`, `templates/`, or `scripts/` with a one-line pointer in `SKILL.md`, or (d) a new class-level umbrella skill (never a per-session `fix-X` or `debug-Y` name).
2. **Read before write:** call `read_file` on the current `SKILL.md` (and any support file being edited) before modifying it.
3. **Edit in place:** replace wrong wording directly (never append `UPDATE: actually...`); strengthen an existing rule rather than duplicating it; write pitfalls as imperative rule + one clause of *why*; drop PR/issue numbers and dates.
4. **Lint immediately:** run `skill_curator.py lint <name>` and resolve every error (especially `name == dirname` and `<= 24,000 B`) and description warnings (`<= 60` chars ending in `.`).
Done when `skill_curator.py lint <name>` exits 0.

### 3. Distill Large Sources (`/learn`-Style Knowledge-Base Skill)

1. Read the target docs/codebase and extract core mental models, decision rules, commands, and anti-patterns (never copy raw passages verbatim).
2. Write a lean `SKILL.md` (`<= 200` lines, always-on rules + pointer index) and place topical depth into `references/<topic>.md` (one file per topic, never per session).
3. Put deterministic multi-step checks or generators into `scripts/` instead of making future sessions rewrite parsers inline.
4. Run `skill_curator.py lint <name>`. Done when all relative links resolve and `SKILL.md` stays well under 24 KB.

### 4. Run Safe Consolidation & Hygiene

1. Run `skill_curator.py status` and `skill_curator.py lint --all` to inspect candidates and any oversized or stale skills.
2. Run `skill_curator.py prune --dry-run` before mutating anything; pin or lock high-value skills first (`pin` blocks staleness transitions; `lock` marks off-limits to automated edits).
3. Take a snapshot (`skill_curator.py snapshot --reason "before-consolidation"`) before merging overlapping narrow skills into a class-level umbrella.
4. Inspect each source skill as a complete package (`references/`, `templates/`, `scripts/`, `assets/`): re-home needed support files and rewrite relative paths before running `skill_curator.py archive <old> --absorbed-into <umbrella>`.
5. Verify with `skill_curator.py lint --all` and `skill_curator.py sync-check`. Roll back any mistake via `skill_curator.py rollback --entry <id>` or `--id <snapshot>`.
Done when lint exits 0 and ledger records every change.

### 5. Tune or Toggle Hooks

- Edit `$PLUGIN/config.json` to adjust `skill_nudge_interval` (default `15` tool iterations), `memory_nudge_interval` (default `10` user turns), `memory_char_limit` (`2200`), `user_char_limit` (`1375`), or set `"auto_review_enabled": false` to keep session-start memory injection while disabling post-turn `Stop` nudges.
- Toggle the whole plugin on/off via Customizations (`[hermes-self-improvement](customization://hermes-self-improvement)`).

## Pitfalls

- **Never hand-edit `memory/MEMORY.md` or `memory/USER.md` directly** — raw writes skip threat scanning, char limits, `§` delimiters, and locking, and trigger external-drift refusal. Always use `memory_store.py`.
- **Never write to `~/.hermes/memories/` from Antigravity** — concurrent cross-agent writers on Hermes's home corrupt memory state; keep stores isolated per harness.
- **Memory changes do not appear in the current session's prompt** — `SessionStart` injects a frozen snapshot once per session to keep prefix caching intact; updates apply on the next conversation.
- **Never archive into `~/.gemini/config/skills/.archive/`** — keep archived skills inside `$PLUGIN/state/archive/` so flat one-level skill scanners never trip over archive folders.
- **Zero usage (`use_count == 0`) is not proof of staleness** — never prune a recently added skill before `stale_after_days`; its trigger simply may not have occurred yet.
- **Do not flatten a multi-file skill into one `references/` note** — re-home its `scripts/`/`templates/`/`references/` and fix links, or keep it standalone.

## Verification

- [ ] `python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/memory_store.py validate` exits 0 with both stores within budget.
- [ ] `python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py lint --all` exits 0 with 0 errors.
- [ ] `python3 ~/.gemini/config/plugins/hermes-self-improvement/scripts/skill_curator.py sync-check` shows expected Antigravity vs Hermes alignment.
