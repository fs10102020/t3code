#!/usr/bin/env python3
"""Shared file-locked core for Hermes-style self-improvement across all T3 harnesses.

Used by:
- Antigravity (standalone + T3 Code managed profile): hook_session_start.py, hook_stop_review.py
- Claude Code (standalone + T3 Code): hook_claude_codex_session_start.py, hook_claude_codex_stop_review.py
- Codex (standalone + T3 Code): hook_claude_codex_session_start.py, hook_claude_codex_stop_review.py
- OpenCode (standalone + T3 Code): ~/.config/opencode/plugins/hermes-self-improvement.js
- Pi (standalone + T3 Code): ~/.pi/agent/extensions/hermes-self-improvement.ts

All writes to state/skill_usage.json and state/review_state.json use fcntl.flock +
atomic os.replace so concurrent T3 threads across different harnesses never race.
Never writes to ~/.hermes/memories/ (Hermes single-writer isolation invariant).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent
_ENV_STATE_DIR = os.environ.get("HERMES_SELF_IMPROVEMENT_STATE_DIR", "").strip()
STATE_DIR = Path(_ENV_STATE_DIR) if _ENV_STATE_DIR else (PLUGIN_ROOT / "state")
REVIEW_STATE_PATH = STATE_DIR / "review_state.json"
SKILL_USAGE_PATH = STATE_DIR / "skill_usage.json"
TRANSCRIPT_CACHE_PATH = STATE_DIR / "transcript_cache.json"

sys.path.insert(0, str(SCRIPTS_DIR))
from memory_store import MemoryStore, load_config  # noqa: E402

SKILL_PATH_RE = re.compile(r"/skills/([a-z0-9][a-z0-9_-]*)/SKILL\.md$")
SKILLS_WRITE_RE = re.compile(
    r"/(?:config|plugins/[^/]+|\.agents|\.claude|\.hermes|\.config/opencode)/skills/[a-z0-9][a-z0-9_-]*/"
)
DELEGATE_WAKEUP_RE = re.compile(
    r"Delegated task\s+(\S+).*?\[(completed|failed|cancelled|canceled|interrupted)\]",
    re.IGNORECASE,
)
PR_WATCH_STOPPED_RE = re.compile(
    r"T3 Code stopped watching pull request\s+#(\d+)\s+\(([^)]+)\)",
    re.IGNORECASE,
)
_PR_URL_RE = re.compile(r"https?://[^/\s]+/([^/\s]+/[^/\s]+)/(?:pull|merge_requests)/(\d+)", re.IGNORECASE)
_TERMINAL_SUBAGENT_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "canceled", "interrupted", "rolled_back", "idle"}
)
_PENDING_RUN_STATUSES = frozenset({"queued", "preparing", "starting"})
_EXECUTION_TURN_ITEM_TYPES = frozenset(
    {
        "command_execution",
        "dynamic_tool",
        "subagent",
        "file_change",
        "file_search",
        "web_search",
        "compaction",
    }
)
_ACTIVE_DELEGATE_STATUSES = frozenset({"starting", "running", "queued", "pending"})
_ACTIVE_DELEGATE_WORK_STATES = frozenset({"working", "waiting_for_children"})
_TERMINAL_DELEGATE_STATUSES = frozenset({"completed", "failed", "cancelled", "canceled", "interrupted"})
_DEFAULT_LOCK_TIMEOUT_SEC = 0.75
_SQLITE_READ_TIMEOUT_SEC = 0.5


def _is_missing_schema_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg or "no such column" in msg


def _safe_fetchall(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if _is_missing_schema_error(exc):
            return []
        raise


def _safe_fetchone(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
    try:
        return conn.execute(sql, params).fetchone()
    except sqlite3.OperationalError as exc:
        if _is_missing_schema_error(exc):
            return None
        raise


def _resolve_t3_mcp_tool_name(raw_name: Any) -> str:
    """Normalize MCP-prefixed T3 tool names (e.g. t3-code.delegate_task, mcp_t3-code_t3_thread_wait)."""
    if not isinstance(raw_name, str):
        return ""
    name = raw_name.strip().lower()
    if not name:
        return ""
    for candidate in ("t3_thread_wait", "delegate_task"):
        if name == candidate or name.endswith("." + candidate) or name.endswith("_" + candidate) or name.endswith("/" + candidate):
            return candidate
    return name


def _run_has_blocked_thread_wait(conn: sqlite3.Connection, running_run_ids: list[str]) -> bool:
    """Mirror T3 Code's deriveBlockedOnThreadWait over active dynamic_tool turn items."""
    for run_id in running_run_ids:
        rows = _safe_fetchall(
            conn,
            "SELECT type, status, payload_json FROM orchestration_v2_projection_turn_items "
            "WHERE run_id = ? AND status IN ('running', 'waiting')",
            (run_id,),
        )
        if not rows:
            continue
        has_wait = False
        has_other_exec = False
        for item_type, _status, payload_raw in rows:
            itype = str(item_type or "")
            if itype not in _EXECUTION_TURN_ITEM_TYPES:
                continue
            payload: dict[str, Any] = {}
            if payload_raw:
                try:
                    parsed = json.loads(payload_raw)
                    if isinstance(parsed, dict):
                        payload = parsed
                except Exception:
                    payload = {}
            if itype == "subagent" and payload.get("origin") == "app_owned":
                continue
            if itype != "dynamic_tool":
                has_other_exec = True
                break
            tool_id = _resolve_t3_mcp_tool_name(payload.get("toolName"))
            tool_input = payload.get("input")
            is_wait_tool = tool_id == "t3_thread_wait" or (
                tool_id == "delegate_task"
                and isinstance(tool_input, dict)
                and tool_input.get("mode") == "wait"
            )
            if not is_wait_tool:
                has_other_exec = True
                break
            has_wait = True
        if has_wait and not has_other_exec:
            return True
    return False


