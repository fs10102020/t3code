"""Shared configuration, request, infra-hash, scoped lockfile, and ledger library.

Imported by both `t3-patches-autofix` and `t3-patches` (plus unit tests) so there is a
single canonical source of truth for:
  - `autofix.json` (schema v2 with automatic v1 upgrade + forbidden-model validation)
  - `autofix-request.json` (schema v2 supporting patch, infra, and mixed targets)
  - `autofix-ledger.json` (version 2 supporting infra keys, reboot SIGTERM recovery,
    deferred_deadline retries, and 24h circuit-breaker exclusions)
  - `INFRA_ALLOWLIST_FILES` and `compute_infra_hashes(pkg_dir)`
  - `compute_scoped_lockfile_hash(wt, ...)` to avoid multi-minute `pnpm install` on
    unrelated lockfile edits
"""

from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "t3-patches"
MANIFEST_PATH = CONFIG_DIR / "patches.json"
OVERRIDES_DIR = CONFIG_DIR / "overrides"
AUTOFIX_CONFIG_PATH = CONFIG_DIR / "autofix.json"

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "t3-patches"
PARKED_DIR = STATE_DIR / "parked"
DIFF_CACHE_DIR = STATE_DIR / "cache"
AUTOFIX_LOCK = STATE_DIR / "autofix.lock"
RUN_LOCK = STATE_DIR / "run.lock"
REQUEST_FILE = STATE_DIR / "autofix-request.json"
LEDGER_FILE = STATE_DIR / "autofix-ledger.json"
BACKUPS_DIR = STATE_DIR / "autofix-backups"
REPORTS_DIR = STATE_DIR / "autofix-reports"
NOTIFIED_FILE = STATE_DIR / "autofix-notified.json"
LAST_ERROR_FILE = STATE_DIR / "last-error.json"

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "t3-patches-autofix"

VALID_BACKENDS: tuple[str, ...] = ("hermes", "agy", "claude", "codex")
FRONTIER_REVIEWER_BACKENDS: tuple[str, ...] = ("agy", "claude", "codex")

BACKEND_PROVIDER_FAMILIES: dict[str, str] = {
    "hermes": "deepseek",
    "agy": "google",
    "claude": "anthropic",
    "codex": "openai",
}

# Hardcoded allowlist of packaging scripts eligible for sandboxed infra self-healing.
# PKGBUILD, *.pkg.tar.zst, /usr/local/sbin/*, and ~/.local/bin/* are NEVER allowed.
INFRA_ALLOWLIST_FILES: tuple[str, ...] = (
    "extract-build-config.mjs",
    "build-server.mjs",
    "build-desktop-main.mjs",
    "patch-asar.mjs",
    "inspect-asar-patches.mjs",
    "resolve-asar.mjs",
    "vitest-desktop-node.config.mjs",
)

FORBIDDEN_OPENCODE_GO_MODEL_PREFIXES: tuple[str, ...] = (
    "minimax-m3.1",
    "minimax/minimax-m3.1",
)

DEFAULT_HEALER_CHAIN: list[dict[str, Any]] = [
    {
        "backend": "hermes",
        "provider_family": "deepseek",
        "provider": "opencode-go",
        "model": "deepseek-v4.1-flash",
        "effort": "max",
        "timeout_s": 300,
        "enabled": True,
    },
    {
        "backend": "agy",
        "provider_family": "google",
        "model": "gemini-4-neon-xhigh",
        "effort": "xhigh",
        "timeout_s": 480,
        "enabled": True,
    },
    {
        "backend": "claude",
        "provider_family": "anthropic",
        "model": "claude-opus-5-6",
        "effort": "xhigh",
        "timeout_s": 480,
        "enabled": True,
    },
    {
        "backend": "codex",
        "provider_family": "openai",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "timeout_s": 480,
        "enabled": True,
    },
]

DEFAULT_REVIEWER_CHAIN: list[dict[str, Any]] = [
    {
        "backend": "agy",
        "provider_family": "google",
        "model": "gemini-4-neon-xhigh",
        "effort": "xhigh",
        "timeout_s": 300,
        "enabled": True,
    },
    {
        "backend": "claude",
        "provider_family": "anthropic",
        "model": "claude-opus-5-6",
        "effort": "xhigh",
        "timeout_s": 300,
        "enabled": True,
    },
    {
        "backend": "codex",
        "provider_family": "openai",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "timeout_s": 300,
        "enabled": True,
    },
    {
        "backend": "hermes",
        "provider_family": "deepseek",
        "provider": "opencode-go",
        "model": "deepseek-v4.1-flash",
        "effort": "max",
        "timeout_s": 300,
        "enabled": True,
    },
]

DEFAULT_AUTOFIX_CONFIG: dict[str, Any] = {
    "schema_version": 2,
    "enabled": True,
    "healer_chain": copy.deepcopy(DEFAULT_HEALER_CHAIN),
    "reviewer_chain": copy.deepcopy(DEFAULT_REVIEWER_CHAIN),
    "require_cross_provider_review": True,
    "review_mode": "always",  # always | auto | never
    "review_line_threshold": 40,
    "healer_fallback_on": [
        "quota_exhausted",
        "auth_failed",
        "deferred_offline",
        "unavailable",
        "timeout",
        "invalid_response",
        "rejected_gate",
        "cannot_fix",
        "failed",
    ],
    "max_healer_retries_per_backend": 0,
    "max_healer_backends_per_target": 3,
    "infra_heal": {
        "enabled": True,
        "allowed_files": list(INFRA_ALLOWLIST_FILES),
        "max_changed_lines": 200,
        "max_changed_files": 2,
        "require_review": True,
    },
    "soft_deadline_s": 26 * 60,
    "max_auto_runs_24h": 4,
    "max_auto_patches_24h": 12,
    "max_offline_retries": 3,
    "offline_retry_min_gap_s": 30 * 60,
    "max_transient_retries": 3,
    "transient_retry_min_gap_s": 6 * 3600,
    "max_reboot_crash_retries": 2,
    "max_deadline_retries": 2,
    "ledger_max_entries": 200,
    "ledger_retention_days": 30,
    "backup_retain_count": 20,
    # Legacy v1 compatibility keys kept in defaults for older callers/tests
    "backend": "hermes",
    "agy_model": "gemini-4-neon-xhigh",
    "agy_effort": "xhigh",
    "agy_print_timeout_s": 480,
    "reviewer_model": "claude-opus-5-6",
    "reviewer_effort": "xhigh",
    "max_healer_retries_per_patch": 0,
}


# ---------------------------------------------------------------------------
# Basic Helpers
# ---------------------------------------------------------------------------


MAX_FUTURE_CLOCK_SKEW = timedelta(minutes=5)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat()


def _normalize_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return now_utc()
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _contains_surrogate(s: str) -> bool:
    """Return True if `s` contains any UTF-16 surrogate code point (U+D800..U+DFFF)."""
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def _safe_print(
    *args: Any,
    sep: str = " ",
    end: str = "\n",
    file: Any = None,
    flush: bool = True,
) -> None:
    """Print args without raising UnicodeEncodeError on surrogates or narrow stream encodings."""
    stream = sys.stdout if file is None else file
    if stream is None:
        return
    sep_str = " " if sep is None else str(sep)
    end_str = "\n" if end is None else str(end)
    rendered = sep_str.join(str(a) for a in args) + end_str
    try:
        print(rendered, end="", file=stream, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        try:
            safe = rendered.encode(enc, errors="backslashreplace").decode(enc, errors="replace")
        except (LookupError, UnicodeError):
            safe = rendered.encode("ascii", errors="backslashreplace").decode("ascii", errors="replace")
        print(safe, end="", file=stream, flush=flush)


def sanitize_for_argv(text: str) -> str:
    """Sanitize text for subprocess argv: escape lone surrogates and NUL bytes."""
    raw = text if isinstance(text, str) else str(text)
    cleaned = raw.encode("utf-8", errors="backslashreplace").decode("utf-8").replace("\x00", "\\x00")
    fs_enc = sys.getfilesystemencoding() or "utf-8"
    if fs_enc.lower().replace("_", "-") != "utf-8":
        try:
            cleaned = cleaned.encode(fs_enc, errors="backslashreplace").decode(fs_enc, errors="replace")
        except (LookupError, UnicodeError):
            cleaned = cleaned.encode("ascii", errors="backslashreplace").decode("ascii", errors="replace")
    return cleaned


_TERM_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?")
_TERM_DCS_RE = re.compile(r"(?:\x1b[PX^_]|\x90|\x98|\x9e|\x9f)[^\x1b\x9c\r\n]*(?:\x1b\\|\x9c)?")
_TERM_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_TERM_ESC_NF_RE = re.compile(r"\x1b[ -/]+[0-~]")
_TERM_ESC2_RE = re.compile(r"\x1b[0-~]")
_TERM_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def strip_terminal_controls(text: str) -> str:
    """Strip ANSI CSI/OSC/DCS/ECMA-48 ESC sequences, normalize CR to LF, and drop C0/C1 control chars."""
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    s = _TERM_OSC_RE.sub("", s)
    s = _TERM_DCS_RE.sub("", s)
    s = _TERM_CSI_RE.sub("", s)
    s = _TERM_ESC_NF_RE.sub("", s)
    s = _TERM_ESC2_RE.sub("", s)
    s = _TERM_CTRL_RE.sub("", s)
    return s


def safe_expanduser(raw: str | Path) -> Path:
    """Expand `~` / `~user` safely, converting RuntimeError/OSError/ValueError into ValueError."""
    try:
        return Path(raw).expanduser()
    except (RuntimeError, OSError, ValueError) as exc:
        raise ValueError(f"cannot expand user path {str(raw)!r}: {exc}") from exc


def parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def get_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "unknown-boot"


def get_boot_time_epoch() -> float | None:
    """Return kernel boot wall-clock Unix epoch timestamp from `/proc/stat` `btime`."""
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, UnicodeDecodeError, ValueError, IndexError):
        pass
    return None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


_SECRET_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"sk-(?:ant-[A-Za-z0-9_-]{8,}|proj-[A-Za-z0-9_-]{8,}|live_[A-Za-z0-9_-]{8,}|test_[A-Za-z0-9_-]{8,})\b"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED]"),
    (re.compile(r"pk_(?:live|test)_[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{8,}\b"), "[REDACTED]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{16,}\b"), "[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"xaat-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"""(?i)(\bx-api-key\b['"]?\s*[:=]\s*['"]?)[^\s'",;}{]{4,}(['"]?)"""), r"\1[REDACTED]\2"),
    (
        re.compile(
            r"""(?i)(\b(?:OPENCODE_GO_API_KEY|OPENROUTER_API_KEY|ANTHROPIC_API_KEY|OPENAI_API_KEY|GEMINI_API_KEY|GOOGLE_API_KEY|EXA_API_KEY|COMMANDCODE_API_KEY)\s*[:=]\s*['"]?)[^\s'",;}{]{4,}(['"]?)"""
        ),
        r"\1[REDACTED]\2",
    ),
    (
        re.compile(
            r"""("(?:accessToken|refreshToken|api_key|apiKey|id_token|access_token|refresh_token|otlpTracesToken)"\s*:\s*")[^"]{6,}(")"""
        ),
        r"\1[REDACTED]\2",
    ),
)


