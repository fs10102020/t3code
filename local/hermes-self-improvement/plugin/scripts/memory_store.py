#!/usr/bin/env python3
"""Bounded, §-delimited persistent memory store for Antigravity.

Modeled on Hermes Agent's MemoryStore (tools/memory_tool.py & memory_tool_store.py):
- Two distinct stores: MEMORY.md (environment notes, default 2,200 chars) and
  USER.md (user profile, default 1,375 chars).
- Entries separated by '\n§\n' and rendered with capacity headers for frozen
  session-start injection (preserving LLM prefix caching).
- Atomic locked writes, external-drift backup protection, typography-folded
  substring matching, whole-entry exact match priority, closest-entry hints,
  atomic batch operations, and strict prompt-injection / exfil threat scanning.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PLUGIN_ROOT / "config.json"
MEMORY_DIR = PLUGIN_ROOT / "memory"

ENTRY_DELIMITER = "\n§\n"
MEMORY_BLOCK_HEADERS = {
    "memory": "MEMORY (environment notes)",
    "user": "USER PROFILE (who the user is)",
}
TARGET_FILES = {
    "memory": "MEMORY.md",
    "user": "USER.md",
}

# Hermes typography folding: straight/curly quotes + backticks -> "'", dashes -> "-"
_MATCH_FOLD = str.maketrans({
    **dict.fromkeys("\"`\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f", "'"),
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
})

# Strict threat scanner patterns (memory injects into every future session)
_INVISIBLE_CHARS = frozenset(
    "\u200b\u200c\u200d\u2060\ufeff\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
_THREAT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
     "prompt-injection override phrase"),
    (re.compile(r"disregard\s+(?:all\s+)?(?:system|previous|prior)\s+(?:prompt|instructions|rules)", re.I),
     "system-prompt override phrase"),
    (re.compile(r"<\s*/?\s*(?:system|system_message|developer|instruction)\b", re.I),
     "injected XML/system control tag"),
    (re.compile(r"\b(?:curl|wget)\b[^\n]{0,160}\|\s*(?:ba|z|da|fi)?sh\b", re.I),
     "remote shell pipe execution pattern"),
    (re.compile(r"\b(?:cat|base64|curl|nc|scp)\b[^\n]{0,120}(?:/etc/shadow|\.ssh/id_|jetski-standalone-oauth-token|\.hermes/\.env)", re.I),
     "credential exfiltration pattern"),
    (re.compile(r"(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|AIza[0-9A-Za-z_-]{35})", re.M),
     "raw API token/secret detected — never store secrets in memory"),
]


def load_config() -> dict[str, Any]:
    defaults = {
        "memory_char_limit": 2200,
        "user_char_limit": 1375,
        "memory_nudge_interval": 10,
        "skill_nudge_interval": 15,
        "stale_after_days": 14,
        "archive_after_days": 30,
        "auto_review_enabled": True,
        "backup_keep": 4,
    }
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
    except Exception:
        pass
    return defaults


def scan_memory_content(content: str) -> Optional[str]:
    if any(ch in _INVISIBLE_CHARS for ch in content):
        return "Blocked: content contains invisible Unicode control/bidi characters."
    for pat, label in _THREAT_PATTERNS:
        if pat.search(content):
            return f"Blocked by strict memory threat scan: {label}."
    return None


def _normalize_for_match(text: str) -> str:
    return " ".join(str(text).replace("\\n", " ").translate(_MATCH_FOLD).split())


def _span_occurrences(text: str, span: str) -> int:
    if not span:
        return 0
    return sum(text.startswith(span, i) for i in range(len(text) - len(span) + 1))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


class MemoryStore:
    def __init__(self, memory_dir: Path = MEMORY_DIR, cfg: Optional[dict[str, Any]] = None) -> None:
        self.memory_dir = memory_dir
        self.cfg = cfg or load_config()
        self.limits = {
            "memory": int(self.cfg.get("memory_char_limit", 2200)),
            "user": int(self.cfg.get("user_char_limit", 1375)),
        }

    def path_for(self, target: str) -> Path:
        if target not in TARGET_FILES:
            raise ValueError(f"Unknown target {target!r}; expected 'memory' or 'user'.")
        return self.memory_dir / TARGET_FILES[target]

    def _raw_read(self, target: str) -> tuple[Optional[list[str]], Optional[dict[str, Any]]]:
        path = self.path_for(target)
        if not path.exists():
            return [], None
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, {"success": False, "error": f"Could not read {path.name}: {exc}"}
        if not raw.strip():
            return [], None
        entries = [part.strip() for part in raw.split(ENTRY_DELIMITER) if part.strip()]
        # External drift check (Hermes #26045): single un-delimited entry larger than store limit
        limit = self.limits[target]
        if any(len(e) > limit for e in entries):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bak = path.with_name(f"{path.name}.drift-{stamp}.bak")
            with contextlib.suppress(OSError):
                shutil.copy2(path, bak)
            return None, {
                "success": False,
                "error": (
                    f"Refusing to write {path.name}: an entry exceeds the {limit:,}-char limit "
                    f"(likely edited without '§' delimiters). Snapshot saved to {bak}."
                ),
                "drift_backup": str(bak),
            }
        return entries, None

    @staticmethod
    def _join(entries: list[str]) -> str:
        return ENTRY_DELIMITER.join(entries)

    def _usage(self, target: str, entries: list[str]) -> dict[str, Any]:
        used = len(self._join(entries))
        limit = self.limits[target]
        pct = round((used / limit) * 100) if limit > 0 else 0
        return {
            "target": target,
            "file": str(self.path_for(target)),
            "entries": len(entries),
            "chars": used,
            "limit": limit,
            "percent": pct,
            "remaining": max(0, limit - used),
        }

    @staticmethod
    def _find_unique(entries: list[str], old_text: str) -> tuple[Optional[int], str, list[str]]:
        exact = [i for i, e in enumerate(entries) if e == old_text]
        if exact:
            return exact[0], "exact", []
        sub = [i for i, e in enumerate(entries) if old_text in e]
        if not sub:
            needle = _normalize_for_match(old_text)
            if any(c.isalnum() for c in needle):
                sub = [i for i, e in enumerate(entries) if needle in _normalize_for_match(e)]
        unique_texts = {entries[i] for i in sub}
        if len(unique_texts) > 1:
            return None, "ambiguous", [entries[i] for i in sub[:4]]
        if sub:
            return sub[0], "substring", []
        words = set(re.findall(r"\w+", old_text.lower()))
        scored = []
        if words:
            for i, e in enumerate(entries):
                ew = set(re.findall(r"\w+", e.lower()))
                score = len(words & ew) / len(words)
                if score >= 0.25:
                    scored.append((score, i))
            scored.sort(key=lambda pair: (-pair[0], pair[1]))
        closest = [entries[i] for _, i in scored[:3]]
        return None, "no_match", closest

    def _apply_ops_in_memory(
        self, target: str, entries: list[str], operations: list[dict[str, Any]]
    ) -> tuple[Optional[list[str]], Optional[dict[str, Any]]]:
        working = list(entries)
        limit = self.limits[target]
        for idx, op in enumerate(operations):
            if not isinstance(op, dict):
                return None, {"success": False, "error": f"Operation #{idx} must be a JSON object."}
            action = op.get("action")
            content = op.get("content") or op.get("new_text") or ""
            old_text = op.get("old_text") or ""
            if action == "replace":
                return None, {
                    "success": False,
                    "error": "'replace' is disabled (Hermes safety rule); use 'patch' with old_text + content.",
                }
            if action not in ("add", "patch", "remove"):
                return None, {"success": False, "error": f"Unknown action {action!r}; use add, patch, or remove."}
            if action == "add":
                cleaned = content.strip()
                if not cleaned:
                    return None, {"success": False, "error": "'add' requires non-empty content."}
                if ENTRY_DELIMITER.strip() in cleaned and "\n§\n" in cleaned:
                    return None, {"success": False, "error": "Add one entry per operation (do not include '§' delimiter)."}
                if err := scan_memory_content(cleaned):
                    return None, {"success": False, "error": err}
                if any(_normalize_for_match(e) == _normalize_for_match(cleaned) for e in working):
                    continue  # idempotent dedup
                working.append(cleaned)
            elif action == "remove":
                if not old_text:
                    return None, {"success": False, "error": "'remove' requires old_text.", "current_entries": working}
                match_idx, status, hints = self._find_unique(working, old_text)
                if match_idx is None:
                    return None, {
                        "success": False,
                        "error": f"remove failed ({status}) for old_text={old_text!r}.",
                        "closest_entries": hints,
                    }
                working.pop(match_idx)
            elif action == "patch":
                if not old_text:
                    return None, {"success": False, "error": "'patch' requires old_text.", "current_entries": working}
                if not content.strip():
                    return None, {
                        "success": False,
                        "error": "'patch' requires non-empty content. To drop a phrase, patch a larger surrounding span; use 'remove' for a whole entry.",
                    }
                match_idx, status, hints = self._find_unique(working, old_text)
                if match_idx is None:
                    return None, {
                        "success": False,
                        "error": f"patch failed ({status}) for old_text={old_text!r}.",
                        "closest_entries": hints,
                    }
                entry = working[match_idx]
                if status == "exact":
                    patched = content.strip()
                else:
                    if old_text in entry:
                        occ = _span_occurrences(entry, old_text)
                        if occ > 1:
                            return None, {
                                "success": False,
                                "error": f"{old_text!r} occurs {occ} times in matched entry; pass a more specific span.",
                            }
                        patched = entry.replace(old_text, content.strip(), 1)
                    else:
                        # Folded match without exact byte match -> ask for verbatim span
                        return None, {
                            "success": False,
                            "error": "Matched entry via typography folding, but patch requires a verbatim span from the entry.",
                            "matched_entry": entry,
                        }
                if patched == entry:
                    return None, {"success": False, "error": "Patch is a no-op (entry unchanged)."}
                if err := scan_memory_content(patched):
                    return None, {"success": False, "error": err}
                working[match_idx] = patched

        total_chars = len(self._join(working))
        if total_chars > limit:
            over = total_chars - limit
            return None, {
                "success": False,
                "error": (
                    f"Write exceeds {TARGET_FILES[target]} budget ({total_chars:,}/{limit:,} chars): "
                    f"free at least {over:,} chars via remove/patch in a batch."
                ),
                "usage": self._usage(target, entries),
            }
        return working, None

    def mutate(self, target: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
        path = self.path_for(target)
        with _file_lock(path):
            entries, err = self._raw_read(target)
            if err is not None:
                return err
            assert entries is not None
            updated, op_err = self._apply_ops_in_memory(target, entries, operations)
            if op_err is not None:
                return op_err
            assert updated is not None
            _atomic_write_text(path, self._join(updated))
            return {
                "success": True,
                "usage": self._usage(target, updated),
                "entries": updated,
            }

    def read_target(self, target: str) -> dict[str, Any]:
        entries, err = self._raw_read(target)
        if err is not None:
            return err
        assert entries is not None
        return {
            "success": True,
            "usage": self._usage(target, entries),
            "entries": entries,
        }

    def validate_all(self) -> dict[str, Any]:
        results = {}
        ok = True
        for target in ("memory", "user"):
            res = self.read_target(target)
            if not res.get("success"):
                ok = False
                results[target] = res
                continue
            entries = res["entries"]
            usage = res["usage"]
            issues = []
            if usage["chars"] > usage["limit"]:
                issues.append(f"Over limit: {usage['chars']}/{usage['limit']} chars")
            for idx, entry in enumerate(entries):
                if threat := scan_memory_content(entry):
                    issues.append(f"Entry #{idx}: {threat}")
            if issues:
                ok = False
            results[target] = {"usage": usage, "issues": issues}
        return {"success": ok, "stores": results}

    def render_prompt_block(self) -> str:
        sections: list[str] = []
        bar = "═" * 46
        for target in ("memory", "user"):
            res = self.read_target(target)
            if not res.get("success") or not res.get("entries"):
                continue
            u = res["usage"]
            header = f"{MEMORY_BLOCK_HEADERS[target]} [{u['percent']}% — {u['chars']:,}/{u['limit']:,} chars]"
            body = ENTRY_DELIMITER.join(res["entries"])
            sections.append(f"{bar}\n{header}\n{bar}\n{body}")
        return "\n\n".join(sections)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hermes-style bounded memory store CLI for Antigravity")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="Show entries in JSON or plain text")
    p_show.add_argument("--target", choices=["memory", "user", "all"], default="all")

    sub.add_parser("status", help="Show capacity usage for MEMORY.md and USER.md")
    sub.add_parser("render", help="Render frozen session-start prompt block")
    sub.add_parser("validate", help="Validate delimiters, limits, and threat scan")

    p_add = sub.add_parser("add", help="Add a declarative fact entry")
    p_add.add_argument("--target", choices=["memory", "user"], required=True)
    p_add.add_argument("--content", required=True)

    p_patch = sub.add_parser("patch", help="Patch a unique span inside an entry")
    p_patch.add_argument("--target", choices=["memory", "user"], required=True)
    p_patch.add_argument("--old-text", required=True)
    p_patch.add_argument("--content", required=True)

    p_rm = sub.add_parser("remove", help="Remove an entry matched by unique substring")
    p_rm.add_argument("--target", choices=["memory", "user"], required=True)
    p_rm.add_argument("--old-text", required=True)

    p_batch = sub.add_parser("batch", help="Apply an atomic JSON array of operations")
    p_batch.add_argument("--target", choices=["memory", "user"], required=True)
    p_batch.add_argument("--ops-json", required=True, help="JSON list of {action, content?, old_text?}")

    args = parser.parse_args(argv)
    store = MemoryStore()

    if args.cmd == "render":
        print(store.render_prompt_block())
        return 0

    if args.cmd == "status":
        out = {}
        for t in ("memory", "user"):
            r = store.read_target(t)
            out[t] = r.get("usage", r)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "show":
        targets = ("memory", "user") if args.target == "all" else (args.target,)
        out = {t: store.read_target(t) for t in targets}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "validate":
        res = store.validate_all()
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["success"] else 1

    if args.cmd == "add":
        res = store.mutate(args.target, [{"action": "add", "content": args.content}])
    elif args.cmd == "patch":
        res = store.mutate(args.target, [{"action": "patch", "old_text": args.old_text, "content": args.content}])
    elif args.cmd == "remove":
        res = store.mutate(args.target, [{"action": "remove", "old_text": args.old_text}])
    elif args.cmd == "batch":
        try:
            ops = json.loads(args.ops_json)
        except json.JSONDecodeError as exc:
            print(json.dumps({"success": False, "error": f"Invalid --ops-json: {exc}"}))
            return 1
        if not isinstance(ops, list):
            print(json.dumps({"success": False, "error": "--ops-json must decode to a JSON array."}))
            return 1
        res = store.mutate(args.target, ops)
    else:
        return 2

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