def _lookup_thread_id_by_native_session(
    conn: sqlite3.Connection,
    native_session_id: str,
    provider: str | None = None,
) -> str:
    """Resolve a T3 thread_id from orchestration_v2_projection_run_attempts.nativeThreadId."""
    sid = native_session_id.strip()
    if not sid:
        return ""
    if provider == "pi":
        row = _safe_fetchone(
            conn,
            "SELECT thread_id FROM orchestration_v2_projection_run_attempts "
            "WHERE provider = 'pi' AND ("
            "  json_extract(payload_json, '$.nativeThreadId') = ? "
            "  OR json_extract(payload_json, '$.nativeThreadId') LIKE ?"
            ") ORDER BY rowid DESC LIMIT 1",
            (sid, f"%_{sid}.jsonl"),
        )
    elif provider:
        row = _safe_fetchone(
            conn,
            "SELECT thread_id FROM orchestration_v2_projection_run_attempts "
            "WHERE provider = ? AND json_extract(payload_json, '$.nativeThreadId') = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (provider, sid),
        )
    else:
        row = _safe_fetchone(
            conn,
            "SELECT thread_id FROM orchestration_v2_projection_run_attempts "
            "WHERE json_extract(payload_json, '$.nativeThreadId') = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (sid,),
        )
    if row and row[0]:
        return str(row[0]).strip()
    return ""


