#!/usr/bin/env python3
"""Check, apply, or refresh the local Hermes self-improvement harness bundle.

Manages the shared plugin under ~/.gemini/config/plugins/hermes-self-improvement/
and the harness adapters for Antigravity (standalone + T3 managed profile),
Claude Code, Codex, OpenCode, and Pi without ever overwriting memory/ or state/.

Usage:
  python3 local/hermes-self-improvement/apply.py --check
  python3 local/hermes-self-improvement/apply.py --dry-run
  python3 local/hermes-self-improvement/apply.py --apply [--wire-hooks] [--link-t3-antigravity]
  python3 local/hermes-self-improvement/apply.py --sync-from-live
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

BUNDLE_DIR = Path(__file__).resolve().parent
PLUGIN_SRC = BUNDLE_DIR / "plugin"
HARNESS_SRC = BUNDLE_DIR / "harnesses"

CORE_SCRIPT_LINE_RE = re.compile(
    r'(")[^"\n]+/\.gemini/config/plugins/hermes-self-improvement/scripts/self_improvement_core\.py(")'
)

EXCLUDED_DIRS = frozenset({"memory", "state", "__pycache__"})
EXCLUDED_SUFFIXES = (".pyc", ".bak")


def _bundle_plugin_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(PLUGIN_SRC.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(PLUGIN_SRC)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if path.name.endswith(EXCLUDED_SUFFIXES):
            continue
        files.append(rel)
    return files


def _file_mappings(home: Path) -> list[tuple[Path, Path, bool]]:
    """Return (bundle_path, live_path, rewrite_core_script) tuples."""
    plugin_dst = home / ".gemini" / "config" / "plugins" / "hermes-self-improvement"
    mappings: list[tuple[Path, Path, bool]] = []
    for rel in _bundle_plugin_files():
        mappings.append((PLUGIN_SRC / rel, plugin_dst / rel, False))
    mappings.append(
        (
            HARNESS_SRC / "opencode" / "hermes-self-improvement.js",
            home / ".config" / "opencode" / "plugins" / "hermes-self-improvement.js",
            True,
        )
    )
    mappings.append(
        (
            HARNESS_SRC / "pi" / "hermes-self-improvement.ts",
            home / ".pi" / "agent" / "extensions" / "hermes-self-improvement.ts",
            True,
        )
    )
    return mappings


def _render_bytes(src: Path, home: Path, rewrite_core: bool) -> bytes:
    raw = src.read_bytes()
    if not rewrite_core:
        return raw
    text = raw.decode("utf-8")
    target_core = str(
        home
        / ".gemini"
        / "config"
        / "plugins"
        / "hermes-self-improvement"
        / "scripts"
        / "self_improvement_core.py"
    )
    rendered = CORE_SCRIPT_LINE_RE.sub(lambda m: f'{m.group(1)}{target_core}{m.group(2)}', text)
    return rendered.encode("utf-8")


def _expected_hook_commands(home: Path) -> dict[str, str]:
    scripts = home / ".gemini" / "config" / "plugins" / "hermes-self-improvement" / "scripts"
    return {
        "SessionStart": f"python3 {scripts / 'hook_claude_codex_session_start.py'}",
        "Stop": f"python3 {scripts / 'hook_claude_codex_stop_review.py'}",
    }


def _json_has_hook(data: dict[str, Any], event: str, command: str) -> bool:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    entries = hooks.get(event)
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            for item in inner:
                if isinstance(item, dict) and item.get("command") == command:
                    return True
        elif entry.get("command") == command:
            return True
    return False


def _merge_hooks_file(
    path: Path,
    home: Path,
    with_status: bool,
    dry_run: bool,
) -> list[str]:
    expected = _expected_hook_commands(home)
    data: dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{path} must contain a JSON object")

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{path}: 'hooks' must be an object")

    changes: list[str] = []
    status_messages = {
        "SessionStart": "Hermes self-improvement (load bounded memory)",
        "Stop": "Hermes self-improvement (cadenced review & skill telemetry)",
    }
    timeouts = {"SessionStart": 5, "Stop": 10}

    for event, command in expected.items():
        if _json_has_hook(data, event, command):
            continue
        event_list = hooks.setdefault(event, [])
        if not isinstance(event_list, list):
            raise ValueError(f"{path}: hooks.{event} must be a list")
        hook_obj: dict[str, Any] = {
            "type": "command",
            "command": command,
            "timeout": timeouts[event],
        }
        if with_status:
            hook_obj = {"statusMessage": status_messages[event], **hook_obj}
        event_list.append({"hooks": [hook_obj]})
        changes.append(f"wire {event} hook in {path}")

    if changes and not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return changes


def _check_t3_antigravity_links(home: Path) -> list[tuple[Path, str]]:
    """Return (plugins_path, status) for each T3 managed Antigravity profile."""
    ag_root = home / ".t3" / "userdata" / "providers" / "antigravity"
    target = home / ".gemini" / "config" / "plugins"
    results: list[tuple[Path, str]] = []
    if not ag_root.is_dir():
        return results
    for profile in sorted(ag_root.iterdir()):
        cfg = profile / "config"
        if not cfg.is_dir():
            continue
        plugins = cfg / "plugins"
        if plugins.is_symlink() and plugins.resolve() == target.resolve():
            results.append((plugins, "ok"))
        elif plugins.exists() or plugins.is_symlink():
            results.append((plugins, f"non-matching ({os.readlink(plugins) if plugins.is_symlink() else 'directory'})"))
        else:
            results.append((plugins, "missing"))
    return results


def cmd_check(home: Path) -> int:
    issues: list[str] = []
    checked = 0
    for src, dst, rewrite_core in _file_mappings(home):
        checked += 1
        expected = _render_bytes(src, home, rewrite_core)
        if not dst.exists():
            issues.append(f"MISSING  {dst}")
            continue
        actual = dst.read_bytes()
        if actual != expected:
            issues.append(f"DRIFT    {dst} (differs from {src.relative_to(BUNDLE_DIR)})")
        if src.parent.name == "scripts" and src.suffix == ".py":
            if not (dst.stat().st_mode & stat.S_IXUSR):
                issues.append(f"MODE     {dst} (missing +x)")

    expected_hooks = _expected_hook_commands(home)
    for label, cfg_path in [
        ("Claude", home / ".claude" / "settings.json"),
        ("Codex", home / ".codex" / "hooks.json"),
    ]:
        if not cfg_path.exists():
            issues.append(f"HOOKS    {label} config missing: {cfg_path}")
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            issues.append(f"HOOKS    {label} config unreadable ({exc}): {cfg_path}")
            continue
        for event, command in expected_hooks.items():
            if not _json_has_hook(data, event, command):
                issues.append(f"HOOKS    {label} missing {event} hook in {cfg_path}")

    for plugins_path, status in _check_t3_antigravity_links(home):
        if status != "ok":
            issues.append(f"SYMLINK  {plugins_path}: {status}")

    if issues:
        print(f"Checked {checked} files — {len(issues)} issue(s):")
        for line in issues:
            print(f"  {line}")
        return 1
    print(f"OK: {checked} bundled files, Claude/Codex hooks, and T3 Antigravity plugin links match live state.")
    return 0


def cmd_apply(home: Path, dry_run: bool, wire_hooks: bool, link_t3: bool) -> int:
    actions: list[str] = []
    for src, dst, rewrite_core in _file_mappings(home):
        expected = _render_bytes(src, home, rewrite_core)
        needs_write = (not dst.exists()) or (dst.read_bytes() != expected)
        wants_exec = src.parent.name == "scripts" and src.suffix == ".py"
        needs_chmod = wants_exec and (not dst.exists() or not (dst.stat().st_mode & stat.S_IXUSR))
        if needs_write:
            actions.append(f"write {dst}")
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(expected)
        if needs_chmod:
            actions.append(f"chmod +x {dst}")
            if not dry_run:
                dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    if wire_hooks:
        actions.extend(_merge_hooks_file(home / ".claude" / "settings.json", home, with_status=False, dry_run=dry_run))
        actions.extend(_merge_hooks_file(home / ".codex" / "hooks.json", home, with_status=True, dry_run=dry_run))

    if link_t3:
        target = home / ".gemini" / "config" / "plugins"
        for plugins_path, status in _check_t3_antigravity_links(home):
            if status == "missing":
                actions.append(f"symlink {plugins_path} -> {target}")
                if not dry_run:
                    plugins_path.symlink_to(target)
            elif status != "ok":
                actions.append(f"SKIP {plugins_path} ({status}; replace manually if desired)")

    prefix = "[dry-run] " if dry_run else ""
    if not actions:
        print(f"{prefix}Already up to date (0 changes).")
    else:
        for line in actions:
            print(f"{prefix}{line}")
    return 0


def cmd_sync_from_live(home: Path, dry_run: bool) -> int:
    actions: list[str] = []
    for src, dst, _rewrite_core in _file_mappings(home):
        if not dst.exists():
            print(f"SKIP missing live file: {dst}", file=sys.stderr)
            continue
        live_bytes = dst.read_bytes()
        if not src.exists() or src.read_bytes() != live_bytes:
            actions.append(f"refresh {src.relative_to(BUNDLE_DIR)} <- {dst}")
            if not dry_run:
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(live_bytes)
                shutil.copymode(dst, src)
    prefix = "[dry-run] " if dry_run else ""
    if not actions:
        print(f"{prefix}Bundle already matches live files (0 changes).")
    else:
        for line in actions:
            print(f"{prefix}{line}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Check, apply, or refresh the local Hermes self-improvement bundle.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Compare bundle against live files, hooks, and symlinks.")
    mode.add_argument("--dry-run", action="store_true", help="Show what --apply would change without writing.")
    mode.add_argument("--apply", action="store_true", help="Apply bundle files to live locations (preserves memory/ and state/).")
    mode.add_argument("--sync-from-live", action="store_true", help="Refresh bundle snapshots from live files on disk.")
    parser.add_argument("--wire-hooks", action="store_true", help="With --apply/--dry-run, merge hooks into ~/.claude/settings.json and ~/.codex/hooks.json.")
    parser.add_argument("--link-t3-antigravity", action="store_true", help="With --apply/--dry-run, symlink missing T3 managed Antigravity config/plugins dirs.")
    parser.add_argument("--home", type=Path, default=Path.home(), help="Override target HOME directory (useful for isolated testing).")
    args = parser.parse_args()

    home = args.home.expanduser().resolve()
    if args.check:
        return cmd_check(home)
    if args.dry_run:
        return cmd_apply(home, dry_run=True, wire_hooks=args.wire_hooks, link_t3=args.link_t3_antigravity)
    if args.apply:
        return cmd_apply(home, dry_run=False, wire_hooks=args.wire_hooks, link_t3=args.link_t3_antigravity)
    if args.sync_from_live:
        return cmd_sync_from_live(home, dry_run=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
