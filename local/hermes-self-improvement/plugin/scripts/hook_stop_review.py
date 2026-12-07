#!/usr/bin/env python3
"""Antigravity Stop hook: Hermes-style review signals + skill usage telemetry.

Runs only when a turn terminates (zero per-tool latency):
1. Parses transcriptPath JSONL to extract read_file hits on SKILL.md files and
   updates state/skill_usage.json (use_count, last_activity_at, reactivating stale skills).
2. Computes Hermes's exact two review counters:
   - tool-calling iterations since last skill edit / skill review (default 15)
   - user turns since last memory write / memory review (default 10)
3. Enforces hard anti-loop and waiting-state guards (continuationActive,
   terminationReason == NO_TOOL_CALL, fullyIdle, T3 Code pending followups in
   statev2.sqlite with transcript fallback, and persisted per-conversation
   last_reviewed_step watermark).
4. When due and truly settled, emits decision="continue" with a focused Hermes reflection prompt.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent

sys.path.insert(0, str(SCRIPTS_DIR))
from self_improvement_core import (  # noqa: E402
    SKILL_PATH_RE as _SKILL_PATH_RE,
    SKILLS_WRITE_RE as _SKILLS_WRITE_RE,
    clear_t3_delegates_from_text,
    evaluate_transcript_review,
    inspect_t3_thread_state,
    load_transcript_cache,
    read_new_jsonl_lines,
    record_skill_usage as _record_skill_usage,
    save_transcript_cache,
    update_t3_pending_from_tool_result,
)

# Pure UI/bookkeeping tools that should not inflate the tool-iteration review counter
_BOOKKEEPING_TOOLS = frozenset({"update_steps", "update_focus", "ask_question"})
_PARSER_VERSION = 1


def _unquote(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            return s.strip('"')
    return s


def _decode_args(raw_args: Any) -> dict[str, Any]:
    if not isinstance(raw_args, dict):
        return {}
    decoded: dict[str, Any] = {}
    for key, val in raw_args.items():
        if isinstance(val, str):
            s = val.strip()
            if s and s[0] in ('"', "{", "[", "t", "f", "n") or (s and (s[0].isdigit() or s[0] == "-")):
                try:
                    decoded[key] = json.loads(s)
                    continue
                except Exception:
                    pass
        decoded[key] = val
    return decoded


def _empty_info() -> dict[str, Any]:
    return {
        "max_step": -1,
        "user_steps": [],
        "tool_iter_steps": [],
        "skill_write_steps": [],
        "memory_write_steps": [],
        "loaded_skills": set(),
        "pending_delegates": set(),
        "pending_pr_watches": set(),
    }


def _parse_transcript(transcript_path: Path, conv_key: str = "") -> dict[str, Any]:
    info = _empty_info()
    if not transcript_path.exists():
        return info

    cache_key = f"agy:{conv_key}" if conv_key else ""
    cached, st = load_transcript_cache(cache_key, transcript_path, _PARSER_VERSION)
    if st is None:
        return info

    start_offset = 0
    line_idx = 0
    pending_tool_queue: list[tuple[str, dict[str, Any]]] = []

    if cached is not None:
        start_offset = int(cached.get("offset", 0))
        line_idx = int(cached.get("line_count", 0))
        info["max_step"] = int(cached.get("max_step", -1))
        info["user_steps"] = list(cached.get("user_steps") or [])
        info["tool_iter_steps"] = list(cached.get("tool_iter_steps") or [])
        info["skill_write_steps"] = list(cached.get("skill_write_steps") or [])
        info["memory_write_steps"] = list(cached.get("memory_write_steps") or [])
        info["loaded_skills"] = set(cached.get("loaded_skills") or [])
        info["pending_delegates"] = set(cached.get("pending_delegates") or [])
        info["pending_pr_watches"] = set(cached.get("pending_pr_watches") or [])
        for item in cached.get("pending_tool_queue") or []:
            if isinstance(item, list) and len(item) == 2 and isinstance(item[1], dict):
                pending_tool_queue.append((str(item[0]), item[1]))
        if start_offset == st.st_size:
            return info

    raw_lines, new_offset = read_new_jsonl_lines(transcript_path, start_offset)

    for offset_idx, line in enumerate(raw_lines):
        idx = line_idx + offset_idx
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        try:
            step_idx = int(rec.get("step_index", idx))
        except (TypeError, ValueError):
            step_idx = idx
        if step_idx > info["max_step"]:
            info["max_step"] = step_idx

        rtype = rec.get("type", "")
        if rtype == "USER_INPUT":
            pending_tool_queue.clear()
            info["user_steps"].append(step_idx)
            clear_t3_delegates_from_text(
                str(rec.get("content") or ""),
                info["pending_delegates"],
                info["pending_pr_watches"],
            )
            continue

        if rtype == "SYSTEM_MESSAGE":
            clear_t3_delegates_from_text(
                str(rec.get("content") or ""),
                info["pending_delegates"],
                info["pending_pr_watches"],
            )
            continue

        if rtype == "GENERIC":
            if pending_tool_queue:
                tname, targs = pending_tool_queue.pop(0)
                update_t3_pending_from_tool_result(
                    tname,
                    targs,
                    str(rec.get("content") or ""),
                    info["pending_delegates"],
                    info["pending_pr_watches"],
                )
            continue

        if rtype == "PLANNER_RESPONSE":
            pending_tool_queue.clear()
            tcs = rec.get("tool_calls") or []
            if not isinstance(tcs, list) or not tcs:
                continue
            substantive = False
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name", ""))
                args = tc.get("args") or {}
                if not isinstance(args, dict):
                    args = {}
                pending_tool_queue.append((tname, _decode_args(args)))
                if tname not in _BOOKKEEPING_TOOLS:
                    substantive = True
                if tname == "read_file":
                    p = _unquote(args.get("Path", ""))
                    m = _SKILL_PATH_RE.search(p)
                    if m:
                        info["loaded_skills"].add(m.group(1))
                elif tname in ("write_file", "edit_file"):
                    p = _unquote(args.get("Path", ""))
                    if _SKILLS_WRITE_RE.search(p):
                        info["skill_write_steps"].append(step_idx)
                    if p.endswith("/memory/MEMORY.md") or p.endswith("/memory/USER.md"):
                        info["memory_write_steps"].append(step_idx)
                elif tname == "run_command":
                    cmd = _unquote(args.get("CommandLine", ""))
                    if "memory_store.py" in cmd and any(
                        tok in cmd for tok in (" add ", " patch ", " remove ", " batch ")
                    ):
                        info["memory_write_steps"].append(step_idx)
                    if "skill_curator.py" in cmd and any(
                        tok in cmd for tok in (" archive ", " restore ", " prune ", " rollback ")
                    ):
                        info["skill_write_steps"].append(step_idx)
            if substantive:
                info["tool_iter_steps"].append(step_idx)

    if cache_key and (cached is None or new_offset != start_offset):
        save_transcript_cache(
            cache_key,
            {
                "v": _PARSER_VERSION,
                "path": str(transcript_path),
                "inode": st.st_ino,
                "offset": new_offset,
                "line_count": line_idx + len(raw_lines),
                "max_step": info["max_step"],
                "user_steps": info["user_steps"],
                "tool_iter_steps": info["tool_iter_steps"],
                "skill_write_steps": info["skill_write_steps"],
                "memory_write_steps": info["memory_write_steps"],
                "loaded_skills": sorted(info["loaded_skills"]),
                "pending_delegates": sorted(info["pending_delegates"]),
                "pending_pr_watches": sorted(info["pending_pr_watches"]),
                "pending_tool_queue": [[n, a] for n, a in pending_tool_queue[-32:]],
            },
        )

    return info


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        print(json.dumps({"decision": "allow"}))
        return 0

    try:
        conv_id = str(payload.get("conversationId") or "")
        transcript_raw = str(payload.get("transcriptPath") or "")
        termination_reason = str(payload.get("terminationReason") or "")
        fully_idle = payload.get("fullyIdle", True)
        continuation_active = bool(payload.get("continuationActive", False))

        info = _parse_transcript(Path(transcript_raw), conv_key=conv_id) if transcript_raw else _empty_info()

        # Always record real skill usage telemetry (cheap, bounded-lock, idempotent)
        _record_skill_usage(conv_id, info["loaded_skills"])

        # Foreground safety & anti-loop guards
        if (
            not conv_id
            or continuation_active
            or termination_reason != "NO_TOOL_CALL"
            or not fully_idle
            or info["max_step"] < 0
        ):
            print(json.dumps({"decision": "allow"}))
            return 0

        # Skip delegated children/workflow/outputSchema/scheduled runs and defer while waiting
        # on T3 Code pending steers, queued/preparing/starting runs, PR watches, subagents, etc.
        # Watermarks in review_state.json stay untouched on defer so review triggers once settled.
        t3_state = inspect_t3_thread_state(native_session_id=conv_id, provider="antigravity")
        if (
            t3_state["skip_inband_review"]
            or t3_state["pending"]
            or (
                not t3_state["authoritative"]
                and (info["pending_delegates"] or info["pending_pr_watches"])
            )
        ):
            print(json.dumps({"decision": "allow"}))
            return 0

        reason = evaluate_transcript_review(
            conv_key=conv_id,
            max_step=info["max_step"],
            user_steps=info["user_steps"],
            tool_iter_steps=info["tool_iter_steps"],
            skill_write_steps=info["skill_write_steps"],
            memory_write_steps=info["memory_write_steps"],
            loaded_skills=info["loaded_skills"],
            skills_dir="~/.gemini/config/skills/",
        )
        if not reason:
            print(json.dumps({"decision": "allow"}))
            return 0

        print(json.dumps({"decision": "continue", "reason": reason}, ensure_ascii=False))
        return 0
    except Exception:
        # Fail open: never wedge or block a turn stop
        print(json.dumps({"decision": "allow"}))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
