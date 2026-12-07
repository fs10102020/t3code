#!/usr/bin/env python3
"""Claude Code & Codex Stop hook: Hermes-style cadenced review + skill telemetry.

Supports both transcript formats transparently:
- Claude Code JSONL (~/.claude/projects/.../<session>.jsonl):
  type == 'user' (non-meta), type == 'assistant' with content[].type == 'tool_use'.
- Codex rollout JSONL (~/.codex/sessions/.../rollout-*.jsonl):
  type == 'response_item' with payload.type in ('message', 'function_call', 'custom_tool_call')
  and type == 'event_msg' with payload.type == 'user_message'.

Defers review while waiting on T3 Code pending followups (statev2.sqlite with transcript
fallback) or native background tasks/agents/wakeups so review only triggers once truly settled.
Emits strict flat JSON (`{"decision": "block", "reason": "..."}` or `{}`) so it
passes both Claude Code's Stop hook parser and Codex's strict StopCommandOutputWire.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

from self_improvement_core import (  # noqa: E402
    SKILL_PATH_RE,
    SKILLS_WRITE_RE,
    clear_t3_delegates_from_text,
    evaluate_transcript_review,
    inspect_t3_thread_state,
    load_transcript_cache,
    parse_json_from_tool_output,
    read_new_jsonl_lines,
    record_skill_usage,
    save_transcript_cache,
    update_t3_pending_from_tool_result,
)

_PARSER_VERSION = 1

_BOOKKEEPING_TOOLS = frozenset({
    "TodoWrite", "TaskUpdate", "AskUserQuestion", "update_plan", "update_steps",
})
_CLAUDE_BG_ID_RE = re.compile(
    r"(?:agentId|agent_id|task_id|shell_id|background with ID)\s*[:=]\s*['\"]?([A-Za-z0-9_.:-]+)",
    re.IGNORECASE,
)
_CLAUDE_TASK_NOTIF_RE = re.compile(
    r"<task-notification>.*?</task-notification>",
    re.DOTALL | re.IGNORECASE,
)
_CLAUDE_TASK_ID_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>", re.IGNORECASE)
_CLAUDE_TASK_STATUS_RE = re.compile(r"<status>\s*([^<\s]+)\s*</status>", re.IGNORECASE)
_CODEX_TERMINAL_AGENT_STATES = frozenset(
    {"completed", "errored", "failed", "shutdown", "closed", "cancelled", "canceled", "not_found"}
)


def _extract_paths_and_cmds(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_extract_paths_and_cmds(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_extract_paths_and_cmds(v))
    return out


def _flatten_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
                elif isinstance(txt, list):
                    parts.append(_flatten_content_text(txt))
        return "\n".join(parts)
    if isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            return txt
    return ""


def _inspect_tool_call(
    tool_name: str,
    tool_input: Any,
    step_idx: int,
    info: dict[str, Any],
) -> bool:
    tname_lower = tool_name.lower()
    substantive = tool_name not in _BOOKKEEPING_TOOLS
    strings = _extract_paths_and_cmds(tool_input)

    is_read = tname_lower in ("read", "read_file", "view_file")
    is_write = tname_lower in ("write", "edit", "multiedit", "apply_patch", "write_file", "edit_file")
    is_shell = tname_lower in ("bash", "exec", "exec_command", "shell", "shell_command", "run_command")

    for s in strings:
        for m in SKILL_PATH_RE.finditer(s):
            if is_read or is_shell:
                info["loaded_skills"].add(m.group(1))
        if is_write or is_shell:
            if SKILLS_WRITE_RE.search(s):
                info["skill_write_steps"].append(step_idx)
            if "/memory/MEMORY.md" in s or "/memory/USER.md" in s:
                info["memory_write_steps"].append(step_idx)
        if is_shell:
            if "memory_store.py" in s and any(tok in s for tok in (" add ", " patch ", " remove ", " batch ")):
                info["memory_write_steps"].append(step_idx)
            if "skill_curator.py" in s and any(tok in s for tok in (" archive ", " restore ", " prune ", " rollback ")):
                info["skill_write_steps"].append(step_idx)

    return substantive


def _handle_claude_tool_result(
    call_id: str,
    tool_name: str,
    tool_input: Any,
    result_text: str,
    is_error: bool,
    info: dict[str, Any],
) -> None:
    args = tool_input if isinstance(tool_input, dict) else {}
    update_t3_pending_from_tool_result(
        tool_name,
        args,
        result_text,
        info["pending_delegates"],
        info["pending_pr_watches"],
    )
    tname = tool_name
    if tname in ("Agent", "Task", "Bash") and args.get("run_in_background") is True:
        if not is_error:
            parsed = parse_json_from_tool_output(result_text)
            bg_id = ""
            if parsed:
                for key in ("agentId", "agent_id", "task_id", "shell_id", "id"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        bg_id = val.strip()
                        break
            if not bg_id:
                m = _CLAUDE_BG_ID_RE.search(result_text)
                if m:
                    bg_id = m.group(1).strip()
            info["native_bg_ids"].add(bg_id or f"__call__:{call_id}")
    elif tname == "TaskStop":
        tid = str(args.get("task_id") or args.get("shell_id") or args.get("id") or "").strip()
        if tid:
            info["native_bg_ids"].discard(tid)
    elif tname == "ScheduleWakeup":
        if not is_error:
            info["native_schedule_pending"] = True


def _clear_claude_task_notifications(text: str, info: dict[str, Any]) -> None:
    if not text or "<task-notification>" not in text.lower():
        return
    for block in _CLAUDE_TASK_NOTIF_RE.findall(text):
        status_m = _CLAUDE_TASK_STATUS_RE.search(block)
        status = status_m.group(1).lower() if status_m else "completed"
        if status not in ("completed", "failed", "stopped", "killed", "cancelled", "canceled", "error"):
            continue
        tid_m = _CLAUDE_TASK_ID_RE.search(block)
        if tid_m:
            tid = tid_m.group(1).strip()
            if tid in info["native_bg_ids"]:
                info["native_bg_ids"].discard(tid)
                continue
        # If launch output didn't expose the task ID and we stored a fallback call marker, pop one.
        for candidate in sorted(info["native_bg_ids"]):
            if candidate.startswith("__call__:"):
                info["native_bg_ids"].discard(candidate)
                break


def _handle_codex_tool_output(
    tool_name: str,
    tool_args: Any,
    output_text: str,
    info: dict[str, Any],
) -> None:
    args = tool_args if isinstance(tool_args, dict) else {}
    update_t3_pending_from_tool_result(
        tool_name,
        args,
        output_text,
        info["pending_delegates"],
        info["pending_pr_watches"],
    )
    tlower = tool_name.lower()
    parsed = parse_json_from_tool_output(output_text)
    if tlower == "spawn_agent":
        if parsed:
            aid = str(parsed.get("agent_id") or parsed.get("id") or "").strip()
            if aid:
                info["codex_agents"].add(aid)
    elif tlower == "close_agent":
        aid = str(args.get("id") or args.get("agent_id") or "").strip()
        if aid:
            info["codex_agents"].discard(aid)
    elif tlower in ("wait", "wait_agent"):
        if parsed and isinstance(parsed.get("status"), dict):
            for aid, st in parsed["status"].items():
                if isinstance(st, str) and st.lower() in _CODEX_TERMINAL_AGENT_STATES:
                    info["codex_agents"].discard(str(aid))
                elif isinstance(st, dict):
                    if any(k.lower() in _CODEX_TERMINAL_AGENT_STATES for k in st):
                        info["codex_agents"].discard(str(aid))
        elif parsed and parsed.get("timed_out") is False:
            ids = args.get("ids")
            if isinstance(ids, list):
                for aid in ids:
                    if isinstance(aid, str):
                        info["codex_agents"].discard(aid)


def _parse_transcript(transcript_path: Path, session_id: str = "") -> tuple[str, dict[str, Any]]:
    info: dict[str, Any] = {
        "max_step": -1,
        "user_steps": [],
        "tool_iter_steps": [],
        "skill_write_steps": [],
        "memory_write_steps": [],
        "loaded_skills": set(),
        "pending_delegates": set(),
        "pending_pr_watches": set(),
        "native_bg_ids": set(),
        "native_schedule_pending": False,
        "codex_agents": set(),
    }
    harness = "claude"
    if not transcript_path.is_file():
        return harness, info

    cache_key = f"cc:{session_id}" if session_id else ""
    cached, st = load_transcript_cache(cache_key, transcript_path, _PARSER_VERSION)
    if st is None:
        return harness, info

    start_offset = 0
    line_idx = 0
    tool_calls_by_id: dict[str, tuple[str, Any]] = {}

    if cached is not None:
        start_offset = int(cached.get("offset", 0))
        line_idx = int(cached.get("line_count", 0))
        harness = str(cached.get("harness") or "claude")
        info["max_step"] = int(cached.get("max_step", -1))
        info["user_steps"] = list(cached.get("user_steps") or [])
        info["tool_iter_steps"] = list(cached.get("tool_iter_steps") or [])
        info["skill_write_steps"] = list(cached.get("skill_write_steps") or [])
        info["memory_write_steps"] = list(cached.get("memory_write_steps") or [])
        info["loaded_skills"] = set(cached.get("loaded_skills") or [])
        info["pending_delegates"] = set(cached.get("pending_delegates") or [])
        info["pending_pr_watches"] = set(cached.get("pending_pr_watches") or [])
        info["native_bg_ids"] = set(cached.get("native_bg_ids") or [])
        info["native_schedule_pending"] = bool(cached.get("native_schedule_pending", False))
        info["codex_agents"] = set(cached.get("codex_agents") or [])
        raw_tc = cached.get("tool_calls_by_id")
        if isinstance(raw_tc, dict):
            for cid, pair in raw_tc.items():
                if isinstance(pair, list) and len(pair) == 2:
                    tool_calls_by_id[str(cid)] = (str(pair[0]), pair[1])
        if start_offset == st.st_size:
            return harness, info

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

        info["max_step"] = idx
        rtype = rec.get("type", "")

        # --- Codex rollout JSONL format ---
        if rtype == "session_meta":
            harness = "codex"
            continue

        if rtype == "event_msg":
            harness = "codex"
            payload = rec.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "user_message":
                info["user_steps"].append(idx)
                msg_text = str(payload.get("message") or payload.get("text") or "")
                clear_t3_delegates_from_text(
                    msg_text, info["pending_delegates"], info["pending_pr_watches"]
                )
            continue

        if rtype == "response_item":
            harness = "codex"
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue
            ptype = payload.get("type", "")
            if ptype == "message" and payload.get("role") == "user":
                # Fallback if event_msg user_message wasn't logged
                if not info["user_steps"] or info["user_steps"][-1] < idx - 2:
                    info["user_steps"].append(idx)
                msg_text = _flatten_content_text(payload.get("content"))
                clear_t3_delegates_from_text(
                    msg_text, info["pending_delegates"], info["pending_pr_watches"]
                )
            elif ptype in ("function_call", "custom_tool_call"):
                tname = str(payload.get("name") or "")
                raw_args = payload.get("arguments") if "arguments" in payload else payload.get("input")
                parsed_args: Any = raw_args
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                    except Exception:
                        parsed_args = raw_args
                call_id = str(payload.get("call_id") or "")
                if call_id:
                    tool_calls_by_id[call_id] = (tname, parsed_args)
                if _inspect_tool_call(tname, parsed_args, idx, info):
                    info["tool_iter_steps"].append(idx)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                call_id = str(payload.get("call_id") or "")
                if call_id and call_id in tool_calls_by_id:
                    tname, parsed_args = tool_calls_by_id.pop(call_id)
                    out_raw = payload.get("output")
                    out_text = out_raw if isinstance(out_raw, str) else json.dumps(out_raw)
                    _handle_codex_tool_output(tname, parsed_args, out_text, info)
            continue

        # --- Claude Code JSONL format ---
        if rtype == "user":
            if rec.get("isMeta"):
                continue
            msg = rec.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                all_tool_results = bool(content) and all(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content
                )
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        cid = str(block.get("tool_use_id") or "")
                        if cid and cid in tool_calls_by_id:
                            tname, tinput = tool_calls_by_id.pop(cid)
                            res_text = _flatten_content_text(block.get("content"))
                            _handle_claude_tool_result(
                                cid,
                                tname,
                                tinput,
                                res_text,
                                bool(block.get("is_error", False)),
                                info,
                            )
                if all_tool_results:
                    continue
            user_text = _flatten_content_text(content)
            info["native_schedule_pending"] = False
            _clear_claude_task_notifications(user_text, info)
            clear_t3_delegates_from_text(
                user_text, info["pending_delegates"], info["pending_pr_watches"]
            )
            info["user_steps"].append(idx)
            continue

        if rtype == "assistant":
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            substantive = False
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tname = str(block.get("name") or "")
                    tinput = block.get("input")
                    cid = str(block.get("id") or "")
                    if cid:
                        tool_calls_by_id[cid] = (tname, tinput)
                    if _inspect_tool_call(tname, tinput, idx, info):
                        substantive = True
            if substantive:
                info["tool_iter_steps"].append(idx)

    if cache_key and (cached is None or new_offset != start_offset):
        # Cap cached unresolved tool calls to keep cache compact.
        tc_items = list(tool_calls_by_id.items())[-64:]
        save_transcript_cache(
            cache_key,
            {
                "v": _PARSER_VERSION,
                "path": str(transcript_path),
                "inode": st.st_ino,
                "offset": new_offset,
                "line_count": line_idx + len(raw_lines),
                "harness": harness,
                "max_step": info["max_step"],
                "user_steps": info["user_steps"],
                "tool_iter_steps": info["tool_iter_steps"],
                "skill_write_steps": info["skill_write_steps"],
                "memory_write_steps": info["memory_write_steps"],
                "loaded_skills": sorted(info["loaded_skills"]),
                "pending_delegates": sorted(info["pending_delegates"]),
                "pending_pr_watches": sorted(info["pending_pr_watches"]),
                "native_bg_ids": sorted(info["native_bg_ids"]),
                "native_schedule_pending": bool(info["native_schedule_pending"]),
                "codex_agents": sorted(info["codex_agents"]),
                "tool_calls_by_id": {k: [v[0], v[1]] for k, v in tc_items},
            },
        )

    return harness, info


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except Exception:
        print("{}")
        return 0

    try:
        # Hard anti-loop guard: never block if a Stop hook already forced continuation
        if bool(payload.get("stop_hook_active", False)):
            print("{}")
            return 0

        session_id = str(payload.get("session_id") or payload.get("thread_id") or "")
        transcript_raw = str(payload.get("transcript_path") or "")
        if not session_id or not transcript_raw:
            print("{}")
            return 0

        harness, info = _parse_transcript(Path(transcript_raw), session_id=session_id)
        conv_key = f"{harness}:{session_id}"
        skills_dir = "~/.claude/skills/" if harness == "claude" else "~/.agents/skills/"
        provider = "claudeAgent" if harness == "claude" else "codex"

        # Skip delegated children/workflow/outputSchema/scheduled runs and defer while waiting
        # on T3 Code pending steers/followups or native background tasks/agents.
        # Record skill telemetry without advancing review_state.json watermarks.
        t3_state = inspect_t3_thread_state(native_session_id=session_id, provider=provider)
        native_pending = bool(
            info["native_bg_ids"] or info["native_schedule_pending"] or info["codex_agents"]
        )
        fallback_t3_pending = not t3_state["authoritative"] and bool(
            info["pending_delegates"] or info["pending_pr_watches"]
        )
        if t3_state["skip_inband_review"] or t3_state["pending"] or native_pending or fallback_t3_pending:
            record_skill_usage(conv_key, info["loaded_skills"])
            print("{}")
            return 0

        reason = evaluate_transcript_review(
            conv_key=conv_key,
            max_step=info["max_step"],
            user_steps=info["user_steps"],
            tool_iter_steps=info["tool_iter_steps"],
            skill_write_steps=info["skill_write_steps"],
            memory_write_steps=info["memory_write_steps"],
            loaded_skills=info["loaded_skills"],
            skills_dir=skills_dir,
        )
        if not reason:
            print("{}")
            return 0

        # Strict flat JSON (compatible with both Claude Code and Codex StopCommandOutputWire)
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
