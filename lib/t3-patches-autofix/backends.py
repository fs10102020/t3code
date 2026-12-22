"""Multi-backend kernel-bwrap sandboxed runner for t3-patches-autofix.

Supports all 4 verified CLI backends strictly inside kernel bubblewrap (`bwrap`)
with `--tmpfs $HOME`, `--unshare-pid`, `--unshare-ipc`, `--die-with-parent`,
per-backend `0700` isolated homes, and `0600` credential files (NEVER logged):
  1. `hermes` (`opencode-go` / `deepseek-v4.1-flash`, `--reasoning max`)
  2. `agy` (`gemini-4-neon-xhigh`, `--effort xhigh`)
  3. `claude` (`claude-opus-5-6`, `--effort xhigh`)
  4. `codex` (`gpt-6.3-astra`, `model_reasoning_effort="high"`, `approval_policy="never"`)
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import ledger_lib
import prompts

HOME = ledger_lib.HOME
CACHE_DIR = ledger_lib.CACHE_DIR
BWRAP_BIN = shutil.which("bwrap") or "/usr/bin/bwrap"
AGY_MAX_INLINE_PROMPT_CHARS = 60_000

STANDALONE_AGY_TOKEN = HOME / ".gemini/antigravity-cli/antigravity-oauth-token"
T3_AGY_PROVIDERS_DIR = HOME / ".t3/userdata/providers/antigravity"
HERMES_ROOT = HOME / ".hermes"
OPENCODE_AUTH_PATH = HOME / ".local/share/opencode/auth.json"
CLAUDE_CREDS_PATH = HOME / ".claude/.credentials.json"
CODEX_AUTH_PATH = HOME / ".codex/auth.json"
CODEX_PKG_DIR = HOME / ".local/lib/node_modules/@openai/codex"

OFFLINE_ERROR_MARKERS: tuple[str, ...] = (
    "no such host",
    "temporary failure in name resolution",
    "name or service not known",
    "connection refused",
    "network is unreachable",
    "dial tcp",
    "i/o timeout",
    "context deadline exceeded",
    "tls handshake timeout",
    "could not resolve host",
    "eai_again",
    "enotfound",
    "enetunreach",
    "nodename nor servname",
)

QUOTA_ERROR_MARKERS: tuple[str, ...] = (
    "quota exceeded",
    "quota_exhausted",
    "rate limit",
    "rate_limit",
    "too many requests",
    "status 429",
    "http 429",
    "429 ",
    "insufficient_quota",
    "usage limit",
    "billing",
    "credit balance",
    "payment required",
    "http 402",
    "overloaded_error",
)

AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication failed",
    "auth_failed",
    "not logged in",
    "login required",
    "token expired",
    "invalid_grant",
    "status 401",
    "http 401",
    "status 403",
    "http 403",
)

# Re-export canonical config validator for convenient single-module imports
validate_autofix_config = ledger_lib.validate_autofix_config


def is_offline_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in OFFLINE_ERROR_MARKERS)


def is_quota_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in QUOTA_ERROR_MARKERS)


def is_auth_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in AUTH_ERROR_MARKERS)


_SECRET_ENV_KEY_RE = re.compile(r"(?:KEY|TOKEN|SECRET|PASS|AUTH|CRED|BEARER|PRIVATE)", re.IGNORECASE)
_LIVE_SECRETS_CACHE: dict[tuple[str, str], tuple[tuple[float | None, float | None], tuple[str, ...]]] = {}


def _load_live_host_secret_values(
    hermes_env_path: Path | None = None,
    opencode_auth_path: Path | None = None,
) -> tuple[str, ...]:
    """Load host secret values into memory (mtime-cached, NEVER logged) for redaction."""
    h_env = (HERMES_ROOT / ".env") if hermes_env_path is None else hermes_env_path
    oc_auth = OPENCODE_AUTH_PATH if opencode_auth_path is None else opencode_auth_path
    cache_key = (str(h_env), str(oc_auth))
    try:
        m1 = h_env.stat().st_mtime if h_env.is_file() else None
    except OSError:
        m1 = None
    try:
        m2 = oc_auth.stat().st_mtime if oc_auth.is_file() else None
    except OSError:
        m2 = None
    sig = (m1, m2)
    cached = _LIVE_SECRETS_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]

    vals: list[str] = []
    if h_env.is_file() and not h_env.is_symlink():
        try:
            for line in h_env.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("export "):
                    s = s[len("export ") :].strip()
                if "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                if (
                    _SECRET_ENV_KEY_RE.search(k)
                    and len(v) >= 8
                    and not v.startswith(("http://", "https://", "/"))
                    and v not in vals
                ):
                    vals.append(v)
        except OSError:
            pass
    oc_key, _ = _extract_opencode_go_api_key(h_env, oc_auth)
    if oc_key and len(oc_key) >= 8 and oc_key not in vals:
        vals.append(oc_key)
    # Longest first so partial substrings don't prevent full replacement
    vals.sort(key=len, reverse=True)
    result = tuple(vals)
    _LIVE_SECRETS_CACHE[cache_key] = (sig, result)
    return result


def scrub_secrets(
    text: str,
    *,
    hermes_env_path: Path | None = None,
    opencode_auth_path: Path | None = None,
) -> str:
    """Strip terminal controls BEFORE scrubbing live host env secrets and well-known secret patterns."""
    if not text:
        return text
    out = ledger_lib.strip_terminal_controls(text)
    for secret_val in _load_live_host_secret_values(hermes_env_path, opencode_auth_path):
        if secret_val in out:
            out = out.replace(secret_val, "[REDACTED]")
    return ledger_lib.scrub_secret_patterns(out)


def sanitize_path(raw_path: str | None) -> str:
    parts = [p for p in (raw_path or "").split(":") if p]
    cleaned: list[str] = []
    for p in parts:
        if "/.t3/userdata/providers/antigravity/" in p:
            continue
        if p not in cleaned:
            cleaned.append(p)
    for required in (
        str(HOME / ".local/bin"),
        str(HOME / ".local/share/pnpm/bin"),
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ):
        if required not in cleaned:
            cleaned.append(required)
    return ":".join(cleaned)


def _current_username(base_env: dict[str, str] | None = None) -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        src = os.environ if base_env is None else base_env
        return src.get("USER", "frontstreet")


def _base_sanitized_env(iso_home: Path, base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = dict(os.environ if base_env is None else base_env)
    username = _current_username(src)
    env: dict[str, str] = {
        "HOME": str(iso_home),
        "USER": username,
        "LOGNAME": username,
        "LANG": src.get("LANG", "en_US.UTF-8"),
        "LC_ALL": src.get("LC_ALL", src.get("LANG", "en_US.UTF-8")),
        "PATH": sanitize_path(src.get("PATH")),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "/bin/false",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        "PYTHONUNBUFFERED": "1",
        "NODE_OPTIONS": "--max-old-space-size=2048",
        "GOMAXPROCS": "2",
        "GOMEMLIMIT": "2048MiB",
        "TMPDIR": "/tmp",
        "XDG_CACHE_HOME": "/tmp/t3-autofix-cache",
    }
    for safe_key in ("TZ", "TERM", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy"):
        if safe_key in src:
            env[safe_key] = src[safe_key]
    return env


def _default_run_cmd(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 120.0,
    kill_pg: bool = False,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            input=input_text,
            stdin=subprocess.DEVNULL if input_text is None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:.0f}s: {' '.join(cmd)}"


# ---------------------------------------------------------------------------
# Worktree node_modules Discovery & Kernel Bubblewrap Builder
# ---------------------------------------------------------------------------


def collect_worktree_node_modules_dirs(wt: Path) -> list[Path]:
    """Dynamically find ALL non-symlinked `node_modules` dirs in `wt` (incl. `oxlint-plugin-t3code/node_modules`)."""
    wt_res = wt.resolve()
    if not wt_res.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirs, _files in os.walk(wt_res, topdown=True, followlinks=False):
        cur = Path(dirpath)
        next_dirs: list[str] = []
        for d in sorted(dirs):
            if d in (".git", ".repos"):
                continue
            cand = cur / d
            if d == "node_modules":
                if cand.is_dir() and not cand.is_symlink():
                    found.append(cand)
                # Never descend inside node_modules
                continue
            if not cand.is_symlink():
                next_dirs.append(d)
        dirs[:] = next_dirs
    return found


def remove_symlinked_node_modules(wt: Path) -> list[str]:
    """Detect and unlink any symlinked `node_modules` (or workspace parent dir) anywhere inside `wt`."""
    wt_res = wt.resolve()
    if not wt_res.is_dir():
        return []
    removed: list[str] = []
    for top_dir in ("apps", "packages", "native", "oxlint-plugin-t3code"):
        p = wt_res / top_dir
        if p.is_symlink():
            p.unlink(missing_ok=True)
            removed.append(top_dir)
    for dirpath, dirs, files in os.walk(wt_res, topdown=True, followlinks=False):
        cur = Path(dirpath)
        for name in list(dirs) + list(files):
            if name != "node_modules":
                continue
            cand = cur / name
            if cand.is_symlink():
                rel = cand.relative_to(wt_res).as_posix()
                cand.unlink(missing_ok=True)
                removed.append(rel)
        dirs[:] = sorted(d for d in dirs if d not in (".git", "node_modules") and not (cur / d).is_symlink())
    return sorted(set(removed))


def snapshot_worktree_node_modules(wt: Path) -> set[tuple[str, int, int]]:
    """Capture `{(rel_path, st_dev, st_ino)}` across all `node_modules` dirs in `wt`.

    Detects parent-directory rename escapes (e.g. `mv wt/apps/server wt/.turbo/orig` +
    creating a forged `wt/apps/server/node_modules`) where `--ro-bind` protects the
    mountpoint itself while its parent directory inside `wt` is writable.
    """
    wt_res = wt.resolve()
    if not wt_res.is_dir():
        return set()
    snap: set[tuple[str, int, int]] = set()
    for nm in collect_worktree_node_modules_dirs(wt_res):
        try:
            st = os.lstat(nm)
            rel = nm.relative_to(wt_res).as_posix()
            snap.add((rel, int(st.st_dev), int(st.st_ino)))
        except OSError:
            pass
    return snap


def diff_node_modules_snapshots(
    before: set[tuple[str, int, int]],
    after: set[tuple[str, int, int]],
) -> list[str]:
    """Return tamper violation messages if worktree `node_modules` layout or inodes drifted."""
    if before == after:
        return []
    before_by_rel = {rel: (dev, ino) for rel, dev, ino in before}
    after_by_rel = {rel: (dev, ino) for rel, dev, ino in after}
    viols: list[str] = []
    for rel in sorted(set(before_by_rel) | set(after_by_rel)):
        b_id = before_by_rel.get(rel)
        a_id = after_by_rel.get(rel)
        if b_id is None:
            viols.append(f"unexpected node_modules directory appeared in worktree: {rel}")
        elif a_id is None:
            viols.append(f"worktree node_modules directory missing or moved: {rel}")
        elif b_id != a_id:
            viols.append(
                f"worktree node_modules inode changed (possible parent-dir rename replacement): {rel} "
                f"(before={b_id[0]}:{b_id[1]}, after={a_id[0]}:{a_id[1]})"
            )
    return viols


def discover_hermes_venv(hermes_root: Path = HERMES_ROOT) -> Path | None:
    """Dynamically locate the committed Python venv for `~/.hermes/hermes-agent` via `facts.json`."""
    agent_dir = hermes_root / "hermes-agent"
    installs_dir = hermes_root / "installs"
    if not installs_dir.is_dir():
        return None

    candidates: list[Path] = []
    # Exact install ID hash matching hermes_cli/venv_sync.py: sha256(resolved agent_dir)[:16]
    if agent_dir.exists():
        install_id = hashlib.sha256(str(agent_dir.resolve()).encode("utf-8")).hexdigest()[:16]
        exact = installs_dir / install_id / "facts.json"
        if exact.is_file():
            candidates.append(exact)

    # Fallback: scan all facts.json sorted by most recently modified
    others = sorted(
        (p for p in installs_dir.glob("*/facts.json") if p.is_file() and p not in candidates),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    candidates.extend(others)

    for facts_path in candidates:
        try:
            data = json.loads(facts_path.read_text(encoding="utf-8"))
            env_str = ((data.get("packages") or {}).get("venv") or {}).get("environment")
            if isinstance(env_str, str) and env_str:
                venv = Path(env_str)
                if (venv / "bin/python").is_file() or (venv / "bin/python3").is_file():
                    return venv
        except Exception:
            continue
    return None


def _backend_bwrap_mounts(
    backend: str | None,
    iso_home: Path | None,
    *,
    hermes_root: Path = HERMES_ROOT,
) -> list[str]:
    """Return minimal RO binary/runtime binds + RW isolated home bind for `backend`."""
    args: list[str] = []
    if backend == "hermes":
        agent_dir = hermes_root / "hermes-agent"
        tools_dir = hermes_root / "tools"
        venv = discover_hermes_venv(hermes_root)
        for p in (agent_dir, tools_dir, venv):
            if p is not None and p.exists():
                rp = p.resolve()
                args.extend(["--ro-bind", str(rp), str(p)])
                if rp != p:
                    args.extend(["--ro-bind", str(rp), str(rp)])
    elif backend == "agy":
        agy_bin = HOME / ".local/bin/agy"
        if agy_bin.exists():
            args.extend(["--ro-bind", str(agy_bin.resolve()), str(agy_bin)])
    elif backend == "claude":
        claude_bin = HOME / ".local/bin/claude"
        if claude_bin.exists():
            args.extend(["--ro-bind", str(claude_bin.resolve()), str(claude_bin)])
    elif backend == "codex":
        if CODEX_PKG_DIR.is_dir():
            args.extend(["--ro-bind", str(CODEX_PKG_DIR.resolve()), str(CODEX_PKG_DIR)])
            args.extend(
                [
                    "--symlink",
                    "../lib/node_modules/@openai/codex/bin/codex.js",
                    str(HOME / ".local/bin/codex"),
                ]
            )
    if iso_home is not None:
        ih = iso_home.resolve()
        args.extend(["--bind", str(ih), str(ih)])
    return args


def build_bwrap_cmd(
    inner_cmd: list[str],
    *,
    wt: Path | None = None,
    cwd: Path | None = None,
    agy_home: Path | None = None,
    backend: str | None = None,
    backend_home: Path | None = None,
    verify_dir: Path | None = None,
    base_repo: Path | None = None,
    pkg_dir: Path | None = None,
    extra_rw_binds: list[Path] | None = None,
    extra_ro_binds: list[Path] | None = None,
    allow_network: bool = False,
    worktree_ro: bool = False,
    wt_ro: bool = False,
    ensure_vite_cache_dirs: bool = False,
    hide_pkg_dir: bool = False,
    bwrap_bin: str = BWRAP_BIN,
    hermes_root: Path = HERMES_ROOT,
) -> list[str]:
    """Wrap any untrusted subprocess (healer, reviewer, or verification gate) inside kernel `bwrap`.

    Invariants:
      - Root filesystem strictly read-only (`--ro-bind / /`).
      - `--unshare-pid` + `--unshare-ipc` + `--die-with-parent` + `--new-session`.
      - Entire `$HOME` shadowed by fresh `--tmpfs`; ONLY explicit allowlist RO paths and
        the single active backend's `0700` isolated home are mounted back in.
      - When `wt` is RW (`worktree_ro=False`), `wt/.git` and ALL `node_modules` directories
        (including `oxlint-plugin-t3code/node_modules`) are overlaid strictly `--ro-bind`
        with ephemeral `--tmpfs` over Vite/Vitest cache dirs.
      - When `worktree_ro=True` (all reviewers and infra healer), `wt` is strictly `--ro-bind`.
    """
    eff_backend = backend or ("agy" if agy_home is not None else None)
    eff_home = backend_home if backend_home is not None else agy_home

    args: list[str] = [
        bwrap_bin,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/run/user",
        "--tmpfs",
        "/var/log",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
    ]
    if not allow_network:
        args.append("--unshare-net")

    args.extend(["--tmpfs", str(HOME)])

    allow_ro_pairs: list[tuple[Path, Path]] = []
    default_ro = [base_repo or (HOME / "dev/t3code"), CACHE_DIR / "ref-diffs"]
    if not hide_pkg_dir:
        default_ro.append(pkg_dir or (HOME / "dev/t3code-local-pkg"))
    for p in default_ro:
        if p and p.exists():
            rp = p.resolve()
            allow_ro_pairs.append((rp, rp))
    for ro in extra_ro_binds or []:
        if ro and ro.exists():
            rp = ro.resolve()
            allow_ro_pairs.append((rp, rp))

    # Preserve backward compat: when no explicit backend specified (e.g. gate tests), expose agy binary if present
    if eff_backend is None:
        agy_bin = HOME / ".local/bin/agy"
        if agy_bin.exists():
            allow_ro_pairs.append((agy_bin.resolve(), agy_bin))

    seen_dests: set[Path] = set()
    for src_p, dst_p in allow_ro_pairs:
        if dst_p not in seen_dests:
            seen_dests.add(dst_p)
            args.extend(["--ro-bind", str(src_p), str(dst_p)])

    if wt is not None and wt.exists():
        wt_res = wt.resolve()
        eff_worktree_ro = bool(worktree_ro or wt_ro)
        if eff_worktree_ro:
            args.extend(["--ro-bind", str(wt_res), str(wt_res)])
            for nm in collect_worktree_node_modules_dirs(wt_res):
                for cache_sub in (".vite-temp", ".vite", ".vitest-cache", ".cache"):
                    cdir = nm / cache_sub
                    if cdir.is_dir() and not cdir.is_symlink():
                        args.extend(["--tmpfs", str(cdir)])
        else:
            args.extend(["--bind", str(wt_res), str(wt_res)])
            wt_git = wt_res / ".git"
            if wt_git.exists():
                args.extend(["--ro-bind", str(wt_git), str(wt_git)])
            for nm in collect_worktree_node_modules_dirs(wt_res):
                for cache_sub in (".vite-temp", ".vite", ".vitest-cache", ".cache"):
                    try:
                        (nm / cache_sub).mkdir(exist_ok=True)
                    except OSError:
                        pass
                args.extend(["--ro-bind", str(nm), str(nm)])
                for cache_sub in (".vite-temp", ".vite", ".vitest-cache", ".cache"):
                    cdir = nm / cache_sub
                    if cdir.is_dir():
                        args.extend(["--tmpfs", str(cdir)])

    args.extend(_backend_bwrap_mounts(eff_backend, eff_home, hermes_root=hermes_root))

    if verify_dir is not None:
        vd = verify_dir.resolve()
        args.extend(["--bind", str(vd), str(vd)])
        vd_git = vd / ".git"
        if vd_git.exists():
            args.extend(["--ro-bind", str(vd_git), str(vd_git)])

    for rw in extra_rw_binds or []:
        r = rw.resolve()
        args.extend(["--bind", str(r), str(r)])
        r_git = r / ".git"
        if r_git.exists():
            args.extend(["--ro-bind", str(r_git), str(r_git)])

    if cwd is not None:
        args.extend(["--chdir", str(cwd.resolve())])

    args.append("--")
    args.extend(inner_cmd)
    return args


# ---------------------------------------------------------------------------
# Per-Backend Isolated 0700 Home Preparation (0600 Secrets Only, Never Logged)
# ---------------------------------------------------------------------------


def find_newest_agy_oauth_token(
    standalone_token: Path = STANDALONE_AGY_TOKEN,
    t3_providers_dir: Path = T3_AGY_PROVIDERS_DIR,
) -> Path | None:
    candidates: list[Path] = []
    if standalone_token.is_file():
        candidates.append(standalone_token)
    if t3_providers_dir.is_dir():
        for tok in t3_providers_dir.glob("*/antigravity-acp/antigravity-oauth-token"):
            if tok.is_file():
                candidates.append(tok)
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _extract_opencode_go_api_key(
    hermes_env_path: Path = HERMES_ROOT / ".env",
    opencode_auth_path: Path = OPENCODE_AUTH_PATH,
) -> tuple[str | None, str | None]:
    """Read `OPENCODE_GO_API_KEY` into memory without ever printing or returning it in reports."""
    if hermes_env_path.is_file():
        try:
            for line in hermes_env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.startswith("export "):
                    s = s[len("export ") :].strip()
                if s.startswith("OPENCODE_GO_API_KEY="):
                    val = s.split("=", 1)[1].strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if val:
                        return val, "hermes_env"
        except OSError:
            pass
    if opencode_auth_path.is_file():
        try:
            data = json.loads(opencode_auth_path.read_text(encoding="utf-8"))
            entry = data.get("opencode-go")
            if isinstance(entry, dict) and isinstance(entry.get("key"), str) and entry["key"].strip():
                return entry["key"].strip(), "opencode_auth_json"
        except Exception:
            pass
    return None, None


def _read_regular_file_nofollow(path: Path, *, max_bytes: int = 1024 * 1024) -> bytes | None:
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
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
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


def _ensure_real_dir_0700(target: Path, *, base: Path | None = None) -> None:
    """Walk components checking is_symlink() BEFORE mkdir + chmod 0o700 so symlinks can never be traversed."""
    if base is not None:
        if base.is_symlink():
            raise OSError(f"refusing symlinked base directory: {base}")
        base.mkdir(parents=True, exist_ok=True)
        try:
            rel = target.relative_to(base)
        except ValueError:
            rel = None
        if rel is not None:
            cur = base
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
                    cur.unlink(missing_ok=True)
                cur.mkdir(mode=0o700, exist_ok=True)
                if cur.is_symlink() or not cur.is_dir():
                    raise OSError(f"failed to ensure real 0700 directory: {cur}")
                os.chmod(cur, 0o700)
            return
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        target.unlink(missing_ok=True)
    if target.parent.is_symlink():
        raise OSError(f"refusing symlinked parent directory: {target.parent}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise OSError(f"failed to ensure real 0700 directory: {target}")
    os.chmod(target, 0o700)


def _force_rmtree(target: Path) -> None:
    """Remove a directory tree even if an untrusted child chmod'd entries read-only/0000 (never follows symlinks)."""
    try:
        if target.is_symlink():
            target.unlink(missing_ok=True)
            return
        if not target.exists():
            return
    except OSError:
        return

    try:
        target_res = target.resolve()
    except OSError:
        target_res = target

    try:
        if not target.is_symlink() and target.is_dir():
            os.chmod(target, 0o700)
            for dirpath, dirs, _files in os.walk(target, topdown=True, followlinks=False):
                cur = Path(dirpath)
                for dname in dirs:
                    sub = cur / dname
                    try:
                        if not sub.is_symlink():
                            os.chmod(sub, 0o700)
                    except OSError:
                        pass
    except OSError:
        pass

    def _on_err(func: Callable[..., Any], raw_path: str, _exc: Any) -> None:
        p = Path(raw_path)
        try:
            if not p.is_symlink():
                os.chmod(p, 0o700)
        except OSError:
            pass
        try:
            parent = p.parent
            if parent != p and not parent.is_symlink():
                try:
                    parent_res = parent.resolve()
                    if parent_res == target_res or parent_res.is_relative_to(target_res):
                        os.chmod(parent, 0o700)
                except OSError:
                    pass
        except OSError:
            pass
        try:
            func(raw_path)
        except OSError:
            pass

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_on_err)
        else:
            shutil.rmtree(target, onerror=_on_err)
    except OSError:
        pass


