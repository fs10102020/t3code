#!/usr/bin/env python3
"""Hermes-inspired skill linter, curator, audit ledger, and cross-harness sync checker.

Ported from Hermes Agent's tools/skill_linter.py, agent/curator.py, and
tools/skill_ledger.py for Antigravity's ~/.gemini/config/skills/ tree:
- Advisory + structural linting (frontmatter, <=60-char description, <=24 KB
  Antigravity preload cap, dangling references, incident-log density, POSIX gating).
- Usage & lifecycle tracking (active -> stale -> archived) with pin/lock guards
  and Hermes's use_count==0 grace floor.
- Recoverable archival into plugin state/archive/ (never hard-deletes; keeps
  ~/.gemini/config/skills/ flat with zero hidden dotdirs).
- Append-only JSONL audit ledger with content-addressed SHA-256 blobs + full
  tar.gz snapshots with reversible pre-rollback safety captures.
- Cross-harness drift checker (Hermes user skills vs Antigravity, .agents, Claude).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent
STATE_DIR = PLUGIN_ROOT / "state"
ARCHIVE_DIR = STATE_DIR / "archive"
BACKUPS_DIR = STATE_DIR / "backups"
BLOBS_DIR = STATE_DIR / "blobs"
LEDGER_PATH = STATE_DIR / "ledger.jsonl"
USAGE_PATH = STATE_DIR / "skill_usage.json"

HOME = Path.home()
AGY_SKILLS_DIR = HOME / ".gemini" / "config" / "skills"
AGY_PLUGINS_DIR = HOME / ".gemini" / "config" / "plugins"
HERMES_SKILLS_DIR = HOME / ".hermes" / "skills"
HERMES_REPO_DIR = HOME / "Desktop" / "hermes-git" / "hermes-agent"
AGENTS_SKILLS_DIR = HOME / ".agents" / "skills"
CLAUDE_SKILLS_DIR = HOME / ".claude" / "skills"

sys.path.insert(0, str(SCRIPTS_DIR))
from memory_store import load_config  # noqa: E402

# Linter constants (Hermes skill_linter.py + Antigravity hard preload cap)
DESC_SOFT_LIMIT = 60
AGY_HARD_MAX_BYTES = 24_000
_MARKETING_WORDS = (
    "powerful", "comprehensive", "seamless", "advanced",
    "cutting-edge", "state-of-the-art", "revolutionary", "robust",
)
_POSIX_PRIMITIVES = (
    "fcntl", "termios", "os.setsid", "signal.SIGKILL",
    "osascript", "/proc/", "apt-get", "systemctl",
)
_FORBIDDEN_FILES = ("README.md", "CHANGELOG.md", "install.sh", ".env", ".env.example", ".gitignore")
_INCIDENT_REF_MIN = 4
_INCIDENT_REF_PER_KCHAR = 0.5
_MAX_REFERENCE_FILES = 60


@dataclass
class LintFinding:
    skill: str
    severity: str  # error | warning
    rule: str
    message: str


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(path: Path, data: Any) -> None:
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


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str, Optional[str]]:
    """Parse YAML frontmatter with PyYAML if available, else clean stdlib fallback."""
    if raw.startswith("\ufeff"):
        return {}, raw, "File begins with UTF-8 BOM before '---'."
    if not raw.startswith("---\n") and not raw.startswith("---\r\n"):
        return {}, raw, "SKILL.md must start at byte 0 with '---'."
    m = re.search(r"\r?\n---\s*(?:\r?\n|$)", raw[3:])
    if not m:
        return {}, raw, "Unclosed YAML frontmatter (missing closing '---')."
    fm_text = raw[3 : 3 + m.start()].strip()
    body = raw[3 + m.end() :]

    try:
        import yaml  # type: ignore
        parsed = yaml.safe_load(fm_text)
        if not isinstance(parsed, dict):
            return {}, body, "Frontmatter must parse as a YAML mapping."
        return parsed, body, None
    except ImportError:
        parsed = {}
        for line in fm_text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line[0].isspace() and ":" in line:
                k, v = line.split(":", 1)
                parsed[k.strip()] = v.strip().strip("\"'")
        return parsed, body, None
    except Exception as exc:
        return {}, body, f"Invalid YAML frontmatter: {exc}"


def _strip_code_blocks(body: str) -> str:
    return re.sub(r"```.*?```", "", body, flags=re.DOTALL)


def discover_agy_skills(include_plugins: bool = True) -> list[tuple[str, Path, str]]:
    """Returns list of (skill_name, skill_dir, source_label)."""
    found: list[tuple[str, Path, str]] = []
    if AGY_SKILLS_DIR.is_dir():
        for entry in sorted(AGY_SKILLS_DIR.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                found.append((entry.name, entry, "global"))
    if include_plugins and AGY_PLUGINS_DIR.is_dir():
        for pdir in sorted(AGY_PLUGINS_DIR.iterdir(), key=lambda p: p.name.lower()):
            sroot = pdir / "skills"
            if pdir.is_dir() and sroot.is_dir():
                for entry in sorted(sroot.iterdir(), key=lambda p: p.name.lower()):
                    if entry.is_dir() and not entry.name.startswith("."):
                        found.append((entry.name, entry, f"plugin:{pdir.name}"))
    return found


def lint_skill_dir(skill_dir: Path) -> list[LintFinding]:
    name_label = skill_dir.name
    findings: list[LintFinding] = []
    sm = skill_dir / "SKILL.md"
    if not sm.is_file():
        return [LintFinding(name_label, "error", "missing-skill-md", "Directory contains no SKILL.md.")]

    raw_bytes = sm.read_bytes()
    if len(raw_bytes) > AGY_HARD_MAX_BYTES:
        findings.append(LintFinding(
            name_label, "error", "oversized-body",
            f"SKILL.md is {len(raw_bytes):,} B (> {AGY_HARD_MAX_BYTES:,} B Antigravity preload cap); move depth into references/.",
        ))

    raw = raw_bytes.decode("utf-8", errors="replace")
    fm, body, fm_err = parse_frontmatter(raw)
    if fm_err:
        findings.append(LintFinding(name_label, "error", "frontmatter-syntax", fm_err))
        return findings

    fm_name = str(fm.get("name", "")).strip()
    if not fm_name:
        findings.append(LintFinding(name_label, "error", "name-missing", "Frontmatter missing required 'name'."))
    else:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", fm_name):
            findings.append(LintFinding(name_label, "error", "name-format", f"Invalid name {fm_name!r} (lowercase alphanumeric/hyphens/underscores)."))
        if fm_name != skill_dir.name:
            findings.append(LintFinding(name_label, "error", "name-dir-mismatch", f"Frontmatter name {fm_name!r} != dirname {skill_dir.name!r}."))

    desc = str(fm.get("description", "")).strip()
    if not desc:
        findings.append(LintFinding(name_label, "error", "description-missing", "Frontmatter missing required 'description'."))
    else:
        if len(desc) > DESC_SOFT_LIMIT:
            findings.append(LintFinding(
                name_label, "warning", "description-length",
                f"Description is {len(desc)} chars (Hermes hardline is <= {DESC_SOFT_LIMIT} chars).",
            ))
        if not desc.endswith("."):
            findings.append(LintFinding(name_label, "warning", "description-period", "Description should be one sentence ending with a period."))
        hits = [w for w in _MARKETING_WORDS if re.search(rf"\b{re.escape(w)}\b", desc.lower())]
        if hits:
            findings.append(LintFinding(name_label, "warning", "description-marketing", f"Marketing adjectives in description: {hits}."))

    if not body.strip():
        findings.append(LintFinding(name_label, "error", "empty-body", "SKILL.md has an empty body."))

    if not re.search(r"^#+\s+When to [Uu]se\b", body, re.MULTILINE):
        findings.append(LintFinding(name_label, "warning", "missing-section", "Missing '## When to Use' trigger section."))

    prose = _strip_code_blocks(body)
    refs = len(re.findall(r"(?<![\w/])#\d{3,6}\b|\b(?:PR|issue)\s*#?\d{3,6}\b", prose))
    if refs >= _INCIDENT_REF_MIN and (refs / max(len(prose), 1)) * 1000 >= _INCIDENT_REF_PER_KCHAR:
        findings.append(LintFinding(
            name_label, "warning", "incident-log-shape",
            f"{refs} PR/issue references in prose; distill to imperative rules without incident narration.",
        ))

    # Dangling relative links under references/, templates/, assets/
    seen_links: set[str] = set()
    for match in re.finditer(r"(references|templates|assets)/[\w./-]+", prose):
        rel = match.group(0).rstrip(".,;:")
        if rel in seen_links or "*" in rel or rel.endswith("/") or "<" in rel:
            continue
        seen_links.add(rel)
        if not (skill_dir / rel).exists():
            findings.append(LintFinding(
                name_label, "warning", "dangling-reference",
                f"Prose references '{rel}', which does not exist in {skill_dir.name}/.",
            ))

    for fname in _FORBIDDEN_FILES:
        if (skill_dir / fname).exists():
            findings.append(LintFinding(name_label, "warning", "forbidden-file", f"Scaffolding file '{fname}' should not live inside a skill dir."))

    refs_dir = skill_dir / "references"
    if refs_dir.is_dir():
        n_refs = sum(1 for p in refs_dir.rglob("*.md") if not any(part.startswith("_") for part in p.parts))
        if n_refs > _MAX_REFERENCE_FILES:
            findings.append(LintFinding(name_label, "warning", "references-sprawl", f"{n_refs} reference files (> {_MAX_REFERENCE_FILES}); consolidate topical notes."))

    scripts_dir = skill_dir / "scripts"
    if not fm.get("platforms") and scripts_dir.is_dir():
        offenders = {}
        for script in scripts_dir.rglob("*"):
            if script.is_file() and script.suffix in (".py", ".sh", ".bash"):
                txt = script.read_text(encoding="utf-8", errors="ignore")
                hit = [p for p in _POSIX_PRIMITIVES if p in txt]
                if hit:
                    offenders[script.name] = hit
        if offenders:
            findings.append(LintFinding(
                name_label, "warning", "platforms-gating",
                f"Scripts use POSIX-only primitives ({offenders}) without 'platforms:' frontmatter.",
            ))

    return findings


# --- Content-addressed blob store & append-only audit ledger ---

def _capture_manifest(skill_dir: Path) -> list[dict[str, str]]:
    """Store every file in skill_dir into state/blobs/<sha256> and return manifest."""
    if not skill_dir.exists():
        return []
    BLOBS_DIR.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, str]] = []
    for p in sorted(skill_dir.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            blob_path = BLOBS_DIR / sha
            if not blob_path.exists():
                blob_path.write_bytes(data)
            manifest.append({"path": p.relative_to(skill_dir).as_posix(), "sha256": sha})
    return manifest


def _append_ledger(
    *,
    actor: str,
    action: str,
    skill: str,
    before: list[dict[str, str]],
    after: list[dict[str, str]],
    absorbed_into: str = "",
    note: str = "",
) -> dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "id": f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}",
        "timestamp": _now_iso(),
        "actor": actor,
        "action": action,
        "skill": skill,
        "absorbed_into": absorbed_into,
        "note": note,
        "before": before,
        "after": after,
    }
    with open(LEDGER_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()
    return entry


def _read_ledger() -> list[dict[str, Any]]:
    if not LEDGER_PATH.exists():
        return []
    entries: list[dict[str, Any]] = []
    for line in LEDGER_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(line)
                if isinstance(obj, dict):
                    entries.append(obj)
    return entries


# --- Usage telemetry & lifecycle state ---

def _load_usage() -> dict[str, Any]:
    data = _load_json(USAGE_PATH, {"skills": {}, "seen_sessions": {}})
    if not isinstance(data, dict):
        data = {"skills": {}, "seen_sessions": {}}
    data.setdefault("skills", {})
    data.setdefault("seen_sessions", {})
    return data


def _seed_usage(usage: dict[str, Any]) -> bool:
    skills_map = usage["skills"]
    changed = False
    now_iso = _now_iso()
    for name, sdir, _src in discover_agy_skills(include_plugins=False):
        if name not in skills_map:
            mtime = datetime.fromtimestamp(sdir.stat().st_mtime, tz=timezone.utc).isoformat()
            skills_map[name] = {
                "use_count": 0,
                "created_at": mtime,
                "first_seen_at": now_iso,
                "last_activity_at": None,
                "state": "active",
                "pinned": False,
                "locked": False,
            }
            changed = True
        elif not skills_map[name].get("first_seen_at"):
            skills_map[name]["first_seen_at"] = skills_map[name].get("created_at") or now_iso
            changed = True
    return changed


# --- Snapshots & Rollback ---

def take_snapshot(reason: str = "manual") -> dict[str, Any]:
    cfg = load_config()
    keep = max(1, int(cfg.get("backup_keep", 4)))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap_dir = BACKUPS_DIR / stamp
    suffix = 1
    while snap_dir.exists():
        snap_dir = BACKUPS_DIR / f"{stamp}-{suffix}"
        suffix += 1
    snap_dir.mkdir(parents=True, exist_ok=True)
    tar_path = snap_dir / "skills.tar.gz"
    count = 0
    with tarfile.open(tar_path, "w:gz") as tf:
        if AGY_SKILLS_DIR.is_dir():
            for child in sorted(AGY_SKILLS_DIR.iterdir(), key=lambda p: p.name):
                if child.name.startswith("."):
                    continue
                tf.add(child, arcname=child.name)
                count += 1
    manifest = {
        "id": snap_dir.name,
        "created_at": _now_iso(),
        "reason": reason,
        "skill_count": count,
        "size_bytes": tar_path.stat().st_size,
    }
    _atomic_write_json(snap_dir / "manifest.json", manifest)

    # Prune old snapshots beyond keep
    snaps = sorted([p for p in BACKUPS_DIR.iterdir() if p.is_dir()], key=lambda p: p.name)
    for old in snaps[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    return manifest


def archive_skill(name: str, *, actor: str = "user", absorbed_into: str = "") -> dict[str, Any]:
    src = AGY_SKILLS_DIR / name
    if not src.is_dir():
        return {"success": False, "error": f"Skill '{name}' not found under {AGY_SKILLS_DIR}."}
    usage = _load_usage()
    rec = usage["skills"].get(name, {})
    if rec.get("pinned"):
        return {"success": False, "error": f"Refused: skill '{name}' is pinned. Unpin it first."}
    if rec.get("locked"):
        return {"success": False, "error": f"Refused: skill '{name}' is locked. Unlock it first."}

    before = _capture_manifest(src)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    dst = ARCHIVE_DIR / name
    if dst.exists():
        shutil.rmtree(dst)
    shutil.move(str(src), str(dst))

    rec = usage["skills"].setdefault(name, {"use_count": 0, "created_at": _now_iso(), "pinned": False, "locked": False})
    rec["state"] = "archived"
    rec["archived_at"] = _now_iso()
    if absorbed_into:
        rec["absorbed_into"] = absorbed_into
    _atomic_write_json(USAGE_PATH, usage)

    entry = _append_ledger(actor=actor, action="archive", skill=name, before=before, after=[], absorbed_into=absorbed_into)
    return {"success": True, "skill": name, "archived_to": str(dst), "ledger_id": entry["id"]}


def restore_skill(name: str, *, actor: str = "user") -> dict[str, Any]:
    src = ARCHIVE_DIR / name
    if not src.is_dir():
        return {"success": False, "error": f"Archived skill '{name}' not found in {ARCHIVE_DIR}."}
    dst = AGY_SKILLS_DIR / name
    if dst.exists():
        return {"success": False, "error": f"Active skill '{name}' already exists at {dst}."}
    shutil.move(str(src), str(dst))
    after = _capture_manifest(dst)

    usage = _load_usage()
    rec = usage["skills"].setdefault(name, {"use_count": 0, "created_at": _now_iso(), "pinned": False, "locked": False})
    rec["state"] = "active"
    rec["last_activity_at"] = _now_iso()
    _atomic_write_json(USAGE_PATH, usage)

    entry = _append_ledger(actor=actor, action="restore", skill=name, before=[], after=after)
    return {"success": True, "skill": name, "restored_to": str(dst), "ledger_id": entry["id"]}


def rollback_snapshot(snapshot_id: str) -> dict[str, Any]:
    snap_dir = BACKUPS_DIR / snapshot_id
    tar_path = snap_dir / "skills.tar.gz"
    if not tar_path.is_file():
        return {"success": False, "error": f"Snapshot '{snapshot_id}' not found."}
    # Reversible safety snapshot first
    safety = take_snapshot(reason=f"pre-rollback to {snapshot_id}")
    with tempfile.TemporaryDirectory(prefix="agy-rollback-") as tmp:
        tmp_path = Path(tmp)
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(tmp_path, filter="data")
        # Clear current non-hidden dirs under AGY_SKILLS_DIR
        AGY_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        for child in list(AGY_SKILLS_DIR.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        for restored in tmp_path.iterdir():
            shutil.move(str(restored), str(AGY_SKILLS_DIR / restored.name))
    return {"success": True, "restored_snapshot": snapshot_id, "safety_snapshot": safety["id"]}


def rollback_ledger_entry(entry_id: str) -> dict[str, Any]:
    entries = _read_ledger()
    target = next((e for e in entries if e.get("id") == entry_id), None)
    if target is None:
        return {"success": False, "error": f"Ledger entry '{entry_id}' not found."}
    skill = target["skill"]
    before = target.get("before") or []
    # Verify all blobs exist before touching disk (fail-closed)
    for item in before:
        if not (BLOBS_DIR / item["sha256"]).is_file():
            return {"success": False, "error": f"Missing blob {item['sha256']} for {item['path']}; rollback aborted."}
    dst = AGY_SKILLS_DIR / skill
    current_manifest = _capture_manifest(dst) if dst.exists() else []
    if dst.exists():
        shutil.rmtree(dst)
    if before:
        dst.mkdir(parents=True, exist_ok=True)
        for item in before:
            out_path = dst / item["path"]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes((BLOBS_DIR / item["sha256"]).read_bytes())
    safety_entry = _append_ledger(
        actor="user", action="rollback", skill=skill,
        before=current_manifest, after=before, note=f"rolled back {entry_id}",
    )
    return {"success": True, "skill": skill, "rolled_back_entry": entry_id, "new_ledger_id": safety_entry["id"]}


def prune_skills(*, stale_days: int, archive_days: int, dry_run: bool) -> dict[str, Any]:
    usage = _load_usage()
    _seed_usage(usage)
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(days=stale_days)
    archive_cutoff = now - timedelta(days=archive_days)
    actions: list[dict[str, str]] = []

    for name, _sdir, _src in discover_agy_skills(include_plugins=False):
        rec = usage["skills"].get(name) or {}
        if rec.get("pinned") or rec.get("locked"):
            continue
        anchor = _parse_iso(rec.get("last_activity_at")) or _parse_iso(rec.get("first_seen_at")) or _parse_iso(rec.get("created_at")) or now
        use_count = int(rec.get("use_count", 0))
        state = rec.get("state", "active")
        # Hermes grace floor: use_count == 0 younger than stale_days is absence of evidence
        if use_count == 0 and anchor > stale_cutoff:
            continue
        if anchor <= archive_cutoff:
            actions.append({"skill": name, "action": "archive", "anchor": anchor.isoformat()})
            if not dry_run:
                archive_skill(name, actor="curator")
        elif anchor <= stale_cutoff and state == "active":
            actions.append({"skill": name, "action": "mark_stale", "anchor": anchor.isoformat()})
            if not dry_run:
                rec["state"] = "stale"
        elif anchor > stale_cutoff and state == "stale":
            actions.append({"skill": name, "action": "reactivate", "anchor": anchor.isoformat()})
            if not dry_run:
                rec["state"] = "active"

    if not dry_run:
        _atomic_write_json(USAGE_PATH, usage)
    return {"dry_run": dry_run, "stale_days": stale_days, "archive_days": archive_days, "actions": actions}


# --- Cross-harness sync checker ---

def run_sync_check() -> dict[str, Any]:
    # Build Hermes default-name set (exact harness-skill-sync rules)
    defaults: set[str] = set()
    for base in (HERMES_REPO_DIR / "skills", HERMES_REPO_DIR / "optional-skills"):
        if base.is_dir():
            for sm in base.rglob("SKILL.md"):
                fm, _, _ = parse_frontmatter(sm.read_text(encoding="utf-8", errors="replace"))
                if fm.get("name"):
                    defaults.add(str(fm["name"]))
                defaults.add(sm.parent.name)
    bm = HERMES_SKILLS_DIR / ".bundled_manifest"
    if bm.is_file():
        for line in bm.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                defaults.add(s.split(":", 1)[0].strip())
    hl = HERMES_SKILLS_DIR / ".hub" / "lock.json"
    if hl.is_file():
        with contextlib.suppress(Exception):
            data = json.loads(hl.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    defaults.add(k)
                    if isinstance(v, dict):
                        defaults.update(v.keys())

    hermes_user: dict[str, Path] = {}
    if HERMES_SKILLS_DIR.is_dir():
        for sm in sorted(HERMES_SKILLS_DIR.rglob("SKILL.md")):
            rel = sm.relative_to(HERMES_SKILLS_DIR)
            if any(part.startswith(".") for part in rel.parts) or rel.parts[0] == "agent-skills":
                continue
            dname = sm.parent.name
            fm, _, _ = parse_frontmatter(sm.read_text(encoding="utf-8", errors="replace"))
            fname = str(fm.get("name", dname))
            if dname not in defaults and fname not in defaults:
                hermes_user[dname] = sm

    def _scan_flat(root: Path) -> dict[str, Path]:
        out: dict[str, Path] = {}
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if d.is_dir() and not d.name.startswith(".") and (d / "SKILL.md").is_file():
                    out[d.name] = d / "SKILL.md"
        return out

    agy = _scan_flat(AGY_SKILLS_DIR)
    agents = _scan_flat(AGENTS_SKILLS_DIR)
    claude = _scan_flat(CLAUDE_SKILLS_DIR)

    def _compare(target: dict[str, Path]) -> dict[str, Any]:
        missing = sorted(set(hermes_user) - set(target))
        extra = sorted(set(target) - set(hermes_user))
        drifted = sorted(k for k in (set(hermes_user) & set(target)) if hermes_user[k].read_bytes() != target[k].read_bytes())
        oversized = sorted(k for k, p in target.items() if p.stat().st_size > AGY_HARD_MAX_BYTES)
        return {
            "count": len(target),
            "missing_from_hermes": missing,
            "extra_local": extra,
            "content_drift_vs_hermes": drifted,
            "oversized_gt_24kb": oversized,
        }

    return {
        "hermes_user_count": len(hermes_user),
        "antigravity": _compare(agy),
        "agents": _compare(agents),
        "claude": _compare(claude),
    }


def main(argv: Optional[list[str]] = None) -> int:
    cfg = load_config()
    parser = argparse.ArgumentParser(description="Hermes-inspired Antigravity skill linter, curator, and ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_lint = sub.add_parser("lint", help="Lint one skill or all Antigravity skills")
    p_lint.add_argument("name", nargs="?", help="Specific skill name")
    p_lint.add_argument("--all", action="store_true", help="Lint all global + plugin skills")
    p_lint.add_argument("--json", action="store_true", dest="as_json")

    p_stat = sub.add_parser("status", help="Show skill library usage, states, and LRU")
    p_stat.add_argument("--json", action="store_true", dest="as_json")

    p_snap = sub.add_parser("snapshot", help="Take tar.gz backup of ~/.gemini/config/skills/")
    p_snap.add_argument("--reason", default="manual")

    p_arch = sub.add_parser("archive", help="Archive a skill recoverably (ledgered)")
    p_arch.add_argument("name")
    p_arch.add_argument("--absorbed-into", default="")

    p_rest = sub.add_parser("restore", help="Restore an archived skill")
    p_rest.add_argument("name")

    for toggle_cmd in ("pin", "unpin", "lock", "unlock"):
        p_t = sub.add_parser(toggle_cmd, help=f"{toggle_cmd.capitalize()} a skill")
        p_t.add_argument("name")

    p_prune = sub.add_parser("prune", help="Run deterministic stale/archive transitions")
    p_prune.add_argument("--stale-days", type=int, default=int(cfg.get("stale_after_days", 14)))
    p_prune.add_argument("--days", type=int, default=int(cfg.get("archive_after_days", 30)))
    p_prune.add_argument("--dry-run", action="store_true")

    p_led = sub.add_parser("ledger", help="Inspect audit ledger")
    p_led.add_argument("--skill", default="")
    p_led.add_argument("--limit", type=int, default=20)

    p_rb = sub.add_parser("rollback", help="List or rollback snapshot / single ledger entry")
    p_rb.add_argument("--list", action="store_true", dest="do_list")
    p_rb.add_argument("--id", default="", help="Snapshot ID to restore")
    p_rb.add_argument("--entry", default="", help="Single ledger entry ID to rollback")

    p_sync = sub.add_parser("sync-check", help="Check skill drift across Hermes, Antigravity, .agents, and Claude")
    p_sync.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)

    if args.cmd == "lint":
        targets = discover_agy_skills(include_plugins=True)
        if args.name:
            targets = [t for t in targets if t[0] == args.name]
            if not targets:
                print(f"Skill '{args.name}' not found.", file=sys.stderr)
                return 1
        all_findings: list[LintFinding] = []
        for _n, sdir, _src in targets:
            all_findings.extend(lint_skill_dir(sdir))
        errors = [f for f in all_findings if f.severity == "error"]
        warnings = [f for f in all_findings if f.severity == "warning"]
        if args.as_json:
            print(json.dumps({
                "checked": len(targets),
                "errors": len(errors),
                "warnings": len(warnings),
                "findings": [asdict(f) for f in all_findings],
            }, indent=2))
        else:
            for f in all_findings:
                print(f"[{f.severity.upper():7s}] {f.skill} ({f.rule}): {f.message}")
            print(f"\nChecked {len(targets)} skills — {len(errors)} error(s), {len(warnings)} warning(s).")
        return 1 if errors else 0

    if args.cmd == "status":
        usage = _load_usage()
        if _seed_usage(usage):
            _atomic_write_json(USAGE_PATH, usage)
        active_list = discover_agy_skills(include_plugins=False)
        archived_list = sorted([p.name for p in ARCHIVE_DIR.iterdir() if p.is_dir()]) if ARCHIVE_DIR.is_dir() else []
        skills_map = usage["skills"]
        pinned = sorted(k for k, v in skills_map.items() if v.get("pinned"))
        locked = sorted(k for k, v in skills_map.items() if v.get("locked"))
        stale = sorted(k for k, v in skills_map.items() if v.get("state") == "stale")
        lru = sorted(
            [(k, v.get("last_activity_at") or v.get("first_seen_at") or "", int(v.get("use_count", 0)))
             for k, v in skills_map.items() if (AGY_SKILLS_DIR / k).is_dir()],
            key=lambda row: (row[1], row[2], row[0]),
        )[:5]
        summary = {
            "active_global_skills": len(active_list),
            "plugin_skills": len(discover_agy_skills(include_plugins=True)) - len(active_list),
            "stale_skills": len(stale),
            "archived_skills": archived_list,
            "pinned": pinned,
            "locked": locked,
            "lru_top5": [{"skill": r[0], "anchor": r[1], "use_count": r[2]} for r in lru],
        }
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "snapshot":
        print(json.dumps(take_snapshot(args.reason), indent=2))
        return 0

    if args.cmd == "archive":
        res = archive_skill(args.name, actor="user", absorbed_into=args.absorbed_into)
        print(json.dumps(res, indent=2))
        return 0 if res["success"] else 1

    if args.cmd == "restore":
        res = restore_skill(args.name, actor="user")
        print(json.dumps(res, indent=2))
        return 0 if res["success"] else 1

    if args.cmd in ("pin", "unpin", "lock", "unlock"):
        usage = _load_usage()
        _seed_usage(usage)
        rec = usage["skills"].setdefault(args.name, {"use_count": 0, "created_at": _now_iso(), "state": "active", "pinned": False, "locked": False})
        if args.cmd in ("pin", "unpin"):
            rec["pinned"] = args.cmd == "pin"
        else:
            rec["locked"] = args.cmd == "lock"
        _atomic_write_json(USAGE_PATH, usage)
        print(json.dumps({"success": True, "skill": args.name, "pinned": rec["pinned"], "locked": rec["locked"]}, indent=2))
        return 0

    if args.cmd == "prune":
        res = prune_skills(stale_days=args.stale_days, archive_days=args.days, dry_run=args.dry_run)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "ledger":
        entries = _read_ledger()
        if args.skill:
            entries = [e for e in entries if e.get("skill") == args.skill]
        print(json.dumps(entries[-args.limit :], indent=2))
        return 0

    if args.cmd == "rollback":
        if args.do_list:
            snaps = []
            if BACKUPS_DIR.is_dir():
                for d in sorted(BACKUPS_DIR.iterdir(), key=lambda p: p.name):
                    mf = d / "manifest.json"
                    if mf.is_file():
                        snaps.append(_load_json(mf, {"id": d.name}))
            print(json.dumps({"snapshots": snaps, "recent_ledger": _read_ledger()[-10:]}, indent=2))
            return 0
        if args.id:
            res = rollback_snapshot(args.id)
        elif args.entry:
            res = rollback_ledger_entry(args.entry)
        else:
            print("Specify --list, --id <snapshot>, or --entry <ledger-id>.", file=sys.stderr)
            return 2
        print(json.dumps(res, indent=2))
        return 0 if res["success"] else 1

    if args.cmd == "sync-check":
        res = run_sync_check()
        print(json.dumps(res, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
