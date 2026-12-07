# Local Hermes Self-Improvement Hardening Bundle

> **Local-only branch (`local/hermes-self-improvement-hardening`) — do not open an upstream PR.**
>
> None of these files modify T3 Code's source tree; they live isolated under
> `local/hermes-self-improvement/` so this branch rebases cleanly onto `upstream/main`
> with zero conflicts and preserves a documented, reproducible snapshot of the
> cross-harness Hermes self-improvement setup.
>
> Personal bounded memory (`memory/MEMORY.md`, `memory/USER.md`) and runtime
> telemetry (`state/*.json`) are intentionally excluded via `.gitignore` and are
> never overwritten by `apply.py`.

## Live Harness Map

| Harness | Live Location | Mode |
|---|---|---|
| Shared core & Antigravity plugin | `~/.gemini/config/plugins/hermes-self-improvement/` | `SessionStart` + `Stop` hooks via `hooks.json` |
| T3 Code managed Antigravity profile | `~/.t3/userdata/providers/antigravity/<hash>/config/plugins` | Symlink to `~/.gemini/config/plugins` |
| Claude Code (standalone + T3 Code) | `~/.claude/settings.json` | Calls `scripts/hook_claude_codex_session_start.py` & `scripts/hook_claude_codex_stop_review.py` |
| Codex (standalone + T3 Code) | `~/.codex/hooks.json` | Calls `scripts/hook_claude_codex_session_start.py` & `scripts/hook_claude_codex_stop_review.py` |
| OpenCode (standalone + T3 Code) | `~/.config/opencode/plugins/hermes-self-improvement.js` | V2/V1 plugin calling `scripts/self_improvement_core.py` |
| Pi (standalone + T3 Code) | `~/.pi/agent/extensions/hermes-self-improvement.ts` | Extension calling `scripts/self_improvement_core.py` |

## Documented Hardening Changes

All changes below were audited against T3 Code's orchestration v2 state schema
(`~/.t3/userdata/statev2.sqlite`) and verified across all 5 harnesses:

1. **Delegated child / workflow / `outputSchema` / scheduled-run guard**
   (`plugin/scripts/self_improvement_core.py`: `inspect_t3_thread_state()`):
   - Skips in-band `Stop` review continuation on delegated child threads
     (`thread:delegated-task:*`, `lineage.relationshipToParent`, `delegatedFrom`,
     `orchestration_v2_projection_subagents.child_thread_id`), workflow threads
     (`workflowRun`), structured-output runs (`outputSchema`), and scheduled runs
     (`scheduledTaskId` / `scheduled-task-message:*`).
   - Prevents the Stop hook from overwriting a delegated child's final report
     with a 1-line Hermes review reply or letting read-only reviewer subagents
     mutate skills, while still recording `SKILL.md` usage telemetry.
2. **Eliminated 10 s Antigravity Stop hook timeouts under HDD load**
   (`self_improvement_core.py`, `hook_stop_review.py`, `hook_claude_codex_stop_review.py`):
   - Replaced unbounded blocking `fcntl.LOCK_EX` with non-blocking
     `LOCK_EX | LOCK_NB` polling bounded to `0.75 s` (`_DEFAULT_LOCK_TIMEOUT_SEC`),
     deferring gracefully on contention.
   - Removed hot-path `os.fsync()` on state JSON writes while keeping atomic
     `mkstemp` + `os.replace`.
   - Added incremental byte-offset JSONL parsing (`state/transcript_cache.json`)
     validated by path, inode, size, and 64-byte header token, keeping partial
     unflushed tail lines intact until newline-terminated.