def purge_stale_ephemeral_homes(
    cache_dir: Path = CACHE_DIR,
    *,
    max_age_s: float = 2 * 3600,
    now_ts: float | None = None,
    current_boot_id: str | None = None,
    boot_time: float | None = None,
) -> int:
    """Purge prior-boot (immediately) and stale (>2h old) entries under `cache_dir/ephemeral-homes/`."""
    ephemeral_base = cache_dir / "ephemeral-homes"
    try:
        if ephemeral_base.is_symlink() or not ephemeral_base.is_dir():
            return 0
    except OSError:
        return 0
    eff_now = time.time() if now_ts is None else now_ts
    cutoff = eff_now - max(0.0, float(max_age_s))
    eff_boot_id = ledger_lib.get_boot_id() if current_boot_id is None else current_boot_id
    eff_btime = ledger_lib.get_boot_time_epoch() if boot_time is None else boot_time
    purged = 0
    try:
        entries = list(ephemeral_base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        is_stale = st.st_mtime < cutoff
        if not is_stale:
            marker_checked = False
            if stat.S_ISDIR(st.st_mode):
                raw_bid = _read_regular_file_nofollow(entry / ".boot_id", max_bytes=256)
                if raw_bid is not None:
                    marker = raw_bid.decode("utf-8", errors="ignore").strip()
                    if marker and eff_boot_id and eff_boot_id != "unknown-boot":
                        marker_checked = True
                        if marker != eff_boot_id:
                            is_stale = True
            if not marker_checked and eff_btime is not None and st.st_mtime < eff_btime:
                is_stale = True
        if not is_stale:
            continue
        try:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                entry.unlink(missing_ok=True)
            else:
                _force_rmtree(entry)
            purged += 1
        except OSError:
            pass
    return purged


def _clean_unexpected_entries(dir_path: Path, allowed_names: set[str]) -> None:
    """Remove unexpected stale files, directories, or symlinks inside a prepared isolated backend home."""
    if not dir_path.is_dir() or dir_path.is_symlink():
        return
    for entry in list(dir_path.iterdir()):
        if entry.name in allowed_names:
            continue
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink(missing_ok=True)
            elif entry.is_dir():
                _force_rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def _make_ephemeral_backend_home(backend: str, cache_dir: Path) -> Path:
    """Create a fresh per-invocation 0700 ephemeral home directory under `cache_dir/ephemeral-homes`."""
    ephemeral_base = cache_dir / "ephemeral-homes"
    _ensure_real_dir_0700(ephemeral_base, base=cache_dir)
    purge_stale_ephemeral_homes(cache_dir)
    ephemeral_home = Path(tempfile.mkdtemp(prefix=f"{backend}-run-", dir=str(ephemeral_base)))
    os.chmod(ephemeral_home, 0o700)
    boot_id = ledger_lib.get_boot_id()
    if boot_id and boot_id != "unknown-boot":
        try:
            ledger_lib.write_text_atomic(ephemeral_home / ".boot_id", boot_id + "\n", mode=0o600, fsync_file=False)
        except OSError:
            pass
    return ephemeral_home


def _sync_secret_file(src: Path, dest: Path) -> bool:
    """Copy a secret file at 0600 only if missing or changed. Never logs file content."""
    if dest.is_symlink():
        dest.unlink(missing_ok=True)
    raw_src = _read_regular_file_nofollow(src, max_bytes=1024 * 1024)
    if raw_src is None:
        return False
    raw_dest = _read_regular_file_nofollow(dest, max_bytes=1024 * 1024)
    need_copy = raw_dest is None or ledger_lib.sha256_bytes(raw_src) != ledger_lib.sha256_bytes(raw_dest)
    if need_copy:
        ledger_lib.write_bytes_atomic(dest, raw_src, mode=0o600)
        return True
    os.chmod(dest, 0o600)
    return False


def prepare_backend_home(
    backend: str,
    *,
    cache_dir: Path = CACHE_DIR,
    home_override: Path | None = None,
    entry: dict[str, Any] | None = None,
    standalone_agy_token: Path = STANDALONE_AGY_TOKEN,
    t3_agy_providers_dir: Path = T3_AGY_PROVIDERS_DIR,
    hermes_root: Path = HERMES_ROOT,
    opencode_auth_path: Path = OPENCODE_AUTH_PATH,
    claude_creds_path: Path = CLAUDE_CREDS_PATH,
    codex_auth_path: Path = CODEX_AUTH_PATH,
) -> dict[str, Any]:
    """Prepare a 0700 isolated HOME under `cache_dir` (or `home_override`) containing ONLY 0600 creds & clean config.

    NEVER logs, prints, or returns credential values.
    """
    b = backend.strip().lower()
    base_root = home_override.parent if home_override is not None else cache_dir
    ephemeral_allowed = {".boot_id"} if home_override is not None else set()

    if b == "agy":
        iso = home_override if home_override is not None else (cache_dir / "agy-home")
        gemini_dir = iso / ".gemini"
        cfg_dir = gemini_dir / "config"
        cli_dir = gemini_dir / "antigravity-cli"
        for d in (iso, gemini_dir, cfg_dir, cli_dir):
            _ensure_real_dir_0700(d, base=base_root)
        _clean_unexpected_entries(iso, {".gemini"} | ephemeral_allowed)
        _clean_unexpected_entries(gemini_dir, {"config", "antigravity-cli"})
        _clean_unexpected_entries(cfg_dir, {"mcp_config.json", "hooks.json", "config.json"})
        _clean_unexpected_entries(cli_dir, {"antigravity-oauth-token"})
        for fname in ("mcp_config.json", "hooks.json", "config.json"):
            fpath = cfg_dir / fname
            if fpath.is_symlink():
                fpath.unlink(missing_ok=True)
            raw_cfg = _read_regular_file_nofollow(fpath, max_bytes=65536)
            if raw_cfg is None or raw_cfg.decode("utf-8", errors="ignore").strip() != "{}":
                ledger_lib.write_text_atomic(fpath, "{}\n", mode=0o600)
            else:
                os.chmod(fpath, 0o600)
        dest_tok = cli_dir / "antigravity-oauth-token"
        src_tok = find_newest_agy_oauth_token(standalone_agy_token, t3_agy_providers_dir)
        synced = _sync_secret_file(src_tok, dest_tok) if src_tok is not None else False
        tok_ok = dest_tok.is_file() and not dest_tok.is_symlink()
        return {
            "backend": "agy",
            "home_dir": str(iso),
            "agy_home": str(iso),
            "token_present": tok_ok,
            "token_mode": oct(dest_tok.stat().st_mode & 0o777) if tok_ok else None,
            "token_synced": synced,
            "token_source": str(src_tok.parent.name) if src_tok else None,
        }

    if b == "hermes":
        iso = home_override if home_override is not None else (cache_dir / "hermes-home")
        install_state = iso / "install-state"
        for d in (iso, install_state):
            _ensure_real_dir_0700(d, base=base_root)
        _clean_unexpected_entries(iso, {"install-state", ".env"} | ephemeral_allowed)
        _clean_unexpected_entries(install_state, set())
        key_val, key_src = _extract_opencode_go_api_key(hermes_root / ".env", opencode_auth_path)
        env_file = iso / ".env"
        if env_file.is_symlink():
            env_file.unlink(missing_ok=True)
        synced = False
        if key_val:
            payload = f"OPENCODE_GO_API_KEY={key_val}\n".encode("utf-8")
            raw_existing = _read_regular_file_nofollow(env_file, max_bytes=65536)
            if raw_existing is None or ledger_lib.sha256_bytes(raw_existing) != ledger_lib.sha256_bytes(payload):
                ledger_lib.write_bytes_atomic(env_file, payload, mode=0o600)
                synced = True
            else:
                os.chmod(env_file, 0o600)
        venv = discover_hermes_venv(hermes_root)
        env_ok = env_file.is_file() and not env_file.is_symlink()
        return {
            "backend": "hermes",
            "home_dir": str(iso),
            "token_present": env_ok,
            "token_mode": oct(env_file.stat().st_mode & 0o777) if env_ok else None,
            "token_synced": synced,
            "token_source": key_src,
            "venv_present": venv is not None,
            "venv_path": str(venv) if venv else None,
        }

    if b == "claude":
        iso = home_override if home_override is not None else (cache_dir / "claude-home")
        dot_claude = iso / ".claude"
        for d in (iso, dot_claude):
            _ensure_real_dir_0700(d, base=base_root)
        _clean_unexpected_entries(iso, {".claude"} | ephemeral_allowed)
        _clean_unexpected_entries(dot_claude, {".credentials.json"})
        dest_creds = dot_claude / ".credentials.json"
        synced = _sync_secret_file(claude_creds_path, dest_creds) if claude_creds_path.is_file() else False
        creds_ok = dest_creds.is_file() and not dest_creds.is_symlink()
        return {
            "backend": "claude",
            "home_dir": str(iso),
            "token_present": creds_ok,
            "token_mode": oct(dest_creds.stat().st_mode & 0o777) if creds_ok else None,
            "token_synced": synced,
            "token_source": ".claude/.credentials.json" if claude_creds_path.is_file() else None,
        }

    if b == "codex":
        # CRITICAL (#14): NEVER place CODEX_HOME under /tmp — always under cache_dir!
        iso = home_override if home_override is not None else (cache_dir / "codex-home")
        _ensure_real_dir_0700(iso, base=base_root)
        _clean_unexpected_entries(iso, {"auth.json", "config.toml"} | ephemeral_allowed)
        dest_auth = iso / "auth.json"
        synced = _sync_secret_file(codex_auth_path, dest_auth) if codex_auth_path.is_file() else False
        model = str((entry or {}).get("model") or "gpt-6.3-astra")
        effort = str((entry or {}).get("effort") or "high")
        # Clean minimal config.toml — strictly excludes host MCP servers, plugins, hooks, marketplaces!
        cfg_toml = (
            f'model = "{model}"\n'
            f'model_reasoning_effort = "{effort}"\n'
            'approval_policy = "never"\n'
        )
        cfg_path = iso / "config.toml"
        if cfg_path.is_symlink():
            cfg_path.unlink(missing_ok=True)
        raw_toml = _read_regular_file_nofollow(cfg_path, max_bytes=65536)
        if raw_toml is None or raw_toml.decode("utf-8", errors="ignore") != cfg_toml:
            ledger_lib.write_text_atomic(cfg_path, cfg_toml, mode=0o600)
        else:
            os.chmod(cfg_path, 0o600)
        auth_ok = dest_auth.is_file() and not dest_auth.is_symlink()
        return {
            "backend": "codex",
            "home_dir": str(iso),
            "token_present": auth_ok,
            "token_mode": oct(dest_auth.stat().st_mode & 0o777) if auth_ok else None,
            "token_synced": synced,
            "token_source": ".codex/auth.json" if codex_auth_path.is_file() else None,
        }

    raise ValueError(f"Unsupported backend: {backend!r}")


def _sync_back_claude_creds_if_refreshed(
    iso_creds: Path,
    host_creds: Path,
    pre_sha: str | None,
) -> bool:
    """If Claude refreshed its OAuth token inside isolated home, sync back safely without clobbering host.

    Hardened against sandbox symlink attacks: refuses symlinks via O_NOFOLLOW + S_ISREG +
    size cap, and requires a valid JSON object containing a `claudeAiOauth` dict with a
    non-empty string `accessToken` before writing back to host `~/.claude/.credentials.json`.
    """
    if not pre_sha:
        return False
    raw_iso = _read_regular_file_nofollow(iso_creds, max_bytes=256 * 1024)
    if raw_iso is None:
        return False
    post_iso_sha = ledger_lib.sha256_bytes(raw_iso)
    if post_iso_sha == pre_sha:
        return False
    try:
        parsed = json.loads(raw_iso.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    oauth = parsed.get("claudeAiOauth")
    if not isinstance(oauth, dict) or not isinstance(oauth.get("accessToken"), str) or not oauth["accessToken"].strip():
        return False

    raw_host = _read_regular_file_nofollow(host_creds, max_bytes=256 * 1024)
    if raw_host is None:
        return False
    if ledger_lib.sha256_bytes(raw_host) != pre_sha:
        return False
    try:
        ledger_lib.write_bytes_atomic(host_creds, raw_iso, mode=0o600)
        return True
    except OSError:
        return False


def build_backend_env(
    backend: str,
    iso_home: Path,
    *,
    hermes_root: Path = HERMES_ROOT,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = _base_sanitized_env(iso_home, base_env)
    b = backend.strip().lower()
    if b == "agy":
        env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 0"
        env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    elif b == "hermes":
        env["HERMES_HOME"] = str(iso_home)
        env["HERMES_INSTALL_STATE_DIR"] = str(iso_home / "install-state")
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
        env["PYTHONPATH"] = str(hermes_root / "hermes-agent")
    elif b == "codex":
        env["CODEX_HOME"] = str(iso_home)
    elif b == "claude":
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


# ---------------------------------------------------------------------------
# Per-Backend Preflight Health & Quota Checks
# ---------------------------------------------------------------------------


def preflight_backend(
    entry: dict[str, Any],
    *,
    cache_dir: Path = CACHE_DIR,
    run_cmd_fn: Callable[..., tuple[int, str, str]] = _default_run_cmd,
    hermes_root: Path = HERMES_ROOT,
) -> tuple[str, dict[str, Any]]:
    """Verify auth, binary/venv readiness, and quota for a single backend chain entry.

    Returns `(status, detail)` where status is one of:
      `"ok" | "quota_exhausted" | "auth_failed" | "deferred_offline" | "unavailable"`
    """
    b = str(entry.get("backend") or "").strip().lower()
    model = str(entry.get("model") or "")
    if b not in ("hermes", "agy", "claude", "codex"):
        return "unavailable", {"detail": f"unknown backend {b!r}"}

    ephemeral_home = _make_ephemeral_backend_home(b, cache_dir)
    try:
        home_info = prepare_backend_home(
            b,
            cache_dir=cache_dir,
            home_override=ephemeral_home,
            entry=entry,
            hermes_root=hermes_root,
        )
        iso_home = Path(home_info["home_dir"])

        if b == "hermes":
            venv = discover_hermes_venv(hermes_root)
            if venv is None:
                return "unavailable", {"step": "hermes_venv", "detail": "committed hermes venv not found", "home": home_info}
            key_val, key_src = _extract_opencode_go_api_key(hermes_root / ".env", OPENCODE_AUTH_PATH)
            if not key_val:
                return "auth_failed", {"step": "opencode_go_key", "detail": "OPENCODE_GO_API_KEY not found", "home": home_info}
            req = urllib.request.Request(
                "https://opencode.ai/zen/go/v1/usage",
                headers={
                    "Authorization": f"Bearer {key_val}",
                    "User-Agent": "t3-patches-autofix/2.0",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                usage_summary: dict[str, Any] = {}
                exhausted = False
                try:
                    parsed = json.loads(body)
                    usage = parsed.get("usage") if isinstance(parsed, dict) else None
                    if isinstance(usage, dict):
                        for win in ("rolling", "weekly", "monthly"):
                            w = usage.get(win)
                            if isinstance(w, dict):
                                pct = w.get("percent")
                                usage_summary[win] = {"percent": pct, "resetsAt": w.get("resetsAt")}
                                if isinstance(pct, (int, float)) and float(pct) >= 99.0:
                                    exhausted = True
                except Exception:
                    pass
                if exhausted:
                    return "quota_exhausted", {"step": "opencode_go_usage", "usage": usage_summary, "key_source": key_src}
                return "ok", {
                    "provider": entry.get("provider", "opencode-go"),
                    "model": model,
                    "key_source": key_src,
                    "usage": usage_summary,
                    "venv": str(venv),
                    "home": home_info,
                }
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                if code in (401, 403):
                    return "auth_failed", {"step": "opencode_go_usage", "http_status": code, "key_source": key_src}
                if code in (402, 429):
                    return "quota_exhausted", {"step": "opencode_go_usage", "http_status": code, "key_source": key_src}
                if code >= 500:
                    return "deferred_offline", {"step": "opencode_go_usage", "http_status": code}
                return "unavailable", {"step": "opencode_go_usage", "http_status": code}
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                return "deferred_offline", {"step": "opencode_go_usage", "detail": scrub_secrets(str(exc))[:200]}

        if b == "agy":
            agy_bin = HOME / ".local/bin/agy"
            if not agy_bin.exists() and not shutil.which("agy"):
                return "unavailable", {"step": "agy_bin", "detail": "agy executable not found"}
            if not home_info.get("token_present"):
                return "auth_failed", {"step": "agy_token", "detail": "antigravity-oauth-token missing", "home": home_info}
            env = build_backend_env("agy", iso_home)
            cmd_login = build_bwrap_cmd(
                ["agy", "login", "--status"],
                cwd=Path("/tmp"),
                backend="agy",
                backend_home=iso_home,
                allow_network=True,
                hide_pkg_dir=True,
            )
            try:
                rc_login, out_login, err_login = run_cmd_fn(cmd_login, env=env, timeout=60)
            except OSError as exc:
                return "unavailable", {"step": "login_status", "errno": exc.errno, "detail": scrub_secrets(str(exc))[:300]}
            comb_login = scrub_secrets(f"{out_login}\n{err_login}".strip())
            if rc_login != 0:
                if is_offline_error(comb_login):
                    return "deferred_offline", {"step": "login_status", "rc": rc_login, "detail": comb_login[:300]}
                return "auth_failed", {"step": "login_status", "rc": rc_login, "detail": comb_login[:300], "home": home_info}

            cmd_usage = build_bwrap_cmd(
                ["agy", "usage", "--json"],
                cwd=Path("/tmp"),
                backend="agy",
                backend_home=iso_home,
                allow_network=True,
                hide_pkg_dir=True,
            )
            try:
                rc_usage, out_usage, err_usage = run_cmd_fn(cmd_usage, env=env, timeout=60)
            except OSError as exc:
                return "unavailable", {"step": "usage", "errno": exc.errno, "detail": scrub_secrets(str(exc))[:300]}
            comb_usage = scrub_secrets(f"{out_usage}\n{err_usage}".strip())
            if rc_usage != 0:
                return "deferred_offline", {"step": "usage", "rc": rc_usage, "detail": comb_usage[:300]}

            buckets_summary: list[dict[str, Any]] = []
            relevant_fracs: list[float] = []
            all_fracs: list[float] = []
            want_gemini = "gemini" in model.lower()
            try:
                parsed = json.loads(out_usage)
                groups = (((parsed.get("command") or {}).get("data") or {}).get("groups")) or []
                for grp in groups:
                    for bk in grp.get("buckets") or []:
                        bid = str(bk.get("id") or "")
                        frac = bk.get("remaining_fraction")
                        if isinstance(frac, (int, float)):
                            fval = float(frac)
                            all_fracs.append(fval)
                            if (want_gemini and "gemini" in bid.lower()) or (not want_gemini and "3p" in bid.lower()):
                                relevant_fracs.append(fval)
                            buckets_summary.append(
                                {
                                    "id": bid,
                                    "window": bk.get("window"),
                                    "remaining_fraction": fval,
                                    "reset_time": bk.get("reset_time"),
                                }
                            )
            except Exception as exc:
                return "deferred_offline", {"step": "usage_parse", "detail": scrub_secrets(str(exc))}

            safe_login = scrub_secrets(out_login).strip()[:160]
            check_fracs = relevant_fracs or all_fracs
            if check_fracs and any(f <= 0.0 for f in check_fracs):
                return "quota_exhausted", {"login": safe_login, "buckets": buckets_summary}
            return "ok", {"login": safe_login, "buckets": buckets_summary, "home": home_info}

        if b == "claude":
            claude_bin = HOME / ".local/bin/claude"
            if not claude_bin.exists():
                return "unavailable", {"step": "claude_bin", "detail": "claude executable not found"}
            if not home_info.get("token_present"):
                return "auth_failed", {"step": "claude_creds", "detail": ".claude/.credentials.json missing", "home": home_info}
            env = build_backend_env("claude", iso_home)
            cmd = build_bwrap_cmd(
                [str(claude_bin), "auth", "status"],
                cwd=Path("/tmp"),
                backend="claude",
                backend_home=iso_home,
                allow_network=True,
                hide_pkg_dir=True,
            )
            try:
                rc, out, err = run_cmd_fn(cmd, env=env, timeout=60)
            except OSError as exc:
                return "unavailable", {"step": "claude_auth", "errno": exc.errno, "detail": scrub_secrets(str(exc))[:300]}
            comb = scrub_secrets(f"{out}\n{err}".strip())
            if rc != 0:
                if is_offline_error(comb):
                    return "deferred_offline", {"step": "claude_auth", "rc": rc, "detail": comb[:300]}
                return "auth_failed", {"step": "claude_auth", "rc": rc, "detail": comb[:300], "home": home_info}
            try:
                parsed = json.loads(out)
                logged_in = bool(parsed.get("loggedIn"))
                if not logged_in:
                    return "auth_failed", {"loggedIn": False, "home": home_info}
                return "ok", {
                    "loggedIn": True,
                    "authMethod": parsed.get("authMethod"),
                    "planTier": parsed.get("planTier") or parsed.get("subscriptionType"),
                    "home": home_info,
                }
            except Exception:
                ok = "logged" in comb.lower() and "false" not in comb.lower()
                return ("ok" if ok else "auth_failed"), {"rc": rc, "detail": comb[:300], "home": home_info}

        if b == "codex":
            codex_entry = CODEX_PKG_DIR / "bin/codex.js"
            if not codex_entry.is_file():
                return "unavailable", {"step": "codex_bin", "detail": f"missing {codex_entry}"}
            if not home_info.get("token_present"):
                return "auth_failed", {"step": "codex_auth", "detail": "codex auth.json missing", "home": home_info}
            # Symlink-safe structural check on isolated auth.json (never expose values!)
            try:
                raw_auth = _read_regular_file_nofollow(iso_home / "auth.json", max_bytes=256 * 1024)
                if raw_auth is None:
                    return "auth_failed", {"step": "codex_auth", "detail": "codex auth.json unreadable or symlink"}
                auth_data = json.loads(raw_auth.decode("utf-8"))
                if not isinstance(auth_data, dict) or not auth_data:
                    return "auth_failed", {"step": "codex_auth", "detail": "codex auth.json is empty"}
            except Exception as exc:
                return "auth_failed", {"step": "codex_auth", "detail": f"invalid codex auth.json: {scrub_secrets(str(exc))}"}
            env = build_backend_env("codex", iso_home)
            cmd = build_bwrap_cmd(
                [str(HOME / ".local/bin/codex"), "--version"],
                cwd=Path("/tmp"),
                backend="codex",
                backend_home=iso_home,
                allow_network=False,
                hide_pkg_dir=True,
            )
            try:
                rc, out, err = run_cmd_fn(cmd, env=env, timeout=30)
            except OSError as exc:
                return "unavailable", {"step": "codex_version", "errno": exc.errno, "detail": scrub_secrets(str(exc))[:200]}
            if rc != 0:
                return "unavailable", {"step": "codex_version", "rc": rc, "detail": scrub_secrets((err or out).strip())[:200]}
            return "ok", {"version": scrub_secrets((out or err).strip())[:80], "model": model, "home": home_info}

        return "unavailable", {"detail": f"unknown backend {b!r}"}
    finally:
        try:
            _force_rmtree(ephemeral_home)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Cross-Provider Reviewer Selection (Fail-Closed Invariant)
# ---------------------------------------------------------------------------


def select_cross_provider_reviewers(
    reviewer_chain: list[dict[str, Any]],
    *,
    healer_backend: str,
    healer_provider_family: str | None = None,
    require_cross_provider: bool = True,
    frontier_only: bool = False,
) -> list[dict[str, Any]]:
    """Return ordered enabled reviewer entries strictly respecting cross-provider & frontier invariants."""
    hb = (healer_backend or "").strip().lower()
    hf = (healer_provider_family or ledger_lib.BACKEND_PROVIDER_FAMILIES.get(hb, "")).strip().lower()
    # Frontier-only reviews (infra heals & Tier 3 retirements) ALWAYS enforce cross-provider independence.
    eff_cross = bool(require_cross_provider or frontier_only)
    selected: list[dict[str, Any]] = []
    for entry in reviewer_chain:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        rb = str(entry.get("backend") or "").strip().lower()
        rf = str(entry.get("provider_family") or ledger_lib.BACKEND_PROVIDER_FAMILIES.get(rb, "")).strip().lower()
        if frontier_only and rb not in ledger_lib.FRONTIER_REVIEWER_BACKENDS:
            continue
        if eff_cross and hb:
            if rb == hb:
                continue
            if hf and rf and rf == hf:
                continue
        selected.append(entry)
    return selected


# ---------------------------------------------------------------------------
# Unified Sandboxed Healer & Reviewer Execution
# ---------------------------------------------------------------------------


def _classify_run_result(
    *,
    backend: str,
    rc: int,
    stdout: str,
    stderr: str,
    last_message_text: str | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any] | None, str, dict[str, Any]]:
    combined_tail = scrub_secrets(f"{stdout}\n{stderr}".strip()[-8000:])[-1500:]
    # Require rc == 0 AND verified terminal success envelope BEFORE parsing/accepting any payload.
    if rc == 0:
        payload, envelope = prompts.parse_agent_json_output(
            stdout,
            backend=backend,
            last_message_text=last_message_text,
            schema=schema,
        )
    else:
        _, envelope = prompts.parse_agent_json_output(
            stdout,
            backend=backend,
            last_message_text=None,
            schema=schema,
        )
        payload = None

    err_field = scrub_secrets(str(envelope.get("error") or ""))
    fin_reason = str(envelope.get("finished_reason") or "")
    if rc == 124 or (backend == "agy" and rc == 3) or fin_reason == "print_timeout" or "print timeout" in err_field.lower():
        return "timeout", None, combined_tail, envelope

    if rc == 0 and payload is not None:
        return "ok", payload, combined_tail, envelope

    diag = f"{err_field}\n{combined_tail}"
    if is_offline_error(diag):
        return "deferred_offline", None, combined_tail, envelope
    if is_quota_error(diag):
        return "quota_exhausted", None, combined_tail, envelope
    if is_auth_error(diag):
        return "auth_failed", None, combined_tail, envelope
    if rc != 0:
        return "failed", None, scrub_secrets(f"{backend} exited {rc}: {combined_tail}"), envelope
    schema_errs = envelope.get("_schema_errors")
    if isinstance(schema_errs, list) and schema_errs:
        detail = "; ".join(str(e) for e in schema_errs[:5])
        return "invalid_response", None, scrub_secrets(f"{backend} failed schema validation ({detail}): {combined_tail}"), envelope
    return "invalid_response", None, scrub_secrets(f"{backend} returned non-schema or incomplete output: {combined_tail}"), envelope


def _run_agent_in_bwrap(
    entry: dict[str, Any],
    *,
    role: str,  # "healer" | "reviewer"
    work_dir: Path,
    wt: Path | None,
    prompt: str,
    schema: dict[str, Any],
    timeout_s: float,
    cache_dir: Path = CACHE_DIR,
    base_repo: Path | None = None,
    pkg_dir: Path | None = None,
    extra_rw_binds: list[Path] | None = None,
    extra_ro_binds: list[Path] | None = None,
    worktree_ro: bool = False,
    hide_pkg_dir: bool = False,
    max_turns: int = 40,
    run_cmd_fn: Callable[..., tuple[int, str, str]] = _default_run_cmd,
    hermes_root: Path = HERMES_ROOT,
) -> tuple[str, dict[str, Any] | None, str, dict[str, Any]]:
    backend = str(entry.get("backend") or "").strip().lower()
    model = str(entry.get("model") or "")
    effort = str(entry.get("effort") or "high")
    provider = str(entry.get("provider") or "opencode-go")
    is_reviewer = role == "reviewer"

    ephemeral_home = _make_ephemeral_backend_home(backend, cache_dir)
    schema_str = json.dumps(schema, separators=(",", ":"))
    schema_file: Path | None = None
    last_msg_file: Path | None = None
    agy_prompt_file: Path | None = None
    eff_extra_ro_binds: list[Path] = list(extra_ro_binds or [])
    iso_home: Path = ephemeral_home
    claude_pre_sha: str | None = None

    t0 = time.monotonic()
    try:
        home_info = prepare_backend_home(
            backend,
            cache_dir=cache_dir,
            home_override=ephemeral_home,
            entry=entry,
            hermes_root=hermes_root,
        )
        iso_home = Path(home_info["home_dir"])
        env = build_backend_env(backend, iso_home, hermes_root=hermes_root)

        if backend == "claude":
            iso_creds = iso_home / ".claude/.credentials.json"
            raw_pre = _read_regular_file_nofollow(iso_creds, max_bytes=256 * 1024)
            claude_pre_sha = ledger_lib.sha256_bytes(raw_pre) if raw_pre is not None else None

        input_text: str | None = None
        if backend == "hermes":
            venv = discover_hermes_venv(hermes_root)
            if venv is None:
                return "unavailable", None, "committed hermes venv not found", {"backend": "hermes"}
            py_bin = venv / "bin/python"
            if not py_bin.is_file():
                py_bin = venv / "bin/python3"
            toolset = "file" if is_reviewer else "file,terminal"
            inner_cmd = [
                str(py_bin),
                "-m",
                "hermes_cli.main",
                "chat",
                "--oneshot",
                "-Q",
                "--safe-mode",
                *([] if is_reviewer else ["--yolo"]),
                "--provider",
                provider,
                "-m",
                model,
                "--reasoning",
                effort,
                "--max-turns",
                str(20 if is_reviewer else max_turns),
                "--format",
                "stream-json",
                "--in",
                str(work_dir.resolve()),
                "-t",
                toolset,
                "--query-file",
                "-",
            ]
            input_text = prompt
        elif backend == "agy":
            print_timeout = max(60, int(timeout_s))
            if len(prompt) > AGY_MAX_INLINE_PROMPT_CHARS:
                ref_dir = cache_dir / "ref-diffs"
                ref_dir.mkdir(parents=True, exist_ok=True)
                pid_tag = f"{os.getpid()}-{int(time.time() * 1000)}"
                agy_prompt_file = ref_dir / f".agy-prompt-{role}-{pid_tag}.txt"
                ledger_lib.write_text_atomic(agy_prompt_file, prompt, mode=0o600, fsync_file=False)
                eff_extra_ro_binds.append(agy_prompt_file)
                agy_prompt_arg = prompts.format_agy_file_prompt(str(agy_prompt_file.resolve()))
            else:
                agy_prompt_arg = prompt
            inner_cmd = [
                "agy",
                "--model",
                model,
                "--effort",
                effort,
                "--mode",
                "plan" if is_reviewer else "accept-edits",
                # Safe for reviewer: bwrap kernel-enforces --ro-bind on wt/staging_dir and --mode plan blocks edits;
                # avoids print-mode non-interactive permission cancellation if agy invokes read-only commands.
                "--dangerously-skip-permissions",
                "--print-timeout",
                f"{print_timeout}s",
                "--output-format",
                "json",
                "--json-schema",
                schema_str,
                "--disable-slash-commands",
                f"-p={agy_prompt_arg}",
            ]
            input_text = None
        elif backend == "claude":
            claude_bin = str(HOME / ".local/bin/claude")
            # Prompt MUST be passed on stdin so `--tools` (variadic) cannot swallow it (#14).
            if is_reviewer:
                inner_cmd = [
                    claude_bin,
                    "-p",
                    "--safe-mode",
                    "--model",
                    model,
                    "--effort",
                    effort,
                    "--output-format",
                    "json",
                    "--json-schema",
                    schema_str,
                    "--no-session-persistence",
                    "--disable-slash-commands",
                    "--permission-mode",
                    "plan",
                    "--permission-prompts",
                    "none",
                    "--tools",
                    "Read,Grep,Glob",
                ]
            else:
                inner_cmd = [
                    claude_bin,
                    "-p",
                    "--safe-mode",
                    "--model",
                    model,
                    "--effort",
                    effort,
                    "--output-format",
                    "json",
                    "--json-schema",
                    schema_str,
                    "--no-session-persistence",
                    "--disable-slash-commands",
                    "--permission-mode",
                    "acceptEdits",
                    "--dangerously-skip-permissions",
                    "--permission-prompts",
                    "none",
                    "--tools",
                    "Read,Edit,Write,Glob,Grep,Bash",
                ]
            input_text = prompt
        elif backend == "codex":
            pid_tag = f"{os.getpid()}-{int(time.time() * 1000)}"
            schema_file = iso_home / f".run-schema-{pid_tag}.json"
            last_msg_file = iso_home / f".run-last-{pid_tag}.json"
            ledger_lib.write_text_atomic(schema_file, schema_str + "\n", mode=0o600, fsync_file=False)
            sandbox_mode = "read-only" if is_reviewer else "workspace-write"
            # Note: `model_reasoning_effort` and `approval_policy = "never"` are set identically
            # in `$CODEX_HOME/config.toml` by `prepare_backend_home`, so deprecated `-c` overrides
            # are omitted while keeping the dedicated `-m` flag.
            inner_cmd = [
                str(HOME / ".local/bin/codex"),
                "exec",
                "-m",
                model,
                "--sandbox",
                sandbox_mode,
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-rules",
                "--output-schema",
                str(schema_file),
                "--json",
                "-o",
                str(last_msg_file),
                "-C",
                str(work_dir.resolve()),
                "-",
            ]
            input_text = prompt
        else:
            return "unavailable", None, f"unsupported backend: {backend}", {"backend": backend}

        bwrap_cmd = build_bwrap_cmd(
            inner_cmd,
            wt=wt,
            cwd=work_dir,
            backend=backend,
            backend_home=iso_home,
            base_repo=base_repo,
            pkg_dir=pkg_dir,
            extra_rw_binds=None if is_reviewer else extra_rw_binds,
            extra_ro_binds=eff_extra_ro_binds,
            allow_network=True,
            worktree_ro=True if is_reviewer else worktree_ro,
            hide_pkg_dir=hide_pkg_dir,
            hermes_root=hermes_root,
        )
        outer_timeout = max(60.0, float(timeout_s) + (60.0 if backend == "agy" else 0.0))
        try:
            rc, out, err = run_cmd_fn(
                bwrap_cmd,
                env=env,
                input_text=input_text,
                timeout=outer_timeout,
                kill_pg=True,
            )
        except OSError as exc:
            elapsed_s = round(time.monotonic() - t0, 2)
            meta = {
                "backend": backend,
                "model": model,
                "effort": effort,
                "provider_family": entry.get("provider_family") or ledger_lib.BACKEND_PROVIDER_FAMILIES.get(backend),
                "rc": 126,
                "errno": exc.errno,
                "elapsed_s": elapsed_s,
                "envelope": {},
            }
            return "unavailable", None, scrub_secrets(f"{backend} exec OSError (errno={exc.errno}): {exc}"), meta

        last_txt = None
        if last_msg_file is not None:
            raw_last = _read_regular_file_nofollow(last_msg_file, max_bytes=2 * 1024 * 1024)
            if raw_last is not None:
                last_txt = raw_last.decode("utf-8", errors="replace")

        status, payload, tail, envelope = _classify_run_result(
            backend=backend,
            rc=rc,
            stdout=out,
            stderr=err,
            last_message_text=last_txt,
            schema=schema,
        )
        elapsed_s = round(time.monotonic() - t0, 2)
        meta = {
            "backend": backend,
            "model": model,
            "effort": effort,
            "provider_family": entry.get("provider_family") or ledger_lib.BACKEND_PROVIDER_FAMILIES.get(backend),
            "rc": rc,
            "elapsed_s": elapsed_s,
            "envelope": envelope,
        }
        return status, payload, tail, meta
    except OSError as exc:
        elapsed_s = round(time.monotonic() - t0, 2)
        meta = {
            "backend": backend,
            "model": model,
            "effort": effort,
            "provider_family": entry.get("provider_family") or ledger_lib.BACKEND_PROVIDER_FAMILIES.get(backend),
            "rc": 126,
            "errno": exc.errno,
            "elapsed_s": elapsed_s,
            "envelope": {},
        }
        return "unavailable", None, scrub_secrets(f"{backend} OSError (errno={exc.errno}): {exc}"), meta
    finally:
        if backend == "claude":
            try:
                _sync_back_claude_creds_if_refreshed(
                    iso_home / ".claude/.credentials.json",
                    CLAUDE_CREDS_PATH,
                    claude_pre_sha,
                )
            except OSError:
                pass
        if schema_file is not None:
            try:
                schema_file.unlink(missing_ok=True)
            except OSError:
                pass
        if last_msg_file is not None:
            try:
                last_msg_file.unlink(missing_ok=True)
            except OSError:
                pass
        if agy_prompt_file is not None:
            try:
                agy_prompt_file.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            _force_rmtree(ephemeral_home)
        except OSError:
            pass


def run_healer_in_bwrap(
    entry: dict[str, Any],
    *,
    work_dir: Path,
    wt: Path | None,
    prompt: str,
    schema: dict[str, Any],
    timeout_s: float,
    cache_dir: Path = CACHE_DIR,
    base_repo: Path | None = None,
    pkg_dir: Path | None = None,
    extra_rw_binds: list[Path] | None = None,
    extra_ro_binds: list[Path] | None = None,
    worktree_ro: bool = False,
    hide_pkg_dir: bool = False,
    max_turns: int = 40,
    run_cmd_fn: Callable[..., tuple[int, str, str]] = _default_run_cmd,
    hermes_root: Path = HERMES_ROOT,
) -> tuple[str, dict[str, Any] | None, str, dict[str, Any]]:
    return _run_agent_in_bwrap(
        entry,
        role="healer",
        work_dir=work_dir,
        wt=wt,
        prompt=prompt,
        schema=schema,
        timeout_s=timeout_s,
        cache_dir=cache_dir,
        base_repo=base_repo,
        pkg_dir=pkg_dir,
        extra_rw_binds=extra_rw_binds,
        extra_ro_binds=extra_ro_binds,
        worktree_ro=worktree_ro,
        hide_pkg_dir=hide_pkg_dir,
        max_turns=max_turns,
        run_cmd_fn=run_cmd_fn,
        hermes_root=hermes_root,
    )


def run_reviewer_in_bwrap(
    entry: dict[str, Any],
    *,
    work_dir: Path,
    wt: Path | None,
    prompt: str,
    schema: dict[str, Any],
    timeout_s: float,
    cache_dir: Path = CACHE_DIR,
    base_repo: Path | None = None,
    pkg_dir: Path | None = None,
    extra_ro_binds: list[Path] | None = None,
    hide_pkg_dir: bool = False,
    run_cmd_fn: Callable[..., tuple[int, str, str]] = _default_run_cmd,
    hermes_root: Path = HERMES_ROOT,
) -> tuple[str, dict[str, Any] | None, str, dict[str, Any]]:
    return _run_agent_in_bwrap(
        entry,
        role="reviewer",
        work_dir=work_dir,
        wt=wt,
        prompt=prompt,
        schema=schema,
        timeout_s=timeout_s,
        cache_dir=cache_dir,
        base_repo=base_repo,
        pkg_dir=pkg_dir,
        extra_rw_binds=None,
        extra_ro_binds=extra_ro_binds,
        worktree_ro=True,
        hide_pkg_dir=hide_pkg_dir,
        run_cmd_fn=run_cmd_fn,
        hermes_root=hermes_root,
    )