def scrub_secret_patterns(text: str) -> str:
    """Strip terminal controls BEFORE redacting API keys, tokens, and auth headers."""
    if not text:
        return text
    out = strip_terminal_controls(text)
    for pat, repl in _SECRET_SCRUB_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _read_regular_file_nofollow(path: Path, *, max_bytes: int = 32 * 1024 * 1024) -> bytes | None:
    """Read a regular file without following symlinks on the file or its parent directory."""
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return None
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        parent_fd = os.open(str(path.parent), dir_flags)
    except (OSError, ValueError):
        return None
    fd = -1
    try:
        fd = os.open(path.name, file_flags, dir_fd=parent_fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.close(parent_fd)
        except OSError:
            pass


VALID_BACKUP_STATUSES: frozenset[str] = frozenset(
    {"pending", "rolling_back", "committed", "rolled_back", "rolled_back_crash"}
)


def has_pending_promotions(backups_dir: Path = BACKUPS_DIR) -> list[str]:
    """Return pending/rolling_back backup IDs under `backups_dir`, failing closed on I/O, symlink, or corrupt errors."""
    try:
        st_root = os.lstat(backups_dir)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"<unreadable-backups-dir:{exc.errno or type(exc).__name__}>"]
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        return [f"<invalid-backups-dir:{backups_dir.name}>"]
    try:
        backups_dir_res = backups_dir.resolve()
        entries = sorted(backups_dir_res.iterdir(), key=lambda d: d.name, reverse=True)
    except OSError as exc:
        return [f"<unreadable-backups-dir:{exc.errno or type(exc).__name__}>"]
    pending: list[str] = []
    for d in entries:
        try:
            st_d = os.lstat(d)
        except FileNotFoundError:
            continue
        except OSError:
            pending.append(f"{d.name} (unreadable-backup-dir)")
            continue
        if stat.S_ISLNK(st_d.st_mode):
            pending.append(f"{d.name} (invalid-backup-dir)")
            continue
        if not stat.S_ISDIR(st_d.st_mode):
            continue
        mf = d / "backup-manifest.json"
        try:
            st_mf = os.lstat(mf)
        except FileNotFoundError:
            continue
        except OSError:
            pending.append(f"{d.name} (unreadable-manifest)")
            continue
        if stat.S_ISLNK(st_mf.st_mode) or not stat.S_ISREG(st_mf.st_mode):
            pending.append(f"{d.name} (invalid-manifest)")
            continue
        raw = _read_regular_file_nofollow(mf, max_bytes=4 * 1024 * 1024)
        if raw is None:
            pending.append(f"{d.name} (unreadable-manifest)")
            continue
        try:
            meta = json.loads(raw.decode("utf-8"))
        except Exception:
            pending.append(f"{d.name} (corrupt-manifest)")
            continue
        if not isinstance(meta, dict):
            pending.append(f"{d.name} (corrupt-manifest)")
            continue
        status = meta.get("status")
        if not isinstance(status, str) or status not in VALID_BACKUP_STATUSES:
            pending.append(f"{d.name} (corrupt-manifest)")
        elif status in ("pending", "rolling_back"):
            pending.append(d.name)
    return pending