def inspect_t3_thread_state(
    thread_id: str | None = None,
    db_path: Path | None = None,
    native_session_id: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of T3 Code's statev2.sqlite for pending work and in-band review safety.

    Returns dict with keys:
      - authoritative (bool): whether statev2.sqlite (or thread_id prefix) gave an authoritative verdict
      - pending (bool): thread has pending work (defer review without advancing watermarks)
      - skip_inband_review (bool): thread/run must NOT run an in-band Stop review (delegated child,
        workflow member, outputSchema run, scheduled run) — record skill usage only
      - reason (str): short machine-readable reason
      - thread_id (str): resolved T3 thread_id if any

    Inside a T3-managed session (T3CODE_THREAD_ID set or resolved from statev2.sqlite), SQLite
    lock/busy errors fail CLOSED (pending=True) so reviews never fire mid-wait under WAL load.
    """
    tid = (thread_id if thread_id is not None else os.environ.get("T3CODE_THREAD_ID", "")).strip()
    t3_env_known = bool(tid)

    # Fast-path delegated child threads even before opening SQLite.
    if tid.startswith("thread:delegated-task:"):
        return {
            "authoritative": True,
            "pending": False,
            "skip_inband_review": True,
            "reason": "delegated_child_thread",
            "thread_id": tid,
        }

    if db_path is None:
        env_db = os.environ.get("T3_STATE_DB", "").strip()
        db_path = Path(env_db) if env_db else (Path.home() / ".t3" / "userdata" / "statev2.sqlite")
    if not db_path.is_file():
        return {
            "authoritative": False,
            "pending": False,
            "skip_inband_review": False,
            "reason": "no_db",
            "thread_id": tid,
        }

    if not tid and not (native_session_id and native_session_id.strip()):
        return {
            "authoritative": False,
            "pending": False,
            "skip_inband_review": False,
            "reason": "no_thread_id",
            "thread_id": "",
        }

    uri = f"file:{db_path}?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_READ_TIMEOUT_SEC)) as conn:
            conn.execute("PRAGMA query_only = ON")

            if not tid and native_session_id:
                tid = _lookup_thread_id_by_native_session(conn, native_session_id, provider=provider)
                if not tid:
                    return {
                        "authoritative": False,
                        "pending": False,
                        "skip_inband_review": False,
                        "reason": "standalone",
                        "thread_id": "",
                    }
                if tid.startswith("thread:delegated-task:"):
                    return {
                        "authoritative": True,
                        "pending": False,
                        "skip_inband_review": True,
                        "reason": "delegated_child_thread",
                        "thread_id": tid,
                    }

            row = _safe_fetchone(
                conn,
                "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ? LIMIT 1",
                (tid,),
            )
            if row is None:
                return {
                    "authoritative": False,
                    "pending": False,
                    "skip_inband_review": False,
                    "reason": "thread_not_found",
                    "thread_id": tid,
                }

            try:
                thread_payload = json.loads(row[0]) if row[0] else {}
            except Exception:
                thread_payload = {}

            if isinstance(thread_payload, dict):
                lineage = thread_payload.get("lineage")
                if isinstance(lineage, dict) and lineage.get("relationshipToParent") in (
                    "subagent",
                    "workflow_member",
                ):
                    return {
                        "authoritative": True,
                        "pending": False,
                        "skip_inband_review": True,
                        "reason": "subagent_thread",
                        "thread_id": tid,
                    }
                if thread_payload.get("delegatedFrom") is not None:
                    return {
                        "authoritative": True,
                        "pending": False,
                        "skip_inband_review": True,
                        "reason": "delegated_thread",
                        "thread_id": tid,
                    }
                if thread_payload.get("workflowRun") is not None:
                    return {
                        "authoritative": True,
                        "pending": False,
                        "skip_inband_review": True,
                        "reason": "workflow_thread",
                        "thread_id": tid,
                    }

            # Fallback child check via subagents projection table.
            child_row = _safe_fetchone(
                conn,
                "SELECT 1 FROM orchestration_v2_projection_subagents WHERE child_thread_id = ? LIMIT 1",
                (tid,),
            )
            if child_row is not None:
                return {
                    "authoritative": True,
                    "pending": False,
                    "skip_inband_review": True,
                    "reason": "subagent_child_row",
                    "thread_id": tid,
                }

            # Inspect runs: skip structured-output/scheduled runs; defer on queued/preparing/starting runs.
            run_rows = _safe_fetchall(
                conn,
                "SELECT run_id, status, payload_json FROM orchestration_v2_projection_runs "
                "WHERE thread_id = ? ORDER BY ordinal DESC",
                (tid,),
            )
            if not run_rows:
                # Minimal test schemas may omit ordinal or payload_json.
                minimal_runs = _safe_fetchall(
                    conn,
                    "SELECT run_id, status FROM orchestration_v2_projection_runs WHERE thread_id = ?",
                    (tid,),
                )
                run_rows = [(r[0], r[1], None) for r in minimal_runs]

            running_run_ids: list[str] = []
            latest_checked = False
            for run_id, status, rpayload_raw in run_rows:
                st = str(status or "").lower()
                if st in _PENDING_RUN_STATUSES:
                    return {
                        "authoritative": True,
                        "pending": True,
                        "skip_inband_review": False,
                        "reason": f"run_{st}",
                        "thread_id": tid,
                    }
                if st == "running" and run_id:
                    running_run_ids.append(str(run_id))
                if not latest_checked or st == "running":
                    latest_checked = True
                    if rpayload_raw:
                        try:
                            rp = json.loads(rpayload_raw)
                        except Exception:
                            rp = None
                        if isinstance(rp, dict):
                            if rp.get("outputSchema") is not None:
                                return {
                                    "authoritative": True,
                                    "pending": False,
                                    "skip_inband_review": True,
                                    "reason": "output_schema_run",
                                    "thread_id": tid,
                                }
                            if rp.get("scheduledTaskId") is not None or str(
                                rp.get("userMessageId") or ""
                            ).startswith("scheduled-task-message:"):
                                return {
                                    "authoritative": True,
                                    "pending": False,
                                    "skip_inband_review": True,
                                    "reason": "scheduled_run",
                                    "thread_id": tid,
                                }

            # Backwards-compatible payload flag + active PR watches.
            if isinstance(thread_payload, dict):
                if thread_payload.get("blockedOnThreadWait") is True:
                    return {
                        "authoritative": True,
                        "pending": True,
                        "skip_inband_review": False,
                        "reason": "blocked_on_thread_wait",
                        "thread_id": tid,
                    }
                for pr in thread_payload.get("pullRequests") or ():
                    if (
                        isinstance(pr, dict)
                        and pr.get("watch") is not None
                        and pr.get("source") != "stack-dismissed"
                    ):
                        return {
                            "authoritative": True,
                            "pending": True,
                            "skip_inband_review": False,
                            "reason": "pr_watch",
                            "thread_id": tid,
                        }

            # Pending mid-turn steers on this thread.
            pending_steer = _safe_fetchone(
                conn,
                "SELECT 1 FROM orchestration_v2_projection_turn_items "
                "WHERE thread_id = ? AND type = 'user_message' AND status = 'pending' LIMIT 1",
                (tid,),
            )
            if pending_steer is not None:
                return {
                    "authoritative": True,
                    "pending": True,
                    "skip_inband_review": False,
                    "reason": "pending_steer",
                    "thread_id": tid,
                }

            # Real blockedOnThreadWait derived from active running/waiting dynamic_tool items.
            if running_run_ids and _run_has_blocked_thread_wait(conn, running_run_ids):
                return {
                    "authoritative": True,
                    "pending": True,
                    "skip_inband_review": False,
                    "reason": "blocked_on_thread_wait",
                    "thread_id": tid,
                }

            # Pending runtime requests (approvals, user input questions, dynamic tool calls).
            pending_req = _safe_fetchone(
                conn,
                "SELECT 1 FROM orchestration_v2_projection_runtime_requests "
                "WHERE thread_id = ? AND status = 'pending' LIMIT 1",
                (tid,),
            )
            if pending_req is not None:
                return {
                    "authoritative": True,
                    "pending": True,
                    "skip_inband_review": False,
                    "reason": "pending_runtime_request",
                    "thread_id": tid,
                }

            # Active or undelivered child subagents.
            for status, payload_raw in _safe_fetchall(
                conn,
                "SELECT status, payload_json FROM orchestration_v2_projection_subagents WHERE thread_id = ?",
                (tid,),
            ):
                st = str(status or "").lower()
                if st not in _TERMINAL_SUBAGENT_STATUSES:
                    return {
                        "authoritative": True,
                        "pending": True,
                        "skip_inband_review": False,
                        "reason": "active_subagent",
                        "thread_id": tid,
                    }
                if st != "idle" and payload_raw:
                    try:
                        sp = json.loads(payload_raw)
                    except Exception:
                        sp = None
                    if isinstance(sp, dict):
                        delivery = (sp.get("completionDelivery") or {}).get("state")
                        if delivery in ("pending", "claimed"):
                            return {
                                "authoritative": True,
                                "pending": True,
                                "skip_inband_review": False,
                                "reason": "undelivered_subagent",
                                "thread_id": tid,
                            }

            # Awaited / subagent / background_task pendingBackgroundTasks.
            for (pt_raw,) in _safe_fetchall(
                conn,
                "SELECT payload_json FROM orchestration_v2_projection_provider_threads WHERE thread_id = ?",
                (tid,),
            ):
                if not pt_raw or "pendingBackgroundTasks" not in pt_raw:
                    continue
                try:
                    pt = json.loads(pt_raw)
                except Exception:
                    continue
                if not isinstance(pt, dict):
                    continue
                for task in pt.get("pendingBackgroundTasks") or ():
                    if isinstance(task, dict) and (
                        task.get("awaited") is True
                        or task.get("kind") in ("subagent", "background_task")
                    ):
                        return {
                            "authoritative": True,
                            "pending": True,
                            "skip_inband_review": False,
                            "reason": "pending_background_task",
                            "thread_id": tid,
                        }

            return {
                "authoritative": True,
                "pending": False,
                "skip_inband_review": False,
                "reason": "settled",
                "thread_id": tid,
            }
    except sqlite3.OperationalError:
        # Inside a known T3-managed thread, fail CLOSED on SQLite lock/busy so we defer safely.
        if t3_env_known or tid:
            return {
                "authoritative": True,
                "pending": True,
                "skip_inband_review": False,
                "reason": "sqlite_busy",
                "thread_id": tid,
            }
        return {
            "authoritative": False,
            "pending": False,
            "skip_inband_review": False,
            "reason": "sqlite_error",
            "thread_id": "",
        }
    except Exception:
        if t3_env_known or tid:
            return {
                "authoritative": True,
                "pending": True,
                "skip_inband_review": False,
                "reason": "sqlite_error",
                "thread_id": tid,
            }
        return {
            "authoritative": False,
            "pending": False,
            "skip_inband_review": False,
            "reason": "error",
            "thread_id": "",
        }


def has_pending_t3_followups(
    thread_id: str | None = None,
    db_path: Path | None = None,
    native_session_id: str | None = None,
    provider: str | None = None,
) -> tuple[bool, bool]:
    """Backwards-compatible wrapper returning (db_authoritative, should_defer_or_skip)."""
    st = inspect_t3_thread_state(
        thread_id=thread_id,
        db_path=db_path,
        native_session_id=native_session_id,
        provider=provider,
    )
    return (bool(st["authoritative"]), bool(st["pending"] or st["skip_inband_review"]))


def parse_json_from_tool_output(text: str) -> dict[str, Any] | None:
    """Extract the first JSON dict from raw tool output (tolerates timestamp/header prefixes)."""
    if not isinstance(text, str) or "{" not in text:
        return None
    s = text.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return None


def _normalize_pr_url(url: str) -> str:
    cleaned = url.strip().strip('"')
    m = _PR_URL_RE.search(cleaned)
    if m:
        return f"{m.group(1).lower()}#{m.group(2)}"
    return cleaned


def pr_watch_key(args: dict[str, Any] | None, parsed: dict[str, Any] | None = None) -> str:
    for source in (parsed, args):
        if not isinstance(source, dict):
            continue
        url = str(source.get("url") or "").strip().strip('"')
        if url:
            return _normalize_pr_url(url)
        repo = str(source.get("repository") or "").strip().strip('"')
        num = source.get("number")
        if repo and num is not None:
            return f"{repo.lower()}#{str(num).strip().strip(chr(34))}"
    return "__watch__"


def _decode_possible_json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        cur: Any = value.strip()
        for _ in range(2):
            if isinstance(cur, dict):
                return cur
            if not isinstance(cur, str):
                break
            try:
                cur = json.loads(cur)
            except Exception:
                break
        if isinstance(cur, dict):
            return cur
    return {}


def update_t3_pending_from_tool_result(
    tool_name: str,
    tool_args: dict[str, Any] | None,
    result_text: str,
    pending_delegates: set[str],
    pending_pr_watches: set[str],
) -> None:
    """Update fallback pending T3 delegate/watch sets from a completed tool call + result."""
    tlower = tool_name.lower()
    args = tool_args if isinstance(tool_args, dict) else {}
    effective = tlower
    if tlower.endswith("tool_call"):
        inner_name = str(args.get("name") or "").strip().strip('"').lower()
        if inner_name:
            effective = inner_name
            inner_args = _decode_possible_json_dict(args.get("arguments"))
            if inner_args:
                args = inner_args

    parsed = parse_json_from_tool_output(result_text) if result_text else None

    if effective.endswith("delegate_task"):
        if parsed and isinstance(parsed.get("taskId"), str):
            tid = parsed["taskId"].strip()
            status = str(parsed.get("status") or "").lower()
            work_state = str(parsed.get("workState") or "").lower()
            if tid:
                if status in _TERMINAL_DELEGATE_STATUSES or work_state == "result_available":
                    pending_delegates.discard(tid)
                elif (
                    status in _ACTIVE_DELEGATE_STATUSES
                    or work_state in _ACTIVE_DELEGATE_WORK_STATES
                    or (not status and not work_state and str(args.get("mode") or "async").strip('"').lower() != "wait")
                ):
                    pending_delegates.add(tid)
    elif effective.endswith("task_cancel"):
        tid = str(args.get("taskId") or "").strip().strip('"')
        if tid:
            pending_delegates.discard(tid)
    elif effective.endswith("task_status"):
        if parsed and isinstance(parsed.get("taskId"), str):
            tid = parsed["taskId"].strip()
            status = str(parsed.get("status") or "").lower()
            work_state = str(parsed.get("workState") or "").lower()
            if tid and (status in _TERMINAL_DELEGATE_STATUSES or work_state == "result_available"):
                pending_delegates.discard(tid)
    elif effective.endswith("unwatch_pull_request"):
        key = pr_watch_key(args, parsed)
        pending_pr_watches.discard(key)
        pending_pr_watches.discard("__watch__")
    elif effective.endswith("watch_pull_request"):
        if not (parsed and (parsed.get("watching") is False or parsed.get("error"))):
            pending_pr_watches.add(pr_watch_key(args, parsed))


def clear_t3_delegates_from_text(
    text: str,
    pending_delegates: set[str],
    pending_pr_watches: set[str] | None = None,
) -> None:
    if not text:
        return
    if pending_delegates:
        for match in DELEGATE_WAKEUP_RE.finditer(text):
            pending_delegates.discard(match.group(1))
    if pending_pr_watches:
        for match in PR_WATCH_STOPPED_RE.finditer(text):
            pending_pr_watches.discard(_normalize_pr_url(match.group(2)))
            pending_pr_watches.discard("__watch__")


@contextlib.contextmanager
def file_lock(path: Path, timeout: float = _DEFAULT_LOCK_TIMEOUT_SEC) -> Iterator[None]:
    """Bounded non-blocking file lock so Stop hooks never hang past harness timeouts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as fh:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Lock timeout on {lock_path}") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _file_head_token(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read(64).hex()
    except OSError:
        return ""


def load_transcript_cache(
    conv_key: str,
    transcript_path: Path,
    parser_version: int,
) -> tuple[dict[str, Any] | None, os.stat_result | None]:
    """Load cached incremental parse state if path/inode/size/head/version still match."""
    try:
        st = transcript_path.stat()
    except OSError:
        return (None, None)
    if not conv_key:
        return (None, st)
    data = load_json(TRANSCRIPT_CACHE_PATH, {"entries": {}})
    if not isinstance(data, dict):
        return (None, st)
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return (None, st)
    entry = entries.get(conv_key)
    if not isinstance(entry, dict):
        return (None, st)
    if (
        entry.get("v") == parser_version
        and entry.get("path") == str(transcript_path)
        and entry.get("inode") == st.st_ino
        and isinstance(entry.get("offset"), int)
        and 0 <= entry["offset"] <= st.st_size
        and entry.get("head") == _file_head_token(transcript_path)
    ):
        return (entry, st)
    return (None, st)


def save_transcript_cache(conv_key: str, entry: dict[str, Any]) -> None:
    """Persist incremental parse state under a short non-blocking lock (best-effort)."""
    if not conv_key:
        return
    if "head" not in entry and isinstance(entry.get("path"), str):
        entry = {**entry, "head": _file_head_token(Path(entry["path"]))}
    try:
        with file_lock(TRANSCRIPT_CACHE_PATH, timeout=0.4):
            data = load_json(TRANSCRIPT_CACHE_PATH, {"entries": {}})
            if not isinstance(data, dict):
                data = {"entries": {}}
            entries = data.setdefault("entries", {})
            if not isinstance(entries, dict):
                entries = {}
                data["entries"] = entries
            entries[conv_key] = entry
            if len(entries) > 120:
                for old_key in list(entries.keys())[:-120]:
                    entries.pop(old_key, None)
            atomic_write_json(TRANSCRIPT_CACHE_PATH, data)
    except (TimeoutError, OSError):
        return


def read_new_jsonl_lines(transcript_path: Path, start_offset: int) -> tuple[list[str], int]:
    """Read newly appended JSONL lines from start_offset without consuming a partial tail line."""
    offset = max(0, int(start_offset))
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return ([], offset)
    if not chunk:
        return ([], offset)

    lines: list[str] = []
    new_offset = offset
    for raw_line in chunk.splitlines(keepends=True):
        has_nl = raw_line.endswith(b"\n")
        text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if has_nl:
            lines.append(text)
            new_offset += len(raw_line)
        else:
            stripped = text.strip()
            if not stripped:
                new_offset += len(raw_line)
            else:
                try:
                    json.loads(stripped)
                except Exception:
                    # Incomplete tail line mid-flush: leave offset before it for next Stop.
                    break
                lines.append(text)
                new_offset += len(raw_line)
    return (lines, new_offset)


def render_frozen_memory_message() -> str:
    store = MemoryStore()
    block = store.render_prompt_block().strip()
    if not block:
        return ""
    mem_cli = SCRIPTS_DIR / "memory_store.py"
    return (
        "[Hermes Self-Improvement — Frozen Session-Start Memory Snapshot]\n"
        "Loaded once at session start (prefix-cache stable). Mid-session updates persist to disk for the next session.\n"
        f"Update via: python3 {mem_cli} <add|patch|remove|batch> --target <memory|user> ...\n\n"
        f"{block}"
    )


def record_skill_usage(conv_key: str, loaded_skills: set[str] | list[str]) -> None:
    names = sorted({str(s).strip() for s in loaded_skills if str(s).strip()})
    if not names or not conv_key:
        return
    try:
        with file_lock(SKILL_USAGE_PATH):
            usage = load_json(SKILL_USAGE_PATH, {"skills": {}, "seen_sessions": {}})
            if not isinstance(usage, dict):
                usage = {"skills": {}, "seen_sessions": {}}
            skills_map = usage.setdefault("skills", {})
            seen_map = usage.setdefault("seen_sessions", {})
            seen_for_conv = set(seen_map.get(conv_key, []))
            now_iso = datetime.now(timezone.utc).isoformat()
            changed = False

            for name in names:
                rec = skills_map.setdefault(
                    name,
                    {
                        "use_count": 0,
                        "created_at": now_iso,
                        "last_activity_at": None,
                        "state": "active",
                        "pinned": False,
                        "locked": False,
                    },
                )
                if name not in seen_for_conv:
                    rec["use_count"] = int(rec.get("use_count", 0)) + 1
                    rec["last_activity_at"] = now_iso
                    if rec.get("state") == "stale":
                        rec["state"] = "active"
                    seen_for_conv.add(name)
                    changed = True

            if changed:
                seen_map[conv_key] = sorted(seen_for_conv)
                if len(seen_map) > 300:
                    for stale_key in list(seen_map.keys())[:-300]:
                        seen_map.pop(stale_key, None)
                atomic_write_json(SKILL_USAGE_PATH, usage)
    except (TimeoutError, OSError):
        return


def build_review_prompt(
    skill_due: bool,
    memory_due: bool,
    loaded_skills: set[str] | list[str],
    skills_dir: str = "~/.gemini/config/skills/",
) -> str:
    mem_cli = SCRIPTS_DIR / "memory_store.py"
    curator_cli = SCRIPTS_DIR / "skill_curator.py"
    lines = [
        "[Hermes Self-Improvement Review — Auto-triggered by turn/tool cadence]",
        "Briefly review this session for durable lessons before finishing. Keep your final reply ultra-short (1 line if saved, or simply confirm done if nothing is worth saving).",
    ]
    if skill_due:
        loaded_str = ", ".join(sorted(set(loaded_skills))) if loaded_skills else "none"
        lines.extend([
            f"• Skills review DUE (skills loaded this session: {loaded_str}):",
            "  Look for: user style/workflow corrections, non-trivial techniques/workarounds, or outdated/missing steps in loaded skills.",
            f"  Preference order: (1) patch a loaded skill (read it first), (2) patch an existing class-level umbrella skill in {skills_dir}, (3) add/extend a topical references/<topic>.md or scripts/ file with a pointer in SKILL.md, (4) create a new class-level umbrella only if no class fits (<=60-char description ending in '.', <=24 KB SKILL.md). After editing, lint with `python3 {curator_cli} lint --all` and propagate updates across harnesses per `harness-skill-sync`.",
        ])
    if memory_due:
        lines.extend([
            f"• Bounded memory review DUE (CLI: python3 {mem_cli} <add|patch|remove|batch> --target <memory|user> ...):",
            "  Pick ONE store per fact (never both): target='user' (USER.md, 1,375 chars) for standing user preferences/style; target='memory' (MEMORY.md, 2,200 chars) for cross-cutting environment facts. Declarative grounded facts only; consolidate/remove if full. Never write to ~/.hermes/memories/.",
        ])
    lines.append(
        "• Do NOT capture: transient setup errors, missing binaries, negative tool refusals ('X doesn't work'), unresolved dead ends, or one-off task narratives. If nothing durable emerged, save nothing and finish immediately."
    )
    return "\n".join(lines)


def evaluate_transcript_review(
    conv_key: str,
    max_step: int,
    user_steps: list[int],
    tool_iter_steps: list[int],
    skill_write_steps: list[int],
    memory_write_steps: list[int],
    loaded_skills: set[str] | list[str],
    skills_dir: str = "~/.gemini/config/skills/",
) -> str | None:
    record_skill_usage(conv_key, loaded_skills)
    cfg = load_config()
    if not cfg.get("auto_review_enabled", True) or not conv_key or max_step < 0:
        return None

    skill_interval = int(cfg.get("skill_nudge_interval", 15))
    mem_interval = int(cfg.get("memory_nudge_interval", 10))

    try:
        with file_lock(REVIEW_STATE_PATH):
            state = load_json(REVIEW_STATE_PATH, {"conversations": {}})
            if not isinstance(state, dict):
                state = {"conversations": {}}
            convs = state.setdefault("conversations", {})
            cstate = convs.setdefault(
                conv_key,
                {"last_reviewed_step": -1, "last_skill_step": -1, "last_memory_step": -1},
            )
            if max_step <= int(cstate.get("last_reviewed_step", -1)):
                return None

            skill_floor = max(int(cstate.get("last_skill_step", -1)), max(skill_write_steps, default=-1))
            mem_floor = max(int(cstate.get("last_memory_step", -1)), max(memory_write_steps, default=-1))

            iters_since_skill = sum(1 for s in tool_iter_steps if s > skill_floor)
            turns_since_memory = sum(1 for s in user_steps if s > mem_floor)

            skill_due = skill_interval > 0 and iters_since_skill >= skill_interval
            memory_due = mem_interval > 0 and turns_since_memory >= mem_interval
            if not (skill_due or memory_due):
                return None

            cstate["last_reviewed_step"] = max_step
            if skill_due:
                cstate["last_skill_step"] = max_step
            if memory_due:
                cstate["last_memory_step"] = max_step
            cstate["updated_at"] = datetime.now(timezone.utc).isoformat()
            if len(convs) > 300:
                for old_key in list(convs.keys())[:-300]:
                    convs.pop(old_key, None)
            atomic_write_json(REVIEW_STATE_PATH, state)
    except (TimeoutError, OSError):
        return None

    return build_review_prompt(skill_due, memory_due, loaded_skills, skills_dir=skills_dir)


def evaluate_counter_review(
    conv_key: str,
    step_marker: int,
    tool_iters_since_skill: int,
    user_turns_since_memory: int,
    loaded_skills: list[str],
    skills_dir: str,
    t3_thread_id: str | None = None,
    native_session_id: str | None = None,
    provider: str | None = None,
    fallback_pending: bool = False,
) -> dict[str, Any]:
    record_skill_usage(conv_key, loaded_skills)
    cfg = load_config()
    if not cfg.get("auto_review_enabled", True) or not conv_key:
        return {"due": False, "skill_due": False, "memory_due": False, "prompt": ""}

    t3_state = inspect_t3_thread_state(
        thread_id=t3_thread_id,
        native_session_id=native_session_id,
        provider=provider,
    )
    if t3_state["skip_inband_review"]:
        return {
            "due": False,
            "skill_due": False,
            "memory_due": False,
            "skipped": True,
            "reason": t3_state["reason"],
            "prompt": "",
        }
    if t3_state["pending"] or (not t3_state["authoritative"] and fallback_pending):
        return {
            "due": False,
            "skill_due": False,
            "memory_due": False,
            "deferred": True,
            "reason": t3_state["reason"] if t3_state["pending"] else "fallback_pending",
            "prompt": "",
        }

    skill_interval = int(cfg.get("skill_nudge_interval", 15))
    mem_interval = int(cfg.get("memory_nudge_interval", 10))
    skill_due = skill_interval > 0 and tool_iters_since_skill >= skill_interval
    memory_due = mem_interval > 0 and user_turns_since_memory >= mem_interval
    if not (skill_due or memory_due):
        return {"due": False, "skill_due": False, "memory_due": False, "prompt": ""}

    try:
        with file_lock(REVIEW_STATE_PATH):
            state = load_json(REVIEW_STATE_PATH, {"conversations": {}})
            if not isinstance(state, dict):
                state = {"conversations": {}}
            convs = state.setdefault("conversations", {})
            cstate = convs.setdefault(
                conv_key,
                {"last_reviewed_step": -1, "last_skill_step": -1, "last_memory_step": -1},
            )
            if step_marker <= int(cstate.get("last_reviewed_step", -1)):
                return {"due": False, "skill_due": False, "memory_due": False, "prompt": ""}
            cstate["last_reviewed_step"] = step_marker
            if skill_due:
                cstate["last_skill_step"] = step_marker
            if memory_due:
                cstate["last_memory_step"] = step_marker
            cstate["updated_at"] = datetime.now(timezone.utc).isoformat()
            if len(convs) > 300:
                for old_key in list(convs.keys())[:-300]:
                    convs.pop(old_key, None)
            atomic_write_json(REVIEW_STATE_PATH, state)
    except (TimeoutError, OSError):
        return {
            "due": False,
            "skill_due": False,
            "memory_due": False,
            "deferred": True,
            "reason": "lock_timeout",
            "prompt": "",
        }

    prompt = build_review_prompt(skill_due, memory_due, loaded_skills, skills_dir=skills_dir)
    return {"due": True, "skill_due": skill_due, "memory_due": memory_due, "prompt": prompt}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared cross-harness Hermes self-improvement helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("render-memory", help="Print frozen session-start memory message")

    p_rec = sub.add_parser("record-skills", help="Record SKILL.md reads into skill_usage.json")
    p_rec.add_argument("--conv", required=True)
    p_rec.add_argument("--skills", nargs="*", default=[])

    p_chk = sub.add_parser("check-review-counters", help="Evaluate counter-based review cadence (JSON on stdin)")
    p_chk.add_argument("--conv", required=True)
    p_chk.add_argument("--step", type=int, required=True)
    p_chk.add_argument("--tool-iters", type=int, required=True)
    p_chk.add_argument("--user-turns", type=int, required=True)
    p_chk.add_argument("--skills-dir", default="~/.agents/skills/")
    p_chk.add_argument("--skills", nargs="*", default=[])
    p_chk.add_argument("--t3-thread-id", default=None)
    p_chk.add_argument("--native-session-id", default=None)
    p_chk.add_argument("--provider", default=None)
    p_chk.add_argument("--fallback-pending", action="store_true")

    p_wait = sub.add_parser("check-t3-waiting", help="Check whether T3 Code thread has pending followups")
    p_wait.add_argument("--t3-thread-id", default=None)
    p_wait.add_argument("--native-session-id", default=None)
    p_wait.add_argument("--provider", default=None)
    p_wait.add_argument("--db", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "render-memory":
        msg = render_frozen_memory_message()
        if msg:
            print(msg)
        return 0
    if args.cmd == "record-skills":
        record_skill_usage(args.conv, args.skills)
        print(json.dumps({"ok": True}))
        return 0
    if args.cmd == "check-t3-waiting":
        st = inspect_t3_thread_state(
            thread_id=args.t3_thread_id,
            db_path=Path(args.db) if args.db else None,
            native_session_id=args.native_session_id,
            provider=args.provider,
        )
        print(json.dumps(st, ensure_ascii=False))
        return 0
    if args.cmd == "check-review-counters":
        res = evaluate_counter_review(
            conv_key=args.conv,
            step_marker=args.step,
            tool_iters_since_skill=args.tool_iters,
            user_turns_since_memory=args.user_turns,
            loaded_skills=args.skills,
            skills_dir=args.skills_dir,
            t3_thread_id=args.t3_thread_id,
            native_session_id=args.native_session_id,
            provider=args.provider,
            fallback_pending=bool(args.fallback_pending),
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