3. **Authoritative T3 waiting-state detection**
   (`self_improvement_core.py`: `inspect_t3_thread_state()` & `_run_has_blocked_thread_wait()`):
   - Opens `~/.t3/userdata/statev2.sqlite` read-only (`mode=ro` + `PRAGMA query_only = ON`,
     `0.5 s` timeout) and **fails closed** (`pending=True, reason="sqlite_busy"`) inside
     T3-managed sessions so reviews never fire mid-wait under WAL load.
   - Defers review without advancing `review_state.json` watermarks whenever any of
     the following are active:
     - pending mid-turn steers (`orchestration_v2_projection_turn_items` `type='user_message' AND status='pending'`),
     - `queued`, `preparing`, or `starting` runs,
     - active `blockedOnThreadWait` derived from running/waiting `dynamic_tool` items
       (`t3_thread_wait` or `delegate_task` with `mode == "wait"`),
     - pending `orchestration_v2_projection_runtime_requests` (approvals, questions, dynamic tools),
     - active or undelivered (`completionDelivery.state` in `pending`/`claimed`) child subagents,
     - active non-dismissed PR watches (`watch != null` and `source != "stack-dismissed"`),
     - awaited / `subagent` / `background_task` entries in `pendingBackgroundTasks`
       (ignoring unawaited daemons).
4. **OpenCode T3 DB coverage & V1 memory snapshot isolation**
   (`self_improvement_core.py`: `_lookup_thread_id_by_native_session()`, `harnesses/opencode/hermes-self-improvement.js`):
   - Resolves `thread_id` from `orchestration_v2_projection_run_attempts` via
     `nativeThreadId` when `T3CODE_THREAD_ID` is unset, giving OpenCode full
     authoritative T3 DB checks.
   - Keys OpenCode V1 frozen session-start memory by session ID instead of a
     single shared `__v1__` key.
5. **Cross-format PR watch/unwatch & standalone fallback**
   (`self_improvement_core.py`, `hook_stop_review.py`, `hook_claude_codex_stop_review.py`,
   `harnesses/opencode/hermes-self-improvement.js`, `harnesses/pi/hermes-self-improvement.ts`):
   - Normalizes PR watch keys across URL (`https://.../owner/repo/pull/N`) and
     `{ repository, number }` forms so `unwatch_pull_request` clears watches
     registered in either format.
   - Preserves native async background tracking for standalone Claude Code
     (`Agent`/`Task`/`Bash` `run_in_background`, `TaskStop`, `<task-notification>`,
     `ScheduleWakeup`), Codex (`spawn_agent`/`wait`/`close_agent`), OpenCode, and Pi.

## Usage (fish-safe one-liners)

Verify live files, hooks, and T3 Antigravity symlink match this worktree:

```fish
python3 /home/frontstreet/dev/t3code-hermes-hardening/local/hermes-self-improvement/apply.py --check
```

Preview what applying this bundle would touch:

```fish
python3 /home/frontstreet/dev/t3code-hermes-hardening/local/hermes-self-improvement/apply.py --dry-run --wire-hooks --link-t3-antigravity
```

Apply the bundle to `$HOME` (preserves `memory/` and `state/`; backs up modified JSON configs to `.bak`):

```fish
python3 /home/frontstreet/dev/t3code-hermes-hardening/local/hermes-self-improvement/apply.py --apply --wire-hooks --link-t3-antigravity
```

After making future edits to the live hooks, pull them back into this worktree before committing:

```fish
python3 /home/frontstreet/dev/t3code-hermes-hardening/local/hermes-self-improvement/apply.py --sync-from-live
```

Keep this worktree rebased cleanly on future `upstream/main`:

```fish
git -C /home/frontstreet/dev/t3code-hermes-hardening fetch upstream
git -C /home/frontstreet/dev/t3code-hermes-hardening rebase upstream/main
```

## Attribution

- `Authored-by: Gemini 4 Neon (Xhigh) through T3 Code Nightly (0.1.15-nightly.20261206.5825) via Antigravity (1.5.25)`
- `Reviewed-by: Claude Opus 5.5 (Xhigh) through T3 Code Nightly (0.1.15-nightly.20261206.5825) via Claude Code (2.1.337)`