def read_json_if_exists(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def read_json_dict_if_exists(path: Path) -> dict[str, Any]:
    """Read a JSON file if it exists and parses to a dict; return `{}` otherwise."""
    data = read_json_if_exists(path)
    return data if isinstance(data, dict) else {}


def _validate_manifest_clean_str(
    val: Any,
    field_name: str,
    manifest_path: Path,
    *,
    require_nonempty: bool = True,
) -> str:
    if not isinstance(val, str):
        raise ValueError(
            f"invalid manifest at {manifest_path}: {field_name} must be a string, got {type(val).__name__}"
        )
    if "\x00" in val or _contains_surrogate(val):
        raise ValueError(
            f"invalid manifest at {manifest_path}: {field_name} contains NUL byte or lone surrogate"
        )
    if require_nonempty and not val.strip():
        raise ValueError(
            f"invalid manifest at {manifest_path}: {field_name} must be a non-empty string"
        )
    return val


def validate_manifest_dict(data: Any, manifest_path: Path) -> dict[str, Any]:
    """Validate a parsed `patches.json` manifest dict while preserving optional test keys."""
    if not isinstance(data, dict):
        raise ValueError(
            f"invalid manifest at {manifest_path}: expected JSON object, got {type(data).__name__}"
        )
    if "package_name" in data and data["package_name"] is not None:
        pkg_name = _validate_manifest_clean_str(data["package_name"], "package_name", manifest_path)
        if pkg_name.strip() != pkg_name or "/" in pkg_name or pkg_name in (".", ".."):
            raise ValueError(
                f"invalid manifest at {manifest_path}: invalid package_name {pkg_name!r}"
            )
    for field in ("pkg_dir", "base_repo_dir", "worktree_dir", "repo"):
        if field in data and data[field] is not None:
            val = _validate_manifest_clean_str(data[field], field, manifest_path)
            if field in ("pkg_dir", "base_repo_dir", "worktree_dir"):
                try:
                    safe_expanduser(val)
                except ValueError as exc:
                    raise ValueError(
                        f"invalid manifest at {manifest_path}: {field} has unexpandable path {val!r}"
                    ) from exc
    if "patches" in data and data["patches"] is not None:
        patches = data["patches"]
        if not isinstance(patches, list):
            raise ValueError(
                f"invalid manifest at {manifest_path}: patches must be a list, got {type(patches).__name__}"
            )
        for idx, entry in enumerate(patches):
            if not isinstance(entry, dict):
                raise ValueError(
                    f"invalid manifest at {manifest_path}: patches[{idx}] must be an object, got {type(entry).__name__}"
                )
            _validate_manifest_clean_str(entry.get("id"), f"patches[{idx}].id", manifest_path)
            if "path" in entry and entry["path"] is not None:
                p_val = _validate_manifest_clean_str(
                    entry["path"], f"patches[{idx}].path", manifest_path, require_nonempty=False
                )
                if p_val:
                    try:
                        safe_expanduser(p_val)
                    except ValueError as exc:
                        raise ValueError(
                            f"invalid manifest at {manifest_path}: patches[{idx}].path has unexpandable path {p_val!r}"
                        ) from exc
            if "pr" in entry and entry["pr"] is not None:
                pr_val = entry["pr"]
                if not isinstance(pr_val, int) or isinstance(pr_val, bool):
                    raise ValueError(
                        f"invalid manifest at {manifest_path}: patches[{idx}].pr must be an int, got {type(pr_val).__name__}"
                    )
    return data


def load_manifest_strict(path: Path) -> dict[str, Any]:
    """Load and validate a `patches.json` manifest strictly."""
    try:
        is_file = path.is_file()
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid manifest at {path}: {exc}") from exc
    if not is_file:
        raise FileNotFoundError(f"missing manifest at {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid manifest at {path}: {exc}") from exc
    return validate_manifest_dict(data, path)


_FSYNC_DIR_IGNORED_ERRNOS: frozenset[int] = frozenset(
    e
    for e in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "EBADF", None),
        getattr(errno, "EROFS", None),
        getattr(errno, "EPERM", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if e is not None
)


def _fsync_dir(dir_path: Path) -> None:
    """Best-effort fsync on a directory fd so atomic renames/unlinks survive power loss.

    Suppresses only unsupported-operation/permission errnos and ALWAYS propagates genuine
    storage errors (EIO, ENOSPC, EDQUOT, etc.).
    """
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(str(dir_path), flags)
        os.fsync(fd)
    except OSError as exc:
        if exc.errno in _FSYNC_DIR_IGNORED_ERRNOS:
            return
        raise
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def write_bytes_atomic(
    path: Path,
    data: bytes,
    *,
    mode: int | None = None,
    fsync_file: bool = True,
) -> None:
    """Atomically write bytes to `path`, preserving existing permissions when `mode is None`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    effective_mode = mode
    if effective_mode is None and path.is_file() and not path.is_symlink():
        try:
            effective_mode = path.stat().st_mode & 0o777
        except OSError:
            effective_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if effective_mode is not None:
                os.fchmod(fh.fileno(), effective_mode)
            if fsync_file:
                os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    if fsync_file:
        _fsync_dir(path.parent)


def prune_orphaned_tmp_files(
    dirs: list[Path],
    *,
    max_age_s: float = 3600.0,
    now_ts: float | None = None,
    boot_time: float | None = None,
) -> list[str]:
    """Prune orphaned hidden `.*.tmp` regular files from prior boots or stale age (never touches symlinks/active writes)."""
    eff_now = time.time() if now_ts is None else now_ts
    cutoff = eff_now - max(0.0, float(max_age_s))
    eff_btime = get_boot_time_epoch() if boot_time is None else boot_time
    removed: list[str] = []
    seen_dirs: set[Path] = set()
    for d in dirs:
        try:
            if d.is_symlink() or not d.is_dir():
                continue
            d_res = d.resolve()
        except OSError:
            continue
        if d_res in seen_dirs:
            continue
        seen_dirs.add(d_res)
        try:
            entries = list(d_res.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not (entry.name.startswith(".") and entry.name.endswith(".tmp")):
                continue
            try:
                st = os.lstat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            is_prior_boot = eff_btime is not None and st.st_mtime < eff_btime
            is_stale = st.st_mtime < cutoff
            if not (is_prior_boot or is_stale):
                continue
            try:
                entry.unlink(missing_ok=True)
                removed.append(str(entry))
            except OSError:
                pass
    return removed


def write_text_atomic(
    path: Path,
    text: str,
    *,
    mode: int | None = None,
    fsync_file: bool = True,
) -> None:
    write_bytes_atomic(path, text.encode("utf-8"), mode=mode, fsync_file=fsync_file)


def write_json_atomic(
    path: Path,
    data: Any,
    *,
    mode: int | None = None,
    fsync_file: bool = True,
) -> None:
    write_text_atomic(path, json.dumps(data, indent=2) + "\n", mode=mode, fsync_file=fsync_file)


# ---------------------------------------------------------------------------
# Infra Script Hashes & Scoped Lockfile Fingerprint
# ---------------------------------------------------------------------------


def compute_infra_hashes(pkg_dir: Path | str) -> dict[str, str]:
    """Return deterministic SHA-256 hashes of every existing allowlisted infra script in `pkg_dir`."""
    try:
        root = safe_expanduser(pkg_dir)
    except ValueError:
        return {}
    hashes: dict[str, str] = {}
    for fname in INFRA_ALLOWLIST_FILES:
        fpath = root / fname
        try:
            if fpath.is_file() and not fpath.is_symlink():
                hashes[fname] = sha256_file(fpath)
        except (OSError, ValueError):
            pass
    return hashes


def _collect_filtered_workspace_dirs(
    wt: Path,
    *,
    need_desktop: bool = False,
    include_oxlint: bool = True,
) -> set[str] | None:
    """Resolve the workspace relative directories belonging to `t3...` (+ optional desktop/oxlint)."""
    pkg_by_name: dict[str, tuple[str, dict[str, Any]]] = {}
    roots = [wt]
    for parent_name in ("apps", "packages", "native"):
        pdir = wt / parent_name
        if pdir.is_dir() and not pdir.is_symlink():
            for child in sorted(pdir.iterdir()):
                if child.is_dir() and not child.is_symlink() and (child / "package.json").is_file():
                    roots.append(child)
    oxlint_dir = wt / "oxlint-plugin-t3code"
    if oxlint_dir.is_dir() and (oxlint_dir / "package.json").is_file():
        roots.append(oxlint_dir)

    wt_res = wt.resolve()
    for d in roots:
        pjson = d / "package.json"
        if not pjson.is_file():
            continue
        try:
            data = json.loads(pjson.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        name = data.get("name")
        rel = "." if d.resolve() == wt_res else d.resolve().relative_to(wt_res).as_posix()
        if isinstance(name, str) and name:
            pkg_by_name[name] = (rel, data)
        if rel == ".":
            pkg_by_name["__root__"] = (".", data)

    seeds: list[str] = ["__root__"]
    if "t3" in pkg_by_name:
        seeds.append("t3")
    else:
        return None
    if need_desktop:
        if "@t3tools/desktop" in pkg_by_name:
            seeds.append("@t3tools/desktop")
        else:
            return None
    if include_oxlint:
        for pname, (rel, _) in pkg_by_name.items():
            if rel == "oxlint-plugin-t3code":
                seeds.append(pname)
                break

    visited_names: set[str] = set()
    selected_rels: set[str] = {"."}
    queue = list(seeds)
    while queue:
        cur = queue.pop()
        if cur in visited_names:
            continue
        visited_names.add(cur)
        entry = pkg_by_name.get(cur)
        if entry is None:
            continue
        rel, data = entry
        selected_rels.add(rel)
        for dep_key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            deps = data.get(dep_key)
            if not isinstance(deps, dict):
                continue
            for dep_name, dep_ver in deps.items():
                if isinstance(dep_ver, str) and dep_ver.startswith("workspace:") and dep_name in pkg_by_name:
                    if dep_name not in visited_names:
                        queue.append(dep_name)
    return selected_rels


def _extract_yaml_top_blocks(lines: list[str]) -> dict[str, list[str]]:
    """Split a top-level YAML document (pnpm-lock.yaml) into `{top_key: lines}` without PyYAML."""
    blocks: dict[str, list[str]] = {}
    cur_key: str | None = None
    cur_lines: list[str] = []
    for line in lines:
        if line and not line[0].isspace() and not line.startswith("#"):
            if cur_key is not None:
                blocks[cur_key] = cur_lines
            key_part = line.split(":", 1)[0].strip().strip("'\"")
            cur_key = key_part
            cur_lines = [line]
        elif cur_key is not None:
            cur_lines.append(line)
    if cur_key is not None:
        blocks[cur_key] = cur_lines
    return blocks


def _extract_yaml_level2_entries(block_lines: list[str]) -> dict[str, list[str]]:
    """Split 2-space indented entries under a top-level YAML mapping (`importers:`, `snapshots:`, etc.)."""
    entries: dict[str, list[str]] = {}
    cur_key: str | None = None
    cur_lines: list[str] = []
    for line in block_lines[1:]:
        if line.startswith("  ") and len(line) > 2 and not line[2].isspace() and not line.lstrip().startswith("#"):
            if cur_key is not None:
                entries[cur_key] = cur_lines
            raw = line[2:].rstrip()
            # Keys may be quoted (e.g. `'@scope/pkg@1.0.0':`) or unquoted (`apps/server:`).
            if raw.startswith("'"):
                end_q = raw.rfind("':")
                cur_key = raw[1:end_q] if end_q > 0 else raw.split(":", 1)[0].strip("'")
            elif raw.startswith('"'):
                end_q = raw.rfind('":')
                cur_key = raw[1:end_q] if end_q > 0 else raw.split(":", 1)[0].strip('"')
            else:
                cur_key = raw.split(":", 1)[0].strip()
            cur_lines = [line]
        elif cur_key is not None:
            cur_lines.append(line)
    if cur_key is not None:
        entries[cur_key] = cur_lines
    return entries


_SNAP_DEP_RE = re.compile(r"^\s{6}(?:'([^']+)'|\"([^\"]+)\"|([^:\s]+)):\s*(.+?)\s*$")
_IMP_SPEC_RE = re.compile(r"^\s{6}(?:'([^']+)'|\"([^\"]+)\"|([^:\s]+)):\s*$")
_IMP_VER_RE = re.compile(r"^\s{8}version:\s*(.+?)\s*$")


def compute_scoped_lockfile_hash(
    wt: Path,
    *,
    need_desktop: bool = False,
    include_oxlint: bool = True,
) -> str:
    """Hash ONLY the pnpm-lock.yaml closure affecting our filtered workspace packages.

    Unrelated lockfile edits (e.g. mobile/docs/evals packages like `nitro-ui-navigation`)
    produce the exact same scoped hash so both `t3-patches` and `t3-patches-autofix`
    skip redundant multi-minute `pnpm install` runs on spinning HDDs.

    Fails safe: falls back to full `pnpm-lock.yaml` SHA-256 on any unexpected YAML layout.
    """
    lockfile = wt / "pnpm-lock.yaml"
    if not lockfile.is_file():
        return ""
    try:
        selected_rels = _collect_filtered_workspace_dirs(
            wt, need_desktop=need_desktop, include_oxlint=include_oxlint
        )
        if not selected_rels:
            return sha256_file(lockfile)

        raw_lines = lockfile.read_text(encoding="utf-8").splitlines()
        top_blocks = _extract_yaml_top_blocks(raw_lines)
        if "importers" not in top_blocks or "snapshots" not in top_blocks:
            return sha256_file(lockfile)

        importers = _extract_yaml_level2_entries(top_blocks["importers"])
        snapshots = _extract_yaml_level2_entries(top_blocks["snapshots"])
        packages = _extract_yaml_level2_entries(top_blocks.get("packages", []))
        patched_deps = _extract_yaml_level2_entries(top_blocks.get("patchedDependencies", []))

        # Verify every selected workspace dir exists in lockfile importers
        if not all(rel in importers for rel in selected_rels):
            return sha256_file(lockfile)

        # Collect direct snapshot keys referenced by selected importers
        needed_snaps: set[str] = set()
        queue: list[str] = []

        def _enqueue_dep(dep_name: str, dep_ver: str) -> None:
            v = dep_ver.strip().strip("'\"")
            if not v or v.startswith("link:") or v.startswith("workspace:"):
                return
            cand = f"{dep_name}@{v}"
            if cand in snapshots and cand not in needed_snaps:
                needed_snaps.add(cand)
                queue.append(cand)
            elif v in snapshots and v not in needed_snaps:
                needed_snaps.add(v)
                queue.append(v)

        for rel in sorted(selected_rels):
            cur_dep: str | None = None
            for line in importers[rel]:
                m_dep = _IMP_SPEC_RE.match(line)
                if m_dep:
                    cur_dep = m_dep.group(1) or m_dep.group(2) or m_dep.group(3)
                    continue
                m_ver = _IMP_VER_RE.match(line)
                if m_ver and cur_dep:
                    _enqueue_dep(cur_dep, m_ver.group(1))
                    cur_dep = None

        # Transitive closure across snapshots
        while queue:
            snap_key = queue.pop()
            for line in snapshots.get(snap_key, []):
                m = _SNAP_DEP_RE.match(line)
                if m:
                    dep_name = m.group(1) or m.group(2) or m.group(3)
                    _enqueue_dep(dep_name, m.group(4))

        # Collect matching `packages` and `patchedDependencies` entries for reachable snapshots
        needed_pkgs: set[str] = set()
        for sk in needed_snaps:
            base_pkg = sk.split("(", 1)[0]
            if base_pkg in packages:
                needed_pkgs.add(base_pkg)
            if sk in packages:
                needed_pkgs.add(sk)

        h = hashlib.sha256()
        h.update(f"scoped-v1:desktop={int(need_desktop)}:oxlint={int(include_oxlint)}\n".encode("utf-8"))
        for meta_key in ("lockfileVersion", "settings", "overrides", "catalogs", "pnpmfileChecksum"):
            if meta_key in top_blocks:
                h.update(("\n".join(top_blocks[meta_key]) + "\n").encode("utf-8"))
        for rel in sorted(selected_rels):
            h.update(("\n".join(importers[rel]) + "\n").encode("utf-8"))
        for sk in sorted(needed_snaps):
            h.update(("\n".join(snapshots[sk]) + "\n").encode("utf-8"))
        for pk in sorted(needed_pkgs):
            h.update(("\n".join(packages[pk]) + "\n").encode("utf-8"))
            if pk in patched_deps:
                h.update(("\n".join(patched_deps[pk]) + "\n").encode("utf-8"))
        return "scoped:" + h.hexdigest()
    except Exception:
        return sha256_file(lockfile)


# ---------------------------------------------------------------------------
# PR Override & Patch Revision Helpers (shared by t3-patches & autofix)
# ---------------------------------------------------------------------------


def override_paths(patch_id: str, overrides_dir: Path | None = None) -> tuple[Path, Path]:
    odir = OVERRIDES_DIR if overrides_dir is None else overrides_dir
    return odir / f"{patch_id}.patch", odir / f"{patch_id}.json"


def read_pr_override(
    patch_id: str,
    *,
    live_pr_head_oid: str | None = None,
    overrides_dir: Path | None = None,
) -> tuple[Path | None, dict[str, Any] | None, str]:
    patch_file, meta_file = override_paths(patch_id, overrides_dir)
    try:
        if not patch_file.is_file() or not meta_file.is_file():
            return None, None, "no_override"
    except (OSError, ValueError):
        return None, None, "unreadable_override"
    meta = read_json_if_exists(meta_file)
    if not isinstance(meta, dict):
        return None, None, "corrupt_override_meta"
    for_oid = meta.get("for_pr_head_oid")
    if live_pr_head_oid and for_oid and live_pr_head_oid != for_oid:
        return None, meta, f"expired_head_changed:{str(for_oid)[:10]}->{live_pr_head_oid[:10]}"
    try:
        actual_sha = sha256_file(patch_file)
    except OSError:
        return None, meta, "corrupt_override_file"
    expected_sha = meta.get("override_sha256")
    if expected_sha and actual_sha != expected_sha:
        return None, meta, "override_sha_mismatch"
    return patch_file, meta, "active"


def compute_patch_rev(
    patch: dict[str, Any],
    *,
    pr_head_oid: str | None = None,
    overrides_dir: Path | None = None,
) -> str:
    if patch.get("kind") == "patch":
        raw_p = patch.get("path")
        if not isinstance(raw_p, str) or not raw_p.strip() or "\x00" in raw_p or _contains_surrogate(raw_p):
            return "missing"
        try:
            pfile = safe_expanduser(raw_p)
            return sha256_file(pfile) if pfile.is_file() else "missing"
        except (OSError, ValueError):
            return "missing"
    base = pr_head_oid or "unknown-head"
    ov_patch, ov_meta, status = read_pr_override(
        patch["id"], live_pr_head_oid=pr_head_oid, overrides_dir=overrides_dir
    )
    if status == "active" and ov_patch is not None and ov_meta is not None:
        return f"{base}+{ov_meta.get('override_sha256') or sha256_file(ov_patch)}"
    return base


# ---------------------------------------------------------------------------
# Configuration Validation & Schema v2 Upgrade
# ---------------------------------------------------------------------------


def _require_bool(val: Any, field_name: str) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"{field_name} must be a boolean, got {type(val).__name__} ({val!r})")
    return val


def _require_int(
    val: Any,
    field_name: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"{field_name} must be an integer, got {type(val).__name__} ({val!r})")
    if min_val is not None and val < min_val:
        raise ValueError(f"{field_name} must be >= {min_val}, got {val!r}")
    if max_val is not None and val > max_val:
        raise ValueError(f"{field_name} must be <= {max_val}, got {val!r}")
    return val


_ROOT_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "soft_deadline_s": (30, 86400),
    "review_line_threshold": (0, 100000),
    "max_healer_retries_per_backend": (0, 100),
    "max_healer_backends_per_target": (1, 20),
    "max_auto_runs_24h": (1, 1000),
    "max_auto_patches_24h": (1, 10000),
    "max_offline_retries": (0, 1000),
    "offline_retry_min_gap_s": (0, 86400 * 30),
    "max_transient_retries": (0, 1000),
    "transient_retry_min_gap_s": (0, 86400 * 30),
    "max_reboot_crash_retries": (0, 100),
    "max_deadline_retries": (0, 100),
    "ledger_max_entries": (1, 100000),
    "ledger_retention_days": (1, 3650),
    "backup_retain_count": (1, 1000),
    "agy_print_timeout_s": (30, 86400),
    "max_healer_retries_per_patch": (0, 100),
}


def _normalize_chain_entry(raw: dict[str, Any], *, role: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{role} entry must be an object, got {type(raw).__name__}")
    raw_backend = raw.get("backend")
    if not isinstance(raw_backend, str) or not raw_backend.strip():
        raise ValueError(f"{role} entry backend must be a non-empty string, got {raw_backend!r}")
    backend = raw_backend.strip().lower()
    if backend not in VALID_BACKENDS:
        raise ValueError(f"Unsupported backend {backend!r} in {role} (expected one of {VALID_BACKENDS})")

    enabled_val = _require_bool(raw["enabled"], f"{role}[{backend}].enabled") if "enabled" in raw else True

    default_list = DEFAULT_HEALER_CHAIN if role == "healer_chain" else DEFAULT_REVIEWER_CHAIN
    base = copy.deepcopy(next((e for e in default_list if e["backend"] == backend), default_list[0]))

    if "model" in raw:
        if not isinstance(raw["model"], str) or not raw["model"].strip():
            raise ValueError(f"{role}[{backend}].model must be a non-empty string, got {raw['model']!r}")
        model_val = raw["model"].strip()
    else:
        model_val = str(base.get("model") or "").strip()
        if not model_val:
            raise ValueError(f"{role} entry for {backend!r} is missing a model")

    if "effort" in raw:
        if not isinstance(raw["effort"], str) or not raw["effort"].strip():
            raise ValueError(f"{role}[{backend}].effort must be a non-empty string, got {raw['effort']!r}")
        effort_val = raw["effort"].strip().lower()
    else:
        effort_val = str(base.get("effort") or "high").strip().lower()

    if "provider_family" in raw:
        if not isinstance(raw["provider_family"], str) or not raw["provider_family"].strip():
            raise ValueError(
                f"{role}[{backend}].provider_family must be a non-empty string, got {raw['provider_family']!r}"
            )
        pf_val = raw["provider_family"].strip().lower()
    else:
        pf_val = BACKEND_PROVIDER_FAMILIES[backend]

    if "provider" in raw:
        if not isinstance(raw["provider"], str):
            raise ValueError(f"{role}[{backend}].provider must be a string, got {raw['provider']!r}")
        provider = raw["provider"].strip().lower()
    else:
        provider = str(base.get("provider") or "").strip().lower()

    if "timeout_s" in raw:
        timeout_val = max(30, _require_int(raw["timeout_s"], f"{role}[{backend}].timeout_s", min_val=0, max_val=86400))
    else:
        timeout_val = max(30, _require_int(base.get("timeout_s", 300), f"{role}[{backend}].timeout_s", min_val=0, max_val=86400))

    entry: dict[str, Any] = {
        **base,
        **raw,
        "backend": backend,
        "provider_family": pf_val,
        "model": model_val,
        "effort": effort_val,
        "timeout_s": timeout_val,
        "enabled": enabled_val,
    }
    if provider:
        entry["provider"] = provider
    elif backend == "hermes":
        provider = "opencode-go"
        entry["provider"] = provider

    # Hard security/quality invariant: NEVER allow minimax-m3.1-flash / minimax-m3.1 on opencode-go!
    model_low = entry["model"].lower()
    is_opencode_go = (
        provider == "opencode-go"
        or (backend == "hermes" and provider in ("", "opencode-go"))
        or "opencode-go" in model_low
    )
    if is_opencode_go:
        if "minimax-m3.1" in model_low or any(
            model_low == bad_pref or model_low.startswith(bad_pref)
            for bad_pref in FORBIDDEN_OPENCODE_GO_MODEL_PREFIXES
        ):
            raise ValueError(
                f"Forbidden model {entry['model']!r} on opencode-go in {role} "
                "(minimax-m3.1* is permanently banned on opencode-go)"
            )
    return entry


def validate_autofix_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an autofix config dict (schema v2). Raises ValueError on invalid entries."""
    if not isinstance(cfg, dict):
        raise ValueError("autofix config must be a JSON object")
    if "schema_version" in cfg:
        sv = _require_int(cfg["schema_version"], "schema_version")
        if sv not in (1, 2):
            raise ValueError(f"Unsupported schema_version {sv!r} (expected 1 or 2)")

    out = copy.deepcopy(DEFAULT_AUTOFIX_CONFIG)
    for k, v in cfg.items():
        if k == "infra_heal":
            if not isinstance(v, dict):
                raise ValueError(f"infra_heal must be a JSON object, got {type(v).__name__}")
            merged_ih = copy.deepcopy(out["infra_heal"])
            for ik, iv in v.items():
                merged_ih[ik] = copy.deepcopy(iv)
            out["infra_heal"] = merged_ih
        else:
            out[k] = copy.deepcopy(v)

    out["enabled"] = _require_bool(out.get("enabled"), "enabled")
    out["require_cross_provider_review"] = _require_bool(
        out.get("require_cross_provider_review"), "require_cross_provider_review"
    )

    healer_raw = out.get("healer_chain")
    if not isinstance(healer_raw, list) or not healer_raw:
        raise ValueError("healer_chain must be a non-empty list")
    out["healer_chain"] = [_normalize_chain_entry(item, role="healer_chain") for item in healer_raw]

    reviewer_raw = out.get("reviewer_chain")
    if not isinstance(reviewer_raw, list) or not reviewer_raw:
        raise ValueError("reviewer_chain must be a non-empty list")
    out["reviewer_chain"] = [_normalize_chain_entry(item, role="reviewer_chain") for item in reviewer_raw]

    raw_rm = out.get("review_mode")
    if not isinstance(raw_rm, str):
        raise ValueError(f"review_mode must be a string, got {type(raw_rm).__name__} ({raw_rm!r})")
    review_mode = raw_rm.strip().lower()
    if review_mode not in ("always", "auto", "never"):
        raise ValueError(f"Invalid review_mode {review_mode!r} (expected always|auto|never)")
    out["review_mode"] = review_mode

    raw_fb = out.get("healer_fallback_on")
    if not isinstance(raw_fb, list) or not raw_fb:
        raise ValueError("healer_fallback_on must be a non-empty list of strings")
    norm_fb: list[str] = []
    for idx, fb_item in enumerate(raw_fb):
        if not isinstance(fb_item, str) or not fb_item.strip():
            raise ValueError(f"healer_fallback_on[{idx}] must be a non-empty string, got {fb_item!r}")
        norm_fb.append(fb_item.strip().lower())
    out["healer_fallback_on"] = list(dict.fromkeys(norm_fb))

    for field_name, (min_val, max_val) in _ROOT_INT_BOUNDS.items():
        out[field_name] = _require_int(out.get(field_name), field_name, min_val=min_val, max_val=max_val)

    for legacy_str_field in ("backend", "agy_model", "agy_effort", "reviewer_model", "reviewer_effort"):
        val = out.get(legacy_str_field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{legacy_str_field} must be a non-empty string, got {val!r}")

    # Restrict infra_heal.allowed_files strictly to a subset of the hardcoded INFRA_ALLOWLIST_FILES.
    # Preserve an explicit empty list [] (explicit null is rejected).
    ih = out["infra_heal"]
    if not isinstance(ih, dict):
        raise ValueError("infra_heal must be a JSON object")
    req_allowed = ih.get("allowed_files")
    if not isinstance(req_allowed, list):
        raise ValueError("infra_heal.allowed_files must be a list")
    for fname in req_allowed:
        if not isinstance(fname, str) or fname not in INFRA_ALLOWLIST_FILES:
            raise ValueError(
                f"Forbidden file {fname!r} in infra_heal.allowed_files "
                f"(allowed subset: {list(INFRA_ALLOWLIST_FILES)})"
            )
    ih["allowed_files"] = list(dict.fromkeys(req_allowed))
    raw_mcl = _require_int(ih.get("max_changed_lines"), "infra_heal.max_changed_lines")
    ih["max_changed_lines"] = max(10, min(500, raw_mcl))
    raw_mcf = _require_int(ih.get("max_changed_files"), "infra_heal.max_changed_files")
    ih["max_changed_files"] = max(1, min(len(INFRA_ALLOWLIST_FILES), raw_mcf))
    _require_bool(ih.get("require_review"), "infra_heal.require_review")
    ih["require_review"] = True  # Always mandatory for infra healing
    ih["enabled"] = _require_bool(ih.get("enabled"), "infra_heal.enabled")

    out["schema_version"] = 2
    # Keep legacy fields synchronized with first enabled entries for older readers
    first_healer = next((e for e in out["healer_chain"] if e.get("enabled", True)), out["healer_chain"][0])
    out["backend"] = first_healer["backend"]
    agy_entry = next((e for e in out["healer_chain"] if e["backend"] == "agy"), None)
    if agy_entry:
        out["agy_model"] = agy_entry["model"]
        out["agy_effort"] = agy_entry["effort"]
        out["agy_print_timeout_s"] = agy_entry["timeout_s"]
    claude_rev = next((e for e in out["reviewer_chain"] if e["backend"] == "claude"), None)
    if claude_rev:
        out["reviewer_model"] = claude_rev["model"]
        out["reviewer_effort"] = claude_rev["effort"]
    return out


def resolve_effective_infra_allowed_files(
    config: dict[str, Any] | None,
    request_allowed_files: list[str] | None = None,
) -> list[str]:
    """Return strict 3-way intersection: INFRA_ALLOWLIST_FILES ∩ config_allowed_files ∩ request_allowed_files.

    Only falls back to INFRA_ALLOWLIST_FILES when an allowlist is None/omitted — NEVER when explicitly [].
    """
    ih = (config or {}).get("infra_heal")
    cfg_raw = ih.get("allowed_files") if isinstance(ih, dict) else None
    if cfg_raw is None:
        cfg_set = set(INFRA_ALLOWLIST_FILES)
    elif isinstance(cfg_raw, list):
        cfg_set = set(cfg_raw)
    else:
        cfg_set = set()

    if request_allowed_files is None:
        req_set: set[str] | None = None
    elif isinstance(request_allowed_files, list):
        req_set = set(request_allowed_files)
    else:
        req_set = set()

    return [
        f
        for f in INFRA_ALLOWLIST_FILES
        if f in cfg_set and (req_set is None or f in req_set)
    ]


def _fail_closed_corrupt_config(cfg_path: Path, detail: str) -> dict[str, Any]:
    _safe_print(
        f"[t3-patches-autofix] WARNING: corrupt or invalid autofix config at {cfg_path} ({detail}); "
        "failing closed with enabled=False and infra_heal.enabled=False.",
        file=sys.stderr,
        flush=True,
    )
    fail_closed = copy.deepcopy(DEFAULT_AUTOFIX_CONFIG)
    fail_closed["enabled"] = False
    fail_closed["infra_heal"]["enabled"] = False
    fail_closed["config_corrupt"] = True
    return validate_autofix_config(fail_closed)


def load_autofix_config(path: Path | None = None) -> dict[str, Any]:
    """Load `~/.config/t3-patches/autofix.json`, cleanly upgrading v1 flat configs to schema v2.

    If `cfg_path` does not exist, returns defaults (`DEFAULT_AUTOFIX_CONFIG`).
    If `cfg_path` exists and is symlinked, unreadable, malformed JSON, non-object, or fails schema
    validation (including strict boolean typing, forbidden models/files, bad v1 fields), fails CLOSED
    (`enabled=False`, `infra_heal.enabled=False`, `config_corrupt=True`) rather than failing open or raising.
    """
    cfg_path = AUTOFIX_CONFIG_PATH if path is None else path
    cfg = copy.deepcopy(DEFAULT_AUTOFIX_CONFIG)
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return validate_autofix_config(cfg)
    raw = _read_regular_file_nofollow(cfg_path, max_bytes=4 * 1024 * 1024)
    if raw is None:
        detail = "symlinked autofix config disallowed" if cfg_path.is_symlink() else "not a readable regular file"
        return _fail_closed_corrupt_config(cfg_path, detail)
    try:
        user_cfg = json.loads(raw.decode("utf-8"))
        if not isinstance(user_cfg, dict):
            return _fail_closed_corrupt_config(cfg_path, f"expected JSON object, got {type(user_cfg).__name__}")

        if "schema_version" in user_cfg:
            sv = _require_int(user_cfg["schema_version"], "schema_version")
            if sv not in (1, 2):
                raise ValueError(f"Unsupported schema_version {sv!r} (expected 1 or 2)")
        else:
            sv = None
        is_v1 = (sv == 1 or sv is None) and "healer_chain" not in user_cfg and "reviewer_chain" not in user_cfg
        if is_v1:
            # Upgrade v1 flat fields cleanly onto v2 chains
            if "backend" in user_cfg:
                if not isinstance(user_cfg["backend"], str) or not user_cfg["backend"].strip():
                    raise ValueError(f"backend must be a non-empty string, got {user_cfg['backend']!r}")
                v1_backend = user_cfg["backend"].strip().lower()
            else:
                v1_backend = ""
            if "agy_model" in user_cfg and (not isinstance(user_cfg["agy_model"], str) or not user_cfg["agy_model"].strip()):
                raise ValueError(f"agy_model must be a non-empty string, got {user_cfg['agy_model']!r}")
            if "agy_effort" in user_cfg and (not isinstance(user_cfg["agy_effort"], str) or not user_cfg["agy_effort"].strip()):
                raise ValueError(f"agy_effort must be a non-empty string, got {user_cfg['agy_effort']!r}")
            v1_agy_timeout = (
                _require_int(user_cfg["agy_print_timeout_s"], "agy_print_timeout_s", min_val=30, max_val=86400)
                if "agy_print_timeout_s" in user_cfg
                else None
            )
            if "reviewer_model" in user_cfg and (
                not isinstance(user_cfg["reviewer_model"], str) or not user_cfg["reviewer_model"].strip()
            ):
                raise ValueError(f"reviewer_model must be a non-empty string, got {user_cfg['reviewer_model']!r}")
            if "reviewer_effort" in user_cfg and (
                not isinstance(user_cfg["reviewer_effort"], str) or not user_cfg["reviewer_effort"].strip()
            ):
                raise ValueError(f"reviewer_effort must be a non-empty string, got {user_cfg['reviewer_effort']!r}")
            v1_max_retries = (
                _require_int(
                    user_cfg["max_healer_retries_per_patch"],
                    "max_healer_retries_per_patch",
                    min_val=0,
                    max_val=100,
                )
                if "max_healer_retries_per_patch" in user_cfg
                else None
            )

            healer_chain = copy.deepcopy(DEFAULT_HEALER_CHAIN)
            reviewer_chain = copy.deepcopy(DEFAULT_REVIEWER_CHAIN)
            for entry in healer_chain:
                if entry["backend"] == "agy":
                    if "agy_model" in user_cfg:
                        entry["model"] = user_cfg["agy_model"].strip()
                    if "agy_effort" in user_cfg:
                        entry["effort"] = user_cfg["agy_effort"].strip()
                    if v1_agy_timeout is not None:
                        entry["timeout_s"] = v1_agy_timeout
            for entry in reviewer_chain:
                if entry["backend"] == "claude":
                    if "reviewer_model" in user_cfg:
                        entry["model"] = user_cfg["reviewer_model"].strip()
                    if "reviewer_effort" in user_cfg:
                        entry["effort"] = user_cfg["reviewer_effort"].strip()
            if v1_backend in VALID_BACKENDS:
                # Promote requested v1 primary backend to the front of healer_chain
                healer_chain.sort(key=lambda e: 0 if e["backend"] == v1_backend else 1)
            merged = copy.deepcopy(cfg)
            for k, v in user_cfg.items():
                merged[k] = v
            merged["healer_chain"] = healer_chain
            merged["reviewer_chain"] = reviewer_chain
            if v1_max_retries is not None and "max_healer_retries_per_backend" not in user_cfg:
                merged["max_healer_retries_per_backend"] = v1_max_retries
            return validate_autofix_config(merged)

        merged = copy.deepcopy(cfg)
        for k, v in user_cfg.items():
            merged[k] = v
        return validate_autofix_config(merged)
    except (ValueError, TypeError, KeyError, OverflowError, json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return _fail_closed_corrupt_config(cfg_path, f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Request Contract (Schema v2, backward-compat with v1 target_patches)
# ---------------------------------------------------------------------------


def build_autofix_request(
    *,
    target_version: str,
    target_commit: str,
    targets: list[dict[str, Any]],
    source: str = "sync",
    file_to_patches: dict[str, list[str]] | None = None,
    infra_hashes: dict[str, str] | None = None,
    defer_half_patched_build: bool = False,
) -> dict[str, Any]:
    """Build a canonical schema_version=2 autofix-request.json payload."""
    norm_targets: list[dict[str, Any]] = []
    legacy_patches: list[dict[str, Any]] = []
    kinds: set[str] = set()

    for raw in targets:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        tk = str(raw.get("target_kind") or ("infra" if str(raw["id"]).startswith("infra:") else "patch"))
        kinds.add(tk)
        rev = str(raw.get("rev") or raw.get("patch_rev") or "")
        item = copy.deepcopy(raw)
        item["target_kind"] = tk
        if rev:
            item["rev"] = rev
            if tk == "patch":
                item["patch_rev"] = rev
        norm_targets.append(item)
        if tk == "patch":
            legacy_patches.append(item)

    if kinds == {"infra"}:
        overall_kind = "infra"
    elif kinds == {"patch"} or not kinds:
        overall_kind = "patch"
    else:
        overall_kind = "mixed"

    ts_compact = now_utc().strftime("%Y%m%dT%H%M%SZ")
    return {
        "schema_version": 2,
        "request_id": f"{ts_compact}-{(target_commit or 'unknown')[:10]}",
        "requested_at": now_iso(),
        "target_version": target_version,
        "target_commit": target_commit,
        "source": source,
        "target_kind": overall_kind,
        "defer_half_patched_build": bool(defer_half_patched_build),
        "targets": norm_targets,
        "target_patches": legacy_patches,
        "file_to_patches": file_to_patches or {},
        "infra_hashes": infra_hashes or {},
    }


def normalize_autofix_request(req: dict[str, Any]) -> dict[str, Any]:
    """Normalize either a v1 (`target_patches`) or v2 (`targets`) request into canonical v2 form."""
    if not isinstance(req, dict):
        return {}
    raw_targets = req.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raw_targets = req.get("target_patches") if isinstance(req.get("target_patches"), list) else []

    norm_targets: list[dict[str, Any]] = []
    legacy_patches: list[dict[str, Any]] = []
    kinds: set[str] = set()
    for raw in raw_targets:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        tk = str(raw.get("target_kind") or ("infra" if str(raw["id"]).startswith("infra:") else "patch"))
        kinds.add(tk)
        item = copy.deepcopy(raw)
        item["target_kind"] = tk
        rev = str(item.get("rev") or item.get("patch_rev") or "")
        if rev:
            item["rev"] = rev
            if tk == "patch":
                item["patch_rev"] = rev
        norm_targets.append(item)
        if tk == "patch":
            legacy_patches.append(item)

    if kinds == {"infra"}:
        overall_kind = "infra"
    elif kinds == {"patch"} or not kinds:
        overall_kind = "patch"
    else:
        overall_kind = "mixed"

    # Infer defer_half_patched_build for legacy v1 requests: True for apply_conflict / reconcile_catchup
    if "defer_half_patched_build" in req:
        defer_half = bool(req["defer_half_patched_build"])
    else:
        src = str(req.get("source") or "")
        defer_half = src in ("sync_on_update", "sync", "reconcile_catchup") or any(
            t.get("failure_kind") == "apply_conflict" for t in norm_targets
        )

    return {
        "schema_version": 2,
        "request_id": req.get("request_id") or f"v1-{str(req.get('target_commit') or 'unknown')[:10]}",
        "requested_at": req.get("requested_at") or now_iso(),
        "target_version": str(req.get("target_version") or ""),
        "target_commit": str(req.get("target_commit") or ""),
        "source": str(req.get("source") or "request"),
        "target_kind": str(req.get("target_kind") or overall_kind),
        "defer_half_patched_build": defer_half,
        "targets": norm_targets,
        "target_patches": legacy_patches,
        "file_to_patches": req.get("file_to_patches") if isinstance(req.get("file_to_patches"), dict) else {},
        "infra_hashes": req.get("infra_hashes") if isinstance(req.get("infra_hashes"), dict) else {},
    }


# ---------------------------------------------------------------------------
# SIGTERM / Shutdown Classification
# ---------------------------------------------------------------------------


def detect_sigterm_reason(
    elapsed_s: float,
    soft_deadline_s: float,
    unit_timeout_s: float = 1800.0,
) -> str:
    """Distinguish reboot/shutdown SIGTERM from systemd TimeoutStartSec SIGTERM."""
    # Check systemd system/user state first (fast, non-blocking).
    for cmd in (
        ["systemctl", "is-system-running"],
        ["systemctl", "--user", "show", "-p", "SystemState", "--value"],
    ):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=False)
            state = (proc.stdout or "").strip().lower()
            if state in ("stopping", "offline", "maintenance"):
                return "sigterm_shutdown"
        except Exception:
            pass

    # If elapsed runtime is near/above unit TimeoutStartSec, classify as unit timeout.
    if elapsed_s >= max(soft_deadline_s + 60.0, unit_timeout_s - 90.0):
        return "sigterm_unit_timeout"

    # Check if run happened inside systemd service and stopped early (reboot/session stop/manual stop).
    try:
        cg = Path("/proc/self/cgroup").read_text(encoding="utf-8", errors="ignore")
        if "t3-patches-autofix.service" in cg:
            return "sigterm_shutdown"
    except OSError:
        pass
    return "sigterm_manual"


# ---------------------------------------------------------------------------
# Canonical Schema v2 Attempt Ledger & 24h Circuit Breaker
# ---------------------------------------------------------------------------


def _load_valid_ledger_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a ledger JSON file via O_NOFOLLOW and validate required schema keys."""
    raw = _read_regular_file_nofollow(path, max_bytes=32 * 1024 * 1024)
    if raw is None:
        if path.is_symlink():
            return None, "refusing symlinked ledger file"
        return None, "not a readable regular file"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(parsed, dict):
        return None, f"expected JSON object, got {type(parsed).__name__}"
    ver = parsed.get("version")
    if isinstance(ver, bool) or ver not in (1, 2):
        return None, f"missing or unsupported 'version' field ({ver!r})"
    if not isinstance(parsed.get("entries"), dict):
        return None, f"missing or malformed 'entries' field ({type(parsed.get('entries')).__name__})"
    if not isinstance(parsed.get("runs"), list):
        return None, f"missing or malformed 'runs' field ({type(parsed.get('runs')).__name__})"
    return parsed, None


class AutofixLedger:
    @staticmethod
    def backup_path_for(path: Path) -> Path:
        return path.with_name(f"{path.name}.bak")

    def __init__(
        self,
        path: Path = LEDGER_FILE,
        config: dict[str, Any] | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.path = path
        self.config = config or load_autofix_config()
        self.read_only = read_only
        self.recovered_from_backup = False
        self.quarantined_corrupt_path: Path | None = None

        data: dict[str, Any] | None = None
        bak_path = self.backup_path_for(path)
        primary_present = path.exists() or path.is_symlink()

        if primary_present:
            parsed, parse_err = _load_valid_ledger_dict(path)
            if parsed is not None:
                data = parsed
            else:
                quarantine_note = ""
                if not read_only and not path.is_symlink():
                    raw_corrupt = _read_regular_file_nofollow(path, max_bytes=32 * 1024 * 1024)
                    if raw_corrupt is not None:
                        ts = now_utc().strftime("%Y%m%dT%H%M%S")
                        q_path = path.with_name(f"{path.name}.corrupt-{ts}")
                        suffix = 1
                        while q_path.exists():
                            q_path = path.with_name(f"{path.name}.corrupt-{ts}-{suffix}")
                            suffix += 1
                        try:
                            write_bytes_atomic(q_path, raw_corrupt, mode=0o600, fsync_file=True)
                            self.quarantined_corrupt_path = q_path
                            quarantine_note = f" (quarantined copy to {q_path})"
                        except OSError as q_exc:
                            quarantine_note = f" (failed to quarantine copy: {q_exc})"

                bak_parsed: dict[str, Any] | None = None
                bak_err: str | None = None
                if bak_path.exists() or bak_path.is_symlink():
                    bak_parsed, bak_err = _load_valid_ledger_dict(bak_path)
                if bak_parsed is not None:
                    data = bak_parsed
                    self.recovered_from_backup = True
                    _safe_print(
                        f"[t3-patches-autofix] WARNING: primary ledger {path} is corrupt ({parse_err}){quarantine_note}; "
                        f"recovered from shadow backup {bak_path}.",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    bak_note = (
                        f"; shadow backup {bak_path} also invalid ({bak_err})"
                        if bak_err
                        else f"; no valid shadow backup at {bak_path}"
                    )
                    _safe_print(
                        f"[t3-patches-autofix] WARNING: primary ledger {path} is corrupt ({parse_err}){quarantine_note}"
                        f"{bak_note}; starting with empty ledger.",
                        file=sys.stderr,
                        flush=True,
                    )
        elif bak_path.exists() or bak_path.is_symlink():
            bak_parsed, bak_err = _load_valid_ledger_dict(bak_path)
            if bak_parsed is not None:
                data = bak_parsed
                self.recovered_from_backup = True
                _safe_print(
                    f"[t3-patches-autofix] WARNING: primary ledger {path} is missing; "
                    f"recovered from shadow backup {bak_path}.",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                _safe_print(
                    f"[t3-patches-autofix] WARNING: primary ledger {path} is missing and shadow backup {bak_path} "
                    f"is invalid ({bak_err}); starting with empty ledger.",
                    file=sys.stderr,
                    flush=True,
                )

        if not isinstance(data, dict):
            data = {"version": 2, "entries": {}, "runs": []}
        data["version"] = 2
        if not isinstance(data.get("entries"), dict):
            data["entries"] = {}
        if not isinstance(data.get("runs"), list):
            data["runs"] = []
        self.data = copy.deepcopy(data)

        if self.recovered_from_backup and not self.read_only:
            try:
                write_json_atomic(self.path, self.data, fsync_file=True)
            except OSError as exc:
                _safe_print(
                    f"[t3-patches-autofix] WARNING: failed to restore primary ledger {self.path} from backup: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

    @staticmethod
    def make_key(
        nightly_commit: str,
        patch_id: str,
        patch_rev: str,
        target_kind: str = "patch",
    ) -> str:
        tk = target_kind or "patch"
        return f"{nightly_commit}:{tk}:{patch_id}:{patch_rev}"

    @staticmethod
    def make_v1_key(nightly_commit: str, patch_id: str, patch_rev: str) -> str:
        return f"{nightly_commit}:{patch_id}:{patch_rev}"

    @staticmethod
    def canonicalize_key(key: str) -> str:
        """Canonicalize a 3-part v1 ledger key (`commit:patch_id:patch_rev`) into v2 (`commit:patch:patch_id:patch_rev`)."""
        raw = str(key or "")
        parts = raw.split(":")
        if len(parts) == 3 and all(parts):
            return f"{parts[0]}:patch:{parts[1]}:{parts[2]}"
        return raw

    def _lookup_entry(
        self,
        nightly_commit: str,
        target_id: str,
        target_rev: str,
        target_kind: str = "patch",
    ) -> tuple[str, dict[str, Any] | None]:
        v2_key = self.make_key(nightly_commit, target_id, target_rev, target_kind=target_kind)
        v2_raw = self.data["entries"].get(v2_key)
        v2_entry = v2_raw if isinstance(v2_raw, dict) else None
        v1_key: str | None = None
        v1_entry: dict[str, Any] | None = None
        if target_kind == "patch":
            v1_key = self.make_v1_key(nightly_commit, target_id, target_rev)
            v1_raw = self.data["entries"].get(v1_key)
            if isinstance(v1_raw, dict):
                v1_entry = v1_raw

        # Rollback suppression takes strict precedence across BOTH v2 and v1 keys.
        if v2_entry is not None and v2_entry.get("status") == "rolled_back_by_user":
            return v2_key, v2_entry
        if v1_entry is not None and v1_entry.get("status") == "rolled_back_by_user":
            assert v1_key is not None
            return v1_key, v1_entry
        if v2_entry is not None:
            return v2_key, v2_entry
        if v1_entry is not None:
            assert v1_key is not None
            return v1_key, v1_entry
        return v2_key, None

    def save(self, *, now: datetime | None = None) -> None:
        if self.read_only:
            return
        self.prune(now=now)
        write_json_atomic(self.path, self.data, fsync_file=True)
        if isinstance(self.data, dict):
            bak_path = self.backup_path_for(self.path)
            try:
                write_json_atomic(bak_path, self.data, mode=0o600, fsync_file=True)
            except OSError as exc:
                _safe_print(
                    f"[t3-patches-autofix] WARNING: failed to write ledger shadow backup {bak_path}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

    def has_unbounded_timestamps(self, now: datetime | None = None) -> bool:
        """Return True if any run or entry has missing/unparseable or future-skewed timestamps."""
        now = _normalize_utc(now)
        max_allowed = now + MAX_FUTURE_CLOCK_SKEW
        for r in self.data.get("runs") or []:
            if not isinstance(r, dict):
                return True
            dt = parse_iso(r.get("at"))
            if dt is None or dt > max_allowed:
                return True
        for entry in (self.data.get("entries") or {}).values():
            if not isinstance(entry, dict):
                return True
            dt_upd = parse_iso(entry.get("updated_at"))
            if dt_upd is None or dt_upd > max_allowed:
                return True
            if "started_at" in entry and entry["started_at"] is not None:
                dt_start = parse_iso(entry.get("started_at"))
                if dt_start is None or dt_start > max_allowed:
                    return True
        return False

    def prune(self, now: datetime | None = None) -> None:
        now = _normalize_utc(now)
        now_iso_str = now.isoformat()
        max_allowed = now + MAX_FUTURE_CLOCK_SKEW
        max_days = self._safe_config_int("ledger_retention_days", 30, min_val=1, max_val=3650)
        max_entries = self._safe_config_int("ledger_max_entries", 200, min_val=1, max_val=100000)
        cutoff = now - timedelta(days=max_days)

        kept: list[tuple[str, dict[str, Any], datetime]] = []
        for k, entry in list(self.data["entries"].items()):
            if not isinstance(entry, dict):
                continue
            dt_upd = parse_iso(entry.get("updated_at"))
            has_started = "started_at" in entry and entry.get("started_at") is not None
            dt_start = parse_iso(entry.get("started_at")) if has_started else None
            if has_started and (dt_start is None or dt_start > max_allowed):
                entry["started_at"] = now_iso_str
                dt_start = now
            if dt_upd is not None and dt_upd > max_allowed:
                entry["updated_at"] = now_iso_str
                dt_upd = now
            dt = dt_upd if dt_upd is not None else (dt_start if dt_start is not None else now)
            if dt >= cutoff:
                if dt_upd is None:
                    entry["updated_at"] = now_iso_str
                kept.append((k, entry, dt))
        kept.sort(key=lambda item: item[2], reverse=True)
        self.data["entries"] = {k: v for k, v, _ in kept[:max_entries]}

        kept_runs: list[dict[str, Any]] = []
        for r in self.data["runs"]:
            if not isinstance(r, dict):
                continue
            dt = parse_iso(r.get("at"))
            if dt is None or dt > max_allowed:
                r["at"] = now_iso_str
                dt = now
            if dt >= cutoff:
                kept_runs.append(r)
        self.data["runs"] = kept_runs[-max_entries:]

    def reconcile_orphans(self, *, autofix_lock_active: bool, now: datetime | None = None) -> list[str]:
        if autofix_lock_active:
            return []
        now = _normalize_utc(now)
        recovered: list[str] = []
        for key, entry in self.data["entries"].items():
            if isinstance(entry, dict) and entry.get("status") == "in_progress":
                entry["status"] = "crashed"
                entry["crashed_at"] = now.isoformat()
                entry["updated_at"] = now.isoformat()
                recovered.append(key)
        return recovered

    def is_eligible(
        self,
        nightly_commit: str,
        patch_id: str,
        patch_rev: str,
        *,
        target_kind: str = "patch",
        allowed_files: list[str] | None = None,
        force: bool = False,
        now: datetime | None = None,
        current_boot_id: str | None = None,
        autofix_lock_active: bool = False,
    ) -> tuple[bool, str]:
        if target_kind == "infra":
            eff_allowed = resolve_effective_infra_allowed_files(self.config, allowed_files)
            if not eff_allowed:
                return False, "infra_empty_allowlist"
            if not force and not bool((self.config.get("infra_heal") or {}).get("enabled", True)):
                return False, "infra_heal_disabled"
        if force:
            return True, "forced"
        now = _normalize_utc(now)
        boot_id = current_boot_id or get_boot_id()
        _, entry = self._lookup_entry(nightly_commit, patch_id, patch_rev, target_kind=target_kind)
        if not isinstance(entry, dict):
            return True, "unattempted"

        status = str(entry.get("status") or "")
        if status == "in_progress" and not autofix_lock_active:
            status = "crashed"

        if status == "rolled_back_by_user":
            return False, "rolled_back_by_user"
        if status == "in_progress":
            return False, "in_progress"
        if status == "crashed":
            max_reboot = self._safe_config_int("max_reboot_crash_retries", 2, min_val=0, max_val=100)
            retries = self._safe_entry_counter(entry, "reboot_retries", default_if_corrupt=max_reboot)
            if entry.get("boot_id") and entry.get("boot_id") != boot_id and retries < max_reboot:
                return True, "reboot_crash_recovery"
            return False, "crashed_same_boot" if entry.get("boot_id") == boot_id else "reboot_retries_exhausted"
        if status == "terminated_sigterm":
            reason = str(entry.get("termination_reason") or "")
            if reason == "sigterm_unit_timeout":
                return False, "already_attempted:sigterm_unit_timeout"
            max_reboot = self._safe_config_int("max_reboot_crash_retries", 2, min_val=0, max_val=100)
            retries = self._safe_entry_counter(entry, "reboot_retries", default_if_corrupt=max_reboot)
            if entry.get("boot_id") and entry.get("boot_id") != boot_id and retries < max_reboot:
                return True, "reboot_sigterm_recovery"
            return False, (
                "terminated_sigterm_same_boot"
                if entry.get("boot_id") == boot_id
                else "reboot_retries_exhausted"
            )
        if status == "deferred_infra_blocked":
            return True, "deferred_infra_blocked_retry"
        if status == "deferred_unstarted":
            return True, "deferred_unstarted_retry"
        if status == "deferred_deadline":
            max_dl = self._safe_config_int("max_deadline_retries", 2, min_val=0, max_val=100)
            retries = self._safe_entry_counter(entry, "deadline_retries", default_if_corrupt=max_dl)
            if retries < max_dl:
                return True, "deferred_deadline_retry"
            return False, "deadline_retries_exhausted"
        if status == "deferred_offline":
            max_off = self._safe_config_int("max_offline_retries", 3, min_val=0, max_val=1000)
            gap_s = self._safe_config_int("offline_retry_min_gap_s", 1800, min_val=0, max_val=86400 * 30)
            retries = self._safe_entry_counter(entry, "offline_retries", default_if_corrupt=max_off)
            if retries >= max_off:
                return False, "offline_retries_exhausted"
            last_dt = parse_iso(entry.get("updated_at"))
            if last_dt is None or last_dt > now + MAX_FUTURE_CLOCK_SKEW or (now - last_dt).total_seconds() < gap_s:
                return False, "offline_cooldown"
            return True, "offline_retry"
        if status in ("quota_exhausted", "auth_failed"):
            max_tr = self._safe_config_int("max_transient_retries", 3, min_val=0, max_val=1000)
            gap_s = self._safe_config_int("transient_retry_min_gap_s", 6 * 3600, min_val=0, max_val=86400 * 30)
            retries = self._safe_entry_counter(entry, "transient_retries", default_if_corrupt=max_tr)
            if retries >= max_tr:
                return False, f"{status}_retries_exhausted"
            last_dt = parse_iso(entry.get("updated_at"))
            if last_dt is None or last_dt > now + MAX_FUTURE_CLOCK_SKEW or (now - last_dt).total_seconds() < gap_s:
                return False, f"{status}_cooldown"
            return True, f"{status}_retry"
        # Backward compat: old v1 ledger entry where reboot SIGTERM was misclassified as timeout
        if (
            status == "timeout"
            and "received SIGTERM" in f"{entry.get('summary') or ''} {entry.get('reason') or ''}"
            and entry.get("boot_id")
            and entry.get("boot_id") != boot_id
        ):
            max_reboot = self._safe_config_int("max_reboot_crash_retries", 2, min_val=0, max_val=100)
            retries = self._safe_entry_counter(entry, "reboot_retries", default_if_corrupt=max_reboot)
            if retries < max_reboot:
                return True, "reboot_sigterm_recovery"
        return False, f"already_attempted:{status}"

    @staticmethod
    def _is_strict_nonneg_int(val: Any) -> bool:
        return isinstance(val, int) and not isinstance(val, bool) and val >= 0

    @staticmethod
    def _safe_coerce_int(val: Any, default: int | None = None) -> int | None:
        if isinstance(val, bool):
            return default
        if isinstance(val, float) and not math.isfinite(val):
            return default
        try:
            return int(val)
        except (ValueError, TypeError, OverflowError):
            return default

    def _safe_config_int(
        self,
        key: str,
        default: int,
        *,
        min_val: int = 0,
        max_val: int | None = None,
    ) -> int:
        cfg = self.config if isinstance(self.config, dict) else {}
        raw = cfg.get(key, default)
        val = raw if (isinstance(raw, int) and not isinstance(raw, bool)) else default
        if val < min_val:
            val = min_val
        if max_val is not None and val > max_val:
            val = max_val
        return val

    @classmethod
    def _safe_entry_counter(cls, entry: dict[str, Any], key: str, *, default_if_corrupt: int) -> int:
        if key not in entry:
            return 0
        val = entry.get(key)
        if not cls._is_strict_nonneg_int(val):
            return default_if_corrupt
        return val

    def check_circuit_breaker(
        self,
        *,
        force: bool = False,
        now: datetime | None = None,
        extra_attempts: int = 0,
    ) -> tuple[bool, str, dict[str, int]]:
        now = _normalize_utc(now)
        cutoff = now - timedelta(hours=24)
        runs_24h = 0
        patches_24h = 0
        for r in self.data["runs"]:
            if not isinstance(r, dict):
                continue
            if r.get("forced") or r.get("dry_run"):
                continue
            if r.get("counts_toward_24h_cap") is False:
                continue
            if r.get("termination_reason") == "sigterm_shutdown":
                continue
            dt = parse_iso(r.get("at"))
            if dt is not None and dt < cutoff:
                continue
            raw_attempts = r.get("llm_patch_attempts", 0)
            if self._is_strict_nonneg_int(raw_attempts):
                if raw_attempts == 0:
                    continue
                runs_24h += 1
                patches_24h += raw_attempts
            else:
                # Fail closed: corrupt llm_patch_attempts inside the 24h window must
                # count toward the 24h cap rather than being silently skipped.
                runs_24h += 1
                patches_24h += 1

        safe_extra = extra_attempts if self._is_strict_nonneg_int(extra_attempts) else 0
        effective_patches_24h = patches_24h + safe_extra
        max_runs = self._safe_config_int("max_auto_runs_24h", 4, min_val=1, max_val=1000)
        max_patches = self._safe_config_int("max_auto_patches_24h", 12, min_val=1, max_val=10000)
        counts = {
            "runs_24h": runs_24h,
            "max_runs_24h": max_runs,
            "patches_24h": effective_patches_24h,
            "max_patches_24h": max_patches,
        }
        if force:
            return True, "forced", counts
        if runs_24h >= max_runs:
            return False, f"24h run cap reached ({runs_24h}/{max_runs})", counts
        if effective_patches_24h >= max_patches:
            return False, f"24h patch attempt cap reached ({effective_patches_24h}/{max_patches})", counts
        return True, "ok", counts

    def mark_in_progress(
        self,
        nightly_commit: str,
        patch_id: str,
        patch_rev: str,
        *,
        failure_kind: str,
        target_kind: str = "patch",
        boot_id: str | None = None,
        now: datetime | None = None,
    ) -> str:
        now = _normalize_utc(now)
        cur_boot = boot_id or get_boot_id()
        existing_key, prev = self._lookup_entry(nightly_commit, patch_id, patch_rev, target_kind=target_kind)
        prev = prev if isinstance(prev, dict) else {}
        key = self.make_key(nightly_commit, patch_id, patch_rev, target_kind=target_kind)
        if existing_key != key and existing_key in self.data["entries"]:
            self.data["entries"].pop(existing_key, None)

        max_reboot = self._safe_config_int("max_reboot_crash_retries", 2, min_val=0, max_val=100)
        max_dl = self._safe_config_int("max_deadline_retries", 2, min_val=0, max_val=100)
        max_off = self._safe_config_int("max_offline_retries", 3, min_val=0, max_val=1000)
        max_tr = self._safe_config_int("max_transient_retries", 3, min_val=0, max_val=1000)
        reboot_retries = self._safe_entry_counter(prev, "reboot_retries", default_if_corrupt=max_reboot)
        deadline_retries = self._safe_entry_counter(prev, "deadline_retries", default_if_corrupt=max_dl)
        offline_retries = self._safe_entry_counter(prev, "offline_retries", default_if_corrupt=max_off)
        transient_retries = self._safe_entry_counter(prev, "transient_retries", default_if_corrupt=max_tr)
        prev_attempts = self._safe_entry_counter(prev, "attempts", default_if_corrupt=0)
        prev_status = str(prev.get("status") or "")
        if prev_status in ("in_progress", "crashed", "terminated_sigterm") or (
            prev_status == "timeout"
            and "received SIGTERM" in f"{prev.get('summary') or ''} {prev.get('reason') or ''}"
        ):
            if prev.get("boot_id") and prev.get("boot_id") != cur_boot:
                reboot_retries += 1

        self.data["entries"][key] = {
            "target_kind": target_kind,
            "nightly_commit": nightly_commit,
            "target_id": patch_id,
            "patch_id": patch_id,
            "target_rev": patch_rev,
            "patch_rev": patch_rev,
            "failure_kind": failure_kind,
            "status": "in_progress",
            "termination_reason": None,
            "boot_id": cur_boot,
            "attempts": prev_attempts + 1,
            "offline_retries": offline_retries,
            "transient_retries": transient_retries,
            "reboot_retries": reboot_retries,
            "deadline_retries": deadline_retries,
            "backends_tried": list(prev.get("backends_tried")) if isinstance(prev.get("backends_tried"), list) else [],
            "started_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        self.save(now=now)
        return key

    def record_outcome(
        self,
        nightly_commit: str,
        patch_id: str,
        patch_rev: str,
        status: str,
        *,
        target_kind: str = "patch",
        summary: str = "",
        report_path: str | None = None,
        backup_id: str | None = None,
        termination_reason: str | None = None,
        backends_tried: list[dict[str, Any]] | None = None,
        reviewer_used: dict[str, Any] | None = None,
        boot_id: str | None = None,
        failure_kind: str | None = None,
        now: datetime | None = None,
    ) -> str:
        now = _normalize_utc(now)
        existing_key, prev = self._lookup_entry(nightly_commit, patch_id, patch_rev, target_kind=target_kind)
        prev = prev if isinstance(prev, dict) else {}
        key = self.make_key(nightly_commit, patch_id, patch_rev, target_kind=target_kind)
        if existing_key != key and existing_key in self.data["entries"]:
            self.data["entries"].pop(existing_key, None)

        max_reboot = self._safe_config_int("max_reboot_crash_retries", 2, min_val=0, max_val=100)
        max_dl = self._safe_config_int("max_deadline_retries", 2, min_val=0, max_val=100)
        max_off = self._safe_config_int("max_offline_retries", 3, min_val=0, max_val=1000)
        max_tr = self._safe_config_int("max_transient_retries", 3, min_val=0, max_val=1000)
        offline_retries = self._safe_entry_counter(prev, "offline_retries", default_if_corrupt=max_off)
        transient_retries = self._safe_entry_counter(prev, "transient_retries", default_if_corrupt=max_tr)
        deadline_retries = self._safe_entry_counter(prev, "deadline_retries", default_if_corrupt=max_dl)
        reboot_retries = self._safe_entry_counter(prev, "reboot_retries", default_if_corrupt=max_reboot)
        if status == "deferred_offline":
            offline_retries += 1
        elif status in ("quota_exhausted", "auth_failed"):
            transient_retries += 1
        elif status == "deferred_deadline":
            deadline_retries += 1
        # Note: `deferred_infra_blocked` and `deferred_unstarted` are non-consuming and never increment any retry counter.

        entry: dict[str, Any] = {
            **prev,
            "target_kind": target_kind,
            "nightly_commit": nightly_commit,
            "target_id": patch_id,
            "patch_id": patch_id,
            "target_rev": patch_rev,
            "patch_rev": patch_rev,
            "status": status,
            "termination_reason": termination_reason,
            "boot_id": boot_id or prev.get("boot_id") or get_boot_id(),
            "summary": scrub_secret_patterns(summary)[:500],
            "offline_retries": offline_retries,
            "transient_retries": transient_retries,
            "reboot_retries": reboot_retries,
            "deadline_retries": deadline_retries,
            "updated_at": now.isoformat(),
        }
        if failure_kind:
            entry["failure_kind"] = failure_kind
        if backends_tried is not None:
            entry["backends_tried"] = backends_tried
        if reviewer_used is not None:
            entry["reviewer_used"] = reviewer_used
        if report_path:
            entry["report_path"] = report_path
        if backup_id:
            entry["backup_id"] = backup_id
        self.data["entries"][key] = entry
        self.save(now=now)
        return key

    def record_run(
        self,
        *,
        target_version: str,
        target_commit: str,
        status: str,
        llm_patch_attempts: int,
        forced: bool,
        dry_run: bool,
        report_path: str | None = None,
        target_kind: str = "patch",
        termination_reason: str | None = None,
        counts_toward_24h_cap: bool | None = None,
        boot_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        now = _normalize_utc(now)
        safe_attempts = llm_patch_attempts if self._is_strict_nonneg_int(llm_patch_attempts) else 0
        if counts_toward_24h_cap is None:
            counts_toward_24h_cap = not (
                forced
                or dry_run
                or safe_attempts <= 0
                or termination_reason == "sigterm_shutdown"
            )
        self.data["runs"].append(
            {
                "at": now.isoformat(),
                "boot_id": boot_id or get_boot_id(),
                "target_version": target_version,
                "target_commit": target_commit,
                "target_kind": target_kind,
                "status": status,
                "termination_reason": termination_reason,
                "llm_patch_attempts": safe_attempts,
                "forced": bool(forced),
                "dry_run": bool(dry_run),
                "counts_toward_24h_cap": bool(counts_toward_24h_cap),
                "report_path": report_path,
            }
        )
        self.save(now=now)

    def mark_rolled_back(self, keys: list[str], *, now: datetime | None = None) -> None:
        now = _normalize_utc(now)
        for raw_key in keys:
            canon_key = self.canonicalize_key(raw_key)
            existing_v2 = self.data["entries"].get(canon_key)
            existing_v1 = self.data["entries"].get(raw_key) if raw_key != canon_key else None
            base: dict[str, Any] = {}
            if isinstance(existing_v1, dict):
                base.update(existing_v1)
            if isinstance(existing_v2, dict):
                base.update(existing_v2)
            if raw_key != canon_key:
                parts = str(raw_key).split(":")
                if len(parts) == 3 and all(parts):
                    base.setdefault("target_kind", "patch")
                    base.setdefault("nightly_commit", parts[0])
                    base.setdefault("target_id", parts[1])
                    base.setdefault("patch_id", parts[1])
                    base.setdefault("target_rev", parts[2])
                    base.setdefault("patch_rev", parts[2])
                self.data["entries"].pop(raw_key, None)
            base["status"] = "rolled_back_by_user"
            base["rolled_back_at"] = now.isoformat()
            base["updated_at"] = now.isoformat()
            self.data["entries"][canon_key] = base
        self.save(now=now)


def get_eligible_targets(
    target_commit: str | None,
    targets: list[dict[str, Any]],
    *,
    ledger_path: Path | None = None,
    config: dict[str, Any] | None = None,
    autofix_lock_active: bool = False,
    force: bool = False,
    now: datetime | None = None,
    current_boot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Shared eligibility filter used by both `t3-patches` and `t3-patches-autofix`."""
    if not target_commit or not targets:
        return []
    cfg = config or load_autofix_config()
    if not cfg.get("enabled", True) and not force:
        return []
    eff_now = _normalize_utc(now)
    eff_path = ledger_path or LEDGER_FILE
    ledger = AutofixLedger(eff_path, cfg, read_only=True)
    if not autofix_lock_active and ledger.has_unbounded_timestamps(now=eff_now):
        try:
            bak_path = AutofixLedger.backup_path_for(eff_path)
            primary_ok = eff_path.is_file() and not eff_path.is_symlink()
            shadow_only_ok = (
                not eff_path.exists()
                and not eff_path.is_symlink()
                and ledger.recovered_from_backup
                and bak_path.is_file()
                and not bak_path.is_symlink()
            )
            if primary_ok or shadow_only_ok:
                eff_lock_path = AUTOFIX_LOCK if eff_path == LEDGER_FILE else (eff_path.parent / "autofix.lock")
                lock_fd = -1
                locked = False
                try:
                    eff_lock_path.parent.mkdir(parents=True, exist_ok=True)
                    open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                    lock_fd = os.open(str(eff_lock_path), open_flags, 0o600)
                    st = os.fstat(lock_fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                        raise OSError(f"refusing non-regular or foreign-owned lock file: {eff_lock_path}")
                    # Non-blocking flock preserves acyclic lock order (autofix.lock -> run.lock).
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    rw_ledger = AutofixLedger(eff_path, cfg, read_only=False)
                    if rw_ledger.has_unbounded_timestamps(now=eff_now):
                        rw_ledger.save(now=eff_now)
                        ledger = rw_ledger
                finally:
                    if locked and lock_fd >= 0:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    if lock_fd >= 0:
                        try:
                            os.close(lock_fd)
                        except OSError:
                            pass
        except (OSError, ValueError):
            pass
    cb_ok, _, _ = ledger.check_circuit_breaker(force=force, now=eff_now)
    if not cb_ok:
        return []
    eligible: list[dict[str, Any]] = []
    for t in targets:
        tid = str(t.get("id") or "")
        tk = str(t.get("target_kind") or ("infra" if tid.startswith("infra:") else "patch"))
        rev = str(t.get("rev") or t.get("patch_rev") or "")
        if not tid or not rev:
            continue
        req_allowed = t.get("allowed_files") if "allowed_files" in t else None
        ok, _ = ledger.is_eligible(
            target_commit,
            tid,
            rev,
            target_kind=tk,
            allowed_files=req_allowed,
            force=force,
            now=eff_now,
            current_boot_id=current_boot_id,
            autofix_lock_active=autofix_lock_active,
        )
        if ok:
            eligible.append(t)
    return eligible
