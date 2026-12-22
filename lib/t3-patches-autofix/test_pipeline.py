#!/usr/bin/env python3
"""Isolated unit & integration tests for t3-patches orchestration, ledger_lib, and t3.fish."""

from __future__ import annotations

import argparse
import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

LIB_DIR = Path("/home/frontstreet/.local/lib/t3-patches-autofix")
AUTOFIX_BIN = Path("/home/frontstreet/.local/bin/t3-patches-autofix")
T3_PATCHES_BIN = Path("/home/frontstreet/.local/bin/t3-patches")
T3_VERIFY_BIN = Path("/home/frontstreet/.local/bin/t3-verify")
T3_FISH = Path("/home/frontstreet/.config/fish/functions/t3.fish")

if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

import ledger_lib  # noqa: E402


def _load_script_module(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


af = _load_script_module("t3_patches_autofix_pipe", AUTOFIX_BIN)
tp = _load_script_module("t3_patches_cli_pipe", T3_PATCHES_BIN)
tv = _load_script_module("t3_verify_cli_pipe", T3_VERIFY_BIN)

_NO_NOTIFY_STATE: dict[str, object] = {}


def setUpModule() -> None:
    if _NO_NOTIFY_STATE:
        tearDownModule()
    orig_which = shutil.which
    orig_path = os.environ.get("PATH")
    shim_dir = tempfile.mkdtemp(prefix="t3-test-nonotify-")
    try:
        shim_dir_real = os.path.realpath(shim_dir)
        shim_notify = Path(shim_dir) / "notify-send"
        shim_notify.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        shim_notify.chmod(0o755)
    except Exception:
        shutil.rmtree(shim_dir, ignore_errors=True)
        raise

    real_notify = orig_which("notify-send")
    parts = orig_path.split(os.pathsep) if orig_path else []
    insert_idx: int | None = None
    if real_notify:
        real_dir = os.path.realpath(os.path.dirname(os.fsdecode(real_notify)))
        if real_dir != "/tmp" and not real_dir.startswith("/tmp/"):
            for i, entry in enumerate(parts):
                if entry and os.path.realpath(entry) == real_dir:
                    insert_idx = i
                    break
    if insert_idx is None:
        for i, entry in enumerate(parts):
            if not entry:
                continue
            entry_real = os.path.realpath(entry)
            if entry_real == "/tmp" or entry_real.startswith("/tmp/"):
                continue
            cand = os.path.join(entry, "notify-send")
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                insert_idx = i
                break
    if insert_idx is None:
        parts.insert(0, shim_dir)
    else:
        parts.insert(insert_idx, shim_dir)
    os.environ["PATH"] = os.pathsep.join(parts)

    def _guarded_which(cmd, mode=os.F_OK | os.X_OK, path=None):
        found = orig_which(cmd, mode=mode, path=path)
        if found is None:
            return None
        try:
            cmd_str = os.fsdecode(cmd)
        except TypeError:
            return found
        if os.path.basename(cmd_str) != "notify-send":
            return found
        found_real = os.path.realpath(os.fsdecode(found))
        if os.path.dirname(found_real) == shim_dir_real:
            return None
        if not found_real.startswith("/tmp/"):
            return None
        return found

    shutil.which = _guarded_which
    _NO_NOTIFY_STATE.update(
        {
            "orig_which": orig_which,
            "orig_path": orig_path,
            "shim_dir": shim_dir,
        }
    )


def tearDownModule() -> None:
    orig_which = _NO_NOTIFY_STATE.get("orig_which")
    if orig_which is not None:
        shutil.which = orig_which
    if "orig_path" in _NO_NOTIFY_STATE:
        orig_path = _NO_NOTIFY_STATE["orig_path"]
        if orig_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = str(orig_path)
    shim_dir = _NO_NOTIFY_STATE.get("shim_dir")
    _NO_NOTIFY_STATE.clear()
    if shim_dir is not None:
        shutil.rmtree(str(shim_dir), ignore_errors=True)


def _git_init_commit(repo: Path, files: dict[str, str], msg: str = "init") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def _state_dir_paths(state_dir: Path) -> dict[str, Path]:
    """Return tp.STATE_DIR and all 15 derived module-level state paths anchored under `state_dir`."""
    reports_dir = state_dir / "autofix-reports"
    return {
        "STATE_DIR": state_dir,
        "PARKED_DIR": state_dir / "parked",
        "DIFF_CACHE_DIR": state_dir / "cache",
        "STAGED_FILE": state_dir / "staged.json",
        "NOTIFIED_FILE": state_dir / "last-notified.json",
        "LAST_ERROR_FILE": state_dir / "last-error.json",
        "APPLYING_FLAG": state_dir / "applying.flag",
        "LOCKFILE_HASH_FILE": state_dir / "last-lockfile.sha256",
        "DESKTOP_LOCKFILE_HASH_FILE": state_dir / "last-desktop-lockfile.sha256",
        "RUN_LOCK": state_dir / "run.lock",
        "AUTOFIX_LOCK": state_dir / "autofix.lock",
        "AUTOFIX_REQUEST_FILE": state_dir / "autofix-request.json",
        "AUTOFIX_LEDGER_FILE": state_dir / "autofix-ledger.json",
        "AUTOFIX_REPORTS_DIR": reports_dir,
        "AUTOFIX_REPORT_LATEST": reports_dir / "latest.json",
        "HARNESS_CHECK_FILE": state_dir / "last-harness-check.json",
    }


def _patch_state_dir(es: ExitStack, state_dir: Path, **overrides: Path) -> dict[str, Path]:
    """Patch tp.STATE_DIR and every derived module global into `es` so tests never touch live state."""
    paths = _state_dir_paths(state_dir)
    if "AUTOFIX_REPORTS_DIR" in overrides and "AUTOFIX_REPORT_LATEST" not in overrides:
        paths["AUTOFIX_REPORT_LATEST"] = overrides["AUTOFIX_REPORTS_DIR"] / "latest.json"
    for attr, val in overrides.items():
        if attr not in paths:
            raise ValueError(f"Unknown tp state-dir override: {attr!r}")
        paths[attr] = val
    for attr, val in paths.items():
        es.enter_context(mock.patch.object(tp, attr, val))
    return paths


@contextmanager
def _isolated_state_dir(state_dir: Path, **overrides: Path):
    """Context manager isolating tp.STATE_DIR and all derived module globals under `state_dir`."""
    with ExitStack() as es:
        yield _patch_state_dir(es, state_dir, **overrides)


class TestHookCFaultAttributionAndMixedHandoff(unittest.TestCase):
    def test_detect_pkg_script_and_infra_origin_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg_dir = Path(td) / "t3code-local-pkg"
            pkg_dir.mkdir()
            stack_err = f"Error: Expected 2 entries\n    at file://{pkg_dir}/build-server.mjs:60:11"
            self.assertEqual(tp._detect_pkg_script_in_error(pkg_dir, stack_err), "build-server.mjs")
            # Once pack/build marker is seen (pack_started=True), _is_infra_origin_error MUST return None
            # so callers run _probe_clean_base_build first rather than blaming infra from a stack frame.
            self.assertIsNone(
                tp._is_infra_origin_error(pkg_dir, "build-server.mjs", stack_err, pack_started=True),
            )
            # Desktop source error inside build-desktop-main.mjs stack frame after pack marker -> None
            desktop_stack_err = (
                "RollupError: apps/desktop/src/main.ts:42:9 Unexpected token\n"
                f"    at file://{pkg_dir}/build-desktop-main.mjs:118:15"
            )
            self.assertEqual(tp._detect_pkg_script_in_error(pkg_dir, desktop_stack_err), "build-desktop-main.mjs")
            self.assertIsNone(
                tp._is_infra_origin_error(pkg_dir, "build-desktop-main.mjs", desktop_stack_err, pack_started=True),
            )
            # Failed before `vp pack` started (pack_started=False) -> infra even without script name in tail
            self.assertEqual(
                tp._is_infra_origin_error(pkg_dir, "build-server.mjs", "SyntaxError: unexpected token", pack_started=False),
                "build-server.mjs",
            )
            self.assertEqual(
                tp._is_infra_origin_error(pkg_dir, "build-desktop-main.mjs", desktop_stack_err, pack_started=False),
                "build-desktop-main.mjs",
            )
            # Real bundler error inside patched TS source AFTER pack started -> NOT infra
            ts_err = "ERROR in packages/provider-opencode/src/server/driver.ts:12:4 Cannot find name 'foo'"
            self.assertIsNone(
                tp._is_infra_origin_error(pkg_dir, "build-server.mjs", ts_err, pack_started=True)
            )

    def test_run_infra_preflight_and_clean_base_probe_restore_branch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("console.error('drift'); process.exit(1);\n", encoding="utf-8")
            (pkg_dir / "build-server.mjs").write_text("process.exit(0);\n", encoding="utf-8")
            wt = root / "wt"
            base_sha = _git_init_commit(wt, {"a.ts": "export const a = 1;\n"}, "base")
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "local/patched-test"], check=True)
            _git_init_commit(wt, {"a.ts": "export const a = 2;\n"}, "patch-1")

            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            with mock.patch.object(tp, "run_cmd", return_value=(1, "", "define drift in extract-build-config.mjs")):
                failures = tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt)
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]["target_kind"], "infra")
            self.assertEqual(failures[0]["id"], "infra:extract-build-config.mjs")
            self.assertTrue(failures[0]["reproduced_on_clean_base"])

            # _probe_clean_base_build checks out base_sha, runs build_cmd, and ALWAYS restores active_branch
            seen_head_during_build: list[str] = []

            def _probe_run(cmd, **kwargs):
                if cmd and cmd[0] == "FAKE_BUILD":
                    cur = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True).strip()
                    seen_head_during_build.append(cur)
                    return 1, "", "infra boom on clean base"
                return orig_run(cmd, **kwargs)

            orig_run = tp.run_cmd
            with mock.patch.object(tp, "run_cmd", side_effect=_probe_run):
                repro, tail = tp._probe_clean_base_build(wt, "local/patched-test", base_sha, ["FAKE_BUILD"])
            self.assertTrue(repro)
            self.assertIn("infra boom", tail)
            self.assertEqual(seen_head_during_build, [base_sha])
            cur_branch = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
            self.assertEqual(cur_branch, "local/patched-test")

    def test_attribute_build_failure_patches_via_file_map_and_git_bisect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            base_sha = _git_init_commit(wt, {"p1.ts": "1\n", "p2.ts": "1\n", "p3.ts": "1\n"}, "base")
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "local/patched-bisect"], check=True)
            c1 = _git_init_commit(wt, {"p1.ts": "good\n"}, "p1")
            c2 = _git_init_commit(wt, {"p2.ts": "BROKEN\n"}, "p2")
            c3 = _git_init_commit(wt, {"p3.ts": "good\n"}, "p3")

            applied = [{"id": "p1"}, {"id": "p2"}, {"id": "p3"}]
            patch_commits = [("p1", c1), ("p2", c2), ("p3", c3)]
            touched = {"p1": ["p1.ts"], "p2": ["p2.ts"], "p3": ["p3.ts"]}

            # 1. File-path match isolates p2 without touching git history
            suspects, f2p = tp._attribute_build_failure_patches(
                wt, "local/patched-bisect", base_sha, applied, patch_commits, touched,
                "Rolldown error in p2.ts:1: unexpected token", build_cmd=["FAKE"],
            )
            self.assertEqual([s["id"] for s in suspects], ["p2"])
            self.assertEqual(f2p["p2.ts"], ["p2"])

            # 2. Ambiguous output (no filename) bisects commits and isolates ONLY p2, restoring branch!
            orig_run = tp.run_cmd

            def _bisect_run(cmd, **kwargs):
                if cmd == ["FAKE_BUILD"]:
                    if "BROKEN" in (wt / "p2.ts").read_text(encoding="utf-8"):
                        return 1, "", "opaque linker error"
                    return 0, "ok", ""
                return orig_run(cmd, **kwargs)

            with mock.patch.object(tp, "run_cmd", side_effect=_bisect_run):
                suspects2, _ = tp._attribute_build_failure_patches(
                    wt, "local/patched-bisect", base_sha, applied, patch_commits, touched,
                    "opaque linker error with no filename", build_cmd=["FAKE_BUILD"],
                )
            self.assertEqual([s["id"] for s in suspects2], ["p2"])
            cur_branch = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
            self.assertEqual(cur_branch, "local/patched-bisect")

    def test_hook_c_infra_drift_emits_infra_only_handoff_never_blaming_healthy_patches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            _git_init_commit(wt, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            (wt / "node_modules/.bin").mkdir(parents=True)
            (wt / "node_modules/.bin/vp").write_text("#!/bin/sh\n", encoding="utf-8")

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "build-server.mjs").write_text("throw new Error('drift');\n", encoding="utf-8")
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")

            p1_file = root / "p1.patch"
            p1_file.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            state_dir.mkdir()

            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p1", "kind": "patch", "path": str(p1_file), "title": "p1", "enabled": True, "verify_needles": [], "test_cmds": []}
                ],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )

            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17_nightly.20261217.6347-1", "0.1.17-nightly.20261217.6347", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "has_desktop_patch_changes", return_value=False))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "run_cmd_tee",
                        return_value=(1, f"Error: Expected 2 entries at {pkg_dir}/build-server.mjs:60"),
                    )
                )

                with self.assertRaises(tp.AutofixHandoff) as ctx:
                    tp._run_sync_locked(args)

            handoff = ctx.exception
            self.assertEqual(handoff.target_kind, "infra")
            self.assertEqual(handoff.patch_ids, [], "healthy applied patch p1 must NOT be blamed on infra drift")
            self.assertEqual(handoff.target_ids, ["infra:build-server.mjs"])
            req = json.loads((state_dir / "autofix-request.json").read_text(encoding="utf-8"))
            self.assertEqual(req["schema_version"], 2)
            self.assertEqual(req["target_kind"], "infra")
            self.assertEqual(req["target_patches"], [])
            self.assertEqual(req["targets"][0]["id"], "infra:build-server.mjs")

    def test_hook_a_conflict_plus_broken_infra_emits_mixed_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 999;\n"}, "tag")
            wt = root / "wt"
            _git_init_commit(wt, {"apps/server/src/a.ts": "export const a = 999;\n"}, "tag")

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")

            # Conflicting patch (expects a = 1, file has a = 999)
            p_conf = root / "p-conf.patch"
            p_conf.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            state_dir.mkdir()
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p-conf", "kind": "patch", "path": str(p_conf), "title": "conf", "enabled": True, "verify_needles": [], "test_cmds": []}
                ],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            broken_infra = [
                tp._make_infra_target(
                    pkg_dir,
                    "extract-build-config.mjs",
                    "infra_build_script_failure",
                    error_tail="broken extractor",
                    infra_hashes=ledger_lib.compute_infra_hashes(pkg_dir),
                )
            ]

            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17_nightly.20261217.6347-1", "0.1.17-nightly.20261217.6347", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=broken_infra))

                with self.assertRaises(tp.AutofixHandoff) as ctx:
                    tp._run_sync_locked(args)

            handoff = ctx.exception
            self.assertEqual(handoff.target_kind, "mixed")
            self.assertTrue(handoff.defer_half_patched_build)
            self.assertEqual(handoff.target_ids, ["infra:extract-build-config.mjs", "p-conf"])
            req = json.loads((state_dir / "autofix-request.json").read_text(encoding="utf-8"))
            self.assertEqual(req["target_kind"], "mixed")
            self.assertEqual([t["id"] for t in req["targets"]], ["infra:extract-build-config.mjs", "p-conf"])


class TestLastErrorBackoffAndScopedLockfile(unittest.TestCase):
    def test_last_error_infra_hashes_bypass_6h_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            bs = pkg_dir / "build-server.mjs"
            bs.write_text("v1\n", encoding="utf-8")
            p1 = root / "p1.patch"
            p1.write_text("diff --git a/a b/a\n", encoding="utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(root / "repo"),
                "worktree_dir": str(root / "wt"),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "p1", "kind": "patch", "path": str(p1), "enabled": True}],
            }

            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17_nightly.20261217.6347-1", "0.1.17-nightly.20261217.6347", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "a" * 12, "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=False))

                tp._write_last_error_state(
                    "build-server.mjs failed",
                    target_kind="infra",
                    failure_kind="infra_build_script_failure",
                    script="build-server.mjs",
                )
                err_data = json.loads((state_dir / "last-error.json").read_text(encoding="utf-8"))
                self.assertEqual(err_data["target_kind"], "infra")
                self.assertEqual(err_data["script"], "build-server.mjs")
                self.assertIn("build-server.mjs", err_data["infra_hashes"])

                args = argparse.Namespace(on_update=True, force=False, skip_tests=True, no_notify=True, auto_install=False, no_heal=True)
                # 1. With identical infra_hashes -> backs off cleanly and returns 0 without touching tag fetch!
                with mock.patch.object(tp, "ensure_tag_fetched", side_effect=AssertionError("should have backed off")):
                    self.assertEqual(tp._run_sync_locked(args), 0)

                # 2. Modifying build-server.mjs changes infra_hashes -> immediately bypasses 6h backoff!
                bs.write_text("v2-healed\n", encoding="utf-8")
                with mock.patch.object(tp, "ensure_tag_fetched", side_effect=RuntimeError("BYPASSED_BACKOFF")):
                    with self.assertRaisesRegex(RuntimeError, "BYPASSED_BACKOFF"):
                        tp._run_sync_locked(args)

    def test_scoped_lockfile_hash_ignores_unrelated_mobile_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "package.json").write_text(json.dumps({"name": "root", "devDependencies": {"vitest": "4.0.0"}}), encoding="utf-8")
            (wt / "apps/server").mkdir(parents=True)
            (wt / "apps/server/package.json").write_text(
                json.dumps({"name": "t3", "dependencies": {"effect": "4.0.0", "@t3tools/shared": "workspace:*"}}),
                encoding="utf-8",
            )
            (wt / "packages/shared").mkdir(parents=True)
            (wt / "packages/shared/package.json").write_text(json.dumps({"name": "@t3tools/shared"}), encoding="utf-8")
            (wt / "apps/mobile").mkdir(parents=True)
            (wt / "apps/mobile/package.json").write_text(
                json.dumps({"name": "@t3tools/mobile", "dependencies": {"nitro-ui-navigation": "1.0.0"}}),
                encoding="utf-8",
            )

            lock_template = (
                "lockfileVersion: '9.0'\n"
                "importers:\n"
                "  .:\n"
                "    devDependencies:\n"
                "      vitest:\n"
                "        specifier: 4.0.0\n"
                "        version: 4.0.0\n"
                "  apps/server:\n"
                "    dependencies:\n"
                "      effect:\n"
                "        specifier: 4.0.0\n"
                "        version: {effect_ver}\n"
                "      '@t3tools/shared':\n"
                "        specifier: workspace:*\n"
                "        version: link:../../packages/shared\n"
                "  packages/shared: {{}}\n"
                "  apps/mobile:\n"
                "    dependencies:\n"
                "      nitro-ui-navigation:\n"
                "        specifier: {mobile_ver}\n"
                "        version: {mobile_ver}\n"
                "packages:\n"
                "  vitest@4.0.0:\n"
                "    resolution: {{integrity: sha512-v}}\n"
                "  effect@{effect_ver}:\n"
                "    resolution: {{integrity: sha512-e}}\n"
                "  nitro-ui-navigation@{mobile_ver}:\n"
                "    resolution: {{integrity: sha512-m}}\n"
                "snapshots:\n"
                "  vitest@4.0.0: {{}}\n"
                "  effect@{effect_ver}: {{}}\n"
                "  nitro-ui-navigation@{mobile_ver}: {{}}\n"
            )
            lock = wt / "pnpm-lock.yaml"
            lock.write_text(lock_template.format(effect_ver="4.0.0", mobile_ver="1.0.0"), encoding="utf-8")
            h1 = ledger_lib.compute_scoped_lockfile_hash(wt)
            self.assertTrue(h1.startswith("scoped:"))

            # Unrelated mobile package bump -> EXACT same scoped hash!
            lock.write_text(lock_template.format(effect_ver="4.0.0", mobile_ver="2.0.0"), encoding="utf-8")
            h2 = ledger_lib.compute_scoped_lockfile_hash(wt)
            self.assertEqual(h1, h2)

            # Server dependency bump -> scoped hash MUST change!
            lock.write_text(lock_template.format(effect_ver="4.0.1", mobile_ver="2.0.0"), encoding="utf-8")
            h3 = ledger_lib.compute_scoped_lockfile_hash(wt)
            self.assertNotEqual(h2, h3)


class TestLedgerRebootSigtermAndDeferredDeadline(unittest.TestCase):
    def test_detect_sigterm_reason_variants(self) -> None:
        cp_stopping = subprocess.CompletedProcess(["systemctl"], 1, stdout="stopping\n", stderr="")
        with mock.patch.object(ledger_lib.subprocess, "run", return_value=cp_stopping):
            self.assertEqual(ledger_lib.detect_sigterm_reason(120.0, 1320.0), "sigterm_shutdown")

        cp_running = subprocess.CompletedProcess(["systemctl"], 0, stdout="running\n", stderr="")
        with mock.patch.object(ledger_lib.subprocess, "run", return_value=cp_running):
            self.assertEqual(ledger_lib.detect_sigterm_reason(1750.0, 1320.0, unit_timeout_s=1800.0), "sigterm_unit_timeout")

        with (
            mock.patch.object(ledger_lib.subprocess, "run", return_value=cp_running),
            mock.patch.object(Path, "read_text", return_value="0::/user.slice/session.scope\n"),
        ):
            self.assertEqual(ledger_lib.detect_sigterm_reason(120.0, 1320.0), "sigterm_manual")

    def test_reboot_sigterm_recovery_vs_unit_timeout_and_24h_cap_and_deferred_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "ledger.json"
            ledger = ledger_lib.AutofixLedger(lp, ledger_lib.validate_autofix_config({}))
            t0 = datetime(2026, 12, 16, 21, 0, 0, tzinfo=timezone.utc)
            commit = "a" * 40

            # 1. sigterm_shutdown on boot-1 -> blocked on boot-1, immediately eligible on boot-2
            ledger.record_outcome(
                commit, "p1", "rev1", "terminated_sigterm",
                termination_reason="sigterm_shutdown", boot_id="boot-1", now=t0,
            )
            self.assertEqual(
                ledger.is_eligible(commit, "p1", "rev1", current_boot_id="boot-1", now=t0),
                (False, "terminated_sigterm_same_boot"),
            )
            self.assertEqual(
                ledger.is_eligible(commit, "p1", "rev1", current_boot_id="boot-2", now=t0),
                (True, "reboot_sigterm_recovery"),
            )

            # 2. sigterm_unit_timeout on boot-1 -> stays permanently blocked even on boot-2
            ledger.record_outcome(
                commit, "p2", "rev2", "terminated_sigterm",
                termination_reason="sigterm_unit_timeout", boot_id="boot-1", now=t0,
            )
            self.assertEqual(
                ledger.is_eligible(commit, "p2", "rev2", current_boot_id="boot-2", now=t0),
                (False, "already_attempted:sigterm_unit_timeout"),
            )

            # 3. Legacy v1 entry where reboot SIGTERM was misclassified as timeout -> recovers on boot-2
            v1_key = ledger.make_v1_key(commit, "p-legacy", "rev-leg")
            ledger.data["entries"][v1_key] = {
                "patch_id": "p-legacy",
                "status": "timeout",
                "boot_id": "boot-1",
                "summary": "AutofixTerminated: received SIGTERM",
                "updated_at": t0.isoformat(),
            }
            self.assertEqual(
                ledger.is_eligible(commit, "p-legacy", "rev-leg", current_boot_id="boot-2", now=t0),
                (True, "reboot_sigterm_recovery"),
            )

            # 4. sigterm_shutdown runs do NOT count toward 24h circuit-breaker cap
            for i in range(6):
                ledger.record_run(
                    target_version="0.1.17",
                    target_commit=commit,
                    status="terminated_sigterm",
                    termination_reason="sigterm_shutdown",
                    llm_patch_attempts=3,
                    forced=False,
                    dry_run=False,
                    now=t0 + timedelta(minutes=i),
                )
            cb_ok, cb_reason, cb_counts = ledger.check_circuit_breaker(now=t0 + timedelta(minutes=10))
            self.assertTrue(cb_ok, cb_reason)
            self.assertEqual(cb_counts["runs_24h"], 0)

            # 5. deferred_deadline retryable up to max_deadline_retries (default 2) without poisoning
            ledger.record_outcome(commit, "p-dl", "rev-dl", "deferred_deadline", now=t0)
            self.assertEqual(ledger.is_eligible(commit, "p-dl", "rev-dl", now=t0), (True, "deferred_deadline_retry"))
            ledger.record_outcome(commit, "p-dl", "rev-dl", "deferred_deadline", now=t0)
            self.assertEqual(ledger.is_eligible(commit, "p-dl", "rev-dl", now=t0), (False, "deadline_retries_exhausted"))

    def test_e2e_sigterm_shutdown_preserves_request_no_retrigger_non_null_report_and_excludes_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "repo"
            target_sha = _git_init_commit(base_repo, {"a.ts": "export const a = 2;\n", "b.ts": "export const b = 2;\n"}, "v2")
            cfg_dir = root / "cfg"
            state_dir = root / "state"
            cache_dir = root / "cache"
            (cfg_dir / "local").mkdir(parents=True)
            state_dir.mkdir(parents=True)
            p1 = cfg_dir / "local/p1.patch"
            p2 = cfg_dir / "local/p2.patch"
            p1.write_text("diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-export const a = 1;\n+export const a = 9;\n", encoding="utf-8")
            p2.write_text("diff --git a/b.ts b/b.ts\n--- a/b.ts\n+++ b/b.ts\n@@ -1 +1 @@\n-export const b = 1;\n+export const b = 9;\n", encoding="utf-8")
            man_path = cfg_dir / "patches.json"
            man_path.write_text(
                json.dumps(
                    {
                        "repo": "example/t3",
                        "base_repo_dir": str(base_repo),
                        "pkg_dir": str(root / "pkg"),
                        "package_name": "t3code-nightly-bin",
                        "patches": [
                            {"id": "p1", "kind": "patch", "path": str(p1), "title": "p1", "verify_needles": [], "test_cmds": [], "enabled": True},
                            {"id": "p2", "kind": "patch", "path": str(p2), "title": "p2", "verify_needles": [], "test_cmds": [], "enabled": True},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            req_file = state_dir / "autofix-request.json"
            req_file.write_text(
                json.dumps(
                    ledger_lib.build_autofix_request(
                        target_version="0.1.17",
                        target_commit=target_sha,
                        targets=[
                            {"id": "p1", "patch_rev": af.sha256_file(p1), "failure_kind": "apply_conflict"},
                            {"id": "p2", "patch_rev": af.sha256_file(p2), "failure_kind": "apply_conflict"},
                        ],
                        defer_half_patched_build=True,
                    )
                ),
                encoding="utf-8",
            )
            systemctl_calls: list[list[str]] = []
            orig_run = af.run_cmd

            def _track_run(cmd, **kwargs):
                if isinstance(cmd, list) and cmd[:3] == ["systemctl", "--user", "start"]:
                    systemctl_calls.append(cmd)
                    return 0, "", ""
                return orig_run(cmd, **kwargs)

            with ExitStack() as es:
                for attr, val in (
                    ("CONFIG_DIR", cfg_dir),
                    ("MANIFEST_PATH", man_path),
                    ("OVERRIDES_DIR", cfg_dir / "overrides"),
                    ("AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"),
                    ("STATE_DIR", state_dir),
                    ("PARKED_DIR", state_dir / "parked"),
                    ("DIFF_CACHE_DIR", state_dir / "cache"),
                    ("AUTOFIX_LOCK", state_dir / "autofix.lock"),
                    ("RUN_LOCK", state_dir / "run.lock"),
                    ("REQUEST_FILE", req_file),
                    ("LEDGER_FILE", state_dir / "autofix-ledger.json"),
                    ("BACKUPS_DIR", state_dir / "autofix-backups"),
                    ("REPORTS_DIR", state_dir / "autofix-reports"),
                    ("NOTIFIED_FILE", state_dir / "autofix-notified.json"),
                    ("LAST_ERROR_FILE", state_dir / "last-error.json"),
                    ("CACHE_DIR", cache_dir),
                    ("WORKTREE_DIR", cache_dir / "worktree"),
                    ("VERIFY_ASAR_DIR", cache_dir / "verify-asar"),
                    ("AGY_HOME_DIR", cache_dir / "agy-home"),
                    ("LOCKFILE_HASH_FILE", cache_dir / "autofix-lockfile.sha256"),
                ):
                    es.enter_context(mock.patch.object(af, attr, val))
                es.enter_context(mock.patch.object(af, "_resolve_installed_target", return_value=("0.1.17", target_sha)))
                es.enter_context(mock.patch.object(af, "preflight_backend_entry", return_value=("ok", {"model": "mock"})))
                es.enter_context(mock.patch.object(af, "ensure_autofix_deps", return_value=None))
                es.enter_context(mock.patch.object(af, "invoke_healer", side_effect=af.AutofixTerminated("received SIGTERM")))
                es.enter_context(mock.patch.object(ledger_lib, "detect_sigterm_reason", return_value="sigterm_shutdown"))
                es.enter_context(mock.patch.object(af, "notify_deduped", return_value=True))
                es.enter_context(mock.patch.object(af, "run_cmd", side_effect=_track_run))

                rc = af.main(["--from-request", "--foreground"])
            self.assertEqual(rc, 1)
            self.assertEqual(systemctl_calls, [], "must NEVER retrigger Pass #2 on SIGTERM shutdown")
            self.assertTrue(req_file.is_file(), "REQUEST_FILE must survive sigterm_shutdown for next boot")
            ldata = json.loads((state_dir / "autofix-ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(len(ldata["runs"]), 1)
            run_rec = ldata["runs"][0]
            self.assertEqual(run_rec["status"], "terminated_sigterm")
            self.assertEqual(run_rec["termination_reason"], "sigterm_shutdown")
            self.assertFalse(run_rec["counts_toward_24h_cap"])
            self.assertTrue(run_rec["report_path"], "report_path must be written BEFORE record_run")
            entries = list(ldata["entries"].values())
            self.assertEqual(len(entries), 1, "unreached p2 must NOT be recorded on SIGTERM")
            self.assertEqual(entries[0]["patch_id"], "p1")
            self.assertEqual(entries[0]["status"], "terminated_sigterm")
            self.assertEqual(entries[0]["termination_reason"], "sigterm_shutdown")


class TestLocksSubprocessControlAndUpdateUx(unittest.TestCase):
    def test_exit_lock_busy_75_when_autofix_lock_held(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "autofix.lock"
            fh = af.acquire_flock(lock_path, "autofix", "holder", wait=False)
            self.assertIsNotNone(fh)
            try:
                with (
                    mock.patch.object(af, "AUTOFIX_LOCK", lock_path),
                    mock.patch.object(af, "AUTOFIX_CONFIG_PATH", Path(td) / "autofix.json"),
                ):
                    rc = af.main(["--foreground", "--no-retrigger", "p1"])
                self.assertEqual(rc, af.EXIT_LOCK_BUSY)
                self.assertEqual(rc, 75)
            finally:
                af.release_flock(fh)

    def test_cmd_update_ctrl_c_130_aborts_and_lock_busy_75_waits_for_autofix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            req_file = root / "autofix-request.json"
            req_file.write_text(json.dumps({"target_kind": "patch", "defer_half_patched_build": True, "targets": []}), encoding="utf-8")
            fake_lock = object()

            def _fake_urlopen(*_a: Any, **_kw: Any) -> io.BytesIO:
                return io.BytesIO(json.dumps({"results": [{"Version": "0.1.17-1"}]}).encode("utf-8"))

            def _base_patches(es: ExitStack) -> dict[str, mock.MagicMock]:
                _patch_state_dir(
                    es,
                    root,
                    AUTOFIX_REQUEST_FILE=req_file,
                    AUTOFIX_REPORTS_DIR=root,
                    AUTOFIX_REPORT_LATEST=root / "latest.json",
                )
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp.urllib.request, "urlopen", side_effect=_fake_urlopen))
                es.enter_context(mock.patch.object(tp, "_check_update_already_synced", return_value=(False, [])))
                m_wait = es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                m_acq = es.enter_context(mock.patch.object(tp, "_acquire_run_lock_acyclic", return_value=(fake_lock, 0)))
                m_har = es.enter_context(mock.patch.object(tp, "run_harness_updates", return_value=0))
                return {"wait": m_wait, "acq": m_acq, "har": m_har}

            upd_args = argparse.Namespace(
                no_wait=False, no_harnesses=False, no_heal=False, force=False, skip_tests=False,
                backend=None, healer_chain=None, reviewer_chain=None,
            )

            # 1. Ctrl-C (rc=130) from foreground autofix aborts immediately (no Pass #2, no harness updates)
            with ExitStack() as es:
                mocks = _base_patches(es)
                m_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", return_value=tp.EXIT_HEALING))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=130))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_130 = tp.cmd_update(upd_args)
            self.assertEqual(rc_130, 130)
            self.assertEqual(m_sync.call_count, 1, "must NOT run Pass #2 after Ctrl-C")
            mocks["har"].assert_not_called()

            # 2. EXIT_LOCK_BUSY (75) waits on autofix.lock, re-acquires run.lock acyclically, and runs Pass #2!
            with ExitStack() as es:
                mocks = _base_patches(es)
                m_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", side_effect=[tp.EXIT_HEALING, 0]))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=tp.EXIT_LOCK_BUSY))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_75 = tp.cmd_update(upd_args)
            self.assertEqual(rc_75, 0)
            mocks["wait"].assert_called_once()
            mocks["acq"].assert_called_once()
            self.assertEqual(m_sync.call_count, 2, "Pass #2 sync must run after waiting on busy autofix lock")

            # 3. Non-zero autofix exit (e.g. rc=1) reads latest.json cleanly (no NameError on AUTOFIX_REPORT_LATEST!)
            (root / "latest.json").write_text(json.dumps({"overall_status": "failed", "tamper_mutations": []}), encoding="utf-8")
            with ExitStack() as es:
                mocks = _base_patches(es)
                m_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", side_effect=[tp.EXIT_HEALING, 0]))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=1))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_fail = tp.cmd_update(upd_args)
            self.assertEqual(rc_fail, 0)
            self.assertEqual(m_sync.call_count, 2, "defer_half_patched_build=True should proceed to Pass #2")

            # 4. Tamper mutations in latest.json must refuse Pass #2 and return af_rc
            (root / "latest.json").write_text(
                json.dumps({"overall_status": "tamper_detected", "tamper_mutations": ["patches/evil.patch"]}),
                encoding="utf-8",
            )
            with ExitStack() as es:
                mocks = _base_patches(es)
                m_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", return_value=tp.EXIT_HEALING))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=2))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_tamper = tp.cmd_update(upd_args)
            self.assertEqual(rc_tamper, 2)
            self.assertEqual(m_sync.call_count, 1, "tamper_mutations must refuse Pass #2 build")

    def test_wait_for_autofix_service_and_pass2_reads_latest_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parked_dir = root / "parked"
            parked_dir.mkdir()
            (root / "latest.json").write_text(json.dumps({"overall_status": "infra_healed"}), encoding="utf-8")
            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    root,
                    AUTOFIX_REPORTS_DIR=root,
                    AUTOFIX_REPORT_LATEST=root / "latest.json",
                    PARKED_DIR=parked_dir,
                )
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "_systemd_unit_active_state", return_value="inactive"))
                es.enter_context(mock.patch.object(tp, "_systemd_unit_exec_result", return_value=("success", 0)))
                es.enter_context(mock.patch.object(tp, "_verify_post_pass2_patches", return_value=True))
                es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                es.enter_context(mock.patch.object(tp.time, "sleep", return_value=None))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = tp._wait_for_autofix_service_and_pass2(defer_half_patched_build=False)
            self.assertEqual(rc, 0)

    def test_acquire_run_lock_acyclic_backs_off_on_autofix_race_window(self) -> None:
        # Sequence: pre-check sees None -> acquires run.lock -> post-check sees autofix active!
        # Must release run.lock, wait for autofix.lock, then retry cleanly.
        af_states = iter([None, {"pid": 999}, None, None])
        fake_fh1, fake_fh2 = object(), object()
        with (
            mock.patch.object(tp, "read_active_autofix_lock", side_effect=lambda: next(af_states)),
            mock.patch.object(tp, "acquire_run_lock", side_effect=[fake_fh1, fake_fh2]),
            mock.patch.object(tp, "release_run_lock") as m_rel,
            mock.patch.object(tp, "wait_for_autofix_lock_release") as m_wait,
        ):
            fh, rc = tp._acquire_run_lock_acyclic("update", "test")
        self.assertEqual(rc, 0)
        self.assertIs(fh, fake_fh2)
        m_rel.assert_called_once_with(fake_fh1)
        m_wait.assert_not_called()  # loop re-enters and sees None on 3rd read, or if active would wait

        # Also test when autofix is still active on re-entry -> calls wait_for_autofix_lock_release
        af_states2 = iter([None, {"pid": 999}, {"pid": 999}, None])
        with (
            mock.patch.object(tp, "read_active_autofix_lock", side_effect=lambda: next(af_states2)),
            mock.patch.object(tp, "acquire_run_lock", side_effect=[fake_fh1, fake_fh2]),
            mock.patch.object(tp, "release_run_lock") as m_rel2,
            mock.patch.object(tp, "wait_for_autofix_lock_release") as m_wait2,
        ):
            fh2, rc2 = tp._acquire_run_lock_acyclic("update", "test")
        self.assertEqual(rc2, 0)
        self.assertIs(fh2, fake_fh2)
        m_rel2.assert_called_once_with(fake_fh1)
        m_wait2.assert_called_once()

    def test_run_cmd_tee_silent_hang_timeout_pgroup_kill_and_watch_markers(self) -> None:
        # 1. Silent hang (0 bytes printed) times out reliably and kills child process group
        t0 = time.monotonic()
        with redirect_stdout(io.StringIO()):
            rc, out = tp.run_cmd_tee(["/bin/sh", "-c", "sleep 30"], timeout=0.6)
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 124)
        self.assertLess(elapsed, 4.0, f"silent hang took too long: {elapsed:.2f}s")
        self.assertIn("timed out", out)

        # 2. watch_markers captures early marker even when truncated from tail_lines
        seen: set[str] = set()
        script = "echo 'Building apps/server for 0.1.17'; i=0; while [ $i -lt 50 ]; do echo line-$i; i=$((i+1)); done"
        with redirect_stdout(io.StringIO()):
            rc2, tail2 = tp.run_cmd_tee(
                ["/bin/sh", "-c", script],
                timeout=10.0,
                tail_lines=5,
                watch_markers=["Building apps/server for "],
                seen_markers_out=seen,
            )
        self.assertEqual(rc2, 0)
        self.assertIn("Building apps/server for ", seen)
        self.assertNotIn("Building apps/server for ", tail2)


class TestStatusTelemetryAndFishForwarding(unittest.TestCase):
    def test_status_json_contract_15_and_t3_verify_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            reports_dir = state_dir / "autofix-reports"
            reports_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)

            af_cfg = ledger_lib.validate_autofix_config({})
            (cfg_dir / "autofix.json").write_text(json.dumps(af_cfg), encoding="utf-8")
            (state_dir / "autofix-request.json").write_text(
                json.dumps(
                    ledger_lib.build_autofix_request(
                        target_version="0.1.17-nightly.20261217.6347",
                        target_commit="24076bc88d63" + "a" * 28,
                        targets=[{"target_kind": "infra", "id": "infra:build-server.mjs", "rev": "r1", "failure_kind": "infra_build_script_failure"}],
                    )
                ),
                encoding="utf-8",
            )
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "infra_healed",
                        "target_version": "0.1.17-nightly.20261217.6347",
                        "target_kind": "infra",
                        "finished_at": "2026-12-17T03:30:00Z",
                        "backend": "agy",
                        "model": "gemini-4-neon-xhigh",
                        "healer_chain_used": [
                            {"backend": "hermes", "model": "deepseek-v4.1-flash", "outcome": "timeout"},
                            {"backend": "agy", "model": "gemini-4-neon-xhigh", "outcome": "healed"},
                        ],
                        "reviewer": {"backend": "claude", "model": "claude-opus-5-5", "verdict": "APPROVE"},
                        "infra_targets": ["infra:build-server.mjs"],
                        "infra_results": [{"id": "infra:build-server.mjs", "status": "healed"}],
                        "patch_counts": {"healed": 0, "failed": 0},
                        "tamper_mutations": [],
                        "backup_id": "20261217-033000",
                    }
                ),
                encoding="utf-8",
            )
            (state_dir / "last-error.json").write_text(
                json.dumps(
                    {
                        "base_pkg": "0.1.17_nightly.20261217.6347-1",
                        "target_kind": "infra",
                        "failure_kind": "infra_build_script_failure",
                        "script": "build-server.mjs",
                        "infra_hashes": {"build-server.mjs": "abc"},
                        "error": "build-server.mjs failed (rc=1)",
                        "at": "2026-12-17T03:20:00Z",
                    }
                ),
                encoding="utf-8",
            )
            manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "pr-50250", "kind": "pr", "pr": 50250, "title": "t", "enabled": True}],
            }

            buf = io.StringIO()
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17_nightly.20261217.6347-1", "0.1.17-nightly.20261217.6347", 1)))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "24076bc88d63", "checks": {"pr-50250": {"applied": False, "stamped": False}}}))
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_pr_override", return_value=(None, None, "no_override")))
                with redirect_stdout(buf):
                    rc = tp.cmd_status(argparse.Namespace(json=True, check_upstream=False))

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            for req_key in (
                "autofix_chain",
                "autofix_circuit_breaker",
                "pending_autofix_request",
                "active_autofix",
                "latest_autofix_report",
                "last_error",
            ):
                self.assertIn(req_key, payload)
            self.assertEqual(payload["pending_autofix_request"]["target_kind"], "infra")
            self.assertEqual(payload["latest_autofix_report"]["target_kind"], "infra")
            self.assertEqual(payload["last_error"]["script"], "build-server.mjs")

            # Feed exact status JSON straight into t3-verify check_patches()
            fake_home = root / "home"
            (fake_home / ".local/bin").mkdir(parents=True)
            (fake_home / ".local/bin/t3-patches").write_text("#!/bin/sh\n", encoding="utf-8")
            with (
                mock.patch.object(tv, "HOME", fake_home),
                mock.patch.object(tv, "is_patches_lock_held", return_value=False),
                mock.patch.object(tv, "is_autofix_lock_held", return_value=False),
                mock.patch.object(tv, "read_runtime_probe_env", return_value=({}, "env_config")),
            ):
                res = tv.check_patches(patches_status=(0, payload, ""), runtime=None)
            self.assertEqual(res.status, "WARN")
            self.assertIn("infra failure in build-server.mjs", res.summary)
            joined = "\n".join(res.details)
            self.assertIn("Queued autofix request (infra): infra:build-server.mjs", joined)
            self.assertIn("hermes/deepseek-v4.1-flash(timeout) -> agy/gemini-4-neon-xhigh(healed)", joined)
            self.assertIn("reviewed by claude/claude-opus-5-5: APPROVE", joined)

    def test_t3_fish_syntax_and_flag_forwarding(self) -> None:
        if not shutil.which("fish") or not T3_FISH.is_file():
            self.skipTest("fish or t3.fish unavailable")
        p_syn = subprocess.run(["fish", "-n", str(T3_FISH)], capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(p_syn.returncode, 0, p_syn.stderr)

        # Mock t3-patches and command t3 inside isolated fish invocation
        with tempfile.TemporaryDirectory() as td:
            mock_bin = Path(td)
            (mock_bin / "t3-patches").write_text("#!/bin/sh\nprintf 'PATCHES:%s\\n' \"$*\"\n", encoding="utf-8")
            (mock_bin / "t3-patches").chmod(0o755)
            (mock_bin / "t3").write_text("#!/bin/sh\nprintf 'RAW_T3:%s\\n' \"$*\"\n", encoding="utf-8")
            (mock_bin / "t3").chmod(0o755)

            env = {**os.environ, "PATH": f"{mock_bin}:{os.environ.get('PATH', '')}"}
            cmd_fwd = (
                f"source {T3_FISH}; "
                "t3 update --backend=hermes --healer-chain hermes,agy --reviewer-chain claude,codex --no-wait"
            )
            p_fwd = subprocess.run(["fish", "--no-config", "-c", cmd_fwd], env=env, capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(p_fwd.returncode, 0, p_fwd.stderr)
            self.assertIn(
                "PATCHES:update --backend=hermes --healer-chain hermes,agy --reviewer-chain claude,codex --no-wait",
                p_fwd.stdout,
            )

            # Unknown flag falls through to `command t3`
            cmd_raw = f"source {T3_FISH}; t3 update --unknown-standalone-flag"
            p_raw = subprocess.run(["fish", "--no-config", "-c", cmd_raw], env=env, capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(p_raw.returncode, 0, p_raw.stderr)
            self.assertIn("RAW_T3:update --unknown-standalone-flag", p_raw.stdout)


class TestWave3bPatchesSecurityRegressions(unittest.TestCase):
    def test_sanitize_pkgbuild_comment_and_generate_pkgbuild_single_line_injection(self) -> None:
        self.assertEqual(tp._sanitize_pkgbuild_comment("p1\r\necho PWNED\n\x00  tab\tid"), "p1 echo PWNED tab id")
        self.assertEqual(tp._sanitize_pkgbuild_comment(None), "")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            wt = root / "wt"
            wt.mkdir()

            pkgbuild_path = tp.generate_pkgbuild(
                pkg_dir=pkg_dir,
                pkg_name="t3code-nightly-bin",
                pkgver="0.1.17_nightly.20261217.6347",
                pkgrel=2,
                upstream_ver="0.1.17-nightly.20261217.6347\r\necho INJECTED_VER",
                wt=wt,
                applied_meta=[
                    {"id": "pr-50250\necho INJECTED_ID_LF\r\necho INJECTED_ID_CRLF"},
                    {"id": "local-fix\x00\rmore"},
                ],
                source_appimage=None,
                source_license=None,
            )
            content = pkgbuild_path.read_text(encoding="utf-8")
            lines = content.splitlines()
            self.assertTrue(lines[0].startswith("# Auto-generated by t3-patches for "), lines[0])
            self.assertTrue(lines[1].startswith("pkgname="), f"comment must stay strictly single-line: {lines[:4]}")
            pkgdesc_lines = [l for l in lines if l.startswith("pkgdesc=")]
            self.assertEqual(len(pkgdesc_lines), 1)
            self.assertNotIn("\r", content)
            self.assertNotIn("\x00", content)
            # No unquoted injected command lines
            self.assertFalse(any(l.strip().startswith("echo INJECTED_") for l in lines), lines[:10])

            # Must remain valid bash syntax
            p_bash = subprocess.run(["bash", "-n", str(pkgbuild_path)], capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(p_bash.returncode, 0, p_bash.stderr)

    def test_read_active_flock_path_uses_lock_sh_and_o_rdonly(self) -> None:
        import fcntl

        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "run.lock"
            self.assertIsNone(tp._read_active_flock_path(lock_path))

            lock_path.write_text(json.dumps({"pid": 54321, "op": "sync"}) + "\n", encoding="utf-8")
            os.chmod(lock_path, 0o444)

            # 1. Unlocked 0o444 file probes cleanly via O_RDONLY
            self.assertIsNone(tp._read_active_flock_path(lock_path))

            # 2. Concurrent LOCK_SH holder does NOT contend with LOCK_SH | LOCK_NB probe
            fd_sh = os.open(str(lock_path), os.O_RDONLY)
            try:
                fcntl.flock(fd_sh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self.assertIsNone(tp._read_active_flock_path(lock_path))
            finally:
                fcntl.flock(fd_sh, fcntl.LOCK_UN)
                os.close(fd_sh)

            # 3. Active LOCK_EX holder IS detected and metadata is returned
            os.chmod(lock_path, 0o644)
            fd_ex = os.open(str(lock_path), os.O_RDWR)
            try:
                fcntl.flock(fd_ex, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.chmod(lock_path, 0o444)
                meta = tp._read_active_flock_path(lock_path)
                self.assertIsNotNone(meta)
                assert meta is not None
                self.assertEqual(meta.get("pid"), 54321)
                self.assertEqual(meta.get("op"), "sync")
            finally:
                fcntl.flock(fd_ex, fcntl.LOCK_UN)
                os.close(fd_ex)
                os.chmod(lock_path, 0o644)

            # 4. Empty file with active LOCK_EX still returns {"pid": None}
            lock_path.write_text("", encoding="utf-8")
            fd_ex2 = os.open(str(lock_path), os.O_RDWR)
            try:
                fcntl.flock(fd_ex2, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(tp._read_active_flock_path(lock_path), {"pid": None})
            finally:
                fcntl.flock(fd_ex2, fcntl.LOCK_UN)
                os.close(fd_ex2)


class TestWave4PipelineAndOpusR3Regressions(unittest.TestCase):
    def _build_pkg_tar_zst_with_asar(self, root: Path, pkg_name: str, asar_files: dict[str, bytes]) -> Path:
        stage = root / "pkg-stage"
        if stage.exists():
            shutil.rmtree(stage)
        asar_path = stage / "opt" / pkg_name / "resources" / "app.asar"
        asar_path.parent.mkdir(parents=True, exist_ok=True)
        af._write_minimal_asar(asar_files, asar_path)
        pkg_tar = root / f"{pkg_name}-0.1.17-1-x86_64.pkg.tar.zst"
        subprocess.run(
            ["tar", "--zstd", "-cf", str(pkg_tar), "-C", str(stage), f"opt/{pkg_name}/resources/app.asar"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return pkg_tar

    def test_opus_r3_1_verify_built_pkg_asar_non_mocked_stamped_but_missing_needle_fails_closed(self) -> None:
        real_pkg_dir = Path("/home/frontstreet/dev/t3code-local-pkg")
        if not (real_pkg_dir / "inspect-asar-patches.mjs").is_file():
            self.skipTest("live inspect-asar-patches.mjs unavailable")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            patch_file = root / "p-local.patch"
            patch_file.write_text("diff --git a/a.ts b/a.ts\n", encoding="utf-8")
            patch_sha = af.sha256_file(patch_file)
            commit12 = "24076bc88d63"
            needle = "UNIQUE_OPUS_R3_VERIFY_NEEDLE_98765"

            manifest = {
                "repo": "example/t3",
                "pkg_dir": str(real_pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p-local",
                        "kind": "patch",
                        "path": str(patch_file),
                        "title": "local test patch",
                        "verify_needles": [needle],
                        "verify_regexes": [],
                        "enabled": True,
                    }
                ],
            }
            manifest_path = root / "patches.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            applied = list(manifest["patches"])

            pkg_json_stamped = json.dumps(
                {
                    "name": "t3code",
                    "version": "0.1.17-nightly.20261217.6347",
                    "buildVersion": "0.1.17-nightly.20261217.6347",
                    "t3codeCommitHash": commit12,
                    "t3codeLocalPatches": [
                        {
                            "id": "p-local",
                            "builtForCommit": commit12,
                            "builtForVersion": "0.1.17-nightly.20261217.6347",
                            "patchSha256": patch_sha,
                        }
                    ],
                }
            ).encode("utf-8")

            with mock.patch.object(tp, "MANIFEST_PATH", manifest_path):
                # 1. Intact: stamped + needle present in bundle -> PASSES (returns None)
                pkg_ok = self._build_pkg_tar_zst_with_asar(
                    root / "ok",
                    "t3code-nightly-bin",
                    {
                        "package.json": pkg_json_stamped,
                        "apps/server/dist/bin.mjs": f"export const marker = '{needle}';\n".encode("utf-8"),
                    },
                )
                tp.verify_built_pkg_asar(
                    pkg_ok, "t3code-nightly-bin", manifest, applied, expect_desktop_main=False
                )

                # 2. Tampered/dropped bundle: stamped in metadata, needle MISSING from bundle -> FAIL CLOSED!
                pkg_missing_needle = self._build_pkg_tar_zst_with_asar(
                    root / "missing-needle",
                    "t3code-nightly-bin",
                    {
                        "package.json": pkg_json_stamped,
                        "apps/server/dist/bin.mjs": b"export const marker = 'DIFFERENT_CODE';\n",
                    },
                )
                with self.assertRaises(tp.BuildVerifyFailureError) as ctx_mn:
                    tp.verify_built_pkg_asar(
                        pkg_missing_needle, "t3code-nightly-bin", manifest, applied, expect_desktop_main=False
                    )
                self.assertEqual(ctx_mn.exception.failure_kind, "asar_verify_failure")
                self.assertEqual(ctx_mn.exception.suspect_patch_ids, ["p-local"])
                self.assertIn(needle, str(ctx_mn.exception))

                # 3. Missing stamp even if needle present -> FAIL CLOSED!
                pkg_unstamped = self._build_pkg_tar_zst_with_asar(
                    root / "unstamped",
                    "t3code-nightly-bin",
                    {
                        "package.json": json.dumps(
                            {
                                "name": "t3code",
                                "version": "0.1.17-nightly.20261217.6347",
                                "t3codeCommitHash": commit12,
                            }
                        ).encode("utf-8"),
                        "apps/server/dist/bin.mjs": f"export const marker = '{needle}';\n".encode("utf-8"),
                    },
                )
                with self.assertRaises(tp.BuildVerifyFailureError) as ctx_us:
                    tp.verify_built_pkg_asar(
                        pkg_unstamped, "t3code-nightly-bin", manifest, applied, expect_desktop_main=False
                    )
                self.assertIn("missing verified patch stamp", str(ctx_us.exception))

                # 4. desktopMainPatched mismatch -> FAIL CLOSED (SyncError)
                with self.assertRaisesRegex(tp.SyncError, "desktopMainPatched=False, expected True"):
                    tp.verify_built_pkg_asar(
                        pkg_ok, "t3code-nightly-bin", manifest, applied, expect_desktop_main=True
                    )

    def test_c1_cmd_install_never_falls_back_to_pacman_u_and_enforces_qkk(self) -> None:
        # 1. _is_sudo_noninteractive_auth_failure rejects root-helper rejections even if they echo sudo text
        self.assertTrue(tp._is_sudo_noninteractive_auth_failure("sudo: a password is required"))
        self.assertTrue(tp._is_sudo_noninteractive_auth_failure("sudo: a terminal is required to read the password"))
        self.assertFalse(tp._is_sudo_noninteractive_auth_failure("t3-patches-install-root: archive verification failed"))
        self.assertFalse(
            tp._is_sudo_noninteractive_auth_failure(
                "t3-patches-install-root: sudo: a password is required"
            )
        )
        self.assertFalse(tp._is_sudo_noninteractive_auth_failure("permission denied"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_file = root / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst"
            pkg_file.write_bytes(b"pkg")
            staged_file = root / "staged.json"
            staged_file.write_text(
                json.dumps(
                    {
                        "pkg_path": str(pkg_file),
                        "upstream_version": "0.1.17",
                        "pkgrel": 2,
                        "applied": ["p1"],
                    }
                ),
                encoding="utf-8",
            )
            fake_helper = root / "t3-patches-install-root"
            fake_helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_helper.chmod(0o755)
            manifest = {"package_name": "t3code-nightly-bin", "patches": []}
            args = argparse.Namespace()

            # Case A: Root helper validation rejection -> NEVER invokes pacman -U or interactive sudo
            seen_cmds_a: list[list[str]] = []

            def _run_a(cmd, **kwargs):
                seen_cmds_a.append(list(cmd))
                return 0, "", ""

            with ExitStack() as es:
                _patch_state_dir(es, root, STAGED_FILE=staged_file)
                es.enter_context(mock.patch.object(tp, "ROOT_INSTALL_HELPER", fake_helper))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "try_root_auto_install",
                        return_value=(False, "t3-patches-install-root: SHA256 mismatch on archive", False),
                    )
                )
                es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=_run_a))
                err_buf = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                    with self.assertRaises(SystemExit) as ex_a:
                        tp.cmd_install(args, already_locked=True)
            self.assertNotEqual(ex_a.exception.code, 0)
            self.assertEqual(seen_cmds_a, [], "validation rejection must NEVER invoke any fallback command")
            self.assertIn("refusing unvalidated fallback", err_buf.getvalue())

            # Case B: Explicit sudo -n auth failure -> invokes interactive `sudo <ROOT_INSTALL_HELPER>` with 0 args!
            seen_cmds_b: list[list[str]] = []

            def _run_b(cmd, **kwargs):
                seen_cmds_b.append(list(cmd))
                return 0, "t3code-nightly-bin: 100 total files, 0 altered files", ""

            with ExitStack() as es:
                _patch_state_dir(es, root, STAGED_FILE=staged_file)
                es.enter_context(mock.patch.object(tp, "ROOT_INSTALL_HELPER", fake_helper))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "try_root_auto_install",
                        return_value=(False, "sudo: a password is required", False),
                    )
                )
                es.enter_context(mock.patch.object(tp.sys.stdin, "isatty", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=_run_b))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_b = tp.cmd_install(args, already_locked=True)
            self.assertEqual(rc_b, 0)
            self.assertEqual(seen_cmds_b[0], ["sudo", str(fake_helper)], "interactive retry must pass 0 args to root helper")
            self.assertEqual(seen_cmds_b[1], ["pacman", "-Qkk", "t3code-nightly-bin"])
            self.assertFalse(any("-U" in c for c in seen_cmds_b), "must NEVER run raw pacman -U")

            # Case C: Non-zero pacman -Qkk fails closed even after ok_inst=True
            with ExitStack() as es:
                _patch_state_dir(es, root, STAGED_FILE=staged_file)
                es.enter_context(mock.patch.object(tp, "ROOT_INSTALL_HELPER", fake_helper))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "try_root_auto_install", return_value=(True, "ok", False)))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "run_cmd",
                        return_value=(1, "warning: t3code-nightly-bin: /opt/t3code-nightly-bin/resources/app.asar (MD5 mismatch)", ""),
                    )
                )
                err_buf_c = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_buf_c):
                    with self.assertRaises(SystemExit) as ex_c:
                        tp.cmd_install(args, already_locked=True)
            self.assertNotEqual(ex_c.exception.code, 0)
            self.assertIn("integrity verification failed", err_buf_c.getvalue())

    def test_hook_a_ineligible_failed_infra_defers_without_running_dependent_patches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 999;\n"}, "tag")
            wt = root / "wt"
            _git_init_commit(wt, {"apps/server/src/a.ts": "export const a = 999;\n"}, "tag")
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")
            p_conf = root / "p-conf.patch"
            p_conf.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            state_dir.mkdir()
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p-conf", "kind": "patch", "path": str(p_conf), "title": "conf", "enabled": True, "verify_needles": [], "test_cmds": []}
                ],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            broken_infra = [
                tp._make_infra_target(
                    pkg_dir,
                    "extract-build-config.mjs",
                    "infra_build_script_failure",
                    error_tail="broken extractor",
                    infra_hashes=ledger_lib.compute_infra_hashes(pkg_dir),
                )
            ]

            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17_nightly.20261217.6347-1", "0.1.17-nightly.20261217.6347", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=broken_infra))
                # Infra target is ineligible (e.g. already attempted/disabled), while parked patch IS eligible
                es.enter_context(mock.patch.object(tp, "get_autofix_eligible_targets", return_value=[]))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(tp.SyncError) as ctx:
                        tp._run_sync_locked(args)

            self.assertEqual(ctx.exception.target_kind, "infra")
            self.assertEqual(ctx.exception.script, "extract-build-config.mjs")
            self.assertFalse((state_dir / "autofix-request.json").exists(), "must NOT emit patch handoff while infra is broken & ineligible")

    def test_preflight_60s_timeout_and_transient_124_127_in_preflight_probe_and_hook_c(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            for fname in ("extract-build-config.mjs", "build-server.mjs", "build-desktop-main.mjs"):
                (pkg_dir / fname).write_text("export {};\n", encoding="utf-8")
            wt = root / "wt"
            base_sha = _git_init_commit(wt, {"a.ts": "1\n"}, "base")
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "local/patched-probe"], check=True)
            _git_init_commit(wt, {"a.ts": "2\n"}, "patch")
            (wt / "node_modules/.bin").mkdir(parents=True)
            (wt / "node_modules/.bin/vp").write_text("#!/bin/sh\n", encoding="utf-8")
            (wt / "apps/desktop/node_modules").mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")

            # 1. All 3 preflight checks use timeout=60
            seen_timeouts: list[tuple[str, Any]] = []

            def _ok_preflight(cmd, **kwargs):
                seen_timeouts.append((Path(cmd[1]).name, kwargs.get("timeout")))
                return 0, "ok", ""

            with mock.patch.object(tp, "run_cmd", side_effect=_ok_preflight):
                res_ok = tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt, check_desktop=True)
            self.assertEqual(res_ok, [])
            self.assertEqual(
                seen_timeouts,
                [
                    ("extract-build-config.mjs", 60),
                    ("build-server.mjs", 60),
                    ("build-desktop-main.mjs", 60),
                ],
            )

            # 2. rc in (124, 127) in preflight treated as transient -> returns [] (never infra failure)
            for trans_rc in (124, 127):
                with mock.patch.object(tp, "run_cmd", return_value=(trans_rc, "", "timed out")):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt), [])

            # 3. rc in (124, 127) in _probe_clean_base_build -> returns (None, tail), never True, restores branch
            orig_run = tp.run_cmd
            for trans_rc in (124, 127):
                def _trans_probe(cmd, _rc=trans_rc, **kwargs):
                    if cmd == ["FAKE_BUILD"]:
                        return _rc, "", "transient timeout"
                    return orig_run(cmd, **kwargs)

                with mock.patch.object(tp, "run_cmd", side_effect=_trans_probe):
                    with redirect_stdout(io.StringIO()):
                        repro, tail = tp._probe_clean_base_build(wt, "local/patched-probe", base_sha, ["FAKE_BUILD"])
                self.assertIsNone(repro, f"rc={trans_rc} must return None, not True/False")
                self.assertIn("transient", tail)
                cur_b = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
                self.assertEqual(cur_b, "local/patched-probe")

            # 4. Hook C server build rc=124 raises retryable SyncError (no AutofixHandoff!)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt_hc = root / "wt-hc"
            _git_init_commit(wt_hc, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            p1_file = root / "p1.patch"
            p1_file.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            state_dir = root / "state-hc"
            state_dir.mkdir()
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt_hc),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "p1", "kind": "patch", "path": str(p1_file), "title": "p1", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "has_desktop_patch_changes", return_value=False))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                es.enter_context(mock.patch.object(tp, "run_cmd_tee", return_value=(124, "timed out after 300s")))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, "timed out.*without blaming patches or infra"):
                        tp._run_sync_locked(args)
            self.assertFalse((state_dir / "autofix-request.json").exists())

    def test_run_patch_tests_json_reporter_isolates_only_failed_files_and_transient_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            pkg_cwd = wt / "packages/foo"
            pkg_cwd.mkdir(parents=True)
            (pkg_cwd / "a.test.ts").write_text("", encoding="utf-8")
            (pkg_cwd / "b.test.ts").write_text("", encoding="utf-8")
            applied = [
                {"id": "p-a", "test_cmds": [{"cwd": "packages/foo", "files": ["a.test.ts"]}]},
                {"id": "p-b", "test_cmds": [{"cwd": "packages/foo", "files": ["b.test.ts"]}]},
            ]

            seen_cmd: list[str] = []

            def _fake_tee_fail(cmd, **kwargs):
                seen_cmd[:] = list(cmd)
                out_arg = next((a for a in cmd if a.startswith("--outputFile=")), "")
                self.assertTrue(out_arg, f"expected --outputFile in {cmd}")
                self.assertIn("--reporter=json", cmd)
                self.assertIn("--reporter=default", cmd)
                json_path = Path(out_arg.split("=", 1)[1])
                json_path.write_text(
                    json.dumps(
                        {
                            "success": False,
                            "testResults": [
                                {"name": str((pkg_cwd / "a.test.ts").resolve()), "status": "passed", "assertionResults": [{"status": "passed"}]},
                                {"name": str((pkg_cwd / "b.test.ts").resolve()), "status": "failed", "assertionResults": [{"status": "failed"}]},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                # Output tail mentions BOTH passing ✓ a.test.ts and failing × b.test.ts!
                return 1, " ✓ a.test.ts (5)\n × b.test.ts (1)\nFAIL b.test.ts"

            with (
                mock.patch.object(tp, "wrap_memory_capped", side_effect=lambda c: c),
                mock.patch.object(tp, "run_cmd_tee", side_effect=_fake_tee_fail),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.TestFailureError) as ctx_f:
                    tp.run_patch_tests(wt, applied)
            self.assertEqual(ctx_f.exception.failing_files, ["packages/foo/b.test.ts"])
            self.assertEqual(ctx_f.exception.suspect_patch_ids, ["p-b"], "passing ✓ file a.test.ts must NOT blame p-a")

            # Transient rc in (124, 127) raises retryable SyncError (NOT TestFailureError!)
            for trans_rc in (124, 127):
                with (
                    mock.patch.object(tp, "wrap_memory_capped", side_effect=lambda c: c),
                    mock.patch.object(tp, "run_cmd_tee", return_value=(trans_rc, "timed out")),
                    redirect_stdout(io.StringIO()),
                ):
                    with self.assertRaises(tp.SyncError) as ctx_t:
                        tp.run_patch_tests(wt, applied)
                self.assertNotIsInstance(ctx_t.exception, tp.TestFailureError)

    def test_attribute_build_failure_unique_basename_only_and_bisect_non_repro_sync_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            base_sha = _git_init_commit(
                wt,
                {"packages/a/src/index.ts": "1\n", "packages/b/src/index.ts": "1\n", "packages/a/src/alpha.ts": "1\n"},
                "base",
            )
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "local/patched-attr"], check=True)
            c1 = _git_init_commit(wt, {"packages/a/src/index.ts": "2\n", "packages/a/src/alpha.ts": "2\n"}, "p1")
            c2 = _git_init_commit(wt, {"packages/b/src/index.ts": "2\n"}, "p2")

            applied = [{"id": "p1"}, {"id": "p2"}]
            patch_commits = [("p1", c1), ("p2", c2)]
            touched = {
                "p1": ["packages/a/src/index.ts", "packages/a/src/alpha.ts"],
                "p2": ["packages/b/src/index.ts"],
            }

            # 1. Unique basename `alpha.ts` matches ONLY p1
            suspects_u, _ = tp._attribute_build_failure_patches(
                wt, "local/patched-attr", base_sha, applied, patch_commits, touched,
                "Rolldown error in alpha.ts:4:1", build_cmd=["FAKE"],
            )
            self.assertEqual([s["id"] for s in suspects_u], ["p1"])

            # 2. Exact repo-relative path `packages/b/src/index.ts` matches ONLY p2
            suspects_exact, _ = tp._attribute_build_failure_patches(
                wt, "local/patched-attr", base_sha, applied, patch_commits, touched,
                "Error in packages/b/src/index.ts:1:1", build_cmd=["FAKE"],
            )
            self.assertEqual([s["id"] for s in suspects_exact], ["p2"])

            # 3. Ambiguous bare basename `index.ts` (shared by p1 & p2) does NOT match both;
            #    falls through to bisect, and when bisect cannot reproduce (rc=0 everywhere),
            #    raises retryable SyncError instead of blaming all patches, while restoring branch!
            orig_run = tp.run_cmd

            def _non_repro_run(cmd, **kwargs):
                if cmd == ["FAKE_BUILD"]:
                    return 0, "ok", ""
                return orig_run(cmd, **kwargs)

            with mock.patch.object(tp, "run_cmd", side_effect=_non_repro_run), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(tp.SyncError, "could not reproduce failure"):
                    tp._attribute_build_failure_patches(
                        wt, "local/patched-attr", base_sha, applied, patch_commits, touched,
                        "TypeError in index.ts:1:1", build_cmd=["FAKE_BUILD"],
                    )
            cur_b = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
            self.assertEqual(cur_b, "local/patched-attr")

    def test_pr_diff_cache_meta_head_oid_and_sha256_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            subprocess.run(["git", "clone", "-q", str(base_repo), str(wt)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            state_dir = root / "state"
            cache_dir = state_dir / "cache"
            cache_dir.mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")

            good_diff = (
                "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n"
            )
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "pr-42", "kind": "pr", "pr": 42, "title": "PR 42", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=True, wait=False,
            )

            def _run_until_deps(live_oid: str, diff_side_effect):
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, DIFF_CACHE_DIR=cache_dir)
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"pr-42": {"applied": False}}}))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                    es.enter_context(mock.patch.object(tp, "read_pr_override", return_value=(None, None, "no_override")))
                    es.enter_context(mock.patch.object(tp, "fetch_pr_info", return_value={"state": "OPEN", "headRefOid": live_oid}))
                    es.enter_context(mock.patch.object(tp, "fetch_pr_diff", side_effect=diff_side_effect))
                    es.enter_context(mock.patch.object(tp, "ensure_server_deps", side_effect=RuntimeError("APPLIED_OK")))
                    with redirect_stdout(io.StringIO()):
                        tp._run_sync_locked(args)

            # 1. Live fetch writes pr-42.patch + pr-42.meta.json with headRefOid & sha256
            with self.assertRaisesRegex(RuntimeError, "APPLIED_OK"):
                _run_until_deps("oid-1111111111", [(True, good_diff)])
            meta = json.loads((cache_dir / "pr-42.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["headRefOid"], "oid-1111111111")
            self.assertEqual(meta["sha256"], af.sha256_file(cache_dir / "pr-42.patch"))

            # Reset worktree back to base for next cache test
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, capture_output=True)

            # 2. Failed live fetch reuses cache when headRefOid + sha256 match
            with self.assertRaisesRegex(RuntimeError, "APPLIED_OK"):
                _run_until_deps("oid-1111111111", [(False, "network timeout")])

            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, capture_output=True)

            # 3. Mismatched headRefOid rejects cache, retries, and raises SyncError on retry failure
            with self.assertRaisesRegex(tp.SyncError, "cached diff rejected"):
                _run_until_deps("oid-2222222222", [(False, "502"), (False, "502 retry")])

            # 4. Corrupted cached diff (sha256 mismatch) rejects cache even when headRefOid matches!
            (cache_dir / "pr-42.patch").write_text(good_diff + "\n# tampered\n", encoding="utf-8")
            with self.assertRaisesRegex(tp.SyncError, "sha256 mismatch"):
                _run_until_deps("oid-1111111111", [(False, "502"), (False, "502 retry")])

    def test_wait_for_autofix_request_id_pass2_verify_and_lock_busy_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parked_dir = root / "parked"
            parked_dir.mkdir()
            t_start = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)

            def _run_wait(
                report: dict[str, Any],
                *,
                req_id: str = "req-abc",
                unit_state: str = "inactive",
                unit_exec: tuple[str, int | None] = ("success", 0),
                post_ok: bool = True,
            ) -> int:
                (root / "latest.json").write_text(json.dumps(report), encoding="utf-8")
                with ExitStack() as es:
                    _patch_state_dir(
                        es,
                        root,
                        AUTOFIX_REPORTS_DIR=root,
                        AUTOFIX_REPORT_LATEST=root / "latest.json",
                        PARKED_DIR=parked_dir,
                    )
                    es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "_systemd_unit_active_state", return_value=unit_state))
                    es.enter_context(mock.patch.object(tp, "_systemd_unit_exec_result", return_value=unit_exec))
                    es.enter_context(mock.patch.object(tp, "_verify_post_pass2_patches", return_value=post_ok))
                    es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                    es.enter_context(mock.patch.object(tp.time, "sleep", return_value=None))
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        return tp._wait_for_autofix_service_and_pass2(
                            defer_half_patched_build=False,
                            request_id=req_id,
                            started_at=t_start,
                            auto_install=True,
                        )

            # 1. Wrong request_id -> refused (rc=1)
            self.assertEqual(
                _run_wait({"overall_status": "healed", "request_id": "req-OLD", "finished_at": "2026-12-17T12:05:00Z"}),
                1,
            )
            # 2. Stale finished_at < started_at -> refused (rc=1)
            self.assertEqual(
                _run_wait({"overall_status": "healed", "request_id": "req-abc", "finished_at": "2026-12-17T11:59:00Z"}),
                1,
            )
            # 3. tamper_abort -> refused (rc=1)
            self.assertEqual(
                _run_wait({"overall_status": "tamper_abort", "request_id": "req-abc", "finished_at": "2026-12-17T12:05:00Z"}),
                1,
            )
            # 4. Pass #2 verification failed -> refused (rc=1)
            self.assertEqual(
                _run_wait(
                    {"overall_status": "healed", "request_id": "req-abc", "finished_at": "2026-12-17T12:05:00Z"},
                    post_ok=False,
                ),
                1,
            )
            # 5. Pass #2 systemd unit failed -> refused (rc=1)
            self.assertEqual(
                _run_wait(
                    {"overall_status": "healed", "request_id": "req-abc", "finished_at": "2026-12-17T12:05:00Z"},
                    unit_state="failed",
                    unit_exec=("exit-code", 1),
                ),
                1,
            )
            # 6. Matching request_id + fresh timestamp + verified Pass #2 -> rc=0
            self.assertEqual(
                _run_wait(
                    {"overall_status": "healed", "request_id": "req-abc", "finished_at": "2026-12-17T12:05:00Z"},
                    post_ok=True,
                ),
                0,
            )

            # 7. cmd_update EXIT_LOCK_BUSY checks latest.json for tamper_abort before starting Pass #2!
            req_file = root / "autofix-request.json"
            req_file.write_text(json.dumps({"target_kind": "patch", "defer_half_patched_build": True, "targets": []}), encoding="utf-8")
            (root / "latest.json").write_text(
                json.dumps({"overall_status": "tamper_abort", "tamper_mutations": ["evil.patch"]}),
                encoding="utf-8",
            )
            fake_lock = object()
            upd_args = argparse.Namespace(
                no_wait=False, no_harnesses=True, no_heal=False, force=False, skip_tests=False,
                backend=None, healer_chain=None, reviewer_chain=None,
            )
            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    root,
                    AUTOFIX_REQUEST_FILE=req_file,
                    AUTOFIX_REPORTS_DIR=root,
                    AUTOFIX_REPORT_LATEST=root / "latest.json",
                )
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(
                    mock.patch.object(
                        tp.urllib.request,
                        "urlopen",
                        side_effect=lambda *a, **kw: io.BytesIO(json.dumps({"results": [{"Version": "0.1.17-1"}]}).encode("utf-8")),
                    )
                )
                es.enter_context(mock.patch.object(tp, "_check_update_already_synced", return_value=(False, [])))
                es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                m_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", return_value=tp.EXIT_HEALING))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=tp.EXIT_LOCK_BUSY))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_busy_tamper = tp.cmd_update(upd_args)
            self.assertEqual(rc_busy_tamper, 1)
            self.assertEqual(m_sync.call_count, 1, "EXIT_LOCK_BUSY + tamper_abort must refuse Pass #2")

    def test_manifest_mutation_locking_no_wait_warning_mixed_label_and_run_cmd_tee_finally(self) -> None:
        # 1. cmd_add_pr and cmd_remove wrap manifest mutations in _acquire_run_lock_acyclic + finally release
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            man_path = root / "patches.json"
            man_path.write_text(json.dumps({"repo": "example/t3", "patches": []}), encoding="utf-8")
            fake_fh = object()

            with (
                _isolated_state_dir(root),
                mock.patch.object(tp, "CONFIG_DIR", root),
                mock.patch.object(tp, "MANIFEST_PATH", man_path),
                mock.patch.object(tp, "OVERRIDES_DIR", root / "overrides"),
                mock.patch.object(tp, "_acquire_run_lock_acyclic", return_value=(fake_fh, 0)) as m_acq,
                mock.patch.object(tp, "release_run_lock") as m_rel,
                mock.patch.object(tp, "fetch_pr_info", return_value={"title": "Test PR 99"}),
                redirect_stdout(io.StringIO()),
            ):
                rc_add = tp.cmd_add_pr(argparse.Namespace(number=99))
                rc_rm = tp.cmd_remove(argparse.Namespace(id="pr-99"))
            self.assertEqual(rc_add, 0)
            self.assertEqual(rc_rm, 0)
            self.assertEqual(m_acq.call_count, 2)
            self.assertEqual(m_rel.call_count, 2)

            # 2. cmd_update emits visible stderr warning when --no-wait paired with override flags
            err_buf = io.StringIO()
            with ExitStack() as es:
                _patch_state_dir(es, root / "state-nw")
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value={"pid": 123}))
                with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                    rc_nw = tp.cmd_update(
                        argparse.Namespace(
                            no_wait=True, no_harnesses=True, no_heal=False, force=False, skip_tests=False,
                            backend="claude", healer_chain="hermes,agy", reviewer_chain="codex",
                        )
                    )
            self.assertEqual(rc_nw, 0)
            warn_text = err_buf.getvalue()
            self.assertIn("WARNING:", warn_text)
            self.assertIn("--backend", warn_text)
            self.assertIn("--healer-chain", warn_text)
            self.assertIn("--reviewer-chain", warn_text)
            self.assertIn("--no-wait", warn_text)

            # 3. cmd_status preserves infra label for `mixed` last_error in human output
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "last-error.json").write_text(
                json.dumps(
                    {
                        "base_pkg": "0.1.17-1",
                        "target_kind": "mixed",
                        "script": "build-server.mjs",
                        "error": "mixed failure",
                        "at": "2026-12-17T03:20:00Z",
                    }
                ),
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=state_dir / "reports")
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", root / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"repo": "example/t3", "package_name": "t3code-nightly-bin", "patches": []}))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "abcdef123456", "checks": {}}))
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                with redirect_stdout(out_buf):
                    tp.cmd_status(argparse.Namespace(json=False, check_upstream=False))
            self.assertIn("Last background infra: build-server.mjs error", out_buf.getvalue())

        # 4. run_cmd_tee cleans up live child process group in `finally:` on ANY unexpected exception
        orig_term = tp._terminate_proc_group
        term_calls: list[int] = []

        def _spy_term(proc, **kwargs):
            term_calls.append(proc.pid)
            return orig_term(proc, **kwargs)

        with (
            mock.patch.object(tp.select, "select", side_effect=RuntimeError("unexpected select failure")),
            mock.patch.object(tp, "_terminate_proc_group", side_effect=_spy_term),
        ):
            with self.assertRaisesRegex(RuntimeError, "unexpected select failure"):
                tp.run_cmd_tee(["/bin/sh", "-c", "sleep 30"], timeout=10.0)
        self.assertEqual(len(term_calls), 1, "finally block must kill live process group on arbitrary exception")


class TestWave4fPipelineRegressions(unittest.TestCase):
    def test_astra_r3_3_pr_cache_rejects_missing_empty_malformed_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            subprocess.run(["git", "clone", "-q", str(base_repo), str(wt)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            state_dir = root / "state"
            cache_dir = state_dir / "cache"
            cache_dir.mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")

            good_diff = (
                "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n"
            )
            (cache_dir / "pr-42.patch").write_text(good_diff, encoding="utf-8")
            good_sha = tp.sha256_bytes(good_diff.encode("utf-8"))

            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "pr-42", "kind": "pr", "pr": 42, "title": "PR 42", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=True, wait=False,
            )

            def _run_with_meta(meta: dict[str, Any]):
                (cache_dir / "pr-42.meta.json").write_text(json.dumps(meta), encoding="utf-8")
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, DIFF_CACHE_DIR=cache_dir)
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"pr-42": {"applied": False}}}))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                    es.enter_context(mock.patch.object(tp, "read_pr_override", return_value=(None, None, "no_override")))
                    es.enter_context(mock.patch.object(tp, "fetch_pr_info", return_value={"state": "OPEN", "headRefOid": "oid-live-1"}))
                    es.enter_context(mock.patch.object(tp, "fetch_pr_diff", side_effect=[(False, "502"), (False, "502 retry")]))
                    es.enter_context(mock.patch.object(tp, "ensure_server_deps", side_effect=RuntimeError("APPLIED_OK")))
                    with redirect_stdout(io.StringIO()):
                        tp._run_sync_locked(args)

            for meta, expected_err in (
                ({"id": "pr-42", "headRefOid": "oid-live-1"}, "missing sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": ""}, "missing sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": "   "}, "missing sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": None}, "missing sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": "abc123"}, "invalid sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": "z" * 64}, "invalid sha256"),
                ({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": "0" * 64}, "sha256 mismatch"),
            ):
                with self.assertRaisesRegex(tp.SyncError, expected_err):
                    _run_with_meta(meta)

            # Uppercase valid 64-hex matching sha256 is accepted!
            with self.assertRaisesRegex(RuntimeError, "APPLIED_OK"):
                _run_with_meta({"id": "pr-42", "headRefOid": "oid-live-1", "sha256": good_sha.upper()})

    def test_astra_r3_5_try_root_auto_install_timeout_recovery_and_both_callers_verify_qkk(self) -> None:
        # 1. try_root_auto_install timeout (rc==124) recovery checks BOTH target pkgrel AND pacman -Qkk == 0
        with tempfile.TemporaryDirectory() as td:
            fake_helper = Path(td) / "root-install"
            fake_helper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_helper.chmod(0o755)
            missing_lck = Path(td) / "no-db.lck"

            with (
                mock.patch.object(tp, "ROOT_INSTALL_HELPER", fake_helper),
                mock.patch.object(tp, "run_cmd", return_value=(124, "", "timed out")),
                mock.patch.object(tp, "Path", side_effect=lambda p: missing_lck if str(p) == "/var/lib/pacman/db.lck" else Path(p)),
                mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-6", "0.1.17", 6)),
            ):
                # 1a. Timeout + matching pkgrel + pacman -Qkk == 0 -> recovers cleanly!
                with mock.patch.object(tp, "verify_pacman_pkg_integrity", return_value=(True, 0, "0 altered files")):
                    ok_rec, msg_rec, timed_out_rec = tp.try_root_auto_install("t3code-nightly-bin", "0.1.17", 6)
                self.assertTrue(ok_rec)
                self.assertFalse(timed_out_rec)
                self.assertIn("passed pacman -Qkk", msg_rec)

                # 1b. Timeout + matching pkgrel + pacman -Qkk != 0 -> fails closed!
                with mock.patch.object(tp, "verify_pacman_pkg_integrity", return_value=(False, 1, "1 altered file")):
                    ok_bad, msg_bad, timed_out_bad = tp.try_root_auto_install("t3code-nightly-bin", "0.1.17", 6)
                self.assertFalse(ok_bad)
                self.assertTrue(timed_out_bad)
                self.assertIn("pacman -Qkk t3code-nightly-bin failed (rc=1)", msg_bad)

                # 1c. Timeout + older pkgrel -> fails closed without claiming success
                with mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-5", "0.1.17", 5)):
                    ok_old, _, timed_out_old = tp.try_root_auto_install("t3code-nightly-bin", "0.1.17", 6)
                self.assertFalse(ok_old)
                self.assertTrue(timed_out_old)

        # 2. Both auto-install callers in _run_sync_locked enforce pacman -Qkk == 0 fail-closed
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            subprocess.run(["git", "clone", "-q", str(base_repo), str(wt)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            local_patch = root / "p1.patch"
            local_patch.write_text(
                "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            staged_pkg = pkg_dir / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst"
            staged_pkg.write_bytes(b"pkg")

            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p1",
                        "kind": "patch",
                        "path": str(local_patch),
                        "title": "p1",
                        "enabled": True,
                        "verify_needles": [],
                        "test_cmds": [],
                    }
                ],
            }
            staged_payload = {
                "base_pkg": "0.1.17-1",
                "upstream_version": "0.1.17",
                "pkgver": "0.1.17",
                "pkgrel": 2,
                "pkg_path": str(staged_pkg),
                "applied": ["p1"],
                "parked": [],
                "local_patch_hashes": {"p1": tp.sha256_file(local_patch)},
                "override_hashes": {},
                "infra_hashes": {},
                "pr_heads": {},
            }
            (state_dir / "staged.json").write_text(json.dumps(staged_payload), encoding="utf-8")

            # Caller 1: Fresh staged package reuse with auto_install=True
            args_c1 = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=True, no_heal=True, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "try_root_auto_install", return_value=(True, "installed", False)))
                es.enter_context(mock.patch.object(tp, "verify_pacman_pkg_integrity", return_value=(False, 1, "warning: altered")))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, r"pacman -Qkk t3code-nightly-bin integrity verification failed after auto-install"):
                        tp._run_sync_locked(args_c1)

            # Caller 2: Freshly built package auto-install with --force
            args_c2 = argparse.Namespace(
                on_update=False, force=True, skip_tests=True, no_notify=True,
                auto_install=True, no_heal=True, wait=False,
            )

            def _fake_tee(cmd, **kw):
                if cmd and cmd[0] == "makepkg":
                    staged_pkg.write_bytes(b"built-pkg")
                return 0, "ok"

            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "prune_stale_patched_branches", return_value=None))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "run_cmd_tee", side_effect=_fake_tee))
                es.enter_context(mock.patch.object(tp, "generate_pkgbuild", return_value=None))
                es.enter_context(mock.patch.object(tp, "verify_built_pkg_asar", return_value=None))
                es.enter_context(mock.patch.object(tp, "prune_old_packages", return_value=None))
                es.enter_context(mock.patch.object(tp, "try_root_auto_install", return_value=(True, "installed", False)))
                es.enter_context(mock.patch.object(tp, "verify_pacman_pkg_integrity", return_value=(False, 1, "warning: altered")))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, r"pacman -Qkk t3code-nightly-bin integrity verification failed after auto-install"):
                        tp._run_sync_locked(args_c2)

    def test_astra_r3_13_verify_built_pkg_asar_fails_closed_on_invalid_regexes_disappeared_criteria_and_bundle_desktop_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_pkg = Path(td) / "t3code-nightly-bin-0.1.17-6-x86_64.pkg.tar.zst"
            fake_pkg.write_bytes(b"fake-zst")
            patch_entry = {
                "id": "p1",
                "kind": "patch",
                "enabled": True,
                "verify_needles": ["n1"],
                "verify_regexes": ["rx1"],
                "desktop_verify_needles": ["dn1"],
                "desktop_verify_regexes": [],
            }
            manifest = {"package_name": "t3code-nightly-bin", "patches": [patch_entry]}

            def _fake_tar(cmd, *, stdout=None, **kw):
                stdout.write(b"fake-asar-payload")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            def _run_verify(built_info: dict[str, Any], *, expect_desktop: bool = True) -> None:
                with (
                    mock.patch.object(tp.subprocess, "run", side_effect=_fake_tar),
                    mock.patch.object(tp, "inspect_installed_asar", return_value=built_info),
                ):
                    tp.verify_built_pkg_asar(fake_pkg, "t3code-nightly-bin", manifest, [patch_entry], expect_desktop_main=expect_desktop)

            # 1. Top-level invalidRegexes -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, "invalidRegexes reported"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [{"id": "p1", "pattern": "[bad", "error": "unterminated"}],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 3, "bundleMatched": True, "desktopMatched": True}},
                    }
                )

            # 2. Per-check invalidRegexes -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, "invalidRegexes reported"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 3, "bundleMatched": True, "invalidRegexes": ["[bad"]}},
                    }
                )

            # 3. Disappeared verification criteria (totalNeedles < expected 3) -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, r"expected 3 verification criteria, inspector reported totalNeedles=1"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 1, "matchedCount": 1, "bundleMatched": True, "desktopMatched": True}},
                    }
                )

            # 4. matchedCount < expected -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, r"matchedCount=2 < expected 3"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 2, "bundleMatched": True, "desktopMatched": True}},
                    }
                )

            # 5. bundleMatched != True even when missingNeedles is empty -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, "bundleMatched!=True"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 3, "bundleMatched": False, "missingNeedles": []}},
                    }
                )

            # 6. desktopMatched != True -> fail closed
            with self.assertRaisesRegex(tp.BuildVerifyFailureError, "desktopMatched!=True"):
                _run_verify(
                    {
                        "desktopMainPatched": True,
                        "invalidRegexes": [],
                        "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 3, "bundleMatched": True, "desktopMatched": False}},
                    }
                )

            # 7. Clean complete verification passes!
            _run_verify(
                {
                    "desktopMainPatched": True,
                    "invalidRegexes": [],
                    "checks": {"p1": {"stamped": True, "applied": True, "totalNeedles": 3, "matchedCount": 3, "bundleMatched": True, "desktopMatched": True}},
                }
            )

    def test_astra_r3_14_terminate_proc_group_and_run_cmd_tee_kill_surviving_descendants_after_leader_exit(self) -> None:
        # 1. Direct _terminate_proc_group kills surviving grandchild even AFTER group leader has already exited!
        proc = subprocess.Popen(
            ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!; exit 0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, _ = proc.communicate(timeout=5)
            child_pid = int(out.decode("utf-8").strip().splitlines()[0])
            self.assertEqual(proc.returncode, 0, "group leader must already have exited")
            self.assertTrue(tp._pgid_alive(proc.pid), "surviving descendant must keep pgid alive")
            os.kill(child_pid, 0)  # confirm descendant is alive before termination

            tp._terminate_proc_group(proc, grace_s=2.0)
            self.assertFalse(tp._pgid_alive(proc.pid), "process group must be completely gone after _terminate_proc_group")
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        finally:
            try:
                os.killpg(proc.pid, tp.signal.SIGKILL)
            except ProcessLookupError:
                pass

        # 2. run_cmd_tee cleans up surviving descendants in `finally:` after leader exits 0 and closes stdout
        with redirect_stdout(io.StringIO()):
            rc, tail = tp.run_cmd_tee(
                ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!; exit 0"],
                timeout=10.0,
            )
        self.assertEqual(rc, 0)
        grandchild_pid = int(tail.strip().splitlines()[0])
        # Give the kernel a tiny moment if needed (already reaped/waited by _terminate_proc_group)
        alive = True
        for _ in range(20):
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        if alive:
            try:
                os.kill(grandchild_pid, tp.signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.assertFalse(alive, f"surviving grandchild PID {grandchild_pid} must be killed by run_cmd_tee finally block")

    def test_deepseek_r2_h1_l1_sanitized_host_env_and_lock_nofollow_mode_reg_uid(self) -> None:
        # 1. t3-patches _sanitized_host_env strips secrets & unlisted vars, keeps XDG/T3 safe vars, and gates MAKEFLAGS
        dirty = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/frontstreet",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "C.UTF-8",
            "XDG_CACHE_HOME": "/tmp/xdg-cache",
            "XDG_CONFIG_HOME": "/tmp/xdg-cfg",
            "T3_LOCAL_PATCHES_META": "[]",
            "T3_API_TOKEN": "secret-t3-tok",
            "T3_SECRET_KEY": "secret-t3-key",
            "MAKEFLAGS": "-j8",
            "PKGEXT": ".pkg.tar.zst",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "DB_PASSWORD": "db-password",
            "npm_config__authToken": "npm-auth",
            "SSH_AUTH_SOCK": "/tmp/ssh.sock",
            "GH_TOKEN": "ghp_123",
            "OPENAI_API_KEY": "sk-123",
            "RANDOM_VAR": "drop-me",
        }
        base_clean = tp._sanitized_host_env(dirty, include_makepkg=False)
        self.assertEqual(base_clean["XDG_CACHE_HOME"], "/tmp/xdg-cache")
        self.assertEqual(base_clean["XDG_CONFIG_HOME"], "/tmp/xdg-cfg")
        self.assertEqual(base_clean["T3_LOCAL_PATCHES_META"], "[]")
        self.assertNotIn("MAKEFLAGS", base_clean)
        self.assertNotIn("PKGEXT", base_clean)
        for bad_k in (
            "T3_API_TOKEN",
            "T3_SECRET_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "DB_PASSWORD",
            "npm_config__authToken",
            "SSH_AUTH_SOCK",
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "RANDOM_VAR",
        ):
            self.assertNotIn(bad_k, base_clean)

        pkg_clean = tp._sanitized_host_env(dirty, include_makepkg=True)
        self.assertEqual(pkg_clean["MAKEFLAGS"], "-j8")
        self.assertEqual(pkg_clean["PKGEXT"], ".pkg.tar.zst")
        self.assertEqual(pkg_clean["XDG_CACHE_HOME"], "/tmp/xdg-cache")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", pkg_clean)
        self.assertNotIn("SSH_AUTH_SOCK", pkg_clean)

        # 2. acquire_run_lock and _read_active_flock_path enforce O_NOFOLLOW, 0o600, S_ISREG, and st_uid
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 2a. Symlink rejected by acquire_run_lock and ignored by _read_active_flock_path
            real_target = root / "real.lock"
            real_target.write_text("", encoding="utf-8")
            sym_lock = root / "sym.lock"
            os.symlink(real_target, sym_lock)
            with _isolated_state_dir(root / "state", RUN_LOCK=sym_lock):
                with self.assertRaises(OSError):
                    tp.acquire_run_lock("test", "sync", wait=False)
            self.assertIsNone(tp._read_active_flock_path(sym_lock))

            # 2b. Non-regular file (FIFO) rejected by acquire_run_lock and returns None (non-blocking!) from _read_active_flock_path
            fifo_lock = root / "fifo.lock"
            os.mkfifo(fifo_lock)
            self.assertIsNone(tp._read_active_flock_path(fifo_lock))
            # Open with O_RDWR | O_NONBLOCK would still open FIFO on Linux; check S_ISREG rejection via mocked fstat
            reg_fake_fifo = root / "reg-fifo.lock"
            reg_fake_fifo.write_text("", encoding="utf-8")
            real_fstat = os.fstat

            def _fake_fifo_fstat(fd):
                st = real_fstat(fd)
                return os.stat_result((stat.S_IFIFO | 0o600, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

            with _isolated_state_dir(root / "state", RUN_LOCK=reg_fake_fifo), mock.patch.object(tp.os, "fstat", side_effect=_fake_fifo_fstat):
                with self.assertRaisesRegex(OSError, "non-regular lock file"):
                    tp.acquire_run_lock("test", "sync", wait=False)
            with mock.patch.object(tp.os, "fstat", side_effect=_fake_fifo_fstat):
                self.assertIsNone(tp._read_active_flock_path(reg_fake_fifo))

            # 2c. Mismatched st_uid rejected by BOTH acquire_run_lock and _read_active_flock_path
            uid_lock = root / "uid.lock"
            uid_lock.write_text("", encoding="utf-8")
            wrong_uid = os.getuid() + 99999
            with _isolated_state_dir(root / "state", RUN_LOCK=uid_lock), mock.patch.object(tp.os, "getuid", return_value=wrong_uid):
                with self.assertRaisesRegex(OSError, "owned by uid"):
                    tp.acquire_run_lock("test", "sync", wait=False)
            with mock.patch.object(tp.os, "getuid", return_value=wrong_uid):
                self.assertIsNone(tp._read_active_flock_path(uid_lock))

            # 2d. Valid lock file tightened from 0o644 -> 0o600, S_ISREG, readable while held, None after release
            good_lock = root / "good.lock"
            good_lock.write_text("", encoding="utf-8")
            os.chmod(good_lock, 0o644)
            with _isolated_state_dir(root / "state", RUN_LOCK=good_lock):
                fh = tp.acquire_run_lock("manual", "sync", wait=False)
                self.assertIsNotNone(fh)
                try:
                    st_l = good_lock.stat()
                    self.assertTrue(stat.S_ISREG(st_l.st_mode))
                    self.assertEqual(oct(st_l.st_mode & 0o777), "0o600")
                    active = tp._read_active_flock_path(good_lock)
                    self.assertIsNotNone(active)
                    assert active is not None
                    self.assertEqual(active.get("pid"), os.getpid())
                    self.assertEqual(active.get("cmd"), "sync")
                finally:
                    tp.release_run_lock(fh)
            self.assertIsNone(tp._read_active_flock_path(good_lock))

    def test_deepseek_pass3_sanitized_env_on_inspect_verify_and_preflight_calls(self) -> None:
        dirty_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/frontstreet",
            "LANG": "en_US.UTF-8",
            "XDG_CACHE_HOME": "/tmp/xdg-cache",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "GH_TOKEN": "ghp_secret",
            "OPENAI_API_KEY": "sk-secret",
            "T3_API_TOKEN": "t3-secret",
            "SSH_AUTH_SOCK": "/tmp/ssh.sock",
            "UNLISTED_HOST_VAR": "should-be-stripped",
        }
        forbidden_keys = (
            "AWS_SECRET_ACCESS_KEY",
            "GH_TOKEN",
            "OPENAI_API_KEY",
            "T3_API_TOKEN",
            "SSH_AUTH_SOCK",
            "UNLISTED_HOST_VAR",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            for name in (
                "inspect-asar-patches.mjs",
                "extract-build-config.mjs",
                "build-server.mjs",
                "build-desktop-main.mjs",
            ):
                (pkg_dir / name).write_text("process.exit(0);\n", encoding="utf-8")
            wt = root / "wt"
            (wt / "node_modules/.bin").mkdir(parents=True)
            (wt / "node_modules/.bin/vp").write_text("#!/bin/sh\n", encoding="utf-8")
            (wt / "apps/desktop/node_modules").mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            fake_pkg = root / "pkg.tar.zst"
            fake_pkg.write_bytes(b"zst")
            manifest = {
                "package_name": "t3code-nightly-bin",
                "pkg_dir": str(pkg_dir),
                "patches": [{"id": "p1", "enabled": True, "verify_needles": ["ok"]}],
            }

            # 1. inspect_installed_asar passes sanitized env (never None / raw os.environ)
            seen_inspect_envs: list[dict[str, str] | None] = []

            def _cap_inspect(cmd, **kwargs):
                seen_inspect_envs.append(kwargs.get("env"))
                return 0, json.dumps({"commitHash": "abcdef123456", "checks": {}}), ""

            with (
                mock.patch.dict(os.environ, dirty_env, clear=True),
                mock.patch.object(tp, "run_cmd", side_effect=_cap_inspect),
            ):
                info = tp.inspect_installed_asar(manifest, asar_path=fake_asar, fast=True)
            self.assertEqual(info.get("commitHash"), "abcdef123456")
            self.assertEqual(len(seen_inspect_envs), 1)
            self.assertIsInstance(seen_inspect_envs[0], dict)
            assert seen_inspect_envs[0] is not None
            self.assertEqual(seen_inspect_envs[0]["XDG_CACHE_HOME"], "/tmp/xdg-cache")
            for fk in forbidden_keys:
                self.assertNotIn(fk, seen_inspect_envs[0])

            # 2. run_infra_preflight_checks passes sanitized env to ALL 3 node scripts
            seen_preflight: list[tuple[str, dict[str, str] | None]] = []

            def _cap_preflight(cmd, **kwargs):
                seen_preflight.append((Path(cmd[1]).name, kwargs.get("env")))
                return 0, "ok", ""

            with (
                mock.patch.dict(os.environ, dirty_env, clear=True),
                mock.patch.object(tp, "run_cmd", side_effect=_cap_preflight),
            ):
                fails = tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt, check_desktop=True)
            self.assertEqual(fails, [])
            self.assertEqual(
                [name for name, _ in seen_preflight],
                ["extract-build-config.mjs", "build-server.mjs", "build-desktop-main.mjs"],
            )
            for script_name, env_arg in seen_preflight:
                self.assertIsInstance(env_arg, dict, f"{script_name} must pass explicit sanitized env")
                assert env_arg is not None
                self.assertEqual(env_arg["XDG_CACHE_HOME"], "/tmp/xdg-cache")
                for fk in forbidden_keys:
                    self.assertNotIn(fk, env_arg, f"{script_name} leaked {fk}")

            # 3. verify_built_pkg_asar passes sanitized env to BOTH tar extract and inspect-asar-patches.mjs
            seen_tar_envs: list[dict[str, str] | None] = []
            seen_verify_node_envs: list[dict[str, str] | None] = []

            def _cap_tar(cmd, *, stdout=None, env=None, **kwargs):
                seen_tar_envs.append(env)
                if stdout is not None:
                    stdout.write(b"fake-asar-bytes")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            def _cap_verify_inspect(cmd, **kwargs):
                seen_verify_node_envs.append(kwargs.get("env"))
                payload = {
                    "desktopMainPatched": False,
                    "invalidRegexes": [],
                    "checks": {
                        "p1": {
                            "stamped": True,
                            "applied": True,
                            "totalNeedles": 1,
                            "matchedCount": 1,
                            "bundleMatched": True,
                        }
                    },
                }
                return 0, json.dumps(payload), ""

            with (
                mock.patch.dict(os.environ, dirty_env, clear=True),
                mock.patch.object(tp.subprocess, "run", side_effect=_cap_tar),
                mock.patch.object(tp, "run_cmd", side_effect=_cap_verify_inspect),
            ):
                tp.verify_built_pkg_asar(
                    fake_pkg,
                    "t3code-nightly-bin",
                    manifest,
                    [{"id": "p1"}],
                    expect_desktop_main=False,
                )
            self.assertEqual(len(seen_tar_envs), 1)
            self.assertEqual(len(seen_verify_node_envs), 1)
            for label, env_arg in (("tar", seen_tar_envs[0]), ("inspect-asar-patches.mjs", seen_verify_node_envs[0])):
                self.assertIsInstance(env_arg, dict, f"verify_built_pkg_asar {label} must pass sanitized env")
                assert env_arg is not None
                for fk in forbidden_keys:
                    self.assertNotIn(fk, env_arg, f"verify_built_pkg_asar {label} leaked {fk}")


class TestResilienceAndCrashRecovery(unittest.TestCase):
    def test_1_partial_worktree_creation_recovery_and_safety_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"src/a.ts": "export const a = 1;\n"}, "init")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17-nightly.1"], check=True)

            # Create a real worktree then simulate power loss mid-worktree-add:
            # directory exists with partial files, .git file is missing, and stale worktree metadata remains.
            wt = root / "t3code-patched-nightly"
            subprocess.run(
                ["git", "-C", str(base_repo), "worktree", "add", "-B", "local/patched-old", str(wt), "v0.1.17-nightly.1"],
                check=True,
                capture_output=True,
            )
            (wt / ".git").unlink()
            (wt / "partial-corrupt.tmp").write_text("partial", encoding="utf-8")
            self.assertTrue((base_repo / ".git/worktrees" / wt.name).is_dir())

            out_q = io.StringIO()
            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp.shutil, "rmtree", side_effect=AssertionError("shutil.rmtree must NEVER be called")),
                redirect_stdout(out_q),
            ):
                branch = tp.reset_worktree_to_tag(
                    base_repo,
                    wt,
                    "0.1.17-nightly.1",
                    configured_worktree=wt,
                )
            self.assertEqual(branch, "local/patched-0.1.17-nightly.1")
            self.assertTrue((wt / ".git").is_file())
            self.assertFalse((wt / "partial-corrupt.tmp").exists())
            q_dirs = sorted(root.glob(f"{wt.name}.quarantine-*"))
            self.assertEqual(len(q_dirs), 1, "non-empty partial worktree must be quarantined via os.rename")
            self.assertEqual((q_dirs[0] / "partial-corrupt.tmp").read_text(encoding="utf-8"), "partial")
            self.assertIn(str(q_dirs[0]), out_q.getvalue())
            head = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(head, tag_sha)

            # Safety guard 1: symlink worktree path MUST be refused and target preserved
            victim = root / "victim-dir"
            victim.mkdir()
            (victim / "keep.txt").write_text("precious", encoding="utf-8")
            sym_wt = root / "sym-wt"
            sym_wt.symlink_to(victim)
            with _isolated_state_dir(root / "state"):
                with self.assertRaises(tp.SyncError):
                    tp.reset_worktree_to_tag(base_repo, sym_wt, "0.1.17-nightly.1", configured_worktree=sym_wt)
                self.assertTrue((victim / "keep.txt").is_file())

                # Safety guard 2: arbitrary path not matching configured_worktree MUST be refused
                other_dir = root / "other-dir"
                other_dir.mkdir()
                (other_dir / "keep.txt").write_text("precious", encoding="utf-8")
                with self.assertRaises(tp.SyncError):
                    tp.reset_worktree_to_tag(base_repo, other_dir, "0.1.17-nightly.1", configured_worktree=wt)
                self.assertTrue((other_dir / "keep.txt").is_file())

                # Safety guard 3: non-directory collision MUST be refused
                file_wt = root / "file-wt"
                file_wt.write_text("not a dir", encoding="utf-8")
                with self.assertRaises(tp.SyncError):
                    tp.reset_worktree_to_tag(base_repo, file_wt, "0.1.17-nightly.1", configured_worktree=file_wt)
                self.assertTrue(file_wt.is_file())

                # Safety guard 4: path matching base_repo MUST be refused
                base_no_git = root / "base-pretend"
                base_no_git.mkdir()
                with self.assertRaises(tp.SyncError):
                    tp.reset_worktree_to_tag(base_no_git, base_no_git, "0.1.17-nightly.1", configured_worktree=base_no_git)
                self.assertTrue(base_no_git.is_dir())

                # Safety guard 5: when configured_worktree is omitted, MANIFEST_PATH worktree_dir is enforced
                manifest_path = root / "patches.json"
                manifest_path.write_text(json.dumps({"worktree_dir": str(wt)}), encoding="utf-8")
                with mock.patch.object(tp, "MANIFEST_PATH", manifest_path):
                    with self.assertRaises(tp.SyncError):
                        tp.reset_worktree_to_tag(base_repo, other_dir, "0.1.17-nightly.1")
                    self.assertTrue((other_dir / "keep.txt").is_file())
                    # Now remove .git from wt again and verify recovery works via MANIFEST_PATH lookup
                    (wt / ".git").unlink()
                    with redirect_stdout(io.StringIO()):
                        branch2 = tp.reset_worktree_to_tag(base_repo, wt, "0.1.17-nightly.1")
                    self.assertEqual(branch2, "local/patched-0.1.17-nightly.1")
                    self.assertTrue((wt / ".git").is_file())

    def test_2_expanded_git_locks_and_corrupt_index_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            _git_init_commit(base_repo, {"a.txt": "original\n"}, "init")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17"], check=True)
            wt = root / "wt"
            subprocess.run(
                ["git", "-C", str(base_repo), "worktree", "add", "-B", "local/patched-0.1.17", str(wt), "v0.1.17"],
                check=True,
                capture_output=True,
            )

            gitdir = tp._resolve_worktree_gitdir(wt)
            assert gitdir is not None
            common_dir = base_repo / ".git"
            lock_files = [
                gitdir / "index.lock",
                gitdir / "HEAD.lock",
                gitdir / "logs/HEAD.lock",
                common_dir / "packed-refs.lock",
                common_dir / "refs/stash.lock",
                common_dir / "logs/refs/stash.lock",
                common_dir / "refs/tags/v0.1.17.lock",
                common_dir / "refs/heads/local/patched-0.1.17.lock",
            ]
            for lf in lock_files:
                lf.parent.mkdir(parents=True, exist_ok=True)
                lf.write_text("lock", encoding="utf-8")

            # Active holder (rc=0) and fuser timeout (rc=124) must NOT be deleted; stale (rc=1) MUST be deleted.
            orig_run = tp.run_cmd

            def _mock_fuser_mixed(cmd, **kwargs):
                if cmd and cmd[0] == "fuser":
                    p = Path(cmd[1])
                    if p == common_dir / "packed-refs.lock":
                        return 0, "1234", ""
                    if p == common_dir / "refs/stash.lock":
                        return 124, "", "timeout"
                    return 1, "", ""
                return orig_run(cmd, **kwargs)

            with (
                mock.patch.object(tp, "_is_git_process_running", return_value=False),
                mock.patch.object(tp, "run_cmd", side_effect=_mock_fuser_mixed),
                mock.patch.object(tp.time, "sleep", return_value=None),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)

            self.assertTrue((common_dir / "packed-refs.lock").exists(), "live-held lock must NOT be unlinked")
            self.assertTrue((common_dir / "refs/stash.lock").exists(), "fuser timeout lock must NOT be unlinked")
            for lf in lock_files:
                if lf not in (common_dir / "packed-refs.lock", common_dir / "refs/stash.lock"):
                    self.assertFalse(lf.exists(), f"stale lock {lf} should have been removed")

            # Now confirm fuser rc==1 cleans the remaining two locks as well
            def _mock_fuser_all_stale(cmd, **kwargs):
                if cmd and cmd[0] == "fuser":
                    return 1, "", ""
                return orig_run(cmd, **kwargs)

            with (
                mock.patch.object(tp, "_is_git_process_running", return_value=False),
                mock.patch.object(tp, "run_cmd", side_effect=_mock_fuser_all_stale),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)
            self.assertFalse((common_dir / "packed-refs.lock").exists())
            self.assertFalse((common_dir / "refs/stash.lock").exists())

            # Corrupt/truncated index recovery in autostash_worktree MUST preserve working-tree edits
            # and back up to distinct timestamped `index.corrupt-*.bak` files (never overwriting a fixed name)!
            for expected_bak_count, (label, bad_bytes) in enumerate((("truncated", b""), ("nul-corrupt", b"\x00" * 64)), start=1):
                (wt / "a.txt").write_text(f"user-edit-{label}\n", encoding="utf-8")
                (wt / f"untracked-{label}.txt").write_text(f"keep-{label}\n", encoding="utf-8")
                idx_file = gitdir / "index"
                idx_file.write_bytes(bad_bytes)

                with (
                    _isolated_state_dir(root / "state"),
                    redirect_stdout(io.StringIO()),
                ):
                    stash_msg = tp.autostash_worktree(wt)

                self.assertIsNotNone(stash_msg, f"autostash should succeed after recovering {label} index")
                self.assertFalse((gitdir / "index.corrupt.bak").exists(), "fixed index.corrupt.bak must not be used")
                bak_files = sorted(gitdir.glob("index.corrupt-*.bak"))
                self.assertEqual(len(bak_files), expected_bak_count)
                st_out = subprocess.check_output(
                    ["git", "-C", str(wt), "status", "--porcelain"],
                    text=True,
                )
                self.assertEqual(st_out.strip(), "", "worktree should be clean after autostashing")
                stash_diff = subprocess.check_output(
                    ["git", "-C", str(wt), "stash", "show", "-u", "-p", "stash@{0}"],
                    text=True,
                )
                self.assertIn(f"user-edit-{label}", stash_diff)
                self.assertIn(f"keep-{label}", stash_diff)

    def test_3a_atomic_park_patch_orphan_cleanup_and_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parked_dir = root / "parked"
            local_patch = root / "local-p.patch"
            local_patch.write_text("manifest-fallback-diff\n", encoding="utf-8")
            manifest = {
                "repo": "example/t3",
                "patches": [
                    {"id": "orphan-patch", "kind": "patch", "path": str(local_patch), "enabled": True},
                    {"id": "corrupt-meta", "kind": "patch", "path": str(local_patch), "enabled": True},
                    {"id": "valid-p", "kind": "patch", "path": str(local_patch), "enabled": True},
                ],
            }

            with ExitStack() as es:
                _patch_state_dir(es, root, PARKED_DIR=parked_dir)

                # 1. Atomic write calls _fsync_dir for both .patch and .json
                fsync_dirs: list[Path] = []
                orig_fsync_dir = tp._fsync_dir

                def _track_fsync(d: Path) -> None:
                    fsync_dirs.append(d)
                    orig_fsync_dir(d)

                with mock.patch.object(tp, "_fsync_dir", side_effect=_track_fsync):
                    pfile = tp.park_patch(
                        {"id": "valid-p", "title": "valid"},
                        "parked-valid-diff\n",
                        "0.1.17",
                        "a" * 40,
                        "error: patch failed: src/a.ts:1",
                        patch_sha256="1" * 64,
                    )
                self.assertTrue(pfile.is_file())
                self.assertTrue((parked_dir / "valid-p.json").is_file())
                self.assertGreaterEqual(len(fsync_dirs), 2)

                # 2. If writing .json fails, orphan .patch is cleaned up automatically
                with mock.patch.object(tp, "write_json_atomic", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        tp.park_patch(
                            {"id": "half-written", "title": "fail"},
                            "half-diff\n",
                            "0.1.17",
                            "a" * 40,
                            "error: patch failed: src/b.ts:1",
                        )
                self.assertFalse((parked_dir / "half-written.patch").exists())
                self.assertFalse((parked_dir / "half-written.json").exists())

                # 3. Create orphan .patch, corrupt .json + .patch, and orphan .json (no .patch)
                (parked_dir / "orphan-patch.patch").write_text("stale-orphan-diff\n", encoding="utf-8")
                (parked_dir / "corrupt-meta.patch").write_text("corrupt-pair-diff\n", encoding="utf-8")
                (parked_dir / "corrupt-meta.json").write_text("{truncated", encoding="utf-8")
                (parked_dir / "orphan-json.json").write_text(
                    json.dumps({"id": "orphan-json", "target_version": "0.1.17", "target_commit": "a" * 40}),
                    encoding="utf-8",
                )

                valid_list = tp.list_valid_parked_entries()
                self.assertEqual([e["id"] for e in valid_list], ["valid-p"])

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_p = tp.cmd_parked(argparse.Namespace())
                self.assertEqual(rc_p, 0)
                self.assertIn("valid-p", buf.getvalue())
                self.assertNotIn("orphan-json", buf.getvalue())
                self.assertNotIn("corrupt-meta", buf.getvalue())
                self.assertNotIn("orphan-patch", buf.getvalue())

                # resolve_patch_diff ignores orphaned/corrupt parked files and uses manifest fallback
                meta_o, diff_o = tp.resolve_patch_diff(manifest, "orphan-patch")
                self.assertEqual(diff_o, "manifest-fallback-diff\n")
                self.assertEqual(meta_o["id"], "orphan-patch")

                _, diff_c = tp.resolve_patch_diff(manifest, "corrupt-meta")
                self.assertEqual(diff_c, "manifest-fallback-diff\n")

                # valid pair is read from PARKED_DIR
                meta_v, diff_v = tp.resolve_patch_diff(manifest, "valid-p")
                self.assertEqual(diff_v, "parked-valid-diff\n")
                self.assertEqual(meta_v["id"], "valid-p")

                # Orphan .json without .patch is NOT considered parked
                is_pk, pk_obj, _ = tp.is_patch_parked_for_current_state(
                    {"id": "orphan-json", "kind": "patch"},
                    "0.1.17",
                    "a" * 40,
                    {"orphan-json": "1" * 64},
                    "example/t3",
                    {},
                )
                self.assertFalse(is_pk)
                self.assertIsNone(pk_obj)

    def test_3b_cmd_status_omits_stale_autofix_request_for_prior_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            reports_dir = state_dir / "autofix-reports"
            reports_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "autofix.json").write_text(json.dumps(ledger_lib.validate_autofix_config({})), encoding="utf-8")

            req_file = state_dir / "autofix-request.json"
            req_file.write_text(
                json.dumps(
                    ledger_lib.build_autofix_request(
                        target_version="0.1.16-nightly.20261215.1000",
                        target_commit="111111111111" + "a" * 28,
                        targets=[{"target_kind": "patch", "id": "p1", "rev": "r1", "failure_kind": "apply_conflict"}],
                    )
                ),
                encoding="utf-8",
            )
            manifest = {"repo": "example/t3", "package_name": "t3code-nightly-bin", "patches": []}

            def _run_status(*, as_json: bool) -> str:
                buf = io.StringIO()
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, AUTOFIX_REQUEST_FILE=req_file, AUTOFIX_REPORTS_DIR=reports_dir)
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "222222222222", "checks": {}}))
                    es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                    with redirect_stdout(buf):
                        tp.cmd_status(argparse.Namespace(json=as_json, check_upstream=False))
                return buf.getvalue()

            # Prior commit request is omitted (None) in JSON and not shown as queued in human output
            stale_payload = json.loads(_run_status(as_json=True))
            self.assertIsNone(stale_payload["pending_autofix_request"])
            self.assertNotIn("Queued autofix request", _run_status(as_json=False))

            # Matching commit request IS reported as active
            req_file.write_text(
                json.dumps(
                    ledger_lib.build_autofix_request(
                        target_version="0.1.17",
                        target_commit="222222222222" + "b" * 28,
                        targets=[{"target_kind": "patch", "id": "p1", "rev": "r1", "failure_kind": "apply_conflict"}],
                    )
                ),
                encoding="utf-8",
            )
            active_payload = json.loads(_run_status(as_json=True))
            self.assertIsInstance(active_payload["pending_autofix_request"], dict)
            self.assertEqual(active_payload["pending_autofix_request"]["targets"], ["p1"])
            self.assertIn("Queued autofix request", _run_status(as_json=False))

    def test_3c_inspect_installed_asar_malformed_json_raises_sync_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            manifest = {"package_name": "t3code-nightly-bin", "pkg_dir": str(pkg_dir), "patches": []}

            with mock.patch.object(tp, "run_cmd", return_value=(0, "{truncated json", "")):
                with self.assertRaises(tp.SyncError) as ctx:
                    tp.inspect_installed_asar(manifest, asar_path=fake_asar, fast=True)
            self.assertIn("inspect-asar-patches.mjs", str(ctx.exception))
            self.assertEqual(ctx.exception.target_kind, "infra")
            self.assertEqual(ctx.exception.failure_kind, "infra_asar_inspect_failure")
            self.assertEqual(ctx.exception.script, "inspect-asar-patches.mjs")

            with mock.patch.object(tp, "run_cmd", return_value=(0, "[1, 2, 3]", "")):
                with self.assertRaises(tp.SyncError) as ctx2:
                    tp.inspect_installed_asar(manifest, asar_path=fake_asar, fast=True)
            self.assertIn("non-object JSON", str(ctx2.exception))

    def test_4_stale_pacman_db_lock_detection_warning_and_deduped_notify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_lock = root / "db.lck"
            fake_lock.write_text("", encoding="utf-8")
            boot_epoch = 1_700_000_000.0
            stale_mtime = boot_epoch - 3600.0
            fresh_mtime = boot_epoch + 120.0
            os.utime(fake_lock, (stale_mtime, stale_mtime))

            # Fake /proc trees: no pacman, zombie pacman, live pacman
            proc_idle = root / "proc_idle"
            (proc_idle / "100").mkdir(parents=True)
            (proc_idle / "100/comm").write_text("bash\n", encoding="utf-8")

            proc_zombie = root / "proc_zombie"
            (proc_zombie / "200").mkdir(parents=True)
            (proc_zombie / "200/comm").write_text("pacman\n", encoding="utf-8")
            (proc_zombie / "200/stat").write_text("200 (pacman) Z 1 200 200 0 -1 0\n", encoding="utf-8")

            proc_live = root / "proc_live"
            (proc_live / "300").mkdir(parents=True)
            (proc_live / "300/comm").write_text("pacman\n", encoding="utf-8")
            (proc_live / "300/stat").write_text("300 (pacman) S 1 300 300 0 -1 0\n", encoding="utf-8")

            self.assertFalse(tp._is_pacman_process_running(proc_idle))
            self.assertFalse(tp._is_pacman_process_running(proc_zombie))
            self.assertTrue(tp._is_pacman_process_running(proc_live))

            # Pre-boot lock + no live pacman -> stale; live pacman or post-boot mtime -> not stale
            with (
                mock.patch.object(tp, "PACMAN_DB_LOCK", fake_lock),
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_pacman_process_running", return_value=False),
            ):
                is_stale, lm, bt = tp._check_stale_pacman_lock()
                self.assertTrue(is_stale)
                self.assertAlmostEqual(lm or 0.0, stale_mtime, places=1)
                self.assertEqual(bt, boot_epoch)

                # wait_for_pacman_and_asar detects stale lock immediately without sleeping 300s
                with mock.patch.object(tp.time, "sleep") as m_sleep:
                    with self.assertRaises(tp.PacmanLockBusyError) as ctx:
                        tp.wait_for_pacman_and_asar(root / "app.asar", max_wait=300)
                self.assertTrue(ctx.exception.stale)
                m_sleep.assert_not_called()

            with (
                mock.patch.object(tp, "PACMAN_DB_LOCK", fake_lock),
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_pacman_process_running", return_value=True),
            ):
                self.assertFalse(tp._check_stale_pacman_lock()[0])

            # Test cmd_sync --on-update stale warning + deduped notification across repeated ticks
            notified_file = root / "last-notified.json"
            sync_args = argparse.Namespace(
                on_update=True, force=False, skip_tests=False, no_notify=False,
                auto_install=False, wait=False, no_heal=False,
            )
            fake_lock_fh = object()
            sent_notifications: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_notifications.append((title, body, urgency))

            with ExitStack() as es:
                _patch_state_dir(es, root, NOTIFIED_FILE=notified_file)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", fake_lock))
                es.enter_context(mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch))
                es.enter_context(mock.patch.object(tp, "_is_pacman_process_running", return_value=False))
                es.enter_context(mock.patch.object(tp, "_get_boot_id", return_value="boot-xyz"))
                es.enter_context(mock.patch.object(tp, "notify", side_effect=_rec_notify))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock_fh))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "_run_sync_locked",
                        side_effect=tp.PacmanLockBusyError(
                            f"pacman lock {fake_lock} still held after 300s",
                            stale=True,
                            lock_mtime=stale_mtime,
                            boot_time=boot_epoch,
                        ),
                    )
                )

                err1 = io.StringIO()
                with redirect_stderr(err1):
                    rc1 = tp.cmd_sync(sync_args)
                self.assertEqual(rc1, 0)
                self.assertIn("appears stale from a prior boot/power loss", err1.getvalue())
                self.assertIn(f"sudo rm {fake_lock}", err1.getvalue())
                self.assertEqual(len(sent_notifications), 1)
                self.assertIn(f"sudo rm {fake_lock}", sent_notifications[0][1])
                self.assertEqual(sent_notifications[0][2], "critical")

                # Second reconcile tick with same stale lock MUST deduplicate desktop notification
                err2 = io.StringIO()
                with redirect_stderr(err2):
                    rc2 = tp.cmd_sync(sync_args)
                self.assertEqual(rc2, 0)
                self.assertEqual(len(sent_notifications), 1, "stale pacman lock alert must be deduplicated")

            # Post-boot fresh lock: silently defers without stale warning or desktop alert
            os.utime(fake_lock, (fresh_mtime, fresh_mtime))
            sent_notifications.clear()
            with ExitStack() as es:
                _patch_state_dir(es, root, NOTIFIED_FILE=notified_file)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", fake_lock))
                es.enter_context(mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch))
                es.enter_context(mock.patch.object(tp, "_is_pacman_process_running", return_value=False))
                es.enter_context(mock.patch.object(tp, "notify", side_effect=_rec_notify))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock_fh))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "_run_sync_locked",
                        side_effect=tp.PacmanLockBusyError(f"pacman lock {fake_lock} still held after 300s"),
                    )
                )
                out_fresh = io.StringIO()
                err_fresh = io.StringIO()
                with redirect_stdout(out_fresh), redirect_stderr(err_fresh):
                    rc_fresh = tp.cmd_sync(sync_args)
                self.assertEqual(rc_fresh, 0)
                self.assertIn("deferring to next reconcile tick", out_fresh.getvalue())
                self.assertEqual(err_fresh.getvalue(), "")
                self.assertEqual(sent_notifications, [])

    def test_5_deferred_unstarted_ledger_status_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger_path = root / "autofix-ledger.json"
            cfg_path = root / "autofix.json"
            cfg = ledger_lib.validate_autofix_config({})
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            commit = "c" * 40
            p_unstarted_file = root / "p-unstarted.patch"
            p_unstarted_file.write_text("diff-unstarted\n", encoding="utf-8")
            p_failed_file = root / "p-failed.patch"
            p_failed_file.write_text("diff-failed\n", encoding="utf-8")
            p_rb_file = root / "p-rb.patch"
            p_rb_file.write_text("diff-rb\n", encoding="utf-8")

            p_unstarted = {"id": "p-unstarted", "kind": "patch", "path": str(p_unstarted_file)}
            p_failed = {"id": "p-failed", "kind": "patch", "path": str(p_failed_file)}
            p_rb = {"id": "p-rb", "kind": "patch", "path": str(p_rb_file)}

            rev_u = ledger_lib.compute_patch_rev(p_unstarted)
            rev_f = ledger_lib.compute_patch_rev(p_failed)
            rev_r = ledger_lib.compute_patch_rev(p_rb)
            now_s = datetime.now(timezone.utc).isoformat()

            ledger_data = {
                "version": 2,
                "entries": {
                    ledger_lib.AutofixLedger.make_key(commit, "p-unstarted", rev_u, target_kind="patch"): {
                        "target_kind": "patch",
                        "nightly_commit": commit,
                        "target_id": "p-unstarted",
                        "patch_id": "p-unstarted",
                        "target_rev": rev_u,
                        "patch_rev": rev_u,
                        "status": "deferred_unstarted",
                        "attempts": 0,
                        "deadline_retries": 0,
                        "updated_at": now_s,
                    },
                    ledger_lib.AutofixLedger.make_key(commit, "infra:build-server.mjs", "infra-rev-1", target_kind="infra"): {
                        "target_kind": "infra",
                        "nightly_commit": commit,
                        "target_id": "infra:build-server.mjs",
                        "patch_id": "infra:build-server.mjs",
                        "target_rev": "infra-rev-1",
                        "patch_rev": "infra-rev-1",
                        "status": "deferred_unstarted",
                        "attempts": 0,
                        "deadline_retries": 0,
                        "updated_at": now_s,
                    },
                    ledger_lib.AutofixLedger.make_key(commit, "p-failed", rev_f, target_kind="patch"): {
                        "target_kind": "patch",
                        "nightly_commit": commit,
                        "target_id": "p-failed",
                        "patch_id": "p-failed",
                        "target_rev": rev_f,
                        "patch_rev": rev_f,
                        "status": "failed",
                        "attempts": 1,
                        "updated_at": now_s,
                    },
                    ledger_lib.AutofixLedger.make_key(commit, "p-rb", rev_r, target_kind="patch"): {
                        "target_kind": "patch",
                        "nightly_commit": commit,
                        "target_id": "p-rb",
                        "patch_id": "p-rb",
                        "target_rev": rev_r,
                        "patch_rev": rev_r,
                        "status": "rolled_back_by_user",
                        "updated_at": now_s,
                    },
                },
                "runs": [],
            }
            ledger_path.write_text(json.dumps(ledger_data), encoding="utf-8")

            with ExitStack() as es:
                _patch_state_dir(es, root, AUTOFIX_LEDGER_FILE=ledger_path)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_path))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))

                # 1. Patch `deferred_unstarted` IS eligible; `failed` and `rolled_back_by_user` are NOT
                eligible_p = tp.get_autofix_eligible_patches(commit, [p_unstarted, p_failed, p_rb], {})
                self.assertEqual([p["id"] for p in eligible_p], ["p-unstarted"])

                # 2. Infra `deferred_unstarted` IS eligible (same semantics as `deferred_infra_blocked`)
                eligible_i = tp.get_autofix_eligible_targets(
                    commit,
                    [
                        {
                            "target_kind": "infra",
                            "id": "infra:build-server.mjs",
                            "rev": "infra-rev-1",
                            "allowed_files": ["build-server.mjs"],
                        }
                    ],
                )
                self.assertEqual([t["id"] for t in eligible_i], ["infra:build-server.mjs"])

                # 3. Respects 24h circuit breaker when cap is reached
                tripped = json.loads(ledger_path.read_text(encoding="utf-8"))
                tripped["runs"] = [
                    {
                        "at": now_s,
                        "llm_patch_attempts": 1,
                        "forced": False,
                        "dry_run": False,
                        "counts_toward_24h_cap": True,
                    }
                    for _ in range(int(cfg["max_auto_runs_24h"]))
                ]
                ledger_path.write_text(json.dumps(tripped), encoding="utf-8")
                self.assertEqual(tp.get_autofix_eligible_patches(commit, [p_unstarted], {}), [])
                self.assertEqual(
                    tp.get_autofix_eligible_targets(
                        commit,
                        [{"target_kind": "infra", "id": "infra:build-server.mjs", "rev": "infra-rev-1"}],
                    ),
                    [],
                )

                # 4. Respects infra_heal.enabled == False
                ledger_path.write_text(json.dumps(ledger_data), encoding="utf-8")
                cfg_no_infra = ledger_lib.validate_autofix_config({"infra_heal": {"enabled": False}})
                cfg_path.write_text(json.dumps(cfg_no_infra), encoding="utf-8")
                self.assertEqual(
                    tp.get_autofix_eligible_targets(
                        commit,
                        [{"target_kind": "infra", "id": "infra:build-server.mjs", "rev": "infra-rev-1"}],
                    ),
                    [],
                )

            # 5. cmd_update EXIT_LOCK_BUSY treats `deferred_unstarted` as unresolved for mixed/infra requests
            req_file = root / "autofix-request.json"
            req_file.write_text(
                json.dumps({"target_kind": "mixed", "defer_half_patched_build": True, "targets": []}),
                encoding="utf-8",
            )
            (root / "latest.json").write_text(
                json.dumps({"overall_status": "deferred_unstarted", "tamper_mutations": []}),
                encoding="utf-8",
            )
            fake_lock = object()
            upd_args = argparse.Namespace(
                no_wait=False, no_harnesses=True, no_heal=False, force=False, skip_tests=False,
                backend=None, healer_chain=None, reviewer_chain=None,
            )
            sync_calls = 0

            def _fake_cmd_sync(s_args, already_locked=False):
                nonlocal sync_calls
                sync_calls += 1
                return tp.EXIT_HEALING

            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    root,
                    AUTOFIX_REQUEST_FILE=req_file,
                    AUTOFIX_REPORTS_DIR=root,
                    AUTOFIX_REPORT_LATEST=root / "latest.json",
                )
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(
                    mock.patch.object(
                        tp.urllib.request,
                        "urlopen",
                        side_effect=lambda *a, **kw: io.BytesIO(json.dumps({"results": [{"Version": "0.1.17-1"}]}).encode("utf-8")),
                    )
                )
                es.enter_context(mock.patch.object(tp, "_check_update_already_synced", return_value=(False, [])))
                es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                es.enter_context(mock.patch.object(tp, "cmd_sync", side_effect=_fake_cmd_sync))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=tp.EXIT_LOCK_BUSY))
                err_upd = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_upd):
                    rc_upd = tp.cmd_update(upd_args)
            self.assertEqual(rc_upd, 1, "unresolved deferred_unstarted on mixed/infra must refuse Pass #2")
            self.assertEqual(sync_calls, 1, "Pass #2 cmd_sync must NOT run when mixed/infra was deferred_unstarted")


class TestFinalHardeningPatchesFixes(unittest.TestCase):
    def test_item1_git_process_running_and_safe_git_lock_abandonment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. _is_git_process_running scans /proc/*/comm and /proc/*/stat, ignoring zombies & non-git
            proc_idle = root / "proc_idle"
            (proc_idle / "101").mkdir(parents=True)
            (proc_idle / "101/comm").write_text("bash\n", encoding="utf-8")
            (proc_idle / "102").mkdir(parents=True)
            (proc_idle / "102/comm").write_text("gitstatusd\n", encoding="utf-8")
            (proc_idle / "103").mkdir(parents=True)
            (proc_idle / "103/comm").write_text("mygit\n", encoding="utf-8")
            self.assertFalse(tp._is_git_process_running(proc_idle))

            proc_zombie = root / "proc_zombie"
            (proc_zombie / "201").mkdir(parents=True)
            (proc_zombie / "201/comm").write_text("git\n", encoding="utf-8")
            (proc_zombie / "201/stat").write_text("201 (git) Z 1 201 201 0 -1 0\n", encoding="utf-8")
            (proc_zombie / "202").mkdir(parents=True)
            (proc_zombie / "202/stat").write_text("202 (git) X 1 202 202 0 -1 0\n", encoding="utf-8")
            self.assertFalse(tp._is_git_process_running(proc_zombie))

            proc_live_comm = root / "proc_live_comm"
            (proc_live_comm / "301").mkdir(parents=True)
            (proc_live_comm / "301/comm").write_text("git\n", encoding="utf-8")
            (proc_live_comm / "301/stat").write_text("301 (git) S 1 301 301 0 -1 0\n", encoding="utf-8")
            self.assertTrue(tp._is_git_process_running(proc_live_comm))

            proc_live_stat_only = root / "proc_live_stat_only"
            (proc_live_stat_only / "302").mkdir(parents=True)
            (proc_live_stat_only / "302/stat").write_text("302 (git) R 1 302 302 0 -1 0\n", encoding="utf-8")
            self.assertTrue(tp._is_git_process_running(proc_live_stat_only))

            # Fallback pgrep when /proc is inaccessible fails closed on timeout (rc=124)
            missing_proc = root / "no-such-proc"
            with mock.patch.object(tp, "run_cmd", return_value=(1, "", "")):
                self.assertFalse(tp._is_git_process_running(missing_proc))
            with mock.patch.object(tp, "run_cmd", return_value=(0, "301\n", "")):
                self.assertTrue(tp._is_git_process_running(missing_proc))
            with mock.patch.object(tp, "run_cmd", return_value=(124, "", "timeout")):
                self.assertTrue(tp._is_git_process_running(missing_proc))

            # 2. clean_stale_worktree_index_lock prior-boot vs current-boot rules
            base_repo = root / "base-repo"
            _git_init_commit(base_repo, {"a.txt": "hello\n"}, "init")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17"], check=True)
            wt = root / "wt"
            subprocess.run(
                ["git", "-C", str(base_repo), "worktree", "add", "-B", "local/patched-0.1.17", str(wt), "v0.1.17"],
                check=True,
                capture_output=True,
            )
            gitdir = tp._resolve_worktree_gitdir(wt)
            assert gitdir is not None
            boot_epoch = 1_750_000_000.0
            orig_run = tp.run_cmd

            # Case A: Prior-boot lock (mtime < boot_time) -> unlinked immediately even if git is running & without fuser
            prior_lock = gitdir / "index.lock"
            prior_lock.write_text("stale-prior-boot", encoding="utf-8")
            os.utime(prior_lock, (boot_epoch - 600.0, boot_epoch - 600.0))
            fuser_calls: list[list[str]] = []

            def _track_fuser_rc1(cmd, **kwargs):
                if cmd and cmd[0] == "fuser":
                    fuser_calls.append(list(cmd))
                    return 1, "", ""
                return orig_run(cmd, **kwargs)

            with (
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_git_process_running", return_value=True),
                mock.patch.object(tp, "run_cmd", side_effect=_track_fuser_rc1),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)
            self.assertFalse(prior_lock.exists(), "prior-boot lock must be unlinked immediately")
            self.assertEqual(fuser_calls, [], "prior-boot lock must unlink without calling fuser")

            # Case B: Current-boot lock while git is running -> NEVER unlinked even if fuser returns rc==1
            cur_lock = gitdir / "index.lock"
            cur_lock.write_text("current-boot-lock", encoding="utf-8")
            os.utime(cur_lock, (boot_epoch + 120.0, boot_epoch + 120.0))
            with (
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_git_process_running", return_value=True),
                mock.patch.object(tp, "run_cmd", side_effect=_track_fuser_rc1),
                mock.patch.object(tp.time, "sleep", return_value=None),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)
            self.assertTrue(cur_lock.exists(), "current-boot lock must NEVER be unlinked while git is running")
            self.assertEqual(fuser_calls, [])

            # Case C: Current-boot lock with post-fuser git race (False before fuser, True after fuser) -> NOT unlinked
            git_states = iter([False, True] * 15)
            with (
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_git_process_running", side_effect=lambda: next(git_states)),
                mock.patch.object(tp, "run_cmd", side_effect=_track_fuser_rc1),
                mock.patch.object(tp.time, "sleep", return_value=None),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)
            self.assertTrue(cur_lock.exists(), "lock must NOT be unlinked when git starts during fuser")

            # Case D: Current-boot lock with no git running AND fuser rc == 1 -> unlinked cleanly
            fuser_calls.clear()
            with (
                mock.patch.object(tp, "_get_boot_time_epoch", return_value=boot_epoch),
                mock.patch.object(tp, "_is_git_process_running", return_value=False),
                mock.patch.object(tp, "run_cmd", side_effect=_track_fuser_rc1),
                redirect_stdout(io.StringIO()),
            ):
                tp.clean_stale_worktree_index_lock(wt)
            self.assertFalse(cur_lock.exists(), "current-boot lock must be unlinked when no git running and fuser rc==1")
            self.assertEqual(len(fuser_calls), 1)

    def test_item2_pending_torn_promotion_blocks_sync_and_update_with_nofollow_and_deduped_alert(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            backups_dir = state_dir / "autofix-backups"
            backups_dir.mkdir(parents=True)

            # Committed / rolled_back backups do NOT block
            committed = backups_dir / "20261218T000001Z-ok"
            committed.mkdir()
            (committed / "backup-manifest.json").write_text(json.dumps({"status": "committed"}), encoding="utf-8")
            rb = backups_dir / "20261218T000002Z-rb"
            rb.mkdir()
            (rb / "backup-manifest.json").write_text(json.dumps({"status": "rolled_back_crash"}), encoding="utf-8")

            # Symlinked backup-manifest.json and FIFO backup-manifest.json MUST fail closed as
            # invalid-manifest (without following symlinks or hanging on FIFO); symlinked backup
            # subdirs MUST fail closed as invalid-backup-dir (matching ledger_lib.has_pending_promotions).
            outside_pending = root / "outside-pending.json"
            outside_pending.write_text(json.dumps({"status": "pending"}), encoding="utf-8")
            sym_manifest_dir = backups_dir / "20261218T000003Z-symfile"
            sym_manifest_dir.mkdir()
            (sym_manifest_dir / "backup-manifest.json").symlink_to(outside_pending)

            outside_dir = root / "outside-bdir"
            outside_dir.mkdir()
            (outside_dir / "backup-manifest.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")
            sym_bdir = backups_dir / "20261218T000004Z-symdir"
            sym_bdir.symlink_to(outside_dir)

            # FIFO named backup-manifest.json MUST NOT hang and MUST fail closed as invalid-manifest
            fifo_dir = backups_dir / "20261218T000005Z-fifo"
            fifo_dir.mkdir()
            os.mkfifo(fifo_dir / "backup-manifest.json")

            with _isolated_state_dir(state_dir):
                self.assertEqual(
                    tp._find_pending_promotions(),
                    [
                        "20261218T000005Z-fifo (invalid-manifest)",
                        "20261218T000004Z-symdir (invalid-backup-dir)",
                        "20261218T000003Z-symfile (invalid-manifest)",
                    ],
                )
            shutil.rmtree(sym_manifest_dir)
            sym_bdir.unlink()
            shutil.rmtree(fifo_dir)
            with _isolated_state_dir(state_dir):
                self.assertEqual(tp._find_pending_promotions(), [])

            # Now create a genuine regular pending torn promotion manifest
            torn = backups_dir / "20261218T010203Z-torn"
            torn.mkdir()
            (torn / "backup-manifest.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")

            notified_file = state_dir / "last-notified.json"
            last_err_file = state_dir / "last-error.json"
            sent_alerts: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_alerts.append((title, body, urgency))

            sync_args = argparse.Namespace(
                on_update=True, force=False, skip_tests=False, no_notify=False,
                auto_install=False, wait=False, no_heal=False,
            )
            fake_lock_fh = object()

            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    state_dir,
                    NOTIFIED_FILE=notified_file,
                    LAST_ERROR_FILE=last_err_file,
                )
                es.enter_context(mock.patch.object(tp, "notify", side_effect=_rec_notify))
                m_manifest = es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                m_wait_pac = es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar"))
                m_reset_wt = es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag"))

                self.assertEqual(tp._find_pending_promotions(), ["20261218T010203Z-torn"])

                # 1. _run_sync_locked fails closed immediately with SyncError BEFORE load_manifest / pacman / worktree
                with self.assertRaises(tp.SyncError) as ctx:
                    tp._run_sync_locked(sync_args)
                self.assertEqual(ctx.exception.failure_kind, "pending_torn_promotion")
                self.assertIn("20261218T010203Z-torn", str(ctx.exception))
                self.assertIn("autofix-rollback 20261218T010203Z-torn", str(ctx.exception))
                self.assertNotIn("--latest", str(ctx.exception))
                m_manifest.assert_not_called()
                m_wait_pac.assert_not_called()
                m_reset_wt.assert_not_called()
                self.assertEqual(len(sent_alerts), 1)
                self.assertEqual(sent_alerts[0][2], "critical")
                self.assertIn("autofix-rollback 20261218T010203Z-torn", sent_alerts[0][1])
                self.assertNotIn("--latest", sent_alerts[0][1])

                # 2. cmd_sync fails closed (SystemExit) and deduplicates the critical alert (still 1 alert total, no double notify!)
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock_fh))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                err_s = io.StringIO()
                with redirect_stderr(err_s):
                    with self.assertRaises(SystemExit) as ex_s:
                        tp.cmd_sync(sync_args)
                self.assertNotEqual(ex_s.exception.code, 0)
                self.assertIn("20261218T010203Z-torn", err_s.getvalue())
                self.assertEqual(len(sent_alerts), 1, "pending promotion alert must be deduplicated across ticks")

                # 3. cmd_update also fails closed BEFORE querying AUR / running paru / running cmd_sync
                m_urlopen = es.enter_context(mock.patch.object(tp.urllib.request, "urlopen"))
                m_cmd_sync = es.enter_context(mock.patch.object(tp, "cmd_sync"))
                upd_args = argparse.Namespace(
                    no_wait=False, no_harnesses=True, no_heal=False, force=False, skip_tests=False,
                    backend=None, healer_chain=None, reviewer_chain=None,
                )
                err_u = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_u):
                    rc_u = tp.cmd_update(upd_args)
                self.assertNotEqual(rc_u, 0)
                self.assertIn("20261218T010203Z-torn", err_u.getvalue())
                m_urlopen.assert_not_called()
                m_cmd_sync.assert_not_called()

    def test_item3_partial_worktree_quarantine_collision_and_empty_rmdir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"src/a.ts": "export const a = 1;\n"}, "init")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17-nightly.2"], check=True)
            wt = root / "t3code-patched-nightly"

            # 1. Empty partial worktree (missing .git) -> rmdir() with NO quarantine dir created
            wt.mkdir()
            out_empty = io.StringIO()
            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp.shutil, "rmtree", side_effect=AssertionError("rmtree must NEVER be called")),
                redirect_stdout(out_empty),
            ):
                br1 = tp.reset_worktree_to_tag(base_repo, wt, "0.1.17-nightly.2", configured_worktree=wt)
            self.assertEqual(br1, "local/patched-0.1.17-nightly.2")
            self.assertTrue((wt / ".git").is_file())
            self.assertEqual(list(root.glob(f"{wt.name}.quarantine-*")), [], "empty dir must be rmdir'd, not quarantined")

            # 2. Non-empty partial worktree with pre-existing quarantine dir of same timestamp -> allocates `-1` suffix without clobbering
            (wt / ".git").unlink()
            (wt / "precious.txt").write_text("keep-me-safe\n", encoding="utf-8")

            fixed_dt = datetime(2026, 12, 18, 5, 0, 0, tzinfo=timezone.utc)
            existing_q = root / f"{wt.name}.quarantine-20261218T050000Z"
            existing_q.mkdir()
            (existing_q / "older.txt").write_text("older-quarantine\n", encoding="utf-8")

            class _FixedDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_dt

            out_q = io.StringIO()
            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp, "datetime", _FixedDatetime),
                mock.patch.object(tp.shutil, "rmtree", side_effect=AssertionError("rmtree must NEVER be called")),
                redirect_stdout(out_q),
            ):
                br2 = tp.reset_worktree_to_tag(base_repo, wt, "0.1.17-nightly.2", configured_worktree=wt)
            self.assertEqual(br2, "local/patched-0.1.17-nightly.2")
            self.assertEqual((existing_q / "older.txt").read_text(encoding="utf-8"), "older-quarantine\n")
            second_q = root / f"{wt.name}.quarantine-20261218T050000Z-1"
            self.assertTrue(second_q.is_dir(), "collision must allocate -1 suffix instead of clobbering")
            self.assertEqual((second_q / "precious.txt").read_text(encoding="utf-8"), "keep-me-safe\n")
            self.assertIn(str(second_q), out_q.getvalue())
            head = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(head, tag_sha)

    def test_item4_fail_closed_load_autofix_config_safe_and_autofix_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_bin = root / "t3-patches-autofix"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg_path = root / "autofix.json"

            # 1. Missing config -> enabled defaults
            with (
                mock.patch.object(tp, "AUTOFIX_BIN", fake_bin),
                mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_path),
            ):
                cfg_default = tp.load_autofix_config_safe()
                self.assertTrue(cfg_default["enabled"])
                self.assertFalse(cfg_default.get("config_corrupt", False))
                self.assertTrue(tp.autofix_enabled())

            # 2. All invalid/corrupt configs fail closed with stderr warning & autofix_enabled() == False
            bad_payloads = [
                ("string_false", json.dumps({"enabled": "false"})),
                ("invalid_review_mode", json.dumps({"review_mode": "invalid_mode"})),
                ("empty_healer_chain", json.dumps({"schema_version": 2, "healer_chain": []})),
                ("truncated_json", "{not-valid-json"),
                ("non_object_json", json.dumps(["not", "an", "object"])),
            ]
            for label, content in bad_payloads:
                cfg_path.write_text(content, encoding="utf-8")
                err_buf = io.StringIO()
                with (
                    mock.patch.object(tp, "AUTOFIX_BIN", fake_bin),
                    mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_path),
                    redirect_stderr(err_buf),
                ):
                    cfg = tp.load_autofix_config_safe()
                    enabled = tp.autofix_enabled()
                self.assertIs(cfg.get("enabled"), False, f"{label}: must fail closed enabled=False")
                self.assertIs((cfg.get("infra_heal") or {}).get("enabled"), False, f"{label}: infra_heal must fail closed")
                self.assertIs(cfg.get("config_corrupt"), True, f"{label}: config_corrupt must be True")
                self.assertFalse(enabled, f"{label}: autofix_enabled() must be False")
                self.assertIn("WARNING:", err_buf.getvalue(), f"{label}: must log stderr warning")

            # 3. Symlinked autofix.json fails closed
            target_cfg = root / "real-autofix.json"
            target_cfg.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            cfg_path.unlink()
            cfg_path.symlink_to(target_cfg)
            err_sym = io.StringIO()
            with (
                mock.patch.object(tp, "AUTOFIX_BIN", fake_bin),
                mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_path),
                redirect_stderr(err_sym),
            ):
                cfg_sym = tp.load_autofix_config_safe()
                self.assertIs(cfg_sym.get("enabled"), False)
                self.assertIs(cfg_sym.get("config_corrupt"), True)
                self.assertFalse(tp.autofix_enabled())
            self.assertIn("WARNING:", err_sym.getvalue())
            cfg_path.unlink()

            # 4. Unexpected ValueError / OSError from ledger_lib.load_autofix_config fails closed (NEVER enabled defaults!)
            cfg_path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
            for exc in (ValueError("bad schema"), OSError("EIO")):
                err_ex = io.StringIO()
                with (
                    mock.patch.object(tp, "AUTOFIX_BIN", fake_bin),
                    mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_path),
                    mock.patch.object(tp.ledger_lib, "load_autofix_config", side_effect=exc),
                    redirect_stderr(err_ex),
                ):
                    cfg_ex = tp.load_autofix_config_safe()
                    self.assertIs(cfg_ex.get("enabled"), False)
                    self.assertIs((cfg_ex.get("infra_heal") or {}).get("enabled"), False)
                    self.assertIs(cfg_ex.get("config_corrupt"), True)
                    self.assertFalse(tp.autofix_enabled())
                self.assertIn("WARNING:", err_ex.getvalue())

    def test_item5_pair_preserving_park_patch_and_strict_pid_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parked_dir = root / "parked"
            parked_dir.mkdir()
            # Plant files outside PARKED_DIR to prove traversal is completely blocked
            (root / "escape.patch").write_text("SECRET_OUTSIDE_DIFF\n", encoding="utf-8")
            (root / "escape.json").write_text(json.dumps({"id": "../escape"}), encoding="utf-8")
            manifest = {"repo": "example/t3", "patches": []}

            with _isolated_state_dir(root, PARKED_DIR=parked_dir):
                # 1. Strict pid validation rejects path traversal and invalid characters
                for bad_pid in ("../escape", "../../etc/passwd", "..", ".", "foo..bar", "a/b", "a\\b", "bad id", ""):
                    self.assertIsNone(tp.read_valid_parked_meta(bad_pid), f"must reject {bad_pid!r}")
                    with self.assertRaises(ValueError):
                        tp.park_patch({"id": bad_pid}, "diff\n", "0.1.17", "a" * 40, "conflict")
                    with redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit):
                            tp.resolve_patch_diff(manifest, bad_pid)

                # 2. Pair-preserving re-park: failed .json write restores previous .patch bytes instead of deleting it!
                tp.park_patch(
                    {"id": "repark-1", "title": "v1"},
                    "OLD_VALID_DIFF_V1\n",
                    "0.1.17-v1",
                    "1" * 40,
                    "error: patch failed: src/a.ts:1",
                )
                old_meta = tp.read_valid_parked_meta("repark-1")
                self.assertIsNotNone(old_meta)
                assert old_meta is not None
                self.assertEqual(old_meta["target_version"], "0.1.17-v1")

                with mock.patch.object(tp, "write_json_atomic", side_effect=OSError("simulated ENOSPC")):
                    with self.assertRaises(OSError):
                        tp.park_patch(
                            {"id": "repark-1", "title": "v2"},
                            "NEW_DIFF_V2_SHOULD_ROLL_BACK\n",
                            "0.1.17-v2",
                            "2" * 40,
                            "error: patch failed: src/b.ts:1",
                        )

                # Previous valid pair MUST still be intact with exact V1 bytes and V1 metadata!
                self.assertEqual((parked_dir / "repark-1.patch").read_text(encoding="utf-8"), "OLD_VALID_DIFF_V1\n")
                preserved_meta = tp.read_valid_parked_meta("repark-1")
                self.assertIsNotNone(preserved_meta)
                assert preserved_meta is not None
                self.assertEqual(preserved_meta["target_version"], "0.1.17-v1")

                # 3. Symlink .patch in PARKED_DIR is refused (O_NOFOLLOW) and victim preserved
                victim = root / "victim.patch"
                victim.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
                (parked_dir / "sym-p.patch").symlink_to(victim)
                with self.assertRaises(OSError):
                    tp.park_patch({"id": "sym-p"}, "evil\n", "0.1.17", "a" * 40, "err")
                self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_TOUCH\n")

    def test_item6_cmd_install_acyclic_locking_exits_75_on_busy(self) -> None:
        args = argparse.Namespace()
        with tempfile.TemporaryDirectory() as td, _isolated_state_dir(Path(td)):
            # 1. Active autofix.lock -> cmd_install returns 75 (EXIT_LOCK_BUSY) without touching run.lock
            err1 = io.StringIO()
            with (
                mock.patch.object(tp, "read_active_autofix_lock", return_value={"pid": 4321, "started_at": "2026-12-18T00:00:00Z"}),
                mock.patch.object(tp, "acquire_run_lock") as m_acq,
                redirect_stderr(err1),
            ):
                rc1 = tp.cmd_install(args)
            self.assertEqual(rc1, tp.EXIT_LOCK_BUSY)
            self.assertEqual(rc1, 75)
            m_acq.assert_not_called()
            self.assertIn("t3-patches-autofix", err1.getvalue())

            # 2. Active run.lock (autofix free) -> cmd_install returns 75 (EXIT_LOCK_BUSY), NOT exit 2
            err2 = io.StringIO()
            with (
                mock.patch.object(tp, "read_active_autofix_lock", return_value=None),
                mock.patch.object(tp, "acquire_run_lock", return_value=None),
                mock.patch.object(tp, "read_active_lock", return_value={"pid": 5678, "mode": "sync", "started_at": "2026-12-18T00:00:00Z"}),
                redirect_stderr(err2),
            ):
                rc2 = tp.cmd_install(args)
            self.assertEqual(rc2, tp.EXIT_LOCK_BUSY)
            self.assertEqual(rc2, 75)
            self.assertIn("5678", err2.getvalue())

            # 3. Race window: autofix acquires between pre-check and post-check -> releases run.lock & returns 75
            fake_fh = object()
            af_seq = iter([None, {"pid": 9876, "started_at": "2026-12-18T00:00:00Z"}])
            err3 = io.StringIO()
            with (
                mock.patch.object(tp, "read_active_autofix_lock", side_effect=lambda: next(af_seq)),
                mock.patch.object(tp, "acquire_run_lock", return_value=fake_fh),
                mock.patch.object(tp, "release_run_lock") as m_rel,
                redirect_stderr(err3),
            ):
                rc3 = tp.cmd_install(args)
            self.assertEqual(rc3, tp.EXIT_LOCK_BUSY)
            m_rel.assert_called_once_with(fake_fh)

    def test_item7_corrupt_index_narrowing_and_single_pass_eligible_targets(self) -> None:
        # 1. Narrowed _is_corrupt_git_index_error: index-specific phrases ONLY (never generic loose-object corrupt!)
        for pos in (
            "fatal: .git/index: index file smaller than expected",
            "error: bad signature 0x00000000\nfatal: index file corrupt",
            "fatal: corrupt index file",
            "error: bad index file sha1 signature",
            "error: bad signature 0xdeadbeef while reading index",
        ):
            self.assertTrue(tp._is_corrupt_git_index_error(pos), f"expected True for: {pos!r}")

        for neg in (
            "error: object file .git/objects/de/adbeef is empty\nfatal: loose object deadbeef is corrupt",
            "error: packfile .git/objects/pack/pack-1234.pack is corrupt",
            "fatal: corrupt loose object 'abcdef'",
            "error: bad signature 0x00000000",
            "",
        ):
            self.assertFalse(tp._is_corrupt_git_index_error(neg), f"expected False for: {neg!r}")

        # 2. autostash_worktree must NOT delete/rename .git/index on a loose-object corrupt error!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(wt, {"a.txt": "hello\n"}, "init")
            idx_path = wt / ".git/index"
            orig_idx_bytes = idx_path.read_bytes()
            orig_run = tp.run_cmd

            def _mock_loose_obj_corrupt(cmd, **kwargs):
                if "status" in cmd and "--porcelain" in cmd:
                    return 128, "", "fatal: loose object deadbeef (stored in .git/objects/de/adbeef) is corrupt"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp, "clean_stale_worktree_index_lock", return_value=None),
                mock.patch.object(tp, "run_cmd", side_effect=_mock_loose_obj_corrupt),
            ):
                with self.assertRaises(tp.SyncError):
                    tp.autostash_worktree(wt)
            self.assertTrue(idx_path.is_file(), "loose-object corrupt error must NEVER touch .git/index")
            self.assertEqual(idx_path.read_bytes(), orig_idx_bytes)
            self.assertEqual(list((wt / ".git").glob("index.corrupt*")), [])

        # 3. get_autofix_eligible_targets delegates directly without redundant AutofixLedger instantiation
        with tempfile.TemporaryDirectory() as td, _isolated_state_dir(Path(td)):
            with (
                mock.patch.object(tp, "autofix_enabled", return_value=True),
                mock.patch.object(tp, "load_autofix_config_safe", return_value={"enabled": True}),
                mock.patch.object(tp, "read_active_autofix_lock", return_value=None),
                mock.patch.object(tp.ledger_lib, "get_eligible_targets", return_value=[]) as m_elig,
                mock.patch.object(tp.ledger_lib, "AutofixLedger", side_effect=AssertionError("redundant ledger load!")),
            ):
                res = tp.get_autofix_eligible_targets("a" * 40, [{"id": "p1", "rev": "r1", "target_kind": "patch"}])
        self.assertEqual(res, [])
        m_elig.assert_called_once()


class TestStage5PatchesHardening(unittest.TestCase):
    def test_stage5_astra1_is_git_process_running_recognizes_git_dash_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Live `git-update-ref` via /proc/<pid>/comm -> True
            p_comm = root / "proc_git_update_ref"
            (p_comm / "401").mkdir(parents=True)
            (p_comm / "401/comm").write_text("git-update-ref\n", encoding="utf-8")
            (p_comm / "401/stat").write_text("401 (git-update-ref) S 1 401 401 0 -1 0\n", encoding="utf-8")
            self.assertTrue(tp._is_git_process_running(p_comm))

            # 2. Live `git-receive-pack` via /proc/<pid>/stat only (missing comm) -> True
            p_stat = root / "proc_git_stat_only"
            (p_stat / "402").mkdir(parents=True)
            (p_stat / "402/stat").write_text("402 (git-receive-pack) R 1 402 402 0 -1 0\n", encoding="utf-8")
            self.assertTrue(tp._is_git_process_running(p_stat))

            # 3. Zombie/dead `git-update-ref` & non-git lookalikes -> False
            p_zombie = root / "proc_git_dash_zombie"
            (p_zombie / "403").mkdir(parents=True)
            (p_zombie / "403/comm").write_text("git-update-ref\n", encoding="utf-8")
            (p_zombie / "403/stat").write_text("403 (git-update-ref) Z 1 403 403 0 -1 0\n", encoding="utf-8")
            (p_zombie / "404").mkdir(parents=True)
            (p_zombie / "404/stat").write_text("404 (git-upload-pack) X 1 404 404 0 -1 0\n", encoding="utf-8")
            (p_zombie / "405").mkdir(parents=True)
            (p_zombie / "405/comm").write_text("gitstatusd\n", encoding="utf-8")
            (p_zombie / "406").mkdir(parents=True)
            (p_zombie / "406/stat").write_text("406 malformed-no-parens\n", encoding="utf-8")
            self.assertFalse(tp._is_git_process_running(p_zombie))

            # 4. Unreadable /proc fallback uses pgrep matching git|git-.*
            missing_proc = root / "missing-proc"
            with mock.patch.object(tp, "run_cmd", return_value=(0, "401\n", "")) as m_run:
                self.assertTrue(tp._is_git_process_running(missing_proc))
            self.assertEqual(m_run.call_args[0][0], ["pgrep", "-x", "git|git-.*"])

    def test_stage5_astra4_find_pending_promotions_fail_closed_and_rolling_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Missing backups_dir (not a symlink) -> []
            missing_dir = root / "does-not-exist"
            self.assertEqual(tp._find_pending_promotions(missing_dir), [])

            # 2. Symlinked backups_dir (both valid target and broken symlink) -> <invalid-backups-dir:...>
            real_target = root / "real-target"
            real_target.mkdir()
            sym_valid = root / "autofix-backups-sym"
            sym_valid.symlink_to(real_target)
            self.assertEqual(tp._find_pending_promotions(sym_valid), ["<invalid-backups-dir:autofix-backups-sym>"])

            sym_broken = root / "autofix-backups-broken"
            sym_broken.symlink_to(root / "nonexistent-target")
            self.assertEqual(tp._find_pending_promotions(sym_broken), ["<invalid-backups-dir:autofix-backups-broken>"])

            # 3. Regular file instead of directory -> <invalid-backups-dir:...>
            file_root = root / "autofix-backups-file"
            file_root.write_text("not-a-dir\n", encoding="utf-8")
            self.assertEqual(tp._find_pending_promotions(file_root), ["<invalid-backups-dir:autofix-backups-file>"])

            # 4. iterdir() EIO -> <unreadable-backups-dir:5>
            eio_dir = root / "eio-backups"
            eio_dir.mkdir()
            with mock.patch.object(Path, "iterdir", side_effect=OSError(errno.EIO, "I/O error")):
                self.assertEqual(tp._find_pending_promotions(eio_dir), [f"<unreadable-backups-dir:{errno.EIO}>"])

            # 5. Child manifest edge cases: rolling_back, EIO lstat, symlink, FIFO, unreadable read, corrupt/bad status, missing
            bdir = root / "backups"
            bdir.mkdir()

            # Allowed terminal statuses & dir without manifest -> skipped cleanly
            for name, status in (
                ("20261218T000001Z-committed", "committed"),
                ("20261218T000002Z-rolled-back", "rolled_back"),
                ("20261218T000003Z-rolled-back-crash", "rolled_back_crash"),
            ):
                d = bdir / name
                d.mkdir()
                (d / "backup-manifest.json").write_text(json.dumps({"status": status}), encoding="utf-8")
            (bdir / "20261218T000004Z-empty").mkdir()
            self.assertEqual(tp._find_pending_promotions(bdir), [])

            # Status == "rolling_back" MUST block just like "pending"
            rb_active = bdir / "20261218T000010Z-rolling-back"
            rb_active.mkdir()
            (rb_active / "backup-manifest.json").write_text(json.dumps({"status": "rolling_back"}), encoding="utf-8")
            self.assertEqual(tp._find_pending_promotions(bdir), ["20261218T000010Z-rolling-back"])
            with _isolated_state_dir(root / "state-rb"):
                (root / "state-rb").mkdir()
                shutil.copytree(bdir, root / "state-rb" / "autofix-backups")
                with self.assertRaises(tp.SyncError) as ctx_rb:
                    tp._assert_no_pending_promotions(no_notify=True)
                self.assertEqual(ctx_rb.exception.failure_kind, "pending_torn_promotion")
                self.assertIn("20261218T000010Z-rolling-back", str(ctx_rb.exception))
            shutil.rmtree(rb_active)

            # Corrupt JSON, non-dict, unknown status, unhashable status -> (corrupt-manifest)
            corrupt_cases = {
                "20261218T000011Z-badjson": "{not-json",
                "20261218T000012Z-nondict": json.dumps(["pending"]),
                "20261218T000013Z-badstatus": json.dumps({"status": "in_progress"}),
                "20261218T000014Z-liststatus": json.dumps({"status": ["pending"]}),
            }
            for cname, content in corrupt_cases.items():
                cd = bdir / cname
                cd.mkdir()
                (cd / "backup-manifest.json").write_text(content, encoding="utf-8")
            got_corrupt = tp._find_pending_promotions(bdir)
            self.assertEqual(
                set(got_corrupt),
                {f"{cname} (corrupt-manifest)" for cname in corrupt_cases},
            )
            for cname in corrupt_cases:
                shutil.rmtree(bdir / cname)

            # Symlinked manifest & FIFO manifest -> (invalid-manifest)
            sym_d = bdir / "20261218T000015Z-sym"
            sym_d.mkdir()
            (sym_d / "backup-manifest.json").symlink_to(root / "nonexistent.json")
            fifo_d = bdir / "20261218T000016Z-fifo"
            fifo_d.mkdir()
            os.mkfifo(fifo_d / "backup-manifest.json")
            self.assertEqual(
                set(tp._find_pending_promotions(bdir)),
                {
                    "20261218T000015Z-sym (invalid-manifest)",
                    "20261218T000016Z-fifo (invalid-manifest)",
                },
            )
            shutil.rmtree(sym_d)
            shutil.rmtree(fifo_d)

            # os.lstat(mf) raising EIO -> (unreadable-manifest)
            eio_child = bdir / "20261218T000017Z-lstat-eio"
            eio_child.mkdir()
            eio_mf = eio_child / "backup-manifest.json"
            eio_mf.write_text(json.dumps({"status": "committed"}), encoding="utf-8")
            orig_lstat = os.lstat

            def _lstat_eio(p, *args, **kwargs):
                if Path(p) == eio_mf:
                    raise OSError(errno.EIO, "simulated EIO on lstat")
                return orig_lstat(p, *args, **kwargs)

            with mock.patch.object(tp.os, "lstat", side_effect=_lstat_eio):
                self.assertEqual(
                    tp._find_pending_promotions(bdir),
                    ["20261218T000017Z-lstat-eio (unreadable-manifest)"],
                )

            # _read_regular_file_nofollow returning None -> (unreadable-manifest)
            orig_read = tp._read_regular_file_nofollow

            def _read_none_on_eio(p: Path, max_bytes: int = 4 * 1024 * 1024):
                if p == eio_mf:
                    return None
                return orig_read(p, max_bytes=max_bytes)

            with mock.patch.object(tp, "_read_regular_file_nofollow", side_effect=_read_none_on_eio):
                self.assertEqual(
                    tp._find_pending_promotions(bdir),
                    ["20261218T000017Z-lstat-eio (unreadable-manifest)"],
                )

    def test_stage5_astra7_atomic_park_patch_fsync_eio_rollback_and_sha256_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parked_dir = root / "parked"
            parked_dir.mkdir()

            with _isolated_state_dir(root, PARKED_DIR=parked_dir):
                # 1. Clean park embeds lowercase 64-hex parked_patch_sha256 verified by read_valid_parked_meta
                v1_diff = "DIFF_V1_ORIGINAL_CONTENT\n"
                v1_sha = hashlib.sha256(v1_diff.encode("utf-8")).hexdigest()
                tp.park_patch(
                    {"id": "p-atomic", "title": "v1"},
                    v1_diff,
                    "0.1.17-v1",
                    "1" * 40,
                    "error: patch failed: src/a.ts:1",
                )
                v1_patch_bytes = (parked_dir / "p-atomic.patch").read_bytes()
                v1_meta_bytes = (parked_dir / "p-atomic.json").read_bytes()
                meta_v1 = tp.read_valid_parked_meta("p-atomic")
                self.assertIsNotNone(meta_v1)
                assert meta_v1 is not None
                self.assertEqual(meta_v1.get("parked_patch_sha256"), v1_sha)

                # 2. Fault-injection A: ledger_lib._fsync_dir raises EIO AFTER .patch os.replace (call #1)
                #    Even when EIO persists during rollback, fallback fsync_file=False restores BOTH V1 files!
                with mock.patch.object(
                    tp.ledger_lib,
                    "_fsync_dir",
                    side_effect=OSError(errno.EIO, "simulated dir fsync EIO after .patch"),
                ):
                    with self.assertRaises(OSError):
                        tp.park_patch(
                            {"id": "p-atomic", "title": "v2-patch-eio"},
                            "DIFF_V2_AFTER_PATCH_EIO\n",
                            "0.1.17-v2",
                            "2" * 40,
                            "error: patch failed: src/b.ts:1",
                        )
                self.assertEqual((parked_dir / "p-atomic.patch").read_bytes(), v1_patch_bytes)
                self.assertEqual((parked_dir / "p-atomic.json").read_bytes(), v1_meta_bytes)
                restored_a = tp.read_valid_parked_meta("p-atomic")
                self.assertIsNotNone(restored_a)
                assert restored_a is not None
                self.assertEqual(restored_a["target_version"], "0.1.17-v1")

                # 3. Fault-injection B: ledger_lib._fsync_dir succeeds on call #1 (.patch) and raises EIO
                #    on call #2 (AFTER .json os.replace ALREADY wrote V2 JSON!) and on subsequent rollback fsyncs!
                orig_ledger_fsync = tp.ledger_lib._fsync_dir
                call_count = 0

                def _fail_after_json(d: Path) -> None:
                    nonlocal call_count
                    call_count += 1
                    if call_count >= 2:
                        raise OSError(errno.EIO, "simulated dir fsync EIO after .json")
                    orig_ledger_fsync(d)

                with mock.patch.object(tp.ledger_lib, "_fsync_dir", side_effect=_fail_after_json):
                    with self.assertRaises(OSError):
                        tp.park_patch(
                            {"id": "p-atomic", "title": "v3-json-eio"},
                            "DIFF_V3_AFTER_JSON_EIO\n",
                            "0.1.17-v3",
                            "3" * 40,
                            "error: patch failed: src/c.ts:1",
                        )
                self.assertGreaterEqual(call_count, 2)
                self.assertEqual((parked_dir / "p-atomic.patch").read_bytes(), v1_patch_bytes)
                self.assertEqual((parked_dir / "p-atomic.json").read_bytes(), v1_meta_bytes)
                restored_b = tp.read_valid_parked_meta("p-atomic")
                self.assertIsNotNone(restored_b)
                assert restored_b is not None
                self.assertEqual(restored_b["target_version"], "0.1.17-v1")

                # 4. Fresh park failing after .json os.replace cleans up BOTH newly created .patch and .json!
                fresh_calls = 0

                def _fail_fresh_after_json(d: Path) -> None:
                    nonlocal fresh_calls
                    fresh_calls += 1
                    if fresh_calls >= 2:
                        raise OSError(errno.EIO, "simulated fresh EIO after .json")
                    orig_ledger_fsync(d)

                with mock.patch.object(tp.ledger_lib, "_fsync_dir", side_effect=_fail_fresh_after_json):
                    with self.assertRaises(OSError):
                        tp.park_patch(
                            {"id": "p-fresh-fail", "title": "fresh"},
                            "FRESH_DIFF\n",
                            "0.1.17-fresh",
                            "4" * 40,
                            "error: patch failed: src/d.ts:1",
                        )
                self.assertFalse((parked_dir / "p-fresh-fail.patch").exists())
                self.assertFalse((parked_dir / "p-fresh-fail.json").exists())

                # 5. Symlinked .json metadata file is refused BEFORE mutating .patch
                victim_meta = root / "victim.json"
                victim_meta.write_text('{"keep": true}\n', encoding="utf-8")
                (parked_dir / "sym-meta.json").symlink_to(victim_meta)
                with self.assertRaises(OSError):
                    tp.park_patch({"id": "sym-meta"}, "diff\n", "0.1.17", "a" * 40, "err")
                self.assertEqual(victim_meta.read_text(encoding="utf-8"), '{"keep": true}\n')
                self.assertFalse((parked_dir / "sym-meta.patch").exists())

                # 6. read_valid_parked_meta rejects parked_patch_sha256 mismatch, uppercase, malformed, and symlink .patch
                (parked_dir / "p-atomic.patch").write_text("TAMPERED_PATCH_BYTES\n", encoding="utf-8")
                self.assertIsNone(tp.read_valid_parked_meta("p-atomic"))

                # Restore valid patch bytes, then tamper metadata sha formats
                (parked_dir / "p-atomic.patch").write_bytes(v1_patch_bytes)
                for bad_sha in (v1_sha.upper(), "0" * 64, "short", "", None, 123):
                    bad_meta = dict(meta_v1)
                    bad_meta["parked_patch_sha256"] = bad_sha
                    (parked_dir / "p-atomic.json").write_text(json.dumps(bad_meta), encoding="utf-8")
                    self.assertIsNone(tp.read_valid_parked_meta("p-atomic"), f"must reject sha={bad_sha!r}")

                # Legacy metadata without parked_patch_sha256 still succeeds for regular file, fails for FIFO/symlink
                legacy_meta = {k: v for k, v in meta_v1.items() if k != "parked_patch_sha256"}
                (parked_dir / "p-atomic.json").write_text(json.dumps(legacy_meta), encoding="utf-8")
                self.assertIsNotNone(tp.read_valid_parked_meta("p-atomic"))

                (parked_dir / "p-atomic.patch").unlink()
                os.mkfifo(parked_dir / "p-atomic.patch")
                self.assertIsNone(tp.read_valid_parked_meta("p-atomic"))

    def test_stage5_astra8_corrupt_index_backup_enospc_aborts_and_preserves_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(wt, {"a.txt": "hello\n"}, "init")
            idx_path = wt / ".git/index"
            corrupt_bytes = b"\x00" * 64
            idx_path.write_bytes(corrupt_bytes)
            orig_run = tp.run_cmd
            reset_calls: list[list[str]] = []

            def _track_run(cmd, **kwargs):
                if "reset" in cmd:
                    reset_calls.append(list(cmd))
                return orig_run(cmd, **kwargs)

            # 1. os.replace fails with ENOSPC -> raises SyncError, preserves original index untouched, never runs git reset!
            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp, "clean_stale_worktree_index_lock", return_value=None),
                mock.patch.object(tp, "run_cmd", side_effect=_track_run),
                mock.patch.object(
                    tp.os,
                    "replace",
                    side_effect=OSError(errno.ENOSPC, "No space left on device"),
                ),
            ):
                with self.assertRaises(tp.SyncError) as ctx:
                    tp.autostash_worktree(wt)
            self.assertIn("failed to back up corrupt git index", str(ctx.exception))
            self.assertIn("aborting recovery to preserve original index", str(ctx.exception))
            self.assertTrue(idx_path.is_file(), "original corrupt index MUST remain untouched on backup failure")
            self.assertEqual(idx_path.read_bytes(), corrupt_bytes)
            self.assertEqual(list((wt / ".git").glob("index.corrupt*")), [])
            self.assertEqual(reset_calls, [], "git reset --mixed HEAD must NOT run if index backup fails")

            # 2. _fsync_dir raises EIO after os.replace -> raises SyncError, backup preserved, never runs git reset!
            with (
                _isolated_state_dir(root / "state"),
                mock.patch.object(tp, "clean_stale_worktree_index_lock", return_value=None),
                mock.patch.object(tp, "run_cmd", side_effect=_track_run),
                mock.patch.object(
                    tp,
                    "_fsync_dir",
                    side_effect=OSError(errno.EIO, "simulated dir fsync EIO"),
                ),
            ):
                with self.assertRaises(tp.SyncError) as ctx_eio:
                    tp.autostash_worktree(wt)
            self.assertIn("failed to back up corrupt git index", str(ctx_eio.exception))
            self.assertIn("aborting recovery to preserve original index", str(ctx_eio.exception))
            baks = sorted((wt / ".git").glob("index.corrupt-*.bak"))
            self.assertEqual(len(baks), 1)
            self.assertEqual(baks[0].read_bytes(), corrupt_bytes)
            self.assertEqual(reset_calls, [], "git reset --mixed HEAD must NOT run if dir fsync fails")

    def test_stage5_deepseek_pass7_5_autofix_request_nofollow_refuses_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            reports_dir = state_dir / "autofix-reports"
            reports_dir.mkdir(parents=True)
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "autofix.json").write_text(json.dumps(ledger_lib.validate_autofix_config({})), encoding="utf-8")

            # Outside regular request file pointed to by symlinked AUTOFIX_REQUEST_FILE
            outside_req = root / "outside-request.json"
            outside_payload = ledger_lib.build_autofix_request(
                target_version="0.1.17",
                target_commit="222222222222" + "b" * 28,
                targets=[
                    {
                        "target_kind": "infra",
                        "id": "infra:extract-build-config.mjs",
                        "script": "extract-build-config.mjs",
                        "rev": "r1",
                        "failure_kind": "infra_build_script_failure",
                    }
                ],
                defer_half_patched_build=True,
            )
            outside_req.write_text(json.dumps(outside_payload), encoding="utf-8")

            sym_req = state_dir / "autofix-request.json"
            sym_req.symlink_to(outside_req)

            # 1. Direct _read_json_nofollow reads regular file, refuses symlink & FIFO
            self.assertIsInstance(tp._read_json_nofollow(outside_req), dict)
            self.assertIsNone(tp._read_json_nofollow(sym_req))
            fifo_req = state_dir / "fifo-request.json"
            os.mkfifo(fifo_req)
            self.assertIsNone(tp._read_json_nofollow(fifo_req))

            # 2. _extract_handoff_infra_script refuses symlinked handoff.request_path
            handoff_sym = tp.AutofixHandoff(
                request_path=sym_req,
                patch_ids=["p1"],
                target_ids=["p1"],
                target_version="0.1.17",
                target_commit="222222222222" + "b" * 28,
                target_kind="patch",
                failure_kind="apply_conflict",
            )
            self.assertIsNone(tp._extract_handoff_infra_script(handoff_sym))

            # Control: regular request_path IS read
            handoff_reg = tp.AutofixHandoff(
                request_path=outside_req,
                patch_ids=["p1"],
                target_ids=["p1"],
                target_version="0.1.17",
                target_commit="222222222222" + "b" * 28,
                target_kind="patch",
                failure_kind="apply_conflict",
            )
            self.assertEqual(tp._extract_handoff_infra_script(handoff_reg), "extract-build-config.mjs")

            # 3. cmd_status refuses symlinked AUTOFIX_REQUEST_FILE (pending_autofix_request is None)
            manifest = {"repo": "example/t3", "package_name": "t3code-nightly-bin", "patches": []}
            buf = io.StringIO()
            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    state_dir,
                    AUTOFIX_REQUEST_FILE=sym_req,
                    AUTOFIX_REPORTS_DIR=reports_dir,
                )
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(
                    mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "222222222222", "checks": {}})
                )
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                with redirect_stdout(buf):
                    tp.cmd_status(argparse.Namespace(json=True, check_upstream=False))
            status_payload = json.loads(buf.getvalue())
            self.assertIsNone(status_payload["pending_autofix_request"])

            # 4. _run_sync_locked backoff bypass refuses symlinked AUTOFIX_REQUEST_FILE
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("v1\n", encoding="utf-8")
            p1 = root / "p1.patch"
            p1.write_text("diff --git a/a b/a\n", encoding="utf-8")
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            sync_manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(root / "repo"),
                "worktree_dir": str(root / "wt"),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "p1", "kind": "patch", "path": str(p1), "enabled": True}],
            }
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REQUEST_FILE=sym_req)
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=sync_manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "inspect_installed_asar",
                        return_value={"commitHash": "222222222222" + "b" * 28, "checks": {"p1": {"applied": False}}},
                    )
                )
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "get_autofix_eligible_targets",
                        side_effect=AssertionError("must NOT evaluate targets from symlinked AUTOFIX_REQUEST_FILE"),
                    )
                )
                tp._write_last_error_state(
                    "patch apply failed",
                    target_kind="patch",
                    failure_kind="apply_conflict",
                )
                s_args = argparse.Namespace(
                    on_update=True, force=False, skip_tests=True, no_notify=True, auto_install=False, no_heal=False
                )
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(tp._run_sync_locked(s_args), 0)

            # 5. cmd_sync handoff launch refuses symlinked pending_handoff.request_path (request_id is None)
            captured_wait_kwargs: dict[str, Any] = {}

            def _fake_wait(**kwargs):
                captured_wait_kwargs.update(kwargs)
                return 0

            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REQUEST_FILE=sym_req)
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=object()))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "_run_sync_locked", side_effect=handoff_sym))
                es.enter_context(mock.patch.object(tp, "launch_autofix_service", return_value=(True, "")))
                es.enter_context(mock.patch.object(tp, "_wait_for_autofix_service_and_pass2", side_effect=_fake_wait))
                sync_args = argparse.Namespace(
                    on_update=False, force=False, skip_tests=True, no_notify=True,
                    auto_install=False, wait=True, no_heal=False,
                )
                with redirect_stdout(io.StringIO()):
                    rc_sync = tp.cmd_sync(sync_args)
            self.assertEqual(rc_sync, 0)
            self.assertIsNone(
                captured_wait_kwargs.get("request_id"),
                "cmd_sync must NOT read request_id from symlinked handoff.request_path",
            )

            # 6. cmd_update refuses symlinked AUTOFIX_REQUEST_FILE (ignores defer_half_patched_build=True)
            outside_patch_req = root / "outside-patch-defer.json"
            outside_patch_req.write_text(
                json.dumps({"target_kind": "patch", "defer_half_patched_build": True, "targets": []}),
                encoding="utf-8",
            )
            sym_upd_req = state_dir / "autofix-request-upd.json"
            sym_upd_req.symlink_to(outside_patch_req)
            fake_lock = object()

            def _fake_urlopen(*_a: Any, **_kw: Any) -> io.BytesIO:
                return io.BytesIO(json.dumps({"results": [{"Version": "0.1.17-1"}]}).encode("utf-8"))

            upd_args = argparse.Namespace(
                no_wait=False, no_harnesses=True, no_heal=False, force=False, skip_tests=True,
                backend=None, healer_chain=None, reviewer_chain=None,
            )
            with ExitStack() as es:
                _patch_state_dir(
                    es,
                    state_dir,
                    AUTOFIX_REQUEST_FILE=sym_upd_req,
                    AUTOFIX_REPORTS_DIR=reports_dir,
                )
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp.urllib.request, "urlopen", side_effect=_fake_urlopen))
                es.enter_context(mock.patch.object(tp, "_check_update_already_synced", return_value=(False, [])))
                m_upd_sync = es.enter_context(mock.patch.object(tp, "cmd_sync", return_value=tp.EXIT_HEALING))
                es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=1))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_upd = tp.cmd_update(upd_args)
            self.assertEqual(rc_upd, 1)
            self.assertEqual(
                m_upd_sync.call_count,
                1,
                "cmd_update must NOT read defer_half_patched_build=True from symlinked AUTOFIX_REQUEST_FILE",
            )


class TestStage6PendingPromotionAdviceAndSymlinkParity(unittest.TestCase):
    def test_stage6_opus_f1_unfinished_blocker_names_exact_id_never_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            backups_dir = state_dir / "autofix-backups"
            backups_dir.mkdir(parents=True)

            # Older unfinished pending backup sits behind a newer committed backup.
            old_pending = backups_dir / "b-old-pending"
            old_pending.mkdir()
            (old_pending / "backup-manifest.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")

            newer_committed = backups_dir / "z-new-committed"
            newer_committed.mkdir()
            (newer_committed / "backup-manifest.json").write_text(json.dumps({"status": "committed"}), encoding="utf-8")

            sent_alerts: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_alerts.append((title, body, urgency))

            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                self.assertEqual(tp._find_pending_promotions(), ["b-old-pending"])
                with self.assertRaises(tp.SyncError) as ctx:
                    tp._assert_no_pending_promotions(no_notify=False)

            err_msg = str(ctx.exception)
            self.assertEqual(ctx.exception.failure_kind, "pending_torn_promotion")
            self.assertIn("b-old-pending", err_msg)
            self.assertIn("t3-patches autofix-rollback b-old-pending", err_msg)
            self.assertIn("t3-patches heal", err_msg)
            self.assertNotIn("--latest", err_msg)
            self.assertNotIn("z-new-committed", err_msg)

            self.assertEqual(len(sent_alerts), 1)
            title, body, urgency = sent_alerts[0]
            self.assertEqual(urgency, "critical")
            self.assertIn("b-old-pending", body)
            self.assertIn("t3-patches autofix-rollback b-old-pending", body)
            self.assertIn("t3-patches heal", body)
            self.assertNotIn("--latest", title)
            self.assertNotIn("--latest", body)
            self.assertNotIn("z-new-committed", body)

            # Multiple unfinished backups (pending + rolling_back): names all, recommends newest unfinished ID.
            newer_rb = backups_dir / "c-newer-rolling-back"
            newer_rb.mkdir()
            (newer_rb / "backup-manifest.json").write_text(json.dumps({"status": "rolling_back"}), encoding="utf-8")
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_dir, NOTIFIED_FILE=state_dir / "last-notified-2.json"),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                self.assertEqual(tp._find_pending_promotions(), ["c-newer-rolling-back", "b-old-pending"])
                with self.assertRaises(tp.SyncError) as ctx_multi:
                    tp._assert_no_pending_promotions(no_notify=False)
            multi_msg = str(ctx_multi.exception)
            self.assertIn("c-newer-rolling-back", multi_msg)
            self.assertIn("b-old-pending", multi_msg)
            self.assertIn("t3-patches autofix-rollback c-newer-rolling-back", multi_msg)
            self.assertNotIn("--latest", multi_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn("c-newer-rolling-back", sent_alerts[0][1])
            self.assertIn("b-old-pending", sent_alerts[0][1])
            self.assertIn("t3-patches autofix-rollback c-newer-rolling-back", sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

    def test_stage6_opus_f1_corrupt_blocker_advises_quarantine_never_latest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            backups_dir = state_dir / "autofix-backups"
            backups_dir.mkdir(parents=True)

            # Corrupt manifest alongside a newer healthy committed backup.
            corrupt_dir = backups_dir / "b-old-corrupt"
            corrupt_dir.mkdir()
            (corrupt_dir / "backup-manifest.json").write_text("{truncated-json", encoding="utf-8")

            newer_committed = backups_dir / "z-new-committed"
            newer_committed.mkdir()
            (newer_committed / "backup-manifest.json").write_text(json.dumps({"status": "committed"}), encoding="utf-8")

            sent_alerts: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_alerts.append((title, body, urgency))

            with (
                _isolated_state_dir(state_dir, NOTIFIED_FILE=state_dir / "last-notified-corrupt.json"),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                self.assertEqual(tp._find_pending_promotions(), ["b-old-corrupt (corrupt-manifest)"])
                with self.assertRaises(tp.SyncError) as ctx:
                    tp._assert_no_pending_promotions(no_notify=False)

            expected_quarantine_cmd = (
                "mkdir -p ~/.local/state/t3-patches/autofix-backups-quarantine && "
                "mv ~/.local/state/t3-patches/autofix-backups/<entry> "
                "~/.local/state/t3-patches/autofix-backups-quarantine/"
            )
            err_msg = str(ctx.exception)
            self.assertEqual(ctx.exception.failure_kind, "pending_torn_promotion")
            self.assertIn("b-old-corrupt (corrupt-manifest)", err_msg)
            self.assertIn("~/.local/state/t3-patches/autofix-backups/", err_msg)
            self.assertIn("~/.local/state/t3-patches/autofix-backups-quarantine/", err_msg)
            self.assertIn(f"`{expected_quarantine_cmd}`", err_msg)
            self.assertIn("t3-patches sync", err_msg)
            self.assertNotIn("--latest", err_msg)
            self.assertNotIn("autofix-rollback", err_msg)
            self.assertNotIn("z-new-committed", err_msg)

            self.assertEqual(len(sent_alerts), 1)
            title, body, urgency = sent_alerts[0]
            self.assertEqual(urgency, "critical")
            self.assertIn("b-old-corrupt (corrupt-manifest)", body)
            self.assertIn("~/.local/state/t3-patches/autofix-backups/", body)
            self.assertIn("~/.local/state/t3-patches/autofix-backups-quarantine/", body)
            self.assertIn(expected_quarantine_cmd, body)
            self.assertIn("t3-patches sync", body)
            self.assertNotIn("--latest", title)
            self.assertNotIn("--latest", body)
            self.assertNotIn("autofix-rollback", body)

            # Mixed corrupt + unfinished: still advises quarantine FIRST, names both blockers, never --latest.
            old_pending = backups_dir / "b-old-pending"
            old_pending.mkdir()
            (old_pending / "backup-manifest.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_dir, NOTIFIED_FILE=state_dir / "last-notified-mixed.json"),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_mix:
                    tp._assert_no_pending_promotions(no_notify=False)
            mix_msg = str(ctx_mix.exception)
            self.assertIn("b-old-corrupt (corrupt-manifest)", mix_msg)
            self.assertIn("b-old-pending", mix_msg)
            self.assertIn("~/.local/state/t3-patches/autofix-backups-quarantine/", mix_msg)
            self.assertIn(f"`{expected_quarantine_cmd}`", mix_msg)
            self.assertIn("t3-patches autofix-rollback b-old-pending", mix_msg)
            self.assertNotIn("--latest", mix_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn("b-old-corrupt (corrupt-manifest)", sent_alerts[0][1])
            self.assertIn("b-old-pending", sent_alerts[0][1])
            self.assertIn("~/.local/state/t3-patches/autofix-backups-quarantine/", sent_alerts[0][1])
            self.assertIn(expected_quarantine_cmd, sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

            # Root-level marker (<invalid-backups-dir:...>) instructs fixing/replacing autofix-backups itself, never per-entry mv or --latest.
            state_sym = root / "state-sym"
            state_sym.mkdir()
            real_target = root / "real-backups"
            real_target.mkdir()
            (state_sym / "autofix-backups").symlink_to(real_target)
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_sym, NOTIFIED_FILE=state_sym / "last-notified-root.json"),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_root:
                    tp._assert_no_pending_promotions(no_notify=False)
            root_msg = str(ctx_root.exception)
            self.assertIn("<invalid-backups-dir:autofix-backups>", root_msg)
            self.assertIn("~/.local/state/t3-patches/autofix-backups", root_msg)
            self.assertIn("itself", root_msg)
            self.assertNotIn("autofix-backups/<entry>", root_msg)
            self.assertNotIn("autofix-backups-quarantine/", root_msg)
            self.assertNotIn("--latest", root_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn("<invalid-backups-dir:autofix-backups>", sent_alerts[0][1])
            self.assertIn("~/.local/state/t3-patches/autofix-backups", sent_alerts[0][1])
            self.assertNotIn("autofix-backups/<entry>", sent_alerts[0][1])
            self.assertNotIn("autofix-backups-quarantine/", sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

    def test_stage6_opus_f2_symlinked_backup_dir_blocks_and_matches_ledger_lib(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            backups_dir = state_dir / "autofix-backups"
            backups_dir.mkdir(parents=True)

            # Regular non-directory file inside autofix-backups/ is still skipped (parity with ledger_lib).
            (backups_dir / "README.txt").write_text("note\n", encoding="utf-8")

            # Outside directory containing a pending manifest, symlinked into autofix-backups/.
            outside_pending = root / "outside-pending-dir"
            outside_pending.mkdir()
            (outside_pending / "backup-manifest.json").write_text(
                json.dumps({"status": "pending"}), encoding="utf-8"
            )
            (backups_dir / "20261218T020000Z-sym-pending").symlink_to(outside_pending)

            # Broken symlink inside autofix-backups/ also fails closed as invalid-backup-dir.
            (backups_dir / "20261218T010000Z-sym-broken").symlink_to(root / "does-not-exist")

            expected = [
                "20261218T020000Z-sym-pending (invalid-backup-dir)",
                "20261218T010000Z-sym-broken (invalid-backup-dir)",
            ]
            sent_alerts: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_alerts.append((title, body, urgency))

            with (
                _isolated_state_dir(state_dir, NOTIFIED_FILE=state_dir / "last-notified-sym.json"),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                tp_found = tp._find_pending_promotions()
                ledger_found = ledger_lib.has_pending_promotions(backups_dir)
                self.assertEqual(tp_found, expected)
                self.assertEqual(tp_found, ledger_found)

                with self.assertRaises(tp.SyncError) as ctx:
                    tp._assert_no_pending_promotions(no_notify=False)

            err_msg = str(ctx.exception)
            expected_quarantine_cmd = (
                "mkdir -p ~/.local/state/t3-patches/autofix-backups-quarantine && "
                "mv ~/.local/state/t3-patches/autofix-backups/<entry> "
                "~/.local/state/t3-patches/autofix-backups-quarantine/"
            )
            self.assertEqual(ctx.exception.failure_kind, "pending_torn_promotion")
            self.assertIn("20261218T020000Z-sym-pending (invalid-backup-dir)", err_msg)
            self.assertIn("~/.local/state/t3-patches/autofix-backups-quarantine/", err_msg)
            self.assertIn(f"`{expected_quarantine_cmd}`", err_msg)
            self.assertNotIn("--latest", err_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertEqual(sent_alerts[0][2], "critical")
            self.assertIn("20261218T020000Z-sym-pending (invalid-backup-dir)", sent_alerts[0][1])
            self.assertIn(expected_quarantine_cmd, sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])


class TestStage10OpusR7Fixes(unittest.TestCase):
    def test_opus_r7_2_state_dir_isolation_never_touches_live_applying_flag(self) -> None:
        live_state_dir = tp.STATE_DIR
        live_state_res = live_state_dir.expanduser().resolve(strict=False)
        live_flag = tp.APPLYING_FLAG
        live_flag_before = live_flag.exists()
        live_mtime_before = live_state_dir.stat().st_mtime_ns if live_state_dir.exists() else None

        # 1. Every Path module global in t3-patches derived from STATE_DIR must be covered by _state_dir_paths!
        discovered_state_attrs = sorted(
            name
            for name, val in vars(tp).items()
            if isinstance(val, Path)
            and (
                val.expanduser().resolve(strict=False) == live_state_res
                or val.expanduser().resolve(strict=False).is_relative_to(live_state_res)
            )
        )
        self.assertGreaterEqual(len(discovered_state_attrs), 15)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outer_live = root / "simulated-live-state"
            outer_live.mkdir()
            outer_flag = outer_live / "applying.flag"
            outer_flag.write_text("sentinel-live-do-not-touch\n", encoding="utf-8")
            outer_res = outer_live.resolve()

            inner_state = root / "isolated-state"
            inner_state.mkdir()
            inner_res = inner_state.resolve()

            with _isolated_state_dir(inner_state) as patched_paths:
                self.assertEqual(
                    set(discovered_state_attrs),
                    set(patched_paths.keys()),
                    "every tp STATE_DIR-derived Path global must be isolated by _patch_state_dir",
                )
                for attr in discovered_state_attrs:
                    val_res = getattr(tp, attr).resolve(strict=False)
                    self.assertTrue(
                        val_res == inner_res or val_res.is_relative_to(inner_res),
                        f"tp.{attr} ({val_res}) escaped isolated state_dir ({inner_res})",
                    )

            # 2. Verify autostash_worktree and _run_sync_locked patch-apply loop never create/remove live or outer applying.flag
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            _git_init_commit(wt, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            p1_file = root / "p1.patch"
            p1_file.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p1",
                        "kind": "patch",
                        "path": str(p1_file),
                        "title": "p1",
                        "enabled": True,
                        "verify_needles": [],
                        "test_cmds": [],
                    }
                ],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=True, wait=False,
            )

            touched_forbidden: list[tuple[str, str]] = []
            seen_inner_flag_ops: list[str] = []
            orig_write_text = Path.write_text
            orig_unlink = Path.unlink

            def _check_path(op: str, p: Path) -> None:
                p_res = p.expanduser().resolve(strict=False)
                if p_res == live_state_res or p_res.is_relative_to(live_state_res):
                    touched_forbidden.append((op, str(p)))
                if p_res == outer_res or p_res.is_relative_to(outer_res):
                    touched_forbidden.append((op, str(p)))
                if p_res == (inner_state / "applying.flag").resolve(strict=False):
                    seen_inner_flag_ops.append(op)

            def _spy_write_text(self_path: Path, data: str, *a: Any, **kw: Any) -> int:
                _check_path("write_text", self_path)
                return orig_write_text(self_path, data, *a, **kw)

            def _spy_unlink(self_path: Path, *a: Any, **kw: Any) -> None:
                _check_path("unlink", self_path)
                return orig_unlink(self_path, *a, **kw)

            with ExitStack() as es:
                # Outer simulated "live" state dir with a sentinel applying.flag, overridden by _patch_state_dir(inner_state)
                _patch_state_dir(es, outer_live)
                _patch_state_dir(es, inner_state)
                es.enter_context(mock.patch.object(Path, "write_text", _spy_write_text))
                es.enter_context(mock.patch.object(Path, "unlink", _spy_unlink))

                # 2a. Clean autostash_worktree unlinks inner applying.flag only
                with redirect_stdout(io.StringIO()):
                    self.assertIsNone(tp.autostash_worktree(wt))

                # 2b. Dirty autostash_worktree with inner applying.flag consumes inner flag, preserves outer sentinel
                (inner_state / "applying.flag").write_text("inner-in-progress\n", encoding="utf-8")
                (wt / "apps/server/src/a.ts").write_text("export const a = 99;\n", encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    stash_msg = tp.autostash_worktree(wt)
                self.assertIsNotNone(stash_msg)
                assert stash_msg is not None
                self.assertTrue(stash_msg.startswith("t3-patch-aborted-apply-"))
                self.assertFalse((inner_state / "applying.flag").exists())

                # 2c. _run_sync_locked writes and cleans inner applying.flag across patch apply
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "inspect_installed_asar",
                        return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}},
                    )
                )
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", side_effect=RuntimeError("APPLIED_CLEAN")))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError, "APPLIED_CLEAN"):
                        tp._run_sync_locked(args)

            self.assertEqual(touched_forbidden, [], f"test touched live/outer state paths: {touched_forbidden}")
            self.assertIn("write_text", seen_inner_flag_ops)
            self.assertIn("unlink", seen_inner_flag_ops)
            self.assertEqual(
                outer_flag.read_text(encoding="utf-8"),
                "sentinel-live-do-not-touch\n",
                "simulated live applying.flag must NEVER be removed or modified",
            )
            self.assertFalse((inner_state / "applying.flag").exists())

        self.assertEqual(live_flag.exists(), live_flag_before)
        if live_mtime_before is not None:
            self.assertEqual(live_state_dir.stat().st_mtime_ns, live_mtime_before)

    def test_opus_r7_5_assert_no_pending_promotions_root_vs_entry_quarantine_advice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sent_alerts: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_alerts.append((title, body, urgency))

            # 1. Symlinked autofix-backups root (<invalid-backups-dir:autofix-backups>)
            state_sym = root / "state-sym"
            state_sym.mkdir()
            real_target = root / "target-dir"
            real_target.mkdir()
            (state_sym / "autofix-backups").symlink_to(real_target)
            with (
                _isolated_state_dir(state_sym),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_sym:
                    tp._assert_no_pending_promotions(no_notify=False)
            sym_msg = str(ctx_sym.exception)
            self.assertEqual(ctx_sym.exception.failure_kind, "pending_torn_promotion")
            self.assertIn("<invalid-backups-dir:autofix-backups>", sym_msg)
            self.assertIn("inspect live files", sym_msg)
            self.assertIn("`~/.local/state/t3-patches/autofix-backups` itself", sym_msg)
            self.assertIn("symlink", sym_msg)
            self.assertIn("permissions", sym_msg)
            self.assertIn("t3-patches sync", sym_msg)
            self.assertNotIn("autofix-backups/<entry>", sym_msg)
            self.assertNotIn("autofix-backups-quarantine/", sym_msg)
            self.assertNotIn("autofix-rollback", sym_msg)
            self.assertNotIn("--latest", sym_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertEqual(sent_alerts[0][2], "critical")
            self.assertIn("<invalid-backups-dir:autofix-backups>", sent_alerts[0][1])
            self.assertIn("~/.local/state/t3-patches/autofix-backups itself", sent_alerts[0][1])
            self.assertNotIn("autofix-backups/<entry>", sent_alerts[0][1])
            self.assertNotIn("autofix-backups-quarantine/", sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

            # 2. Regular file autofix-backups root (<invalid-backups-dir:autofix-backups>)
            state_file = root / "state-file"
            state_file.mkdir()
            (state_file / "autofix-backups").write_text("not-a-directory\n", encoding="utf-8")
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_file),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_file:
                    tp._assert_no_pending_promotions(no_notify=False)
            file_msg = str(ctx_file.exception)
            self.assertIn("<invalid-backups-dir:autofix-backups>", file_msg)
            self.assertIn("`~/.local/state/t3-patches/autofix-backups` itself", file_msg)
            self.assertNotIn("autofix-backups/<entry>", file_msg)
            self.assertNotIn("autofix-backups-quarantine/", file_msg)
            self.assertNotIn("--latest", file_msg)

            # 3. Unreadable autofix-backups root (<unreadable-backups-dir:13>)
            state_unreadable = root / "state-unreadable"
            (state_unreadable / "autofix-backups").mkdir(parents=True)
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_unreadable),
                mock.patch.object(Path, "iterdir", side_effect=PermissionError(errno.EACCES, "Permission denied")),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_unr:
                    tp._assert_no_pending_promotions(no_notify=False)
            unr_msg = str(ctx_unr.exception)
            self.assertIn(f"<unreadable-backups-dir:{errno.EACCES}>", unr_msg)
            self.assertIn("`~/.local/state/t3-patches/autofix-backups` itself", unr_msg)
            self.assertIn("permissions", unr_msg)
            self.assertNotIn("autofix-backups/<entry>", unr_msg)
            self.assertNotIn("autofix-backups-quarantine/", unr_msg)
            self.assertNotIn("--latest", unr_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn(f"<unreadable-backups-dir:{errno.EACCES}>", sent_alerts[0][1])
            self.assertIn("~/.local/state/t3-patches/autofix-backups itself", sent_alerts[0][1])
            self.assertNotIn("autofix-backups/<entry>", sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

            # 4. Combined root blocker + entry corrupt + unfinished ID mentions ALL three cleanly, never --latest
            state_combo = root / "state-combo"
            state_combo.mkdir()
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_combo),
                mock.patch.object(
                    tp,
                    "_find_pending_promotions",
                    return_value=[
                        f"<unreadable-backups-dir:{errno.EACCES}>",
                        "b-corrupt (corrupt-manifest)",
                        "b-unfinished",
                    ],
                ),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_combo:
                    tp._assert_no_pending_promotions(no_notify=False)
            expected_quarantine_cmd = (
                "mkdir -p ~/.local/state/t3-patches/autofix-backups-quarantine && "
                "mv ~/.local/state/t3-patches/autofix-backups/<entry> "
                "~/.local/state/t3-patches/autofix-backups-quarantine/"
            )
            combo_msg = str(ctx_combo.exception)
            self.assertIn(f"<unreadable-backups-dir:{errno.EACCES}>", combo_msg)
            self.assertIn("`~/.local/state/t3-patches/autofix-backups` itself", combo_msg)
            self.assertIn("b-corrupt (corrupt-manifest)", combo_msg)
            self.assertIn(f"`{expected_quarantine_cmd}`", combo_msg)
            self.assertIn("b-unfinished", combo_msg)
            self.assertIn("t3-patches autofix-rollback b-unfinished", combo_msg)
            self.assertNotIn("--latest", combo_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn(f"<unreadable-backups-dir:{errno.EACCES}>", sent_alerts[0][1])
            self.assertIn("b-corrupt (corrupt-manifest)", sent_alerts[0][1])
            self.assertIn(expected_quarantine_cmd, sent_alerts[0][1])
            self.assertIn("b-unfinished", sent_alerts[0][1])
            self.assertIn("t3-patches autofix-rollback b-unfinished", sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])

            # 5. Per-backup corrupt entry ONLY preserves mkdir -p + mv autofix-backups/<entry> -> autofix-backups-quarantine/
            state_entry = root / "state-entry"
            bad_entry = state_entry / "autofix-backups" / "20261218T030000Z-corrupt"
            bad_entry.mkdir(parents=True)
            (bad_entry / "backup-manifest.json").write_text("{broken", encoding="utf-8")
            sent_alerts.clear()
            with (
                _isolated_state_dir(state_entry),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
            ):
                with self.assertRaises(tp.SyncError) as ctx_ent:
                    tp._assert_no_pending_promotions(no_notify=False)
            ent_msg = str(ctx_ent.exception)
            self.assertIn("20261218T030000Z-corrupt (corrupt-manifest)", ent_msg)
            self.assertIn(f"`{expected_quarantine_cmd}`", ent_msg)
            self.assertNotIn("autofix-rollback", ent_msg)
            self.assertNotIn("--latest", ent_msg)
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn(expected_quarantine_cmd, sent_alerts[0][1])
            self.assertNotIn("--latest", sent_alerts[0][1])


class TestStage11OpusR8Fixes(unittest.TestCase):
    def test_opus_r8_6_per_entry_quarantine_hints_include_mkdir_p(self) -> None:
        """Every per-entry quarantine hint in SyncError + notify body creates the quarantine dir first."""
        expected_cmd = (
            "mkdir -p ~/.local/state/t3-patches/autofix-backups-quarantine && "
            "mv ~/.local/state/t3-patches/autofix-backups/<entry> "
            "~/.local/state/t3-patches/autofix-backups-quarantine/"
        )
        per_entry_cases = [
            ("entry-only", ["20261218T040000Z-corrupt (corrupt-manifest)"]),
            ("entry-and-unfinished", ["20261218T040000Z-corrupt (corrupt-manifest)", "20261218T050000Z-pending"]),
            ("root-and-entry", ["<invalid-backups-dir:autofix-backups>", "20261218T040000Z-corrupt (corrupt-manifest)"]),
            (
                "root-entry-and-unfinished",
                [
                    f"<unreadable-backups-dir:{errno.EACCES}>",
                    "20261218T040000Z-corrupt (corrupt-manifest)",
                    "20261218T050000Z-pending",
                ],
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for label, blockers in per_entry_cases:
                with self.subTest(case=label):
                    state_dir = root / f"state-{label}"
                    state_dir.mkdir()
                    sent_alerts: list[tuple[str, str, str]] = []

                    def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                        sent_alerts.append((title, body, urgency))

                    with (
                        _isolated_state_dir(state_dir),
                        mock.patch.object(tp, "_find_pending_promotions", return_value=blockers),
                        mock.patch.object(tp, "notify", side_effect=_rec_notify),
                    ):
                        with self.assertRaises(tp.SyncError) as ctx:
                            tp._assert_no_pending_promotions(no_notify=False)

                    err_msg = str(ctx.exception)
                    self.assertIn(f"`{expected_cmd}`", err_msg)
                    self.assertNotIn("via `mv ", err_msg)
                    self.assertEqual(len(sent_alerts), 1)
                    notify_body = sent_alerts[0][1]
                    self.assertEqual(sent_alerts[0][2], "critical")
                    self.assertIn(expected_cmd, notify_body)
                    self.assertNotIn("via mv ", notify_body)

            # Control: root-only blocker never prints per-entry mkdir -p / quarantine mv guidance.
            state_root_only = root / "state-root-only"
            state_root_only.mkdir()
            root_alerts: list[tuple[str, str, str]] = []
            with (
                _isolated_state_dir(state_root_only),
                mock.patch.object(
                    tp,
                    "_find_pending_promotions",
                    return_value=["<invalid-backups-dir:autofix-backups>"],
                ),
                mock.patch.object(
                    tp,
                    "notify",
                    side_effect=lambda title, body, urgency="normal": root_alerts.append((title, body, urgency)),
                ),
            ):
                with self.assertRaises(tp.SyncError) as ctx_root:
                    tp._assert_no_pending_promotions(no_notify=False)
            self.assertNotIn("mkdir -p", str(ctx_root.exception))
            self.assertNotIn("autofix-backups-quarantine", str(ctx_root.exception))
            self.assertEqual(len(root_alerts), 1)
            self.assertNotIn("mkdir -p", root_alerts[0][1])
            self.assertNotIn("autofix-backups-quarantine", root_alerts[0][1])


class TestStage12OpusR9ScannerParityAndPrune(unittest.TestCase):
    def test_opus_r9_scanner_parity_unreadable_backup_dir_and_chmod_000(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "backups"
            bdir.mkdir()
            c1 = bdir / "20261218T000001Z-child"
            c1.mkdir()
            mf = c1 / "backup-manifest.json"
            mf.write_text(json.dumps({"status": "committed"}), encoding="utf-8")

            # 1. os.lstat(child) OSError -> BOTH scanners report (unreadable-backup-dir)
            orig_lstat = os.lstat

            def _eio_on_child(p, *args, **kwargs):
                if Path(p) == c1:
                    raise OSError(errno.EIO, "simulated child lstat EIO")
                return orig_lstat(p, *args, **kwargs)

            with (
                mock.patch.object(tp.os, "lstat", side_effect=_eio_on_child),
                mock.patch.object(ledger_lib.os, "lstat", side_effect=_eio_on_child),
            ):
                self.assertEqual(tp._find_pending_promotions(bdir), [f"{c1.name} (unreadable-backup-dir)"])
                self.assertEqual(ledger_lib.has_pending_promotions(bdir), [f"{c1.name} (unreadable-backup-dir)"])

            # 2. os.lstat(mf) OSError -> BOTH scanners report (unreadable-manifest)
            def _eio_on_mf(p, *args, **kwargs):
                if Path(p) == mf:
                    raise OSError(errno.EIO, "simulated mf lstat EIO")
                return orig_lstat(p, *args, **kwargs)

            with (
                mock.patch.object(tp.os, "lstat", side_effect=_eio_on_mf),
                mock.patch.object(ledger_lib.os, "lstat", side_effect=_eio_on_mf),
            ):
                self.assertEqual(tp._find_pending_promotions(bdir), [f"{c1.name} (unreadable-manifest)"])
                self.assertEqual(ledger_lib.has_pending_promotions(bdir), [f"{c1.name} (unreadable-manifest)"])

            # 3. Real filesystem chmod parity (non-root): chmod 000 child, chmod 444 backups root, chmod 000 backups root
            if os.geteuid() != 0:
                c1.chmod(0o000)
                try:
                    tp_c0 = tp._find_pending_promotions(bdir)
                    ll_c0 = ledger_lib.has_pending_promotions(bdir)
                    self.assertEqual(tp_c0, [f"{c1.name} (unreadable-manifest)"])
                    self.assertEqual(ll_c0, tp_c0)
                finally:
                    c1.chmod(0o700)

                bdir.chmod(0o444)
                try:
                    tp_r444 = tp._find_pending_promotions(bdir)
                    ll_r444 = ledger_lib.has_pending_promotions(bdir)
                    self.assertEqual(tp_r444, [f"{c1.name} (unreadable-backup-dir)"])
                    self.assertEqual(ll_r444, tp_r444)
                finally:
                    bdir.chmod(0o700)

                bdir.chmod(0o000)
                try:
                    tp_r0 = tp._find_pending_promotions(bdir)
                    ll_r0 = ledger_lib.has_pending_promotions(bdir)
                    self.assertEqual(tp_r0, [f"<unreadable-backups-dir:{errno.EACCES}>"])
                    self.assertEqual(ll_r0, tp_r0)
                finally:
                    bdir.chmod(0o700)

    def test_opus_r9_ledger_prune_stamps_corrupt_at_and_evicts_after_retention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lp = root / "ledger.json"
            cfg = ledger_lib.validate_autofix_config({"ledger_retention_days": 10})
            t0 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=timezone.utc)

            led = ledger_lib.AutofixLedger(lp, cfg)
            led.data["entries"] = {
                "k-corrupt": {"status": "failed", "updated_at": "bad", "started_at": ""},
                "k-old-start": {
                    "status": "failed",
                    "updated_at": "bad",
                    "started_at": (t0 - timedelta(days=15)).isoformat(),
                },
            }
            led.data["runs"] = [
                {"at": "bad-ts", "llm_patch_attempts": 1, "forced": False, "dry_run": False},
                {"at": None, "llm_patch_attempts": 1, "forced": False, "dry_run": False},
                {"at": "", "llm_patch_attempts": 1, "forced": False, "dry_run": False},
                {"llm_patch_attempts": 1, "forced": False, "dry_run": False},
            ]
            led.prune(now=t0)
            self.assertNotIn("k-old-start", led.data["entries"])
            self.assertEqual(led.data["entries"]["k-corrupt"]["updated_at"], t0.isoformat())
            self.assertEqual([r["at"] for r in led.data["runs"]], [t0.isoformat()] * 4)
            self.assertFalse(led.check_circuit_breaker(now=t0 + timedelta(hours=23))[0])
            self.assertTrue(led.check_circuit_breaker(now=t0 + timedelta(hours=25))[0])
            led.prune(now=t0 + timedelta(days=11))
            self.assertEqual(led.data["entries"], {})
            self.assertEqual(led.data["runs"], [])


class TestStage13OpusReview10PipelineHardening(unittest.TestCase):
    """Regression tests for Opus Review 10 findings #1-#3 in t3-patches & ledger_lib."""

    def test_opus_r10_t3_patches_status_and_pending_promotions_non_utf8_and_chmod_000(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            overrides_dir = cfg_dir / "overrides"
            parked_dir = state_dir / "parked"
            reports_dir = state_dir / "autofix-reports"
            backups_dir = state_dir / "autofix-backups"
            staged_dir = root / "staged-dir"
            for d in (state_dir, cfg_dir, overrides_dir, parked_dir, reports_dir, backups_dir, staged_dir):
                d.mkdir(parents=True)

            af_cfg = ledger_lib.validate_autofix_config({})
            (cfg_dir / "autofix.json").write_text(json.dumps(af_cfg), encoding="utf-8")
            (reports_dir / "latest.json").write_text(json.dumps({"overall_status": "healed"}), encoding="utf-8")
            (overrides_dir / "pr-1.patch").write_text("diff\n", encoding="utf-8")
            (overrides_dir / "pr-1.json").write_text(json.dumps({"id": "pr-1", "for_pr_head_oid": "111"}), encoding="utf-8")
            staged_pkg = staged_dir / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst"
            staged_pkg.write_bytes(b"pkg")
            (state_dir / "staged.json").write_text(
                json.dumps({"upstream_version": "0.1.17", "pkg_path": str(staged_pkg), "pkgrel": 2}),
                encoding="utf-8",
            )
            manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "pr-1", "kind": "pr", "pr": 1, "title": "t\ud800", "enabled": True}],
            }

            # 1. chmod 000 overrides, parked, reports, and staged dir must NOT crash tp.cmd_status()
            if os.geteuid() != 0:
                overrides_dir.chmod(0o000)
                parked_dir.chmod(0o000)
                reports_dir.chmod(0o000)
                staged_dir.chmod(0o000)
                try:
                    self.assertIsNone(tp.read_json_if_exists(reports_dir / "latest.json"))
                    buf = io.StringIO()
                    with ExitStack() as es:
                        _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, PARKED_DIR=parked_dir)
                        es.enter_context(mock.patch.object(tp, "CONFIG_DIR", cfg_dir))
                        es.enter_context(mock.patch.object(tp, "OVERRIDES_DIR", overrides_dir))
                        es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                        es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                        es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                        es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "abc", "checks": {"pr-1": {"applied": True, "stamped": True}}}))
                        es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                        es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                        with redirect_stdout(buf):
                            rc = tp.cmd_status(argparse.Namespace(json=True, check_upstream=False))
                    self.assertEqual(rc, 0)
                    st_json = json.loads(buf.getvalue())
                    self.assertEqual(st_json["active_overrides"], {})
                    self.assertEqual(st_json["parked"], [])
                    self.assertIsNone(st_json["latest_autofix_report"])
                    self.assertFalse(st_json["staged_ready"])
                finally:
                    overrides_dir.chmod(0o700)
                    parked_dir.chmod(0o700)
                    reports_dir.chmod(0o700)
                    staged_dir.chmod(0o700)

            # 2. cmd_status + _assert_no_pending_promotions + notify + die survive lone surrogates under utf-8, ascii, utf-16
            bad_bdir = Path(os.fsdecode(os.fsencode(backups_dir) + b"/20991231-bad\xffname"))
            bad_bdir.mkdir()
            (bad_bdir / "backup-manifest.json").write_text("{corrupt", encoding="utf-8")

            for enc in ("utf-8", "ascii", "utf-16"):
                raw_out = io.BytesIO()
                strict_out = io.TextIOWrapper(raw_out, encoding=enc, errors="strict")
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, PARKED_DIR=parked_dir)
                    es.enter_context(mock.patch.object(tp, "CONFIG_DIR", cfg_dir))
                    es.enter_context(mock.patch.object(tp, "OVERRIDES_DIR", overrides_dir))
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "abc", "checks": {"pr-1": {"applied": True, "stamped": True}}}))
                    es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                    es.enter_context(mock.patch("sys.stdout", strict_out))
                    rc_txt = tp.cmd_status(argparse.Namespace(json=False, check_upstream=False))
                strict_out.flush()
                self.assertEqual(rc_txt, 0, enc)
                self.assertIn("\\ud800", raw_out.getvalue().decode(enc, errors="replace"), enc)

                # _assert_no_pending_promotions -> notify (no notify-send) + SyncError -> die(str(exc)) under strict encoding
                raw_n_out = io.BytesIO()
                raw_n_err = io.BytesIO()
                strict_n_out = io.TextIOWrapper(raw_n_out, encoding=enc, errors="strict")
                strict_n_err = io.TextIOWrapper(raw_n_err, encoding=enc, errors="strict")
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir)
                    es.enter_context(mock.patch.object(tp.shutil, "which", return_value=None))
                    es.enter_context(mock.patch("sys.stdout", strict_n_out))
                    es.enter_context(mock.patch("sys.stderr", strict_n_err))
                    with self.assertRaises(tp.SyncError) as ctx:
                        tp._assert_no_pending_promotions(no_notify=False)
                    with self.assertRaises(SystemExit) as ex_die:
                        tp.die(str(ctx.exception))
                strict_n_out.flush()
                strict_n_err.flush()
                self.assertEqual(ex_die.exception.code, 2, enc)
                out_decoded = raw_n_out.getvalue().decode(enc, errors="replace")
                err_decoded = raw_n_err.getvalue().decode(enc, errors="replace")
                self.assertIn("20991231-bad\\udcffname", out_decoded, enc)
                self.assertIn("20991231-bad\\udcffname", err_decoded, enc)
                self.assertIn("autofix-backups-quarantine", err_decoded, enc)
                self.assertNotIn("Traceback", err_decoded, enc)
                (state_dir / "last-notified.json").unlink(missing_ok=True)

            # 3. Real `t3-patches sync` CLI subprocess under PYTHONIOENCODING=utf-16 with non-UTF-8 corrupt backup dir
            fake_home = root / "cli-home"
            lib_parent = fake_home / ".local/lib"
            lib_parent.mkdir(parents=True)
            os.symlink(LIB_DIR, lib_parent / "t3-patches-autofix")
            cli_state = fake_home / ".local/state/t3-patches"
            cli_backups = cli_state / "autofix-backups"
            cli_cfg = fake_home / ".config/t3-patches"
            cli_backups.mkdir(parents=True)
            cli_cfg.mkdir(parents=True)
            cli_bad = Path(os.fsdecode(os.fsencode(cli_backups) + b"/20991231-bad\xffname"))
            cli_bad.mkdir()
            (cli_bad / "backup-manifest.json").write_text("{corrupt", encoding="utf-8")

            env = dict(os.environ)
            env["HOME"] = str(fake_home)
            env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
            env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
            env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONIOENCODING"] = "utf-16"

            proc_sync = subprocess.run(
                [sys.executable, "-B", str(T3_PATCHES_BIN), "sync", "--no-notify"],
                env=env,
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.assertNotEqual(proc_sync.returncode, 0)
            err_cli = proc_sync.stderr.decode("utf-16")
            self.assertIn("20991231-bad\\udcffname", err_cli)
            self.assertIn("autofix-backups-quarantine", err_cli)
            self.assertNotIn("Traceback", err_cli)

    def test_opus_r10_t3_patches_get_autofix_eligible_targets_stamps_future_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            state_dir.mkdir()
            cfg_dir.mkdir()
            cfg = ledger_lib.validate_autofix_config({})
            (cfg_dir / "autofix.json").write_text(json.dumps(cfg), encoding="utf-8")
            lp = state_dir / "autofix-ledger.json"
            seed = ledger_lib.AutofixLedger(lp, cfg)
            seed.data["runs"] = [
                {"at": "2099-01-01T00:00:00+00:00", "llm_patch_attempts": 1, "forced": False, "dry_run": False}
                for _ in range(4)
            ]
            ledger_lib.write_json_atomic(lp, seed.data, fsync_file=True)

            fake_bin = root / "t3-patches-autofix"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            targets = [{"target_kind": "patch", "id": "p1", "rev": "r1"}]
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_BIN", fake_bin))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                res = tp.get_autofix_eligible_targets("a" * 40, targets)
            self.assertEqual(res, [])
            reloaded = ledger_lib.AutofixLedger(lp, cfg, read_only=True)
            self.assertFalse(reloaded.has_unbounded_timestamps())
            self.assertTrue(all(ledger_lib.parse_iso(r["at"]).year < 2099 for r in reloaded.data["runs"]))


class TestStage14OpusReview11CliAndLedgerHardening(unittest.TestCase):
    """Regression tests for Opus Review 11 findings #4-#7 in t3-patches & ledger_lib."""

    def test_opus_r11_6_7_real_cli_status_and_parked_wrong_type_json_and_surrogates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            lib_parent = fake_home / ".local/lib"
            lib_parent.mkdir(parents=True)
            os.symlink(LIB_DIR, lib_parent / "t3-patches-autofix")

            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_pacman = fake_bin / "pacman"
            fake_pacman.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"-Q\" ]; then\n"
                "  echo \"$2 0.1.17-1\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 1\n",
                encoding="utf-8",
            )
            fake_pacman.chmod(0o755)

            pkg_dir = root / "pkg-dir"
            pkg_dir.mkdir()
            inspector = pkg_dir / "inspect-asar-patches.mjs"
            inspector.write_text(
                "process.stdout.write(JSON.stringify({commitHash: 'deadbeef1234', checks: {p1: {applied: false, stamped: false}}}));\n",
                encoding="utf-8",
            )

            cfg_dir = fake_home / ".config/t3-patches"
            state_dir = fake_home / ".local/state/t3-patches"
            parked_dir = state_dir / "parked"
            reports_dir = state_dir / "autofix-reports"
            backups_dir = state_dir / "autofix-backups"
            for d in (cfg_dir, parked_dir, reports_dir, backups_dir):
                d.mkdir(parents=True)

            manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "pkg_dir": str(pkg_dir),
                "patches": [{"id": "p1", "kind": "patch", "path": str(root / "p1.patch"), "title": "Patch 1", "enabled": True}],
            }
            (cfg_dir / "patches.json").write_text(json.dumps(manifest), encoding="utf-8")
            (cfg_dir / "autofix.json").write_text(json.dumps(ledger_lib.validate_autofix_config({})), encoding="utf-8")

            staged_pkg = root / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst"
            staged_pkg.write_bytes(b"pkg")
            (parked_dir / "p1.patch").write_bytes(b"diff --git a/x b/x\n")

            def _run_tp(cli_args: list[str], *, enc_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
                env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
                env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                env["PYTHONPATH"] = str(LIB_DIR)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env["PYTHONIOENCODING"] = "utf-8:strict"
                if enc_env:
                    env.update(enc_env)
                return subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )

            # Case A: last-error as list, staged with string pkgrel, parked with int conflicts, request with int target id
            (state_dir / "last-error.json").write_text(json.dumps(["bad", "list"]), encoding="utf-8")
            (state_dir / "staged.json").write_text(
                json.dumps({"upstream_version": "0.1.17", "pkg_path": str(staged_pkg), "pkgrel": "99"}),
                encoding="utf-8",
            )
            (parked_dir / "p1.json").write_text(
                json.dumps({"id": "p1", "target_version": "0.1.17", "parked_at": 123, "conflicts": 12345}),
                encoding="utf-8",
            )
            (state_dir / "autofix-request.json").write_text(
                json.dumps(
                    {
                        "target_version": "0.1.17",
                        "target_commit": "deadbeef1234",
                        "target_kind": "patch",
                        "targets": [{"id": 42, "rev": "r1", "failure_kind": "apply_conflict"}],
                    }
                ),
                encoding="utf-8",
            )

            for enc_label, enc_extra, dec_enc in (
                ("utf8", {"PYTHONIOENCODING": "utf-8:strict"}, "utf-8"),
                ("ascii_c", {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii:strict"}, "ascii"),
                ("utf16", {"PYTHONIOENCODING": "utf-16"}, "utf-16"),
            ):
                p_st = _run_tp(["status"], enc_env=enc_extra)
                self.assertIn(p_st.returncode, (0, 1), f"Case A status {enc_label}: {p_st.stderr!r}")
                out_st = p_st.stdout.decode(dec_enc)
                err_st = p_st.stderr.decode(dec_enc, errors="replace")
                self.assertNotIn("Traceback", out_st, enc_label)
                self.assertNotIn("Traceback", err_st, enc_label)
                self.assertIn("12345", out_st, enc_label)
                self.assertIn("Queued autofix request (patch): 42", out_st, enc_label)

                p_js = _run_tp(["status", "--json"], enc_env=enc_extra)
                self.assertIn(p_js.returncode, (0, 1), f"Case A status --json {enc_label}: {p_js.stderr!r}")
                self.assertNotIn("Traceback", p_js.stderr.decode(dec_enc, errors="replace"), enc_label)
                parsed_a = json.loads(p_js.stdout.decode(dec_enc))
                self.assertIsNone(parsed_a["last_error"], enc_label)
                self.assertFalse(parsed_a["staged_ready"], enc_label)
                self.assertEqual(parsed_a["pending_autofix_request"]["targets"], ["42"], enc_label)

                p_pk = _run_tp(["parked"], enc_env=enc_extra)
                self.assertEqual(p_pk.returncode, 0, f"Case A parked {enc_label}: {p_pk.stderr!r}")
                out_pk = p_pk.stdout.decode(dec_enc)
                self.assertNotIn("Traceback", out_pk, enc_label)
                self.assertNotIn("Traceback", p_pk.stderr.decode(dec_enc, errors="replace"), enc_label)
                self.assertIn("p1", out_pk, enc_label)
                self.assertIn("12345", out_pk, enc_label)

            # Case B: last-error as string, staged with bool pkgrel, parked with list-of-int + lone-surrogate conflicts,
            #         request with non-str target_commit
            (state_dir / "last-error.json").write_text(json.dumps("unexpected-string"), encoding="utf-8")
            (state_dir / "staged.json").write_text(
                json.dumps({"upstream_version": "0.1.17", "pkg_path": str(staged_pkg), "pkgrel": True}),
                encoding="utf-8",
            )
            raw_parked_b = json.dumps(
                {
                    "id": "p1",
                    "target_version": ["0.1.17"],
                    "parked_at": "bad-ts",
                    "conflicts": [123, 456, "SURR_PLACEHOLDER"],
                }
            ).replace("SURR_PLACEHOLDER", "bad\\ud800.ts")
            (parked_dir / "p1.json").write_text(raw_parked_b, encoding="utf-8")
            (state_dir / "autofix-request.json").write_text(
                json.dumps({"target_version": "0.1.17", "target_commit": 99999, "targets": [{"id": 42}]}),
                encoding="utf-8",
            )

            for enc_label, enc_extra, dec_enc in (
                ("utf8", {"PYTHONIOENCODING": "utf-8:strict"}, "utf-8"),
                ("ascii_c", {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii:strict"}, "ascii"),
                ("utf16", {"PYTHONIOENCODING": "utf-16"}, "utf-16"),
            ):
                p_st = _run_tp(["status"], enc_env=enc_extra)
                self.assertIn(p_st.returncode, (0, 1), f"Case B status {enc_label}: {p_st.stderr!r}")
                out_st = p_st.stdout.decode(dec_enc)
                self.assertNotIn("Traceback", out_st, enc_label)
                self.assertNotIn("Traceback", p_st.stderr.decode(dec_enc, errors="replace"), enc_label)
                self.assertIn("123, 456, bad\\ud800.ts", out_st, enc_label)

                p_js = _run_tp(["status", "--json"], enc_env=enc_extra)
                self.assertIn(p_js.returncode, (0, 1), f"Case B status --json {enc_label}: {p_js.stderr!r}")
                self.assertNotIn("Traceback", p_js.stderr.decode(dec_enc, errors="replace"), enc_label)
                parsed_b = json.loads(p_js.stdout.decode(dec_enc))
                self.assertIsNone(parsed_b["last_error"], enc_label)
                self.assertFalse(parsed_b["staged_ready"], enc_label)
                self.assertIsNone(parsed_b["pending_autofix_request"], enc_label)

                p_pk = _run_tp(["parked"], enc_env=enc_extra)
                self.assertEqual(p_pk.returncode, 0, f"Case B parked {enc_label}: {p_pk.stderr!r}")
                out_pk = p_pk.stdout.decode(dec_enc)
                self.assertNotIn("Traceback", out_pk, enc_label)
                self.assertNotIn("Traceback", p_pk.stderr.decode(dec_enc, errors="replace"), enc_label)
                self.assertIn("123, 456, bad\\ud800.ts", out_pk, enc_label)

            # Case C: staged.json as list, dict/bool/str conflicts, dict last-error with wrong-type fields & surrogate
            (state_dir / "staged.json").write_text(json.dumps(["bad-staged-list"]), encoding="utf-8")
            (state_dir / "last-error.json").write_text(
                json.dumps(
                    {
                        "base_pkg": "0.1.17-1",
                        "target_kind": ["infra"],
                        "script": 456,
                        "at": 123,
                        "error": "ERR_PLACEHOLDER",
                    }
                ).replace("ERR_PLACEHOLDER", "boom\\ud800err"),
                encoding="utf-8",
            )
            for conflicts_val, expected_text in (
                ({"a": 1}, "unknown"),
                (True, "unknown"),
                ("single.ts", "single.ts"),
            ):
                (parked_dir / "p1.json").write_text(
                    json.dumps({"id": "p1", "target_version": "0.1.17", "conflicts": conflicts_val}),
                    encoding="utf-8",
                )
                p_pk_c = _run_tp(["parked"], enc_env={"PYTHONIOENCODING": "ascii:strict"})
                self.assertEqual(p_pk_c.returncode, 0)
                self.assertIn(expected_text, p_pk_c.stdout.decode("ascii"))
                self.assertNotIn("Traceback", p_pk_c.stderr.decode("ascii", errors="replace"))

                p_st_c = _run_tp(["status"], enc_env={"PYTHONIOENCODING": "ascii:strict"})
                self.assertIn(p_st_c.returncode, (0, 1))
                out_c = p_st_c.stdout.decode("ascii")
                self.assertIn("boom\\ud800err", out_c)
                self.assertNotIn("Traceback", p_st_c.stderr.decode("ascii", errors="replace"))

    def test_opus_r11_helpers_sync_staged_and_pipeline_ledger_parity(self) -> None:
        self.assertEqual(tp._safe_int(5, 0), 5)
        self.assertEqual(tp._safe_int(True, 0), 0)
        self.assertEqual(tp._safe_int("5", 0), 0)
        self.assertEqual(tp._format_str_list([1, None, "", "a"], fallback="fb"), "1, a")
        self.assertEqual(tp._format_str_list("src/a.ts", fallback="fb"), "src/a.ts")
        self.assertEqual(tp._format_str_list("", fallback="fb"), "fb")
        self.assertEqual(tp._format_str_list(42, fallback="fb"), "42")
        self.assertEqual(tp._format_str_list(True, fallback="fb"), "fb")
        self.assertEqual(tp._format_str_list({"x": 1}, fallback="fb"), "fb")
        self.assertEqual(tp._format_str_list(None, fallback="fb"), "fb")
        self.assertEqual(tp.age_str(12345), "?")
        self.assertEqual(tp.elapsed_str(["bad"]), "?")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            parked_dir = state_dir / "parked"
            pkg_dir = root / "pkgs"
            state_dir.mkdir()
            parked_dir.mkdir()
            pkg_dir.mkdir()

            # 1. read_valid_parked_meta under chmod 000 PARKED_DIR returns None
            if os.geteuid() != 0:
                (parked_dir / "p1.json").write_text(json.dumps({"id": "p1"}), encoding="utf-8")
                (parked_dir / "p1.patch").write_text("diff\n", encoding="utf-8")
                parked_dir.chmod(0o000)
                try:
                    with _isolated_state_dir(state_dir, PARKED_DIR=parked_dir):
                        self.assertIsNone(tp.read_valid_parked_meta("p1"))
                finally:
                    parked_dir.chmod(0o700)

            # 2. _installed_applied_pr_heads ignores bool/str pkgrel
            staged_file = state_dir / "staged.json"
            staged_file.write_text(
                json.dumps({"upstream_version": "0.1.17", "pkgrel": True, "pr_heads": {"p1": "deadbeef"}}),
                encoding="utf-8",
            )
            with _isolated_state_dir(state_dir, STAGED_FILE=staged_file):
                self.assertEqual(tp._installed_applied_pr_heads({}, "0.1.17-1", "0.1.17", 1), {})

            # 3. print_parked_banner & prune_old_packages survive surrogates under ascii:strict
            raw_b = io.BytesIO()
            strict_out = io.TextIOWrapper(raw_b, encoding="ascii", errors="strict")
            bad_pkg = Path(os.fsdecode(os.fsencode(pkg_dir) + b"/t3code-nightly-bin-0.1.17-1-x86_64.pkg.tar.zst"))
            bad_pkg.write_bytes(b"old")
            bad_pkg2 = Path(os.fsdecode(os.fsencode(pkg_dir) + b"/t3code-nightly-bin-0.1.17-2-\xff.pkg.tar.zst"))
            bad_pkg2.write_bytes(b"older")
            os.utime(bad_pkg, (1000, 1000))
            os.utime(bad_pkg2, (500, 500))
            with mock.patch("sys.stdout", strict_out):
                tp.print_parked_banner([{"id": 99, "conflicts": [1, "bad\ud800.ts"], "target_version": "0.1.17"}])
                tp.prune_old_packages(pkg_dir, "t3code-nightly-bin", keep=1)
            strict_out.flush()
            decoded = raw_b.getvalue().decode("ascii")
            self.assertIn("bad\\ud800.ts", decoded)
            self.assertIn("Pruned old package:", decoded)

            # 4. _verify_post_pass2_patches & _check_update_already_synced survive wrong-type staged.json
            staged_pkg = root / "s.pkg.tar.zst"
            staged_pkg.write_bytes(b"x")
            staged_file.write_text(
                json.dumps({"upstream_version": "0.1.17", "pkg_path": 123, "pkgrel": "99", "applied": "not-a-list"}),
                encoding="utf-8",
            )
            manifest = {"repo": "example/t3", "package_name": "t3code-nightly-bin", "patches": [{"id": "p1", "kind": "patch", "path": str(root / "p1.patch"), "enabled": True}]}
            with (
                _isolated_state_dir(state_dir, STAGED_FILE=staged_file),
                mock.patch.object(tp, "load_manifest", return_value=manifest),
                mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)),
                mock.patch.object(tp, "inspect_installed_asar", return_value={"error": "missing", "checks": {}}),
            ):
                self.assertFalse(tp._verify_post_pass2_patches(set(), require_installed=False))

            # 5. Pipeline parity: tp.get_autofix_eligible_targets recovers .bak-only ledger with corrupt updated_at
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            cfg = ledger_lib.validate_autofix_config({})
            (cfg_dir / "autofix.json").write_text(json.dumps(cfg), encoding="utf-8")
            fake_af_bin = root / "t3-patches-autofix"
            fake_af_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_af_bin.chmod(0o755)
            lp = state_dir / "autofix-ledger.json"
            bak_lp = ledger_lib.AutofixLedger.backup_path_for(lp)
            t0 = datetime(2026, 12, 18, 15, 0, 0, tzinfo=timezone.utc)
            commit = "c" * 40
            k = ledger_lib.AutofixLedger.make_key(commit, "p1", "r1")
            ledger_lib.write_json_atomic(
                bak_lp,
                {
                    "version": 2,
                    "entries": {
                        k: {
                            "status": "auth_failed",
                            "transient_retries": 0,
                            "started_at": (t0 - timedelta(days=1)).isoformat(),
                            "updated_at": "bad-ts",
                        }
                    },
                    "runs": [],
                },
                fsync_file=True,
            )
            with (
                _isolated_state_dir(state_dir, AUTOFIX_LEDGER_FILE=lp),
                mock.patch.object(tp, "AUTOFIX_BIN", fake_af_bin),
                mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", cfg_dir / "autofix.json"),
                mock.patch.object(tp, "read_active_autofix_lock", return_value=None),
                mock.patch.object(ledger_lib, "now_utc", return_value=t0),
            ):
                self.assertEqual(tp.get_autofix_eligible_targets(commit, [{"target_kind": "patch", "id": "p1", "rev": "r1"}]), [])
            self.assertTrue(lp.is_file())
            reloaded = ledger_lib.AutofixLedger(lp, cfg, read_only=True)
            self.assertEqual(reloaded.data["entries"][k]["updated_at"], t0.isoformat())


class TestStage15OpusReview12Hardening(unittest.TestCase):
    """Opus Review 12 (#2, #3, #4) & full JSON-type/manifest validation sweep."""

    def test_r12_2_wrong_type_last_notified_json_across_sync_notify_paths(self) -> None:
        wrong_payloads: list[Any] = [[1], "x", 123, True, None]
        corrupt_raw_samples: list[bytes] = [b"{corrupt", b"\xff\xfe\xfd"]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg_dir = root / "cfg"
            pkg_dir = root / "pkg"
            base_repo = root / "repo"
            wt_dir = root / "wt"
            paru_cache = root / "paru"
            for d in (state_dir, cfg_dir, pkg_dir, paru_cache):
                d.mkdir(parents=True)

            (pkg_dir / "build-server.mjs").write_text("console.log('ok');\n", encoding="utf-8")
            (pkg_dir / "PKGBUILD").write_text("pkgname=t3code-nightly-bin\n", encoding="utf-8")
            _git_init_commit(base_repo, {"app.ts": "export const v = 1;\n"}, msg="base")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17"], check=True)
            tag_commit = subprocess.check_output(["git", "-C", str(base_repo), "rev-parse", "HEAD"], text=True).strip()

            p_good = root / "good.patch"
            p_good.write_text(
                "diff --git a/app.ts b/app.ts\n"
                "--- a/app.ts\n"
                "+++ b/app.ts\n"
                "@@ -1 +1 @@\n"
                "-export const v = 1;\n"
                "+export const v = 2;\n",
                encoding="utf-8",
            )
            p_bad = root / "bad.patch"
            p_bad.write_text(
                "diff --git a/app.ts b/app.ts\n"
                "--- a/app.ts\n"
                "+++ b/app.ts\n"
                "@@ -1 +1 @@\n"
                "-NON_EXISTENT_LINE\n"
                "+REPLACEMENT\n",
                encoding="utf-8",
            )
            fake_asar = root / "opt/t3code-nightly-bin/resources/app.asar"
            fake_asar.parent.mkdir(parents=True, exist_ok=True)
            fake_asar.write_bytes(b"asar")

            notified_file = state_dir / "last-notified.json"

            # 1. Direct notify_deduped across wrong JSON types, corrupt JSON, non-UTF-8, and OSError write failure
            sent_notes: list[tuple[str, str, str]] = []

            def _rec_notify(title: str, body: str, urgency: str = "normal") -> None:
                sent_notes.append((title, body, urgency))

            for raw_bytes in [*[json.dumps(v).encode("utf-8") for v in wrong_payloads], *corrupt_raw_samples]:
                notified_file.write_bytes(raw_bytes)
                sent_notes.clear()
                with (
                    _isolated_state_dir(state_dir),
                    mock.patch.object(tp, "notify", side_effect=_rec_notify),
                ):
                    tp.notify_deduped("Title", "Body", urgency="normal", sig="sig-1", sig_key="sig")
                self.assertEqual(len(sent_notes), 1)
                written = json.loads(notified_file.read_text(encoding="utf-8"))
                self.assertIsInstance(written, dict)
                self.assertEqual(written["sig"], "sig-1")

            # Read-only NOTIFIED_FILE write error must never crash notify_deduped
            notified_file.write_text(json.dumps([1]), encoding="utf-8")
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "notify", side_effect=_rec_notify),
                mock.patch.object(tp, "write_json_atomic", side_effect=OSError(errno.EACCES, "ro")),
            ):
                tp.notify_deduped("Title", "Body", urgency="normal", sig="sig-2", sig_key="sig")

            # 2. _run_sync_locked & cmd_sync paths with wrong-type last-notified.json
            def _make_manifest(patch_file: Path, pid: str) -> dict[str, Any]:
                return {
                    "repo": "example/t3",
                    "base_repo_dir": str(base_repo),
                    "worktree_dir": str(wt_dir),
                    "pkg_dir": str(pkg_dir),
                    "package_name": "t3code-nightly-bin",
                    "patches": [{"id": pid, "kind": "patch", "path": str(patch_file), "title": pid, "enabled": True}],
                }

            fake_lock_fh = object()
            orig_write_json = tp.write_json_atomic

            def _sync_patches(es: ExitStack, manifest: dict[str, Any], *, fail_notified_write: bool = False) -> None:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "CONFIG_DIR", cfg_dir))
                es.enter_context(mock.patch.object(tp, "OVERRIDES_DIR", cfg_dir / "overrides"))
                es.enter_context(mock.patch.object(tp, "T3_SETTINGS_PATH", cfg_dir / "missing-settings.json"))
                es.enter_context(mock.patch.object(tp, "maybe_notify_outdated_harnesses", return_value=None))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(paru_cache, fake_asar.parent.parent, fake_asar)))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "inspect_installed_asar",
                        return_value={"commitHash": tag_commit, "checks": {}, "stampedPatches": []},
                    )
                )
                es.enter_context(mock.patch.object(tp, "_assert_no_pending_promotions", return_value=None))
                es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock_fh))
                es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=False))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "ensure_desktop_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", return_value=None))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                es.enter_context(mock.patch.object(tp, "generate_pkgbuild", return_value=None))
                es.enter_context(mock.patch.object(tp, "verify_built_pkg_asar", return_value=None))
                es.enter_context(mock.patch.object(tp, "prune_old_packages", return_value=None))
                es.enter_context(mock.patch.object(tp, "notify", side_effect=_rec_notify))
                if fail_notified_write:
                    def _guarded_write(path: Path, data: Any, *a: Any, **kw: Any) -> None:
                        if path == notified_file:
                            raise OSError(errno.EROFS, "readonly notified")
                        return orig_write_json(path, data, *a, **kw)
                    es.enter_context(mock.patch.object(tp, "write_json_atomic", side_effect=_guarded_write))

            def _fake_tee(cmd: list[str], **_kw: Any) -> tuple[int, str]:
                if cmd and cmd[0] == "makepkg":
                    (pkg_dir / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst").write_bytes(b"pkg")
                return 0, ""

            for bad_val in wrong_payloads[:4]:
                # 2a. Background sync --on-update rebuilding + staged notification
                notified_file.write_text(json.dumps(bad_val), encoding="utf-8")
                (state_dir / "staged.json").unlink(missing_ok=True)
                (state_dir / "last-error.json").unlink(missing_ok=True)
                sent_notes.clear()
                s_args_staged = argparse.Namespace(
                    on_update=True, force=False, skip_tests=True, no_notify=False, auto_install=False, wait=False, no_heal=True
                )
                with ExitStack() as es:
                    _sync_patches(es, _make_manifest(p_good, "p-good"))
                    es.enter_context(mock.patch.object(tp, "run_cmd_tee", side_effect=_fake_tee))
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc = tp.cmd_sync(s_args_staged)
                self.assertEqual(rc, 0)
                self.assertEqual(len(sent_notes), 2, f"expected rebuilding + staged notifies for {bad_val!r}")
                self.assertIn("rebuilding", sent_notes[0][0])
                self.assertIn("ready to install", sent_notes[1][0])

                # 2b. Background sync --on-update auto_install notification
                notified_file.write_text(json.dumps(bad_val), encoding="utf-8")
                (state_dir / "staged.json").unlink(missing_ok=True)
                sent_notes.clear()
                s_args_inst = argparse.Namespace(
                    on_update=True, force=True, skip_tests=True, no_notify=False, auto_install=True, wait=False, no_heal=True
                )
                orig_run_cmd = tp.run_cmd

                def _fake_qkk(cmd: list[str], **kw: Any) -> tuple[int, str, str]:
                    if isinstance(cmd, list) and cmd[:2] == ["pacman", "-Qkk"]:
                        return 0, "", ""
                    return orig_run_cmd(cmd, **kw)

                with ExitStack() as es:
                    _sync_patches(es, _make_manifest(p_good, "p-good"))
                    es.enter_context(mock.patch.object(tp, "run_cmd_tee", side_effect=_fake_tee))
                    es.enter_context(mock.patch.object(tp, "try_root_auto_install", return_value=(True, "", "")))
                    es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=_fake_qkk))
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc = tp.cmd_sync(s_args_inst)
                self.assertEqual(rc, 0)
                self.assertIn("auto-applied", sent_notes[-1][0])

                # 2c. All-parked notification + OSError write guard
                notified_file.write_text(json.dumps(bad_val), encoding="utf-8")
                shutil.rmtree(state_dir / "parked", ignore_errors=True)
                sent_notes.clear()
                s_args_parked = argparse.Namespace(
                    on_update=True, force=True, skip_tests=True, no_notify=False, auto_install=False, wait=False, no_heal=True
                )
                with ExitStack() as es:
                    _sync_patches(es, _make_manifest(p_bad, "p-bad"), fail_notified_write=True)
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc = tp.cmd_sync(s_args_parked)
                self.assertEqual(rc, 1)
                self.assertIn("parked", sent_notes[-1][0])

                # 2d. Error handler notification
                notified_file.write_text(json.dumps(bad_val), encoding="utf-8")
                sent_notes.clear()
                with ExitStack() as es:
                    _sync_patches(es, _make_manifest(p_good, "p-good"))
                    es.enter_context(
                        mock.patch.object(
                            tp,
                            "_run_sync_locked",
                            side_effect=tp.SyncError("sync exploded", target_kind="patch", failure_kind="apply_conflict"),
                        )
                    )
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx_err:
                            tp.cmd_sync(s_args_staged)
                self.assertEqual(ctx_err.exception.code, 2)
                self.assertIn("FAILED", sent_notes[-1][0])

                # 2e. Healing handoff notification
                notified_file.write_text(json.dumps(bad_val), encoding="utf-8")
                sent_notes.clear()
                req_p = state_dir / "autofix-request.json"
                req_p.write_text(json.dumps({"request_id": "req-1", "requested_at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
                handoff = tp.AutofixHandoff(
                    target_version="0.1.17",
                    target_commit=tag_commit,
                    patch_ids=["p-bad"],
                    failure_kind="apply_conflict",
                    request_path=req_p,
                    defer_half_patched_build=True,
                )
                with ExitStack() as es:
                    _sync_patches(es, _make_manifest(p_bad, "p-bad"))
                    es.enter_context(mock.patch.object(tp, "_run_sync_locked", side_effect=handoff))
                    es.enter_context(mock.patch.object(tp, "launch_autofix_service", return_value=(True, "")))
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        rc_h = tp.cmd_sync(s_args_staged)
                self.assertEqual(rc_h, 0)
                self.assertIn("self-healing", sent_notes[-1][0])

    def test_r12_3_wrong_type_last_harness_check_json_subprocess_and_notify(self) -> None:
        wrong_payloads: list[Any] = [[1], "x", 123, True, None]
        corrupt_samples: list[bytes] = [b"{corrupt", b"\xff\xfe"]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            py_stub = root / "pystub"
            state_dir = fake_home / ".local/state/t3-patches"
            settings_file = fake_home / ".t3/userdata/settings.json"
            codex_pkg = fake_home / ".local/lib/node_modules/@openai/codex/package.json"
            notify_log = root / "notify.log"
            for d in (fake_bin, py_stub, state_dir, settings_file.parent, codex_pkg.parent):
                d.mkdir(parents=True)

            settings_file.write_text(
                json.dumps({"providerInstances": {"c1": {"driver": "codex", "enabled": True}}}),
                encoding="utf-8",
            )
            codex_pkg.write_text(json.dumps({"name": "@openai/codex", "version": "1.0.0"}), encoding="utf-8")

            fake_notify = fake_bin / "notify-send"
            fake_notify.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {json.dumps(str(notify_log))}\nexit 0\n",
                encoding="utf-8",
            )
            fake_notify.chmod(0o755)

            # Stub urllib offline inside the real CLI subprocess
            (py_stub / "sitecustomize.py").write_text(
                "import io, json, urllib.request\n"
                "def _fake_urlopen(req, timeout=10):\n"
                "    return io.BytesIO(json.dumps({'version': '1.2.0'}).encode('utf-8'))\n"
                "urllib.request.urlopen = _fake_urlopen\n",
                encoding="utf-8",
            )

            hcheck_file = state_dir / "last-harness-check.json"

            def _run_harnesses(cli_args: list[str]) -> subprocess.CompletedProcess[str]:
                env = {
                    "HOME": str(fake_home),
                    "XDG_CONFIG_HOME": str(fake_home / ".config"),
                    "XDG_STATE_HOME": str(fake_home / ".local/state"),
                    "XDG_CACHE_HOME": str(fake_home / ".cache"),
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                    "PYTHONPATH": f"{py_stub}:{LIB_DIR}",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONIOENCODING": "utf-8:strict",
                }
                return subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )

            # 1. Real CLI subprocesses: harnesses --check --json AND harnesses --check --json --notify
            for raw_bytes in [*[json.dumps(v).encode("utf-8") for v in wrong_payloads[:4]], *corrupt_samples]:
                for extra_flags in ([], ["--notify"]):
                    hcheck_file.write_bytes(raw_bytes)
                    proc = _run_harnesses(["harnesses", "--check", "--json", *extra_flags])
                    self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}")
                    self.assertNotIn("Traceback", proc.stdout + proc.stderr)
                    parsed = json.loads(proc.stdout)
                    self.assertEqual(parsed["outdated"][0]["bin"], "codex")
                    self.assertEqual(parsed["outdated"][0]["latest"], "1.2.0")
                    disk_data = json.loads(hcheck_file.read_text(encoding="utf-8"))
                    self.assertIsInstance(disk_data, dict)
                    if extra_flags:
                        self.assertIn("codex:1.0.0->1.2.0", str(disk_data.get("notified_sig")))

            self.assertTrue(notify_log.is_file())

            # 2. maybe_notify_outdated_harnesses() unit checks: wrong types, naive timestamps, and OSError guards
            check_calls: list[int] = []

            def _rec_run_harness(**_kw: Any) -> int:
                check_calls.append(1)
                return 0

            with _isolated_state_dir(state_dir), mock.patch.object(tp, "run_harness_updates", side_effect=_rec_run_harness):
                for bad in [*wrong_payloads]:
                    check_calls.clear()
                    hcheck_file.write_text(json.dumps(bad), encoding="utf-8")
                    tp.maybe_notify_outdated_harnesses()
                    self.assertEqual(len(check_calls), 1, f"expected check call for {bad!r}")

                # Fresh naive timestamp (30m ago, UTC assumed) -> rate-limited without TypeError
                check_calls.clear()
                naive_recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(tzinfo=None).isoformat()
                hcheck_file.write_text(json.dumps({"checked_at": naive_recent}), encoding="utf-8")
                tp.maybe_notify_outdated_harnesses()
                self.assertEqual(check_calls, [])

                # Stale naive timestamp (8h ago, UTC assumed) -> triggers check cleanly
                check_calls.clear()
                naive_old = (datetime.now(timezone.utc) - timedelta(hours=8)).replace(tzinfo=None).isoformat()
                hcheck_file.write_text(json.dumps({"checked_at": naive_old}), encoding="utf-8")
                tp.maybe_notify_outdated_harnesses()
                self.assertEqual(len(check_calls), 1)

            # 3. Non-dict npm/installed JSON + OSError on write_json_atomic(HARNESS_CHECK_FILE, ...)
            codex_pkg.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
            with (
                mock.patch.object(tp, "HOME", fake_home),
                mock.patch.object(tp, "run_cmd", return_value=(1, "", "")),
            ):
                self.assertIsNone(tp.get_harness_installed_version("codex"))

            with mock.patch.object(
                tp.urllib.request,
                "urlopen",
                return_value=io.BytesIO(json.dumps(["not-a-dict"]).encode("utf-8")),
            ):
                self.assertIsNone(tp.fetch_harness_latest_version("codex"))

            codex_pkg.write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
            hcheck_file.write_text(json.dumps([1]), encoding="utf-8")
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "HOME", fake_home),
                mock.patch.object(tp, "T3_SETTINGS_PATH", settings_file),
                mock.patch.object(tp, "read_active_lock", return_value=None),
                mock.patch.object(tp, "notify", side_effect=lambda *_a, **_kw: None),
                mock.patch.object(tp, "write_json_atomic", side_effect=OSError(errno.EROFS, "ro")),
                mock.patch.object(
                    tp.urllib.request,
                    "urlopen",
                    return_value=io.BytesIO(json.dumps({"version": "1.2.0"}).encode("utf-8")),
                ),
            ):
                with redirect_stdout(io.StringIO()):
                    rc_ro = tp.run_harness_updates(check_only=True, notify_if_behind=True, as_json=True)
            self.assertEqual(rc_ro, 0)

    def test_r12_4_manifest_strict_validation_and_cli_status_zero_tracebacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            cfg_dir = fake_home / ".config/t3-patches"
            state_dir = fake_home / ".local/state/t3-patches"
            for d in (fake_bin, cfg_dir, state_dir):
                d.mkdir(parents=True)

            fake_pacman = fake_bin / "pacman"
            fake_pacman.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_pacman.chmod(0o755)

            # 1. Unit checks on ledger_lib.read_json_dict_if_exists & validate_manifest_dict & load_manifest_strict
            probe_json = root / "probe.json"
            for raw_b in (b"[1]", b'"x"', b"123", b"true", b"null", b"{bad", b"\xff"):
                probe_json.write_bytes(raw_b)
                self.assertEqual(ledger_lib.read_json_dict_if_exists(probe_json), {})
            probe_json.write_text(json.dumps({"ok": 1}), encoding="utf-8")
            self.assertEqual(ledger_lib.read_json_dict_if_exists(probe_json), {"ok": 1})

            self.assertEqual(tp.get_installed_pkg("bad/pkg"), (None, None, None))
            self.assertEqual(tp.get_installed_pkg(".."), (None, None, None))
            self.assertEqual(tp.get_installed_pkg("t3\ud800"), (None, None, None))
            self.assertIn("error", tp.inspect_installed_asar({}))
            self.assertIn("error", tp.inspect_installed_asar({"pkg_dir": 123}))
            self.assertIn("error", tp.inspect_installed_asar({"pkg_dir": "/tmp", "package_name": "a/b"}))

            manifest_file = cfg_dir / "patches.json"

            def _run_tp_status(cli_args: list[str], *, enc_env: dict[str, str] | None = None) -> tuple[int, str, str]:
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
                env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
                env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                env["PYTHONPATH"] = str(LIB_DIR)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                enc = "utf-8"
                env["PYTHONIOENCODING"] = "utf-8:strict"
                if enc_env:
                    env.update(enc_env)
                    enc = env["PYTHONIOENCODING"].split(":", 1)[0]
                proc = subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                return proc.returncode, proc.stdout.decode(enc, errors="strict"), proc.stderr.decode(enc, errors="strict")

            # 2. Missing manifest -> clean exit 2, ZERO traceback
            manifest_file.unlink(missing_ok=True)
            for args in (["status"], ["status", "--json"]):
                rc, out, err = _run_tp_status(args)
                self.assertEqual(rc, 2)
                self.assertNotIn("Traceback", out + err)
                self.assertIn("missing manifest", err)

            # 3. Invalid raw/typed/deep/oversized manifests -> clean exit 2, ZERO traceback across UTF-8, ASCII, UTF-16
            invalid_raw_cases: list[tuple[str, bytes]] = [
                ("empty", b""),
                ("malformed", b"{bad"),
                ("non_utf8", b"\xff\xfe{bad"),
                ("list_root", b"[1, 2]"),
                ("str_root", b'"x"'),
                ("int_root", b"123"),
                ("bool_root", b"true"),
                ("null_root", b"null"),
                ("pkg_name_int", json.dumps({"package_name": 123}).encode("utf-8")),
                ("pkg_name_list", json.dumps({"package_name": []}).encode("utf-8")),
                ("pkg_name_surrogate", b'{"package_name": "t3\\ud800"}'),
                ("pkg_name_slash", json.dumps({"package_name": "a/b"}).encode("utf-8")),
                ("pkg_name_dotdot", json.dumps({"package_name": ".."}).encode("utf-8")),
                ("pkg_name_ws", json.dumps({"package_name": " bad "}).encode("utf-8")),
                ("pkg_dir_int", json.dumps({"pkg_dir": 123}).encode("utf-8")),
                ("pkg_dir_empty", json.dumps({"pkg_dir": "   "}).encode("utf-8")),
                ("pkg_dir_surrogate", b'{"pkg_dir": "/tmp/\\ud800"}'),
                ("patches_str", json.dumps({"patches": "bad"}).encode("utf-8")),
                ("patches_item_int", json.dumps({"patches": [123]}).encode("utf-8")),
                ("patches_missing_id", json.dumps({"patches": [{"kind": "patch"}]}).encode("utf-8")),
                ("patches_bool_pr", json.dumps({"patches": [{"id": "p1", "pr": True}]}).encode("utf-8")),
                ("patches_str_pr", json.dumps({"patches": [{"id": "p1", "pr": "1"}]}).encode("utf-8")),
                ("patches_surrogate_path", b'{"patches": [{"id": "p1", "path": "x\\ud800"}]}'),
                ("deep_nesting", (b"[" * 2500) + (b"]" * 2500)),
                ("oversized_int", b'{"patches": [], "big": ' + (b"9" * 5000) + b"}"),
            ]
            enc_profiles = (
                {"PYTHONIOENCODING": "utf-8:strict"},
                {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii:strict"},
                {"PYTHONIOENCODING": "utf-16"},
            )
            multi_enc_labels = {"malformed", "non_utf8", "list_root", "pkg_name_surrogate", "patches_surrogate_path", "deep_nesting", "oversized_int"}
            for label, payload_bytes in invalid_raw_cases:
                manifest_file.write_bytes(payload_bytes)
                profiles = enc_profiles if label in multi_enc_labels else (enc_profiles[0],)
                for cli_args in (["status"], ["status", "--json"]):
                    for enc_env in profiles:
                        rc, out, err = _run_tp_status(cli_args, enc_env=enc_env)
                        self.assertEqual(rc, 2, f"{label} {cli_args} {enc_env}: err={err!r}")
                        self.assertNotIn("Traceback", out + err, f"{label} {cli_args} {enc_env}")
                        self.assertIn("invalid manifest", err, f"{label} {cli_args} {enc_env}")

            # 4. Minimal `{}` manifest (missing pkg_dir): status --json succeeds cleanly without KeyError
            manifest_file.write_text(json.dumps({}), encoding="utf-8")
            rc_min, out_min, err_min = _run_tp_status(["status", "--json"])
            self.assertEqual(rc_min, 0, err_min)
            self.assertNotIn("Traceback", out_min + err_min)
            min_json = json.loads(out_min)
            self.assertIsNone(min_json["commit_hash"])
            self.assertEqual(min_json["patches"], [])

            # 5. _write_last_error_state tolerates corrupt/missing manifest without raising
            manifest_file.write_bytes(b"{corrupt")
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "MANIFEST_PATH", manifest_file),
                mock.patch.object(tp, "get_installed_pkg", return_value=(None, None, None)),
                mock.patch.object(tp, "compute_infra_hashes", return_value={}),
                redirect_stderr(io.StringIO()),
            ):
                tp._write_last_error_state("err", target_kind="patch")
            self.assertTrue((state_dir / "last-error.json").is_file())

            # 6. Operational commands report missing required keys cleanly (no raw KeyError)
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "MANIFEST_PATH", manifest_file),
                mock.patch.object(tp, "load_manifest", return_value={"patches": []}),
                mock.patch.object(tp, "_assert_no_pending_promotions", return_value=None),
                mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)),
            ):
                with self.assertRaises(tp.SyncError) as sync_ctx:
                    tp._run_sync_locked(
                        argparse.Namespace(on_update=False, force=False, skip_tests=True, no_notify=True, auto_install=False, no_heal=True)
                    )
                self.assertIn("base_repo_dir", str(sync_ctx.exception))

                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as add_ctx:
                    with (
                        mock.patch.object(tp, "_acquire_run_lock_acyclic", return_value=(object(), 0)),
                        mock.patch.object(tp, "release_run_lock", return_value=None),
                    ):
                        tp.cmd_add_pr(argparse.Namespace(number=123))
                self.assertEqual(add_ctx.exception.code, 2)


class TestStage16OpusReview13PipelineFixes(unittest.TestCase):
    """Regression tests for Opus Review 13 findings #4-#6 and sibling sweeps in ledger_lib & t3-patches."""

    def test_r13_ledger_lib_safe_print_sanitize_and_safe_expanduser(self) -> None:
        # 1. _safe_print drop-in compatibility across args, sep, end, flush, and strict encodings
        for enc in ("utf-8", "ascii", "utf-16", "utf-16-be"):
            raw = io.BytesIO()
            tw = io.TextIOWrapper(raw, encoding=enc, errors="strict")
            ledger_lib._safe_print(file=tw)
            ledger_lib._safe_print("a", 42, "b\ud800c", sep="|", end="!\n", file=tw, flush=False)
            ledger_lib._safe_print("emoji 🚀 + — + \udfff", file=tw, flush=True)
            ledger_lib._safe_print("x", "y", sep=None, end=None, file=tw)  # type: ignore[arg-type]
            tw.flush()
            decoded = raw.getvalue().decode(enc, errors="strict")
            self.assertIn("a|42|b\\ud800c!\n", decoded, enc)
            self.assertIn("\\udfff", decoded, enc)
            self.assertIn("x y\n", decoded, enc)

        # 2. sanitize_for_argv escapes lone surrogates and NUL bytes while preserving normal UTF-8
        sanitized = ledger_lib.sanitize_for_argv("T3 — \ud800\x00\udfff")
        self.assertEqual(sanitized, "T3 — \\ud800\\x00\\udfff")

        # 3. safe_expanduser expands ~ and converts RuntimeError for ~unknownuser into ValueError
        self.assertEqual(ledger_lib.safe_expanduser("~"), Path.home())
        with self.assertRaises(ValueError) as ctx_exp:
            ledger_lib.safe_expanduser("~unknownuser/patches")
        self.assertIn("cannot expand user path", str(ctx_exp.exception))

        # 4. validate_manifest_dict rejects ~unknownuser/... in path fields while allowing empty/None patch path
        base_man = {
            "pkg_dir": "/tmp/pkg",
            "base_repo_dir": "/tmp/repo",
            "worktree_dir": "/tmp/wt",
            "patches": [{"id": "p1", "kind": "patch", "path": "~/p1.patch"}],
        }
        self.assertEqual(ledger_lib.validate_manifest_dict(base_man, Path("/tmp/m.json")), base_man)
        self.assertEqual(
            ledger_lib.validate_manifest_dict(
                {"patches": [{"id": "p1", "kind": "patch", "path": ""}]}, Path("/tmp/m.json")
            )["patches"][0]["path"],
            "",
        )
        for bad_field, bad_man in (
            ("pkg_dir", {**base_man, "pkg_dir": "~unknownuser/pkg"}),
            ("base_repo_dir", {**base_man, "base_repo_dir": "~unknownuser/repo"}),
            ("worktree_dir", {**base_man, "worktree_dir": "~unknownuser/wt"}),
            ("patches[0].path", {**base_man, "patches": [{"id": "p1", "kind": "patch", "path": "~unknownuser/p1.patch"}]}),
        ):
            with self.assertRaises(ValueError) as ctx_val:
                ledger_lib.validate_manifest_dict(bad_man, Path("/tmp/m.json"))
            self.assertIn(bad_field, str(ctx_val.exception))
            self.assertIn("unexpandable path", str(ctx_val.exception))

        # 5. ledger_lib & t3-patches helpers handle ~unknownuser cleanly
        self.assertEqual(ledger_lib.compute_infra_hashes("~unknownuser/pkg"), {})
        self.assertEqual(ledger_lib.compute_patch_rev({"kind": "patch", "path": "~unknownuser/p1.patch"}), "missing")
        self.assertEqual(tp.current_local_patch_hashes([{"id": "p1", "kind": "patch", "path": "~unknownuser/p1.patch"}]), {})
        asar_res = tp.inspect_installed_asar({"pkg_dir": "~unknownuser/pkg"})
        self.assertIn("error", asar_res)
        self.assertIn("cannot expand user path", asar_res["error"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            state_dir.mkdir()
            bad_man_file = root / "patches.json"
            bad_man_file.write_text(json.dumps({"pkg_dir": "~unknownuser/pkg", "patches": []}), encoding="utf-8")
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "MANIFEST_PATH", bad_man_file),
                mock.patch.object(tp, "get_installed_pkg", return_value=(None, None, None)),
                redirect_stderr(io.StringIO()),
            ):
                tp._write_last_error_state("sync err")
            self.assertTrue((state_dir / "last-error.json").is_file())
            with self.assertRaises(tp.SyncError):
                tp._validate_safe_partial_worktree_removal(
                    Path("/tmp/base"),
                    Path("~unknownuser/wt"),
                    configured_worktree=Path("/tmp/wt"),
                )
            with self.assertRaises(tp.SyncError):
                tp.reset_worktree_to_tag(Path("/tmp/base"), Path("~unknownuser/wt"), "0.1.17")

    def test_r13_4_real_cli_unknownuser_expanduser_zero_tracebacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            cfg_dir = fake_home / ".config/t3-patches"
            state_dir = fake_home / ".local/state/t3-patches"
            pkg_dir = root / "pkg"
            base_repo = root / "base-repo"
            wt_dir = root / "wt"
            for d in (fake_bin, cfg_dir, state_dir, pkg_dir, base_repo, wt_dir):
                d.mkdir(parents=True)

            fake_pacman = fake_bin / "pacman"
            fake_pacman.write_text('#!/bin/sh\necho "t3code-nightly-bin 0.1.17-1"\n', encoding="utf-8")
            fake_pacman.chmod(0o755)
            patch_file = root / "p1.patch"
            patch_file.write_text("diff --git a/a b/a\n", encoding="utf-8")

            def _run_tp(cli_args: list[str]) -> tuple[int, str, str]:
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
                env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
                env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                env["PYTHONPATH"] = str(LIB_DIR)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env["PYTHONIOENCODING"] = "utf-8:strict"
                proc = subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                return proc.returncode, proc.stdout, proc.stderr

            base_manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "pkg_dir": str(pkg_dir),
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt_dir),
                "patches": [{"id": "p1", "kind": "patch", "path": str(patch_file), "enabled": True}],
            }
            for field_label, patch_fn in (
                ("pkg_dir", lambda m: {**m, "pkg_dir": "~unknownuser/pkg"}),
                ("base_repo_dir", lambda m: {**m, "base_repo_dir": "~unknownuser/repo"}),
                ("worktree_dir", lambda m: {**m, "worktree_dir": "~unknownuser/wt"}),
                (
                    "patches[0].path",
                    lambda m: {**m, "patches": [{"id": "p1", "kind": "patch", "path": "~unknownuser/p1.patch", "enabled": True}]},
                ),
            ):
                (cfg_dir / "patches.json").write_text(json.dumps(patch_fn(base_manifest)), encoding="utf-8")
                for cmd_args in (
                    ["status"],
                    ["status", "--json"],
                    ["sync", "--on-update", "--no-notify"],
                    ["diff", "p1"],
                    ["apply", "p1"],
                ):
                    rc, out, err = _run_tp(cmd_args)
                    self.assertNotEqual(rc, 0, f"{field_label} {cmd_args}: out={out!r} err={err!r}")
                    self.assertNotIn("Traceback", out + err, f"{field_label} {cmd_args}")
                    self.assertIn("unexpandable path", err, f"{field_label} {cmd_args}")

            # Defense-in-depth when load_manifest is bypassed directly
            bypass_manifest = {
                "repo": "example/t3",
                "pkg_dir": "~unknownuser/pkg",
                "base_repo_dir": "~unknownuser/repo",
                "worktree_dir": "~unknownuser/wt",
                "patches": [{"id": "p1", "kind": "patch", "path": "~unknownuser/p1.patch", "enabled": True}],
            }
            with _isolated_state_dir(state_dir), redirect_stderr(io.StringIO()) as err_buf:
                with self.assertRaises(SystemExit) as ex_diff:
                    tp.resolve_patch_diff(bypass_manifest, "p1")
                self.assertEqual(ex_diff.exception.code, 2)
                self.assertIn("cannot expand user path", err_buf.getvalue())

    def test_r13_5_surrogates_unparking_status_parked_notify_and_diff_multi_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            cfg_dir = fake_home / ".config/t3-patches"
            state_dir = fake_home / ".local/state/t3-patches"
            parked_dir = state_dir / "parked"
            pkg_dir = root / "pkg"
            base_repo = root / "base-repo"
            wt_dir = root / "wt"
            for d in (fake_bin, cfg_dir, parked_dir, pkg_dir, base_repo, wt_dir):
                d.mkdir(parents=True)

            _git_init_commit(base_repo, {"a.ts": "export const x = 1;\n"}, msg="init")
            patch_bytes = "diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-export const x = 1;\n+export const x = 2; // — 🚀\n".encode(
                "utf-8"
            )
            local_patch = root / "p1.patch"
            local_patch.write_bytes(patch_bytes)

            (pkg_dir / "inspect-asar-patches.mjs").write_text(
                "process.stdout.write(JSON.stringify({commitHash: 'deadbeef1234', checks: {p1: {applied: false, stamped: false}}}));\n",
                encoding="utf-8",
            )
            fake_pacman = fake_bin / "pacman"
            fake_pacman.write_text('#!/bin/sh\necho "t3code-nightly-bin 0.1.17-1"\n', encoding="utf-8")
            fake_pacman.chmod(0o755)
            notify_log = root / "notify-argv.json"
            fake_notify = fake_bin / "notify-send"
            fake_notify.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(notify_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
                encoding="utf-8",
            )
            fake_notify.chmod(0o755)

            manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "pkg_dir": str(pkg_dir),
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt_dir),
                "patches": [{"id": "p1", "kind": "patch", "path": str(local_patch), "title": "Patch — 1", "enabled": True}],
            }
            (cfg_dir / "patches.json").write_text(json.dumps(manifest), encoding="utf-8")
            (cfg_dir / "autofix.json").write_text(
                json.dumps(ledger_lib.validate_autofix_config({"enabled": False})), encoding="utf-8"
            )
            parked_patch_bytes = b"diff --git a/x b/x\n"
            (parked_dir / "p1.patch").write_bytes(parked_patch_bytes)
            raw_pk_json = (
                json.dumps(
                    {
                        "id": "p1",
                        "target_version": "TARGET_VER",
                        "target_commit": "000000000000",
                        "conflicts": ["CONFLICT_FILE"],
                        "parked_patch_sha256": hashlib.sha256(parked_patch_bytes).hexdigest(),
                    }
                )
                .replace("TARGET_VER", "0.1.0\\ud800")
                .replace("CONFLICT_FILE", "src/\\ud800bad.ts")
            )
            (parked_dir / "p1.json").write_text(raw_pk_json, encoding="utf-8")

            def _run_tp(cli_args: list[str], enc_env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
                env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
                env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                env["PYTHONPATH"] = str(LIB_DIR)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env.update(enc_env)
                return subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )

            enc_profiles = (
                ("utf8", {"PYTHONIOENCODING": "utf-8:strict"}, "utf-8"),
                ("ascii_c", {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii:strict"}, "ascii"),
                ("utf16", {"PYTHONIOENCODING": "utf-16"}, "utf-16"),
            )
            for label, enc_extra, dec_enc in enc_profiles:
                p_st = _run_tp(["status"], enc_extra)
                self.assertIn(p_st.returncode, (0, 1), label)
                out_st = p_st.stdout.decode(dec_enc)
                err_st = p_st.stderr.decode(dec_enc, errors="replace")
                self.assertNotIn("Traceback", out_st + err_st, label)
                self.assertNotIn("UnicodeEncodeError", out_st + err_st, label)
                self.assertIn("\\ud800", out_st, label)

                p_pk = _run_tp(["parked"], enc_extra)
                self.assertEqual(p_pk.returncode, 0, label)
                out_pk = p_pk.stdout.decode(dec_enc)
                err_pk = p_pk.stderr.decode(dec_enc, errors="replace")
                self.assertNotIn("Traceback", out_pk + err_pk, label)
                self.assertNotIn("UnicodeEncodeError", out_pk + err_pk, label)
                self.assertIn("\\ud800", out_pk, label)

                # Real CLI sync --on-update unparking (:4512) when installed app.asar exists
                if Path("/opt/t3code-nightly-bin/resources/app.asar").is_file():
                    p_sy = _run_tp(["sync", "--on-update", "--no-notify"], enc_extra)
                    out_sy = p_sy.stdout.decode(dec_enc)
                    err_sy = p_sy.stderr.decode(dec_enc, errors="replace")
                    self.assertNotIn("Traceback", out_sy + err_sy, label)
                    self.assertNotIn("UnicodeEncodeError", out_sy + err_sy, label)
                    self.assertIn("Unparking p1", out_sy, label)
                    self.assertIn("\\ud800", out_sy, label)

                # Direct in-process strict encoding tests for unparking at :4512 and :6619
                (state_dir / "last-error.json").unlink(missing_ok=True)
                raw_out = io.BytesIO()
                strict_out = io.TextIOWrapper(raw_out, encoding=dec_enc, errors="strict")
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, PARKED_DIR=parked_dir)
                    es.enter_context(mock.patch.object(tp, "MANIFEST_PATH", cfg_dir / "patches.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar", return_value=None))
                    es.enter_context(
                        mock.patch.object(
                            tp,
                            "inspect_installed_asar",
                            return_value={"commitHash": "deadbeef1234", "checks": {"p1": {"applied": False}}},
                        )
                    )
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", side_effect=tp.SyncError("stop-test")))
                    es.enter_context(mock.patch("sys.stdout", strict_out))
                    with self.assertRaises(tp.SyncError):
                        tp._run_sync_locked(
                            argparse.Namespace(
                                on_update=True,
                                force=False,
                                skip_tests=True,
                                no_notify=True,
                                auto_install=False,
                                no_heal=True,
                            )
                        )
                    already, _ = tp._check_update_already_synced(
                        manifest,
                        "t3code-nightly-bin",
                        "0.1.17-1",
                        "0.1.17",
                        1,
                    )
                    self.assertFalse(already)
                strict_out.flush()
                printed = raw_out.getvalue().decode(dec_enc, errors="strict")
                self.assertIn("Unparking p1", printed, label)
                self.assertIn("will retry", printed, label)
                self.assertIn("rebuild needed", printed, label)
                self.assertIn("\\ud800", printed, label)

                # notify() with lone surrogates and NUL bytes -> sanitized before notify-send
                notify_log.unlink(missing_ok=True)
                with mock.patch.dict(os.environ, {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", **enc_extra}):
                    tp.notify("Title \ud800\x00", "Body \udfff\x00", urgency="critical")
                sent_argv = json.loads(notify_log.read_text(encoding="utf-8"))
                self.assertEqual(sent_argv[4], "Title \\ud800\\x00")
                self.assertEqual(sent_argv[5], "Body \\udfff\\x00")

            # cmd_diff (:7239) under ascii:strict with non-ASCII UTF-8 diff
            (parked_dir / "p1.json").unlink()
            (parked_dir / "p1.patch").unlink()
            p_diff = _run_tp(["diff", "p1"], {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": "ascii:strict"})
            self.assertEqual(p_diff.returncode, 0, p_diff.stderr)
            self.assertIn("\\u2014", p_diff.stdout.decode("ascii"))
            self.assertNotIn("Traceback", p_diff.stderr.decode("ascii", errors="replace"))

    def test_r13_6_non_utf8_and_unreadable_patch_files_diff_apply_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            cfg_dir = fake_home / ".config/t3-patches"
            state_dir = fake_home / ".local/state/t3-patches"
            parked_dir = state_dir / "parked"
            overrides_dir = cfg_dir / "overrides"
            pkg_dir = root / "pkg"
            base_repo = root / "base-repo"
            wt_dir = root / "wt"
            for d in (fake_bin, cfg_dir, parked_dir, overrides_dir, pkg_dir, base_repo, wt_dir):
                d.mkdir(parents=True)

            _git_init_commit(base_repo, {"a.ts": "export const x = 1;\n"}, msg="init")
            fake_pacman = fake_bin / "pacman"
            fake_pacman.write_text('#!/bin/sh\necho "t3code-nightly-bin 0.1.17-1"\n', encoding="utf-8")
            fake_pacman.chmod(0o755)

            local_patch = root / "p1.patch"
            local_patch.write_text("diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-export const x = 1;\n+export const x = 2;\n", encoding="utf-8")
            manifest = {
                "repo": "example/t3",
                "package_name": "t3code-nightly-bin",
                "pkg_dir": str(pkg_dir),
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt_dir),
                "patches": [
                    {"id": "p1", "kind": "patch", "path": str(local_patch), "enabled": True},
                    {"id": "pr-1", "kind": "pr", "pr": 1, "enabled": True},
                ],
            }
            (cfg_dir / "patches.json").write_text(json.dumps(manifest), encoding="utf-8")

            def _run_tp(cli_args: list[str]) -> tuple[int, str, str]:
                env = dict(os.environ)
                env["HOME"] = str(fake_home)
                env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
                env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
                env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
                env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
                env["PYTHONPATH"] = str(LIB_DIR)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env["PYTHONIOENCODING"] = "utf-8:strict"
                proc = subprocess.run(
                    [sys.executable, "-B", str(T3_PATCHES_BIN), *cli_args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                return proc.returncode, proc.stdout, proc.stderr

            # 1. Non-UTF-8 parked patch -> clean exit 2 on diff & apply
            bad_bytes = b"\xff\xfe\x80"
            (parked_dir / "p1.patch").write_bytes(bad_bytes)
            (parked_dir / "p1.json").write_text(
                json.dumps({"id": "p1", "parked_patch_sha256": hashlib.sha256(bad_bytes).hexdigest()}),
                encoding="utf-8",
            )
            for cmd in (["diff", "p1"], ["apply", "p1"]):
                rc, out, err = _run_tp(cmd)
                self.assertEqual(rc, 2, f"parked {cmd}: {err!r}")
                self.assertNotIn("Traceback", out + err)
                self.assertIn("not valid UTF-8", err)
            (parked_dir / "p1.patch").unlink()
            (parked_dir / "p1.json").unlink()

            # 2. Non-UTF-8 override patch -> clean exit 2 on diff & apply + SyncError in _run_sync_locked
            (overrides_dir / "pr-1.patch").write_bytes(bad_bytes)
            (overrides_dir / "pr-1.json").write_text(
                json.dumps({"id": "pr-1", "override_sha256": hashlib.sha256(bad_bytes).hexdigest()}),
                encoding="utf-8",
            )
            for cmd in (["diff", "pr-1"], ["apply", "pr-1"]):
                rc, out, err = _run_tp(cmd)
                self.assertEqual(rc, 2, f"override {cmd}: {err!r}")
                self.assertNotIn("Traceback", out + err)
                self.assertIn("cannot read override patch file", err)

            # 3. Non-UTF-8 local patch -> clean exit 2 on diff & apply
            local_patch.write_bytes(bad_bytes)
            for cmd in (["diff", "p1"], ["apply", "p1"]):
                rc, out, err = _run_tp(cmd)
                self.assertEqual(rc, 2, f"local {cmd}: {err!r}")
                self.assertNotIn("Traceback", out + err)
                self.assertIn("cannot read patch file", err)

            # 3b. Unreadable (chmod 000) local/override patch files -> clean exit 2, 0 tracebacks
            if os.geteuid() != 0:
                local_patch.write_text("diff\n", encoding="utf-8")
                local_patch.chmod(0o000)
                try:
                    rc_perm, out_perm, err_perm = _run_tp(["diff", "p1"])
                    self.assertEqual(rc_perm, 2)
                    self.assertNotIn("Traceback", out_perm + err_perm)
                    self.assertIn("cannot read patch file", err_perm)
                finally:
                    local_patch.chmod(0o644)
                local_patch.write_bytes(bad_bytes)

            # 4. _run_sync_locked handles non-UTF-8 local patch & override cleanly via SyncError
            head_sha = subprocess.check_output(["git", "-C", str(base_repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17", head_sha], check=True)
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "OVERRIDES_DIR", overrides_dir))
                es.enter_context(mock.patch.object(tp, "MANIFEST_PATH", cfg_dir / "patches.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar", return_value=None))
                es.enter_context(
                    mock.patch.object(
                        tp,
                        "inspect_installed_asar",
                        return_value={"commitHash": head_sha, "checks": {"p1": {"applied": False}, "pr-1": {"applied": False}}},
                    )
                )
                es.enter_context(mock.patch.object(tp, "fetch_pr_info", return_value={"state": "OPEN", "headRefOid": "abc"}))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "prune_stale_patched_branches", return_value=None))
                es.enter_context(mock.patch.object(tp, "rollback_worktree_uncommitted", return_value=None))
                pr_only_man = {**manifest, "patches": [manifest["patches"][1]]}
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=pr_only_man))
                with self.assertRaises(tp.SyncError) as ctx_ov:
                    tp._run_sync_locked(
                        argparse.Namespace(on_update=False, force=True, skip_tests=True, no_notify=True, auto_install=False, no_heal=True)
                    )
                self.assertIn("cannot read override patch file", str(ctx_ov.exception))

                local_only_man = {**manifest, "patches": [manifest["patches"][0]]}
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=local_only_man))
                with self.assertRaises(tp.SyncError) as ctx_loc:
                    tp._run_sync_locked(
                        argparse.Namespace(on_update=False, force=True, skip_tests=True, no_notify=True, auto_install=False, no_heal=True)
                    )
                self.assertIn("cannot read local patch file", str(ctx_loc.exception))

            # 5. cmd_apply_dryrun catches SyncError when tag is missing
            local_patch.write_text("diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-export const x = 1;\n+export const x = 2;\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(base_repo), "tag", "-d", "v0.1.17"], check=True, capture_output=True)
            rc_ap, out_ap, err_ap = _run_tp(["apply", "p1"])
            self.assertEqual(rc_ap, 2)
            self.assertNotIn("Traceback", out_ap + err_ap)

            # 6. Non-UTF-8 lockfile hash & gitdir/commondir files do not raise UnicodeDecodeError
            lock_f = state_dir / "last-lockfile.sha256"
            dlock_f = state_dir / "last-desktop-lockfile.sha256"
            lock_f.write_bytes(bad_bytes)
            dlock_f.write_bytes(bad_bytes)
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, LOCKFILE_HASH_FILE=lock_f, DESKTOP_LOCKFILE_HASH_FILE=dlock_f)
                es.enter_context(mock.patch.object(tp, "run_cmd", return_value=(0, "", "")))
                es.enter_context(mock.patch.object(tp, "write_text_atomic", return_value=None, create=True))
                with redirect_stdout(io.StringIO()):
                    tp.ensure_server_deps(wt_dir)
                    tp.ensure_desktop_deps(wt_dir)
            fake_wt = root / "fake-wt"
            fake_wt.mkdir()
            (fake_wt / ".git").write_bytes(bad_bytes)
            self.assertIsNone(tp._resolve_worktree_gitdir(fake_wt))
            fake_gitdir = root / "fake-gitdir"
            fake_gitdir.mkdir()
            (fake_gitdir / "commondir").write_bytes(bad_bytes)
            with mock.patch.object(tp, "run_cmd", return_value=(1, "", "")):
                self.assertIsNone(tp._resolve_worktree_common_dir(fake_wt, fake_gitdir))


class TestAutostashWorktreeIntentToAddAndFailClosed(unittest.TestCase):
    def test_ita_plus_modified_tracked_files_preserves_both_in_stash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "base"
            _git_init_commit(base, {"tracked.ts": "export const v = 1;\n"}, "base")
            c2 = _git_init_commit(
                base,
                {
                    "tracked.ts": "export const v = 2;\n",
                    "from-commit.ts": "export const added = true;\n",
                },
                "second",
            )
            # 1. Standard repo: ITA (non-empty + 0-byte) + modified tracked + untracked
            wt = root / "wt"
            _git_init_commit(wt, {"tracked.ts": "export const a = 1;\n"}, "init")
            (wt / "tracked.ts").write_text("export const a = 42;\n", encoding="utf-8")
            (wt / "ita-new.ts").write_text("export const ita = 'keep-me';\n", encoding="utf-8")
            (wt / "ita-empty.ts").write_text("", encoding="utf-8")
            (wt / "untracked.ts").write_text("export const u = 9;\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "-N", "ita-new.ts", "ita-empty.ts"], check=True)

            with _isolated_state_dir(root / "state1"), redirect_stdout(io.StringIO()):
                stash_msg = tp.autostash_worktree(wt)

            self.assertIsNotNone(stash_msg)
            assert stash_msg is not None
            self.assertTrue(stash_msg.startswith("t3-patch-autostash-"))
            st_after = subprocess.check_output(["git", "-C", str(wt), "status", "--porcelain"], text=True)
            self.assertEqual(st_after.strip(), "")
            stash_diff = subprocess.check_output(
                ["git", "-C", str(wt), "stash", "show", "-u", "-p", "stash@{0}"],
                text=True,
            )
            self.assertIn("export const a = 42;", stash_diff)
            self.assertIn("export const ita = 'keep-me';", stash_diff)
            self.assertIn("ita-empty.ts", stash_diff)
            self.assertIn("export const u = 9;", stash_diff)

            # 2. Linked worktree detached HEAD with `git reset --mixed -N HEAD~1` (live incident reproducer)
            linked = root / "linked-wt"
            subprocess.run(["git", "-C", str(base), "worktree", "add", "--detach", str(linked), c2], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(linked), "reset", "--mixed", "-N", "HEAD~1"], check=True, capture_output=True)
            with _isolated_state_dir(root / "state2"), redirect_stdout(io.StringIO()):
                linked_msg = tp.autostash_worktree(linked)
            self.assertIsNotNone(linked_msg)
            linked_status = subprocess.check_output(["git", "-C", str(linked), "status", "--porcelain"], text=True)
            self.assertEqual(linked_status.strip(), "")
            linked_diff = subprocess.check_output(
                ["git", "-C", str(linked), "stash", "show", "-u", "-p", "stash@{0}"],
                text=True,
            )
            self.assertIn("export const v = 2;", linked_diff)
            self.assertIn("export const added = true;", linked_diff)

    def test_gitignore_matched_ita_preserved_and_worktree_clean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(
                wt,
                {
                    "tracked.txt": "base\n",
                    ".gitignore": "*.ignored\nignored_dir/\n",
                },
                "init",
            )
            (wt / "secret.ignored").write_text("ignored-ita-secret\n", encoding="utf-8")
            (wt / "ignored_dir").mkdir()
            (wt / "ignored_dir/nested.txt").write_text("nested-ignored-ita\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(wt), "add", "-f", "-N", "secret.ignored", "ignored_dir/nested.txt"],
                check=True,
            )

            with _isolated_state_dir(root / "state"), redirect_stdout(io.StringIO()):
                stash_msg = tp.autostash_worktree(wt)

            self.assertIsNotNone(stash_msg)
            st_after = subprocess.check_output(["git", "-C", str(wt), "status", "--porcelain"], text=True)
            self.assertEqual(st_after.strip(), "")
            self.assertFalse((wt / "secret.ignored").exists())
            self.assertFalse((wt / "ignored_dir/nested.txt").exists())
            stash_diff = subprocess.check_output(
                ["git", "-C", str(wt), "stash", "show", "-u", "-p", "stash@{0}"],
                text=True,
            )
            self.assertIn("ignored-ita-secret", stash_diff)
            self.assertIn("nested-ignored-ita", stash_diff)

    def test_special_char_ita_filenames_preserved_without_glob_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(wt, {"tracked.txt": "base\n", ".gitignore": "*.ignored\n"}, "init")
            weird_name = "-weird * ? [a] 'single' \"double\" name.txt"
            magic_name = ":(top)magic.txt"
            (wt / weird_name).write_text("weird-ita-body\n", encoding="utf-8")
            (wt / magic_name).write_text("magic-ita-body\n", encoding="utf-8")
            # Decoy ignored file that a non-literal `*` glob would accidentally match if --literal-pathspecs were missing
            (wt / "-weird decoy.ignored").write_text("must-not-be-staged\n", encoding="utf-8")
            subprocess.run(
                ["git", "--literal-pathspecs", "-C", str(wt), "add", "-N", "--", weird_name, magic_name],
                check=True,
            )

            with _isolated_state_dir(root / "state"), redirect_stdout(io.StringIO()):
                stash_msg = tp.autostash_worktree(wt)

            self.assertIsNotNone(stash_msg)
            st_after = subprocess.check_output(["git", "-C", str(wt), "status", "--porcelain"], text=True)
            self.assertEqual(st_after.strip(), "")
            stash_diff = subprocess.check_output(
                ["git", "-C", str(wt), "stash", "show", "-u", "-p", "stash@{0}"],
                text=True,
            )
            self.assertIn("weird-ita-body", stash_diff)
            self.assertIn("magic-ita-body", stash_diff)
            self.assertNotIn("must-not-be-staged", stash_diff)
            self.assertTrue((wt / "-weird decoy.ignored").is_file())

    def test_deleted_on_disk_ita_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Deleted-on-disk ITA + existing ITA + modified tracked file -> succeeds & preserves real edits
            wt1 = root / "wt1"
            _git_init_commit(wt1, {"tracked.txt": "v1\n"}, "init")
            (wt1 / "tracked.txt").write_text("v2-modified\n", encoding="utf-8")
            (wt1 / "keep-ita.txt").write_text("keep-ita-content\n", encoding="utf-8")
            (wt1 / "gone-ita.txt").write_text("deleted-before-autostash\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt1), "add", "-N", "keep-ita.txt", "gone-ita.txt"], check=True)
            (wt1 / "gone-ita.txt").unlink()

            with _isolated_state_dir(root / "state1"), redirect_stdout(io.StringIO()):
                msg1 = tp.autostash_worktree(wt1)
            self.assertIsNotNone(msg1)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt1), "status", "--porcelain"], text=True).strip(),
                "",
            )
            diff1 = subprocess.check_output(["git", "-C", str(wt1), "stash", "show", "-u", "-p", "stash@{0}"], text=True)
            self.assertIn("v2-modified", diff1)
            self.assertIn("keep-ita-content", diff1)

            # 2. ONLY a deleted-on-disk ITA entry -> succeeds and leaves worktree clean
            wt2 = root / "wt2"
            _git_init_commit(wt2, {"tracked.txt": "v1\n"}, "init")
            (wt2 / "only-gone.txt").write_text("bye\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt2), "add", "-N", "only-gone.txt"], check=True)
            (wt2 / "only-gone.txt").unlink()
            with _isolated_state_dir(root / "state2"), redirect_stdout(io.StringIO()):
                tp.autostash_worktree(wt2)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt2), "status", "--porcelain"], text=True).strip(),
                "",
            )

            # 3. Concurrent unlink AFTER diff-files --diff-filter=A and BEFORE add -f (only dirty entry):
            #    add -f cleans dead entry, stash push says "No local changes to save", APPLYING_FLAG unlinked, returns None
            wt3 = root / "wt3"
            _git_init_commit(wt3, {"tracked.txt": "v1\n"}, "init")
            (wt3 / "race-ita.txt").write_text("raced\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt3), "add", "-N", "race-ita.txt"], check=True)
            state3 = root / "state3"
            state3.mkdir()
            flag3 = state3 / "applying.flag"
            flag3.write_text("in-progress\n", encoding="utf-8")
            orig_run_bytes = tp._run_git_bytes

            def _unlink_before_add(cmd, **kwargs):
                if "add" in cmd and "--pathspec-from-file=-" in cmd:
                    (wt3 / "race-ita.txt").unlink(missing_ok=True)
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state3),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_unlink_before_add),
                redirect_stdout(io.StringIO()),
            ):
                msg3 = tp.autostash_worktree(wt3)
            self.assertIsNone(msg3)
            self.assertFalse(flag3.exists())
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt3), "status", "--porcelain"], text=True).strip(),
                "",
            )

            # 4. Deleted-on-disk ITA replaced by a directory with files (D/F conflict) -> fails closed, preserves data + flag
            wt4 = root / "wt4"
            _git_init_commit(wt4, {"tracked.txt": "v1\n"}, "init")
            (wt4 / "foo").write_text("was-file\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt4), "add", "-N", "foo"], check=True)
            (wt4 / "foo").unlink()
            (wt4 / "foo").mkdir()
            (wt4 / "foo/inner.txt").write_text("precious-inner\n", encoding="utf-8")
            state4 = root / "state4"
            state4.mkdir()
            flag4 = state4 / "applying.flag"
            flag4.write_text("in-progress\n", encoding="utf-8")
            with _isolated_state_dir(state4), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError):
                    tp.autostash_worktree(wt4)
            self.assertTrue(flag4.exists(), "APPLYING_FLAG must be preserved when stash push fails on D/F conflict")
            self.assertEqual((wt4 / "foo/inner.txt").read_text(encoding="utf-8"), "precious-inner\n")

    def test_applying_flag_preserved_on_failure_and_unlinked_only_after_verified_clean_stash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Simulated git stash push failure -> SyncError (with stdout+stderr), APPLYING_FLAG preserved;
            #    subsequent clean retry uses t3-patch-aborted-apply- prefix and unlinks APPLYING_FLAG.
            wt = root / "wt"
            _git_init_commit(wt, {"a.txt": "v1\n"}, "init")
            (wt / "a.txt").write_text("v2\n", encoding="utf-8")
            state_dir = root / "state"
            state_dir.mkdir()
            flag = state_dir / "applying.flag"
            flag.write_text("0.1.18\n", encoding="utf-8")
            orig_run = tp.run_cmd

            def _fail_stash(cmd, **kwargs):
                if "stash" in cmd and "push" in cmd:
                    return 128, "a.txt: needs merge\n", "error: could not write index\n"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "run_cmd", side_effect=_fail_stash),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx:
                    tp.autostash_worktree(wt)
            self.assertIn("needs merge", str(ctx.exception))
            self.assertIn("could not write index", str(ctx.exception))
            self.assertTrue(flag.exists(), "APPLYING_FLAG must remain intact when git stash push fails")

            # Retry cleanly -> succeeds with aborted-apply prefix and unlinks APPLYING_FLAG
            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                msg = tp.autostash_worktree(wt)
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertTrue(msg.startswith("t3-patch-aborted-apply-"))
            self.assertFalse(flag.exists(), "APPLYING_FLAG must be unlinked after verified clean stash")

            # 2. Unmerged conflict when initial ls-files -u fails transiently -> diff-files --diff-filter=U
            #    fails closed with SyncError, preserves APPLYING_FLAG, and never runs add -f on ITA entries!
            wt_u = root / "wt_unmerged"
            _git_init_commit(wt_u, {"c.txt": "base\n"}, "base")
            subprocess.run(["git", "-C", str(wt_u), "checkout", "-q", "-b", "other"], check=True)
            _git_init_commit(wt_u, {"c.txt": "other-side\n"}, "other")
            subprocess.run(["git", "-C", str(wt_u), "checkout", "-q", "-"], check=True)
            _git_init_commit(wt_u, {"c.txt": "main-side\n"}, "main")
            merge_proc = subprocess.run(["git", "-C", str(wt_u), "merge", "other"], capture_output=True, text=True)
            self.assertNotEqual(merge_proc.returncode, 0)
            (wt_u / "ita-during-conflict.txt").write_text("ita\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_u), "add", "-N", "ita-during-conflict.txt"], check=True)

            state_u = root / "state_u"
            state_u.mkdir()
            flag_u = state_u / "applying.flag"
            flag_u.write_text("0.1.18\n", encoding="utf-8")
            orig_run_bytes = tp._run_git_bytes
            add_called: list[list[str]] = []

            def _timeout_ls_files_u(cmd, **kwargs):
                if "ls-files" in cmd and "-u" in cmd:
                    return 124, b"", b"timed out"
                if "add" in cmd and "--pathspec-from-file=-" in cmd:
                    add_called.append(list(cmd))
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_u),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_timeout_ls_files_u),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_u:
                    tp.autostash_worktree(wt_u)
            self.assertIn("unmerged index entries", str(ctx_u.exception))
            self.assertIn("c.txt", str(ctx_u.exception))
            self.assertTrue(flag_u.exists(), "APPLYING_FLAG must be preserved on unmerged fail-closed")
            self.assertEqual(add_called, [], "must not mutate index with add -f when unmerged entries exist")

            # 3. diff-files --diff-filter=A failure & add -f failure both fail closed and preserve APPLYING_FLAG
            wt_err = root / "wt_err"
            _git_init_commit(wt_err, {"a.txt": "v1\n"}, "init")
            (wt_err / "ita.txt").write_text("ita\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_err), "add", "-N", "ita.txt"], check=True)
            state_e = root / "state_e"
            state_e.mkdir()
            flag_e = state_e / "applying.flag"
            flag_e.write_text("0.1.18\n", encoding="utf-8")

            def _fail_diff_files_a(cmd, **kwargs):
                if "diff-files" in cmd and "--diff-filter=A" in cmd:
                    return 128, b"", b"fatal: diff-files A error"
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_e),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_fail_diff_files_a),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_df:
                    tp.autostash_worktree(wt_err)
            self.assertIn("diff-files A error", str(ctx_df.exception))
            self.assertTrue(flag_e.exists())

            def _fail_add_f(cmd, **kwargs):
                if "add" in cmd and "--pathspec-from-file=-" in cmd:
                    return 128, b"", b"fatal: add -f denied"
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_e),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_fail_add_f),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_add:
                    tp.autostash_worktree(wt_err)
            self.assertIn("add -f denied", str(ctx_add.exception))
            self.assertTrue(flag_e.exists())

    def test_post_stash_dirty_or_failed_status_fails_closed_preserving_applying_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Real dirty submodule: git stash push -u exits 0 ("No local changes to save") leaving ` M sub`!
            #    autostash_worktree MUST fail closed with SyncError and preserve APPLYING_FLAG.
            sub_src = root / "sub_src"
            _git_init_commit(sub_src, {"s.txt": "sub-base\n"}, "sub-init")
            wt_sub = root / "wt_sub"
            _git_init_commit(wt_sub, {"a.txt": "v1\n"}, "init")
            subprocess.run(
                ["git", "-C", str(wt_sub), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(wt_sub), "commit", "-q", "-m", "add-sub"], check=True)
            (wt_sub / "sub/s.txt").write_text("dirty-inside-submodule\n", encoding="utf-8")

            state_sub = root / "state_sub"
            state_sub.mkdir()
            flag_sub = state_sub / "applying.flag"
            flag_sub.write_text("0.1.18\n", encoding="utf-8")

            with _isolated_state_dir(state_sub), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_sub:
                    tp.autostash_worktree(wt_sub)
            self.assertIn("still dirty after git stash push -u", str(ctx_sub.exception))
            self.assertIn("sub", str(ctx_sub.exception))
            self.assertTrue(flag_sub.exists(), "APPLYING_FLAG must be preserved when post-stash status is non-empty")

            # 2. Simulated post-stash `git status --porcelain` failure (rc != 0) -> SyncError + APPLYING_FLAG preserved
            wt2 = root / "wt2"
            _git_init_commit(wt2, {"a.txt": "v1\n"}, "init")
            (wt2 / "a.txt").write_text("v2\n", encoding="utf-8")
            state2 = root / "state2"
            state2.mkdir()
            flag2 = state2 / "applying.flag"
            flag2.write_text("0.1.18\n", encoding="utf-8")
            orig_run = tp.run_cmd
            status_calls = 0

            def _fail_second_status(cmd, **kwargs):
                nonlocal status_calls
                if "status" in cmd and "--porcelain" in cmd:
                    status_calls += 1
                    if status_calls == 2:
                        return 128, "", "fatal: post-stash status I/O error"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(state2),
                mock.patch.object(tp, "run_cmd", side_effect=_fail_second_status),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_st:
                    tp.autostash_worktree(wt2)
            self.assertEqual(status_calls, 2)
            self.assertIn("post-stash git status failed", str(ctx_st.exception))
            self.assertIn("post-stash status I/O error", str(ctx_st.exception))
            self.assertTrue(flag2.exists(), "APPLYING_FLAG must be preserved when post-stash status check fails")

    def test_unmerged_ls_files_u_fail_closed_preserves_conflicts_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. UU + untracked file with APPLYING_FLAG absent -> fails closed preserving BOTH files & user edits
            wt_uu = root / "wt_uu"
            _git_init_commit(wt_uu, {"c.txt": "base\n"}, "base")
            subprocess.run(["git", "-C", str(wt_uu), "checkout", "-q", "-b", "other"], check=True)
            _git_init_commit(wt_uu, {"c.txt": "other-side\n"}, "other")
            subprocess.run(["git", "-C", str(wt_uu), "checkout", "-q", "-"], check=True)
            _git_init_commit(wt_uu, {"c.txt": "main-side\n"}, "main")
            m_uu = subprocess.run(["git", "-C", str(wt_uu), "merge", "other"], capture_output=True, text=True)
            self.assertNotEqual(m_uu.returncode, 0)
            (wt_uu / "c.txt").write_text("user-manual-resolution\n", encoding="utf-8")
            (wt_uu / "keep-untracked.txt").write_text("precious-untracked\n", encoding="utf-8")

            with _isolated_state_dir(root / "state_uu"), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_uu:
                    tp.autostash_worktree(wt_uu)
            self.assertIn("unmerged conflict entries", str(ctx_uu.exception))
            self.assertIn("c.txt", str(ctx_uu.exception))
            self.assertEqual((wt_uu / "c.txt").read_text(encoding="utf-8"), "user-manual-resolution\n")
            self.assertEqual((wt_uu / "keep-untracked.txt").read_text(encoding="utf-8"), "precious-untracked\n")
            self.assertTrue(
                subprocess.check_output(["git", "-C", str(wt_uu), "ls-files", "-u"], text=True).strip(),
                "unmerged index entries must remain untouched when APPLYING_FLAG is absent",
            )

            # 2. AA + untracked file with APPLYING_FLAG absent -> fails closed preserving BOTH files
            wt_aa = root / "wt_aa"
            _git_init_commit(wt_aa, {"base.txt": "base\n"}, "base")
            subprocess.run(["git", "-C", str(wt_aa), "checkout", "-q", "-b", "other"], check=True)
            _git_init_commit(wt_aa, {"aa.txt": "other-aa\n"}, "other-aa")
            subprocess.run(["git", "-C", str(wt_aa), "checkout", "-q", "-"], check=True)
            _git_init_commit(wt_aa, {"aa.txt": "main-aa\n"}, "main-aa")
            m_aa = subprocess.run(["git", "-C", str(wt_aa), "merge", "other"], capture_output=True, text=True)
            self.assertNotEqual(m_aa.returncode, 0)
            (wt_aa / "aa.txt").write_text("user-aa-resolution\n", encoding="utf-8")
            (wt_aa / "keep-aa-untracked.txt").write_text("keep-aa-untracked\n", encoding="utf-8")

            with _isolated_state_dir(root / "state_aa"), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_aa:
                    tp.autostash_worktree(wt_aa)
            self.assertIn("unmerged conflict entries", str(ctx_aa.exception))
            self.assertIn("aa.txt", str(ctx_aa.exception))
            self.assertEqual((wt_aa / "aa.txt").read_text(encoding="utf-8"), "user-aa-resolution\n")
            self.assertEqual((wt_aa / "keep-aa-untracked.txt").read_text(encoding="utf-8"), "keep-aa-untracked\n")

            # 3. APPLYING_FLAG present + UU + untracked file (even with status.showUntrackedFiles=no!) ->
            #    refuses BEFORE writing any backup diff, preserves BOTH files & APPLYING_FLAG across repeated retries
            subprocess.run(["git", "-C", str(wt_uu), "config", "status.showUntrackedFiles", "no"], check=True)
            state_flag_u = root / "state_flag_u"
            state_flag_u.mkdir()
            flag_u = state_flag_u / "applying.flag"
            flag_u.write_text("0.1.18\n", encoding="utf-8")

            for _ in range(2):
                with _isolated_state_dir(state_flag_u), redirect_stdout(io.StringIO()):
                    with self.assertRaises(tp.SyncError) as ctx_fu:
                        tp.autostash_worktree(wt_uu)
                self.assertIn("untracked files", str(ctx_fu.exception))
                self.assertIn("keep-untracked.txt", str(ctx_fu.exception))
                self.assertEqual((wt_uu / "c.txt").read_text(encoding="utf-8"), "user-manual-resolution\n")
                self.assertEqual((wt_uu / "keep-untracked.txt").read_text(encoding="utf-8"), "precious-untracked\n")
                self.assertTrue(flag_u.exists(), "APPLYING_FLAG must remain intact when refusing cleanup over untracked files")
                self.assertEqual(
                    list(state_flag_u.glob("aborted-conflict-*.diff")),
                    [],
                    "refused unmerged retry must create 0 backup files",
                )

            # 4. APPLYING_FLAG present + UU with ZERO untracked files -> cleans interrupted apply via reset --hard
            #    (never git clean -fd), saves diff backup, unlinks APPLYING_FLAG, leaves worktree clean
            (wt_uu / "keep-untracked.txt").unlink()
            with _isolated_state_dir(state_flag_u), redirect_stdout(io.StringIO()):
                res_clean = tp.autostash_worktree(wt_uu)
            self.assertIsNone(res_clean)
            self.assertFalse(flag_u.exists(), "APPLYING_FLAG must be unlinked after clean interrupted-apply reset")
            self.assertEqual((wt_uu / "c.txt").read_text(encoding="utf-8"), "main-side\n")
            saved_diffs = list(state_flag_u.glob("aborted-conflict-*.diff"))
            self.assertEqual(len(saved_diffs), 1)
            self.assertIn("user-manual-resolution", saved_diffs[0].read_text(encoding="utf-8"))
            self.assertEqual(
                subprocess.check_output(
                    ["git", "-C", str(wt_uu), "status", "--porcelain", "--untracked-files=all"],
                    text=True,
                ).strip(),
                "",
            )

    def test_status_config_overrides_catch_untracked_and_dirty_submodules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. status.showUntrackedFiles=no in repo config must NOT hide untracked files
            wt_u = root / "wt_u"
            _git_init_commit(wt_u, {"a.txt": "v1\n"}, "init")
            subprocess.run(["git", "-C", str(wt_u), "config", "status.showUntrackedFiles", "no"], check=True)
            (wt_u / "hidden.txt").write_text("must-be-stashed\n", encoding="utf-8")
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt_u), "status", "--porcelain"], text=True).strip(),
                "",
                "sanity: unhardened git status hides hidden.txt when status.showUntrackedFiles=no",
            )
            with _isolated_state_dir(root / "state_u"), redirect_stdout(io.StringIO()):
                msg_u = tp.autostash_worktree(wt_u)
            self.assertIsNotNone(msg_u)
            self.assertFalse((wt_u / "hidden.txt").exists())
            stash_diff = subprocess.check_output(
                ["git", "-C", str(wt_u), "stash", "show", "-u", "-p", "stash@{0}"],
                text=True,
            )
            self.assertIn("must-be-stashed", stash_diff)

            # 2. diff.ignoreSubmodules=all & submodule.sub.ignore=all must NOT hide dirty submodules
            sub_src = root / "sub_src"
            _git_init_commit(sub_src, {"s.txt": "sub-v1\n"}, "sub-init")
            wt_sub = root / "wt_sub"
            _git_init_commit(wt_sub, {"a.txt": "v1\n"}, "init")
            subprocess.run(
                ["git", "-C", str(wt_sub), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(wt_sub), "commit", "-q", "-m", "add-sub"], check=True)
            subprocess.run(["git", "-C", str(wt_sub), "config", "diff.ignoreSubmodules", "all"], check=True)
            subprocess.run(["git", "-C", str(wt_sub), "config", "submodule.sub.ignore", "all"], check=True)
            (wt_sub / "sub/s.txt").write_text("dirty-sub-hidden-by-config\n", encoding="utf-8")
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt_sub), "status", "--porcelain"], text=True).strip(),
                "",
                "sanity: unhardened git status hides dirty submodule when diff.ignoreSubmodules=all",
            )
            state_sub = root / "state_sub"
            state_sub.mkdir()
            flag_sub = state_sub / "applying.flag"
            flag_sub.write_text("0.1.18\n", encoding="utf-8")
            with _isolated_state_dir(state_sub), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_sub:
                    tp.autostash_worktree(wt_sub)
            self.assertIn("still dirty after git stash push -u", str(ctx_sub.exception))
            self.assertIn("sub", str(ctx_sub.exception))
            self.assertTrue(flag_sub.exists())

    def test_raw_bytes_cr_collision_and_non_utf8_ita_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(wt, {"tracked.txt": "base\n"}, "init")
            # Force raw non-UTF-8 bytes in `git status --porcelain` too (verifying run_cmd errors='replace')
            subprocess.run(["git", "-C", str(wt), "config", "core.quotepath", "false"], check=True)

            wt_b = os.fsencode(wt)
            with open(os.path.join(wt_b, b"foo\r"), "wb") as fh:
                fh.write(b"ita-cr-only\n")
            with open(os.path.join(wt_b, b"foo\n"), "wb") as fh:
                fh.write(b"untracked-lf-only\n")
            with open(os.path.join(wt_b, b"bad\xff.txt"), "wb") as fh:
                fh.write(b"non-utf8-ita-body\n")
            subprocess.run(
                [
                    "git",
                    "--literal-pathspecs",
                    "-C",
                    str(wt),
                    "add",
                    "-N",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ],
                input=b"foo\r\x00bad\xff.txt\x00",
                check=True,
            )

            with _isolated_state_dir(root / "state"), redirect_stdout(io.StringIO()):
                msg = tp.autostash_worktree(wt)

            self.assertIsNotNone(msg)
            self.assertEqual(
                subprocess.check_output(
                    ["git", "-C", str(wt), "status", "--porcelain", "-z", "--untracked-files=all"],
                ),
                b"",
            )
            # Index tree (stash@{0}^2) MUST contain foo\r and bad\xff.txt, NEVER foo\n (no CR->LF collision!)
            idx_tree = [
                p
                for p in subprocess.check_output(
                    ["git", "-C", str(wt), "ls-tree", "-z", "--name-only", "stash@{0}^2"]
                ).split(b"\x00")
                if p
            ]
            self.assertIn(b"foo\r", idx_tree)
            self.assertIn(b"bad\xff.txt", idx_tree)
            self.assertNotIn(b"foo\n", idx_tree)
            # Untracked tree (stash@{0}^3) MUST contain foo\n and NOT foo\r
            untr_tree = [
                p
                for p in subprocess.check_output(
                    ["git", "-C", str(wt), "ls-tree", "-z", "--name-only", "stash@{0}^3"]
                ).split(b"\x00")
                if p
            ]
            self.assertIn(b"foo\n", untr_tree)
            self.assertNotIn(b"foo\r", untr_tree)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt), "cat-file", "blob", b"stash@{0}^2:foo\r"]),
                b"ita-cr-only\n",
            )
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt), "cat-file", "blob", b"stash@{0}^2:bad\xff.txt"]),
                b"non-utf8-ita-body\n",
            )
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt), "cat-file", "blob", b"stash@{0}^3:foo\n"]),
                b"untracked-lf-only\n",
            )

            # _run_git_bytes converts OSError & TimeoutExpired cleanly into fail-closed non-zero rc -> SyncError
            (wt / "tracked.txt").write_text("dirty\n", encoding="utf-8")
            with (
                _isolated_state_dir(root / "state_err"),
                mock.patch.object(tp.subprocess, "run", side_effect=OSError(errno.EIO, "simulated eio")),
                redirect_stdout(io.StringIO()),
            ):
                rc_b, out_b, err_b = tp._run_git_bytes(["git", "diff-files"])
                self.assertEqual(rc_b, 126)
                self.assertEqual(out_b, b"")
                self.assertIn(b"simulated eio", err_b)
            with (
                _isolated_state_dir(root / "state_to"),
                mock.patch.object(tp.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 1)),
                redirect_stdout(io.StringIO()),
            ):
                rc_t, out_t, err_t = tp._run_git_bytes(["git", "diff-files"], timeout=1)
                self.assertEqual(rc_t, 124)
                self.assertEqual(out_t, b"")
                self.assertIn(b"timed out", err_t)

    def test_fsmonitor_and_hooks_path_never_executed_during_autostash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            _git_init_commit(wt, {"a.txt": "v1\n"}, "init")
            hooks_dir = root / "hooks"
            hooks_dir.mkdir()
            fsmon_marker = root / "fsmonitor.ran"
            hook_marker = root / "ref_tx.ran"
            fsmon_script = root / "fsmonitor.sh"
            fsmon_script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(fsmon_marker))}\nexit 0\n", encoding="utf-8")
            fsmon_script.chmod(0o755)
            ref_hook = hooks_dir / "reference-transaction"
            ref_hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(hook_marker))}\nexit 0\n", encoding="utf-8")
            ref_hook.chmod(0o755)

            subprocess.run(["git", "-C", str(wt), "config", "core.fsmonitor", str(fsmon_script)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "core.hooksPath", str(hooks_dir)], check=True)

            # 1. Dirty autostash (modified + ITA + untracked) must execute NEITHER fsmonitor NOR reference-transaction
            (wt / "a.txt").write_text("v2\n", encoding="utf-8")
            (wt / "ita.txt").write_text("ita\n", encoding="utf-8")
            (wt / "untr.txt").write_text("untr\n", encoding="utf-8")
            subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(wt), "add", "-N", "ita.txt"],
                check=True,
            )
            with _isolated_state_dir(root / "state1"), redirect_stdout(io.StringIO()):
                msg = tp.autostash_worktree(wt)
            self.assertIsNotNone(msg)
            self.assertFalse(fsmon_marker.exists(), "core.fsmonitor must NOT execute during autostash_worktree")
            self.assertFalse(hook_marker.exists(), "core.hooksPath reference-transaction must NOT execute during autostash_worktree")

            # 1b. Failed stash push ITA rollback must ALSO execute neither fsmonitor nor hooksPath
            (wt / "ita-fail.txt").write_text("ita-fail\n", encoding="utf-8")
            subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(wt), "add", "-N", "ita-fail.txt"],
                check=True,
            )
            orig_run = tp.run_cmd

            def _fail_stash_once(cmd, **kwargs):
                if "stash" in cmd and "push" in cmd:
                    return 128, "", "fatal: fail stash"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(root / "state1b"),
                mock.patch.object(tp, "run_cmd", side_effect=_fail_stash_once),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError):
                    tp.autostash_worktree(wt)
            self.assertFalse(fsmon_marker.exists(), "core.fsmonitor must NOT execute during failed-stash ITA rollback")
            self.assertFalse(hook_marker.exists(), "core.hooksPath must NOT execute during failed-stash ITA rollback")

            # Cleanly stash the rolled-back ITA entry via autostash_worktree before the unhardened sanity check
            with _isolated_state_dir(root / "state1c"), redirect_stdout(io.StringIO()):
                msg1c = tp.autostash_worktree(wt)
            self.assertIsNotNone(msg1c)
            self.assertFalse(fsmon_marker.exists())
            self.assertFalse(hook_marker.exists())

            # 2. Non-vacuous sanity check: unhardened git commands DO execute both scripts
            (wt / "a.txt").write_text("v3\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wt), "stash", "push", "-u", "-m", "unhardened"], check=True, capture_output=True)
            self.assertTrue(fsmon_marker.exists(), "sanity: unhardened git status triggers core.fsmonitor")
            self.assertTrue(hook_marker.exists(), "sanity: unhardened git stash triggers reference-transaction hook")

    def test_failed_stash_push_restores_materialized_ita_back_to_ita_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Simulated stash push failure after add -f restores good-ita.txt + gitignored ITA back to ` A` (not `A `)
            wt1 = root / "wt1"
            _git_init_commit(wt1, {"a.txt": "v1\n", ".gitignore": "*.ignored\n"}, "init")
            (wt1 / "good-ita.txt").write_text("keep-ita\n", encoding="utf-8")
            (wt1 / "secret.ignored").write_text("keep-ignored-ita\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt1), "add", "-f", "-N", "good-ita.txt", "secret.ignored"], check=True)
            state1 = root / "state1"
            state1.mkdir()
            flag1 = state1 / "applying.flag"
            flag1.write_text("0.1.18\n", encoding="utf-8")
            orig_run = tp.run_cmd

            def _fail_stash_push(cmd, **kwargs):
                if "stash" in cmd and "push" in cmd:
                    return 128, "", "fatal: simulated stash failure"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(state1),
                mock.patch.object(tp, "run_cmd", side_effect=_fail_stash_push),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError):
                    tp.autostash_worktree(wt1)
            self.assertTrue(flag1.exists())
            st1 = subprocess.check_output(["git", "-C", str(wt1), "status", "--porcelain"], text=True)
            self.assertIn(" A good-ita.txt", st1)
            self.assertIn(" A secret.ignored", st1)
            self.assertNotIn("A  good-ita.txt", st1)
            self.assertNotIn("A  secret.ignored", st1)
            self.assertEqual((wt1 / "good-ita.txt").read_text(encoding="utf-8"), "keep-ita\n")

            # 2. Real D/F conflict on another file `foo` alongside `good-ita.txt` -> stash push fails,
            #    good-ita.txt is rolled back to ` A`, foo/inner.txt is preserved
            wt2 = root / "wt2"
            _git_init_commit(wt2, {"a.txt": "v1\n"}, "init")
            (wt2 / "good-ita.txt").write_text("keep-me-ita\n", encoding="utf-8")
            (wt2 / "foo").write_text("was-file\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt2), "add", "-N", "good-ita.txt", "foo"], check=True)
            (wt2 / "foo").unlink()
            (wt2 / "foo").mkdir()
            (wt2 / "foo/inner.txt").write_text("precious-inner\n", encoding="utf-8")
            with _isolated_state_dir(root / "state2"), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError):
                    tp.autostash_worktree(wt2)
            st2 = subprocess.check_output(["git", "-C", str(wt2), "status", "--porcelain"], text=True)
            self.assertIn(" A good-ita.txt", st2)
            self.assertNotIn("A  good-ita.txt", st2)
            self.assertEqual((wt2 / "good-ita.txt").read_text(encoding="utf-8"), "keep-me-ita\n")
            self.assertEqual((wt2 / "foo/inner.txt").read_text(encoding="utf-8"), "precious-inner\n")

    def test_locale_independent_stash_detection_and_stash_list_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Localized no-op stdout ("Aucune modification locale à enregistrer") returns None via refs/stash comparison
            #    both when no prior stash exists AND when an earlier stash already exists!
            wt = root / "wt"
            _git_init_commit(wt, {"a.txt": "v1\n"}, "init")
            orig_run = tp.run_cmd
            orig_run_bytes = tp._run_git_bytes

            for case_idx, seed_prior_stash in enumerate((False, True)):
                if seed_prior_stash:
                    (wt / "a.txt").write_text("prior-stash-edit\n", encoding="utf-8")
                    subprocess.run(["git", "-C", str(wt), "stash", "push", "-u", "-m", "prior-stash"], check=True, capture_output=True)
                (wt / "race-ita.txt").write_text("raced\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(wt), "add", "-N", "race-ita.txt"], check=True)
                state_dir = root / f"state_fr_{case_idx}"
                state_dir.mkdir()
                flag = state_dir / "applying.flag"
                flag.write_text("0.1.18\n", encoding="utf-8")

                def _unlink_before_add(cmd, **kwargs):
                    if "add" in cmd and "--pathspec-from-file=-" in cmd:
                        (wt / "race-ita.txt").unlink(missing_ok=True)
                    return orig_run_bytes(cmd, **kwargs)

                def _french_noop_stdout(cmd, **kwargs):
                    rc, out, err = orig_run(cmd, **kwargs)
                    if "stash" in cmd and "push" in cmd and rc == 0:
                        return rc, "Aucune modification locale à enregistrer\n", err
                    return rc, out, err

                with (
                    _isolated_state_dir(state_dir),
                    mock.patch.object(tp, "_run_git_bytes", side_effect=_unlink_before_add),
                    mock.patch.object(tp, "run_cmd", side_effect=_french_noop_stdout),
                    redirect_stdout(io.StringIO()),
                ):
                    res = tp.autostash_worktree(wt)
                self.assertIsNone(res, f"localized no-op must return None (seed_prior_stash={seed_prior_stash})")
                self.assertFalse(flag.exists())

            # 2. Real stash created -> returns msg even if stdout is localized/spoofed, AND exact -m msg is in `git stash list`
            (wt / "a.txt").write_text("v2-real-edit\n", encoding="utf-8")

            def _spoof_noop_stdout_on_real_stash(cmd, **kwargs):
                rc, out, err = orig_run(cmd, **kwargs)
                if "stash" in cmd and "push" in cmd and rc == 0:
                    return rc, "No local changes to save\n", err
                return rc, out, err

            with (
                _isolated_state_dir(root / "state_real"),
                mock.patch.object(tp, "run_cmd", side_effect=_spoof_noop_stdout_on_real_stash),
                redirect_stdout(io.StringIO()),
            ):
                msg = tp.autostash_worktree(wt)
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertTrue(msg.startswith("t3-patch-autostash-"))
            stash_list = subprocess.check_output(["git", "-C", str(wt), "stash", "list"], text=True)
            self.assertIn(msg, stash_list.splitlines()[0])

    def test_applying_flag_invalid_types_unwritable_dir_and_diff_files_u_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. APPLYING_FLAG as directory (clean AND dirty worktree) -> controlled SyncError (never IsADirectoryError)
            wt_dir = root / "wt_dir"
            _git_init_commit(wt_dir, {"a.txt": "v1\n"}, "init")
            state_dir = root / "state_dir"
            (state_dir / "applying.flag").mkdir(parents=True)
            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_clean_dir:
                    tp.autostash_worktree(wt_dir)
            self.assertIn("applying flag", str(ctx_clean_dir.exception).lower())

            (wt_dir / "a.txt").write_text("v2\n", encoding="utf-8")
            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_dirty_dir:
                    tp.autostash_worktree(wt_dir)
            self.assertIn("applying flag", str(ctx_dirty_dir.exception).lower())
            self.assertEqual(
                (wt_dir / "a.txt").read_text(encoding="utf-8"),
                "v2\n",
                "dirty worktree must not be stashed/mutated when APPLYING_FLAG is an invalid directory",
            )

            # 2. APPLYING_FLAG as broken symlink (clean AND dirty) -> controlled SyncError, never silently ignored
            wt_sym = root / "wt_sym"
            _git_init_commit(wt_sym, {"a.txt": "v1\n"}, "init")
            state_sym = root / "state_sym"
            state_sym.mkdir()
            broken_flag = state_sym / "applying.flag"
            broken_flag.symlink_to(root / "definitely-does-not-exist")
            self.assertTrue(broken_flag.is_symlink())
            self.assertFalse(broken_flag.exists())
            with _isolated_state_dir(state_sym), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_clean_sym:
                    tp.autostash_worktree(wt_sym)
            self.assertIn("symlink", str(ctx_clean_sym.exception).lower())
            self.assertTrue(broken_flag.is_symlink())

            (wt_sym / "a.txt").write_text("v2-sym\n", encoding="utf-8")
            with _isolated_state_dir(state_sym), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_dirty_sym:
                    tp.autostash_worktree(wt_sym)
            self.assertIn("symlink", str(ctx_dirty_sym.exception).lower())
            self.assertEqual((wt_sym / "a.txt").read_text(encoding="utf-8"), "v2-sym\n")

            # 2b. APPLYING_FLAG as live symlink -> controlled SyncError, target file untouched
            target_file = root / "target-outside.txt"
            target_file.write_text("do-not-unlink\n", encoding="utf-8")
            state_live = root / "state_live"
            state_live.mkdir()
            (state_live / "applying.flag").symlink_to(target_file)
            with _isolated_state_dir(state_live), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_live_sym:
                    tp.autostash_worktree(wt_sym)
            self.assertIn("symlink", str(ctx_live_sym.exception).lower())
            self.assertEqual(target_file.read_text(encoding="utf-8"), "do-not-unlink\n")

            # 3. APPLYING_FLAG as regular file in unwritable directory -> controlled SyncError (never PermissionError)
            wt_ro = root / "wt_ro"
            _git_init_commit(wt_ro, {"a.txt": "v1\n"}, "init")
            state_ro = root / "state_ro"
            state_ro.mkdir()
            ro_flag = state_ro / "applying.flag"
            ro_flag.write_text("0.1.18\n", encoding="utf-8")
            state_ro.chmod(0o555)
            try:
                with _isolated_state_dir(state_ro), redirect_stdout(io.StringIO()):
                    with self.assertRaises(tp.SyncError) as ctx_ro:
                        tp.autostash_worktree(wt_ro)
                self.assertIn("failed to remove applying flag", str(ctx_ro.exception))
            finally:
                state_ro.chmod(0o755)

            # 4. diff-files --diff-filter=U non-zero rc (`rc_unm != 0`) -> SyncError, preserves APPLYING_FLAG, never runs add -f
            wt_unm_err = root / "wt_unm_err"
            _git_init_commit(wt_unm_err, {"a.txt": "v1\n"}, "init")
            (wt_unm_err / "ita.txt").write_text("ita\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_unm_err), "add", "-N", "ita.txt"], check=True)
            state_unm = root / "state_unm"
            state_unm.mkdir()
            flag_unm = state_unm / "applying.flag"
            flag_unm.write_text("0.1.18\n", encoding="utf-8")
            orig_run_bytes = tp._run_git_bytes
            add_or_stash_calls: list[list[str]] = []

            def _fail_diff_files_u(cmd, **kwargs):
                if "diff-files" in cmd and "--diff-filter=U" in cmd:
                    return 128, b"", b"fatal: diff-files U failed"
                if "add" in cmd and "--pathspec-from-file=-" in cmd:
                    add_or_stash_calls.append(list(cmd))
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_unm),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_fail_diff_files_u),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_unm_err:
                    tp.autostash_worktree(wt_unm_err)
            self.assertIn("diff-files U failed", str(ctx_unm_err.exception))
            self.assertTrue(flag_unm.exists(), "APPLYING_FLAG must be preserved when diff-files -U fails")
            self.assertEqual(add_or_stash_calls, [], "must not run add -f when diff-files -U fails")


class TestAutostashAndRunCmdOpusFinalFixes(unittest.TestCase):
    def _make_two_file_conflict(self, wt: Path) -> None:
        _git_init_commit(
            wt,
            {
                "c1.txt": "c1-base\n",
                "c2.txt": "c2-base\n",
                "staged_only.txt": "orig-staged-only\n",
            },
            "base",
        )
        subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "other"], check=True)
        _git_init_commit(wt, {"c1.txt": "c1-other\n", "c2.txt": "c2-other\n"}, "other")
        subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-"], check=True)
        _git_init_commit(wt, {"c1.txt": "c1-main\n", "c2.txt": "c2-main\n"}, "main")
        m = subprocess.run(["git", "-C", str(wt), "merge", "other"], capture_output=True, text=True)
        self.assertNotEqual(m.returncode, 0)

    def test_interrupted_apply_preserves_staged_resolution_and_staged_new_file_in_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            self._make_two_file_conflict(wt)

            # Resolve c1.txt AND stage it; create & stage helper.txt; stage staged_only.txt then revert worktree to HEAD!
            (wt / "c1.txt").write_text("c1-staged-resolution\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "c1.txt"], check=True)
            (wt / "helper.txt").write_text("staged-helper-body\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "helper.txt"], check=True)
            (wt / "staged_only.txt").write_text("staged-only-index-content\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "staged_only.txt"], check=True)
            (wt / "staged_only.txt").write_text("orig-staged-only\n", encoding="utf-8")
            # Keep c2.txt unmerged (UU) with unstaged resolution
            (wt / "c2.txt").write_text("c2-unstaged-resolution\n", encoding="utf-8")

            # Non-vacuous sanity check: plain `git diff` completely misses staged c1.txt and staged helper.txt!
            plain_diff = subprocess.check_output(["git", "-C", str(wt), "diff"], text=True)
            self.assertNotIn("c1-staged-resolution", plain_diff)
            self.assertNotIn("staged-helper-body", plain_diff)
            self.assertNotIn("helper.txt", plain_diff)

            state_dir = root / "state"
            state_dir.mkdir()
            flag = state_dir / "applying.flag"
            flag.write_text("0.1.18\n", encoding="utf-8")

            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                res = tp.autostash_worktree(wt)

            self.assertIsNone(res)
            self.assertFalse(flag.exists(), "APPLYING_FLAG must be unlinked after clean interrupted-apply reset")
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"], text=True).strip(),
                "",
            )
            saved_diffs = list(state_dir.glob("aborted-conflict-*.diff"))
            self.assertEqual(len(saved_diffs), 1)
            backup_text = saved_diffs[0].read_text(encoding="utf-8")
            self.assertIn("# === git diff --binary HEAD ===", backup_text)
            self.assertIn("# === git diff --binary --cached ===", backup_text)
            head_section, cached_section = backup_text.split("# === git diff --binary --cached ===", 1)
            self.assertIn("c1-staged-resolution", head_section)
            self.assertIn("helper.txt", head_section)
            self.assertIn("staged-helper-body", head_section)
            self.assertIn("c2-unstaged-resolution", head_section)
            self.assertIn("c1-staged-resolution", cached_section)
            self.assertIn("helper.txt", cached_section)
            self.assertIn("staged-helper-body", cached_section)
            self.assertIn("staged-only-index-content", cached_section)

    def test_interrupted_apply_backup_failure_aborts_before_reset_preserving_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            self._make_two_file_conflict(wt)

            (wt / "c1.txt").write_text("c1-precious-staged\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "c1.txt"], check=True)
            (wt / "helper.txt").write_text("precious-helper\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "add", "helper.txt"], check=True)
            (wt / "c2.txt").write_text("c2-precious-unstaged\n", encoding="utf-8")

            state_dir = root / "state"
            state_dir.mkdir()
            flag = state_dir / "applying.flag"
            flag.write_text("0.1.18\n", encoding="utf-8")

            orig_run_bytes = tp._run_git_bytes

            # 1a. Timeout (rc=124) on `git diff ... HEAD` -> SyncError, worktree NOT reset, flag preserved
            def _timeout_head_diff(cmd, **kwargs):
                if "diff" in cmd and "HEAD" in cmd:
                    return 124, b"", b"timed out after 30s"
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_timeout_head_diff),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(tp.SyncError, "rc=124"):
                    tp.autostash_worktree(wt)
            self.assertTrue(flag.exists())
            self.assertEqual((wt / "c1.txt").read_text(encoding="utf-8"), "c1-precious-staged\n")
            self.assertEqual((wt / "helper.txt").read_text(encoding="utf-8"), "precious-helper\n")
            self.assertEqual((wt / "c2.txt").read_text(encoding="utf-8"), "c2-precious-unstaged\n")
            self.assertIn("c2.txt", subprocess.check_output(["git", "-C", str(wt), "ls-files", "-u"], text=True))

            # 1b. Timeout (rc=124) on `git diff ... --cached` -> SyncError, worktree NOT reset
            def _timeout_cached_diff(cmd, **kwargs):
                if "diff" in cmd and "--cached" in cmd:
                    return 124, b"", b"timed out after 30s"
                return orig_run_bytes(cmd, **kwargs)

            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "_run_git_bytes", side_effect=_timeout_cached_diff),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(tp.SyncError, "rc=124"):
                    tp.autostash_worktree(wt)
            self.assertTrue(flag.exists())
            self.assertEqual((wt / "helper.txt").read_text(encoding="utf-8"), "precious-helper\n")

            # 2a. Disk-full OSError (ENOSPC) during fsync -> SyncError, partial diff cleaned up, worktree NOT reset
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp.os, "fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaisesRegex(tp.SyncError, "No space left on device"):
                    tp.autostash_worktree(wt)
            self.assertEqual(list(state_dir.glob("aborted-conflict-*.diff")), [], "partial backup must be unlinked on failure")
            self.assertTrue(flag.exists())
            self.assertEqual((wt / "c1.txt").read_text(encoding="utf-8"), "c1-precious-staged\n")
            self.assertEqual((wt / "helper.txt").read_text(encoding="utf-8"), "precious-helper\n")
            self.assertEqual((wt / "c2.txt").read_text(encoding="utf-8"), "c2-precious-unstaged\n")
            self.assertIn("c2.txt", subprocess.check_output(["git", "-C", str(wt), "ls-files", "-u"], text=True))

            # 2b. Unwritable STATE_DIR -> SyncError on open, worktree NOT reset
            ro_state = root / "state_ro"
            ro_state.mkdir()
            ro_flag = ro_state / "applying.flag"
            ro_flag.write_text("0.1.18\n", encoding="utf-8")
            ro_state.chmod(0o555)
            try:
                with _isolated_state_dir(ro_state), redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, "failed to save unmerged conflict diff"):
                        tp.autostash_worktree(wt)
            finally:
                ro_state.chmod(0o755)
            self.assertTrue(ro_flag.exists())
            self.assertEqual((wt / "helper.txt").read_text(encoding="utf-8"), "precious-helper\n")

            # 3. Unborn/orphan HEAD fails closed cleanly with SyncError
            wt_unborn = root / "wt_unborn"
            wt_unborn.mkdir()
            subprocess.run(["git", "-C", str(wt_unborn), "init", "-q"], check=True)
            (wt_unborn / "x.txt").write_text("unborn\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_unborn), "add", "x.txt"], check=True)
            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(tp.SyncError, "failed to capture unmerged conflict diff against HEAD"):
                    tp._save_unmerged_conflict_diff(wt_unborn)

            # 4. Legitimately empty HEAD and --cached diffs (rc == 0) return None without writing a file
            wt_clean = root / "wt_clean"
            _git_init_commit(wt_clean, {"a.txt": "v1\n"}, "init")
            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                self.assertIsNone(tp._save_unmerged_conflict_diff(wt_clean))
            self.assertEqual(list(state_dir.glob("aborted-conflict-*.diff")), [])

    def test_interrupted_apply_binary_patch_no_ext_diff_and_mixed_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            wt.mkdir()
            subprocess.run(["git", "-C", str(wt), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            (wt / "mixed.txt").write_text("line1-base\nline2-common\nline3-base\n", encoding="utf-8")
            (wt / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
            subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "base"], check=True)

            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "other"], check=True)
            (wt / "mixed.txt").write_text("line1-other\nline2-common\nline3-other\n", encoding="utf-8")
            (wt / "blob.bin").write_bytes(b"\x00\x01\xff\xfe")
            subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "other"], check=True)

            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-"], check=True)
            (wt / "mixed.txt").write_text("line1-main\nline2-common\nline3-main\n", encoding="utf-8")
            (wt / "blob.bin").write_bytes(b"\x00\x01\xaa\xbb")
            subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "main"], check=True)

            m = subprocess.run(["git", "-C", str(wt), "merge", "other"], capture_output=True, text=True)
            self.assertNotEqual(m.returncode, 0)

            # Mixed ours/theirs resolution on mixed.txt (line1 from ours/main, line3 from theirs/other)
            (wt / "mixed.txt").write_text("line1-main\nline2-common\nline3-other\n", encoding="utf-8")
            # Binary resolution on unmerged blob.bin + newly staged binary file staged.bin
            (wt / "blob.bin").write_bytes(b"\x00\x01\xde\xad\xbe\xef")
            (wt / "staged.bin").write_bytes(b"\x00\xff\x10\x20\x30")
            subprocess.run(["git", "-C", str(wt), "add", "staged.bin"], check=True)

            # Configure malicious diff.external, textconv, and color.diff=always
            ext_marker = root / "ext_diff.ran"
            ext_script = root / "ext_diff.sh"
            ext_script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(ext_marker))}\nexit 0\n", encoding="utf-8")
            ext_script.chmod(0o755)
            textconv_marker = root / "textconv.ran"
            textconv_script = root / "textconv.sh"
            textconv_script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(textconv_marker))}\necho fake\n", encoding="utf-8")
            textconv_script.chmod(0o755)

            subprocess.run(["git", "-C", str(wt), "config", "diff.external", str(ext_script)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "color.diff", "always"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "diff.mybin.textconv", str(textconv_script)], check=True)
            (wt / ".git/info/attributes").write_text("*.bin diff=mybin\n", encoding="utf-8")

            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "applying.flag").write_text("0.1.18\n", encoding="utf-8")

            with (
                _isolated_state_dir(state_dir),
                mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": str(ext_script)}),
                redirect_stdout(io.StringIO()),
            ):
                res = tp.autostash_worktree(wt)

            self.assertIsNone(res)
            self.assertFalse(ext_marker.exists(), "diff.external / GIT_EXTERNAL_DIFF must NEVER execute")
            self.assertFalse(textconv_marker.exists(), "textconv must NEVER execute")

            saved_diffs = list(state_dir.glob("aborted-conflict-*.diff"))
            self.assertEqual(len(saved_diffs), 1)
            raw_backup = saved_diffs[0].read_bytes()
            self.assertNotIn(b"\x1b[", raw_backup, "ANSI color escapes must not appear in backup diff")
            backup_text = raw_backup.decode("utf-8")
            self.assertIn("diff --git a/blob.bin b/blob.bin", backup_text)
            self.assertIn("diff --git a/staged.bin b/staged.bin", backup_text)
            self.assertIn("GIT binary patch", backup_text)
            self.assertNotIn("Binary files differ", backup_text)
            self.assertIn("-line3-main", backup_text)
            self.assertIn("+line3-other", backup_text)

            # Non-vacuous sanity check: unhardened `git diff HEAD` DOES trigger diff.external
            (wt / "mixed.txt").write_text("trigger-ext\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt), "diff", "HEAD"], check=True, capture_output=True)
            self.assertTrue(ext_marker.exists(), "sanity: unhardened git diff triggers diff.external")

    def test_interrupted_apply_renamed_ita_caught_by_no_renames_refuses_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            tracked_body = "".join(f"tracked line {i}\n" for i in range(10))
            _git_init_commit(wt, {"c.txt": "base\n", "orig_tracked.txt": tracked_body}, "base")
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "other"], check=True)
            _git_init_commit(wt, {"c.txt": "other-side\n"}, "other")
            subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-"], check=True)
            _git_init_commit(wt, {"c.txt": "main-side\n"}, "main")
            m = subprocess.run(["git", "-C", str(wt), "merge", "other"], capture_output=True, text=True)
            self.assertNotEqual(m.returncode, 0)

            # Move tracked file and run `git add -N` (renamed intent-to-add)
            (wt / "orig_tracked.txt").rename(wt / "renamed_ita.txt")
            subprocess.run(["git", "-C", str(wt), "add", "-N", "renamed_ita.txt"], check=True)

            # Non-vacuous sanity check: WITHOUT --no-renames git collapses ` D` + ` A` into ` R`!
            raw_with_renames = subprocess.check_output(
                ["git", "-C", str(wt), "status", "--porcelain", "-z", "--untracked-files=all"],
            )
            self.assertIn(b" R renamed_ita.txt\x00orig_tracked.txt\x00", raw_with_renames)
            self.assertNotIn(b" A renamed_ita.txt\x00", raw_with_renames)

            state_dir = root / "state"
            state_dir.mkdir()
            flag = state_dir / "applying.flag"
            flag.write_text("0.1.18\n", encoding="utf-8")

            with _isolated_state_dir(state_dir), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx:
                    tp.autostash_worktree(wt)

            self.assertIn("untracked files", str(ctx.exception))
            self.assertIn("renamed_ita.txt", str(ctx.exception))
            self.assertTrue((wt / "renamed_ita.txt").is_file(), "renamed ITA file must NOT be deleted by reset")
            self.assertEqual((wt / "renamed_ita.txt").read_text(encoding="utf-8"), tracked_body)
            self.assertFalse((wt / "orig_tracked.txt").exists(), "git reset --hard must NOT have run")
            self.assertTrue(flag.exists(), "APPLYING_FLAG must remain intact when refusing reset")
            self.assertEqual(list(state_dir.glob("aborted-conflict-*.diff")), [], "refused renamed ITA must create 0 backup files")
            self.assertIn("c.txt", subprocess.check_output(["git", "-C", str(wt), "ls-files", "-u"], text=True))

    def test_rc_126_oserror_treated_as_transient_across_apply_probe_preflight_bisect_and_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. run_cmd and run_cmd_tee return rc == 126 on transient OSError (ENOMEM/EAGAIN)
            with mock.patch.object(tp.subprocess, "run", side_effect=OSError(errno.ENOMEM, "Cannot allocate memory")):
                rc_cmd, _, err_cmd = tp.run_cmd(["git", "status"])
            self.assertEqual(rc_cmd, 126)
            self.assertIn("Cannot allocate memory", err_cmd)
            with mock.patch.object(tp.subprocess, "Popen", side_effect=OSError(errno.EAGAIN, "Resource temporarily unavailable")):
                rc_tee, err_tee = tp.run_cmd_tee(["node", "build.mjs"])
            self.assertEqual(rc_tee, 126)
            self.assertIn("Resource temporarily unavailable", err_tee)

            # 2. run_infra_preflight_checks treats rc == 126 as transient -> [] (never infra failure)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            for fname in ("extract-build-config.mjs", "build-server.mjs", "build-desktop-main.mjs"):
                (pkg_dir / fname).write_text("export {};\n", encoding="utf-8")
            wt_p = root / "wt_probe"
            base_sha = _git_init_commit(wt_p, {"a.ts": "1\n"}, "base")
            subprocess.run(["git", "-C", str(wt_p), "checkout", "-q", "-b", "local/patched-126"], check=True)
            c1 = _git_init_commit(wt_p, {"a.ts": "2\n"}, "p1")
            c2 = _git_init_commit(wt_p, {"b.ts": "3\n"}, "p2")
            (wt_p / "node_modules/.bin").mkdir(parents=True)
            (wt_p / "node_modules/.bin/vp").write_text("#!/bin/sh\n", encoding="utf-8")
            (wt_p / "apps/desktop/node_modules").mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")

            with mock.patch.object(tp, "run_cmd", return_value=(126, "", "ENOMEM")), redirect_stdout(io.StringIO()):
                self.assertEqual(tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt_p, check_desktop=True), [])

            # 3. _probe_clean_base_build treats rc == 126 as transient -> returns (None, tail), never True, restores branch
            orig_run = tp.run_cmd

            def _probe_126(cmd, **kwargs):
                if cmd == ["FAKE_BUILD"]:
                    return 126, "", "failed to execute node: ENOMEM"
                return orig_run(cmd, **kwargs)

            with mock.patch.object(tp, "run_cmd", side_effect=_probe_126), redirect_stdout(io.StringIO()):
                repro, tail = tp._probe_clean_base_build(wt_p, "local/patched-126", base_sha, ["FAKE_BUILD"])
            self.assertIsNone(repro, "rc=126 must return None (inconclusive), never True or False")
            self.assertIn("ENOMEM", tail)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt_p), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip(),
                "local/patched-126",
            )

            # 4. _attribute_build_failure_patches bisect treats rc == 126 as transient SyncError and restores branch
            with mock.patch.object(tp, "run_cmd", side_effect=_probe_126), redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(tp.SyncError, "transient rc 124/126/127"):
                    tp._attribute_build_failure_patches(
                        wt_p,
                        "local/patched-126",
                        base_sha,
                        [{"id": "p1"}, {"id": "p2"}],
                        [("p1", c1), ("p2", c2)],
                        {"p1": ["a.ts"], "p2": ["b.ts"]},
                        "opaque bundler failure",
                        build_cmd=["FAKE_BUILD"],
                    )
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(wt_p), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip(),
                "local/patched-126",
            )

            # 5. run_patch_tests treats rc == 126 as retryable SyncError (NOT TestFailureError)
            pkg_cwd = wt_p / "packages/foo"
            pkg_cwd.mkdir(parents=True)
            (pkg_cwd / "a.test.ts").write_text("", encoding="utf-8")
            with (
                mock.patch.object(tp, "wrap_memory_capped", side_effect=lambda c: c),
                mock.patch.object(tp, "run_cmd_tee", return_value=(126, "failed to execute vp: ENOMEM")),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_tests:
                    tp.run_patch_tests(wt_p, [{"id": "p1", "test_cmds": [{"cwd": "packages/foo", "files": ["a.test.ts"]}]}])
            self.assertNotIsInstance(ctx_tests.exception, tp.TestFailureError)

            # 6. _run_sync_locked: rc == 126 on git apply --check / git apply / git apply --3way raises SyncError
            #    and does NOT park the patch or emit autofix-request.json!
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            p1_file = root / "p1.patch"
            p1_file.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n+++ b/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )

            for stage in ("check", "apply", "3way"):
                wt_s = root / f"wt_{stage}"
                _git_init_commit(wt_s, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
                state_s = root / f"state_{stage}"
                state_s.mkdir()
                manifest = {
                    "repo": "example/t3",
                    "base_repo_dir": str(base_repo),
                    "worktree_dir": str(wt_s),
                    "pkg_dir": str(pkg_dir),
                    "package_name": "t3code-nightly-bin",
                    "patches": [{"id": "p1", "kind": "patch", "path": str(p1_file), "title": "p1", "enabled": True, "verify_needles": [], "test_cmds": []}],
                }

                def _fail_apply_126(cmd, _stage=stage, **kwargs):
                    if "apply" in cmd:
                        if _stage == "check" and "--check" in cmd:
                            return 126, "", "failed to execute git: ENOMEM"
                        if _stage == "apply" and "--check" not in cmd and "--3way" not in cmd:
                            return 126, "", "failed to execute git: ENOMEM"
                        if _stage == "3way":
                            if "--check" in cmd:
                                return 1, "", "error: patch does not apply"
                            if "--3way" in cmd:
                                return 126, "", "failed to execute git: ENOMEM"
                    return orig_run(cmd, **kwargs)

                with ExitStack() as es:
                    _patch_state_dir(es, state_s)
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_s / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                    es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                    es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=_fail_apply_126))
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaisesRegex(tp.SyncError, r"failed transiently \(rc=126\)"):
                            tp._run_sync_locked(args)
                self.assertFalse((state_s / "parked" / "p1.json").exists(), f"stage={stage}: rc=126 must NOT park patch")
                self.assertFalse((state_s / "autofix-request.json").exists(), f"stage={stage}: rc=126 must NOT emit autofix request")

            # 7. Hook C server build rc == 126 raises retryable SyncError without blaming patches or infra
            wt_hc = root / "wt_hc126"
            _git_init_commit(wt_hc, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            state_hc = root / "state_hc126"
            state_hc.mkdir()
            manifest_hc = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt_hc),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "p1", "kind": "patch", "path": str(p1_file), "title": "p1", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            with ExitStack() as es:
                _patch_state_dir(es, state_hc)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_hc / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest_hc))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "has_desktop_patch_changes", return_value=False))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                es.enter_context(mock.patch.object(tp, "run_cmd_tee", return_value=(126, "failed to execute node: ENOMEM")))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, r"rc=126.*without blaming patches or infra"):
                        tp._run_sync_locked(args)
            self.assertFalse((state_hc / "autofix-request.json").exists())

    def test_non_utf8_pr_diff_fails_closed_with_sync_error_never_corrupts_or_caches(self) -> None:
        raw_non_utf8 = (
            b"diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n"
            b"@@ -1 +1 @@\n-export const a = 1;\n+export const a = 'caf\xe9';\n"
        )
        raw_valid_utf8 = (
            b"diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n"
            b"@@ -1 +1 @@\n-export const a = 1;\n+export const a = 'caf\xc3\xa9';\n"
        )

        # 1. Direct fetch_pr_diff on b"caf\xe9" raises SyncError (never silently decodes as U+FFFD)
        fake_bad = subprocess.CompletedProcess(["gh"], 0, stdout=raw_non_utf8, stderr=b"")
        with mock.patch.object(tp.subprocess, "run", return_value=fake_bad):
            with self.assertRaisesRegex(tp.SyncError, "not valid UTF-8"):
                tp.fetch_pr_diff("example/t3", 99)

        # 2. Valid UTF-8 succeeds cleanly
        fake_good = subprocess.CompletedProcess(["gh"], 0, stdout=raw_valid_utf8, stderr=b"")
        with mock.patch.object(tp.subprocess, "run", return_value=fake_good):
            ok, text = tp.fetch_pr_diff("example/t3", 99)
        self.assertTrue(ok)
        self.assertIn("café", text)
        self.assertNotIn("\ufffd", text)

        # 3. End-to-end _run_sync_locked: non-UTF-8 gh pr diff raises SyncError and NEVER writes corrupted cache
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            subprocess.run(["git", "clone", "-q", str(base_repo), str(wt)], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            state_dir = root / "state"
            cache_dir = state_dir / "cache"
            cache_dir.mkdir(parents=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [{"id": "pr-99", "kind": "pr", "pr": 99, "title": "PR 99", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=True, wait=False,
            )
            orig_subproc_run = tp.subprocess.run

            def _gh_non_utf8(cmd, *a, **kw):
                if isinstance(cmd, list) and cmd[:3] == ["gh", "pr", "diff"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=raw_non_utf8, stderr=b"")
                return orig_subproc_run(cmd, *a, **kw)

            with ExitStack() as es:
                _patch_state_dir(es, state_dir, DIFF_CACHE_DIR=cache_dir)
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"pr-99": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                es.enter_context(mock.patch.object(tp, "read_pr_override", return_value=(None, None, "no_override")))
                es.enter_context(mock.patch.object(tp, "fetch_pr_info", return_value={"state": "OPEN", "headRefOid": "oid-9999999999"}))
                es.enter_context(mock.patch.object(tp.subprocess, "run", side_effect=_gh_non_utf8))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(tp.SyncError, "not valid UTF-8"):
                        tp._run_sync_locked(args)
            self.assertFalse((cache_dir / "pr-99.patch").exists(), "corrupted replacement bytes must NEVER be cached")
            self.assertFalse((cache_dir / "pr-99.meta.json").exists())
            self.assertFalse((state_dir / "parked" / "pr-99.json").exists())

            # 4. resolve_patch_diff fails cleanly via die() (SystemExit 2) on non-UTF-8 gh pr diff
            err_buf = io.StringIO()
            with (
                _isolated_state_dir(state_dir),
                mock.patch.object(tp, "read_pr_override", return_value=(None, None, "no_override")),
                mock.patch.object(tp.subprocess, "run", side_effect=_gh_non_utf8),
                redirect_stderr(err_buf),
            ):
                with self.assertRaises(SystemExit) as ctx_exit:
                    tp.resolve_patch_diff(manifest, "pr-99")
            self.assertEqual(ctx_exit.exception.code, 2)
            self.assertIn("not valid UTF-8", err_buf.getvalue())

    def test_post_stash_dirty_submodule_and_status_failure_name_created_stash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Dirty submodule PLUS modified superproject file -> stash IS created for superproject edit,
            #    and SyncError names both the created stash message `t3-patch-autostash-...` and its OID!
            sub_src = root / "sub_src"
            _git_init_commit(sub_src, {"s.txt": "sub-base\n"}, "sub-init")
            wt_sub = root / "wt_sub"
            _git_init_commit(wt_sub, {"a.txt": "v1\n"}, "init")
            subprocess.run(
                ["git", "-C", str(wt_sub), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub"],
                check=True,
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(wt_sub), "commit", "-q", "-m", "add-sub"], check=True)
            (wt_sub / "a.txt").write_text("v2-superproject-edit\n", encoding="utf-8")
            (wt_sub / "sub/s.txt").write_text("dirty-inside-submodule\n", encoding="utf-8")

            with _isolated_state_dir(root / "state_sub"), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_sub:
                    tp.autostash_worktree(wt_sub)

            err_sub = str(ctx_sub.exception)
            stash_oid = subprocess.check_output(["git", "-C", str(wt_sub), "rev-parse", "refs/stash"], text=True).strip()
            stash_list = subprocess.check_output(["git", "-C", str(wt_sub), "stash", "list", "-n", "1"], text=True).strip()
            self.assertIn("still dirty after git stash push -u", err_sub)
            self.assertIn("created stash t3-patch-autostash-", err_sub)
            self.assertIn(stash_oid[:12], err_sub)
            self.assertIn("sub", err_sub)
            # Confirm the exact stash message recorded in git stash list is present in the SyncError
            stash_msg = stash_list.split(": ", 2)[-1]
            self.assertIn(stash_msg, err_sub)
            self.assertIn(
                "v2-superproject-edit",
                subprocess.check_output(["git", "-C", str(wt_sub), "stash", "show", "-p", "stash@{0}"], text=True),
            )

            # 2. Only dirty submodule (NO stash created) -> does NOT falsely claim a stash was created
            with _isolated_state_dir(root / "state_sub2"), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_sub2:
                    tp.autostash_worktree(wt_sub)
            self.assertIn("still dirty after git stash push -u", str(ctx_sub2.exception))
            self.assertNotIn("created stash", str(ctx_sub2.exception))

            # 3. Post-stash `git status` failure after real stash creation -> SyncError names created stash & OID
            wt_st = root / "wt_st"
            _git_init_commit(wt_st, {"a.txt": "v1\n"}, "init")
            (wt_st / "a.txt").write_text("v2-stashed-before-status-fail\n", encoding="utf-8")
            orig_run = tp.run_cmd
            status_calls = 0

            def _fail_post_status(cmd, **kwargs):
                nonlocal status_calls
                if "status" in cmd and "--porcelain" in cmd:
                    status_calls += 1
                    if status_calls == 2:
                        return 128, "", "fatal: post-stash status failure"
                return orig_run(cmd, **kwargs)

            with (
                _isolated_state_dir(root / "state_st"),
                mock.patch.object(tp, "run_cmd", side_effect=_fail_post_status),
                redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(tp.SyncError) as ctx_st:
                    tp.autostash_worktree(wt_st)
            err_st = str(ctx_st.exception)
            oid_st = subprocess.check_output(["git", "-C", str(wt_st), "rev-parse", "refs/stash"], text=True).strip()
            self.assertIn("post-stash git status failed", err_st)
            self.assertIn("created stash t3-patch-autostash-", err_st)
            self.assertIn(oid_st[:12], err_st)


class TestInspectorTransientAndPolishes(unittest.TestCase):
    def test_inspect_installed_asar_transient_rcs_at_sync_and_verify_built_pkg_asar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "inspect-asar-patches.mjs").write_text("export {};\n", encoding="utf-8")
            base_repo = root / "base"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            _git_init_commit(wt, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar-bytes")
            fake_pkg = pkg_dir / "t3code-nightly-bin-0.1.17-2-x86_64.pkg.tar.zst"
            fake_pkg.write_bytes(b"fake-pkg")
            p1_file = root / "p1.patch"
            p1_file.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n+++ a/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p1",
                        "kind": "patch",
                        "path": str(p1_file),
                        "title": "p1",
                        "enabled": True,
                        "verify_needles": [],
                        "test_cmds": [],
                    }
                ],
            }
            args = argparse.Namespace(
                on_update=False,
                force=False,
                skip_tests=True,
                no_notify=True,
                auto_install=False,
                no_heal=False,
                wait=False,
            )

            # 1. Direct inspect_installed_asar marks rc in (124, 126, 127) transient=True (even with empty stderr/stdout),
            #    and marks non-transient rc=1 as transient=False.
            for rc in (124, 126, 127):
                with mock.patch.object(tp, "run_cmd", return_value=(rc, "", "")):
                    info = tp.inspect_installed_asar(manifest, asar_path=fake_asar, fast=True)
                self.assertEqual(info.get("rc"), rc)
                self.assertTrue(info.get("transient"), f"rc={rc} must be marked transient=True")
                self.assertTrue(info.get("error"), f"rc={rc} must still carry a non-empty error string")

            with mock.patch.object(tp, "run_cmd", return_value=(1, "", "SyntaxError: bad inspector")):
                info_1 = tp.inspect_installed_asar(manifest, asar_path=fake_asar, fast=True)
            self.assertEqual(info_1.get("rc"), 1)
            self.assertFalse(info_1.get("transient"))

            # Transient stat OSError (EIO) on asar_path.is_file() is also marked transient=True.
            class _FailingStatPath(type(fake_asar)):
                def is_file(self, *a, **kw):
                    raise OSError(errno.EIO, "Input/output error")

            info_eio = tp.inspect_installed_asar(manifest, asar_path=_FailingStatPath(str(fake_asar)), fast=True)
            self.assertTrue(info_eio.get("transient"))
            self.assertIn("Input/output error", info_eio.get("error", ""))

            # 2. _run_sync_locked: rc in (124, 126, 127) raises retryable SyncError (NOT AutofixHandoff / infra)
            #    with ZERO autofix-request.json written.
            for rc, err_msg in (
                (124, "timed out after 120s: node inspect-asar-patches.mjs"),
                (126, "failed to execute node: [Errno 12] Cannot allocate memory"),
                (127, "command not found: node"),
            ):
                state_s = root / f"state_sync_{rc}"
                state_s.mkdir()
                with ExitStack() as es:
                    _patch_state_dir(es, state_s)
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_s / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar", return_value=None))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "paru", root / "opt", fake_asar)))
                    es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "run_cmd", return_value=(rc, "", err_msg)))
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaises(tp.SyncError) as ctx_s:
                            tp._run_sync_locked(args)
                self.assertNotIsInstance(ctx_s.exception, tp.BuildVerifyFailureError)
                self.assertNotEqual(ctx_s.exception.target_kind, "infra", f"rc={rc} must not blame infra")
                self.assertIsNone(ctx_s.exception.failure_kind)
                self.assertIsNone(ctx_s.exception.script)
                self.assertIn(f"rc={rc}", str(ctx_s.exception))
                self.assertFalse(
                    (state_s / "autofix-request.json").exists(),
                    f"_run_sync_locked rc={rc} must NOT write autofix-request.json",
                )

            # Non-vacuous control at _run_sync_locked: non-transient rc=1 DOES emit autofix-request.json & AutofixHandoff(infra)
            state_rc1 = root / "state_sync_rc1"
            state_rc1.mkdir()
            with ExitStack() as es:
                _patch_state_dir(es, state_rc1)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_rc1 / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar", return_value=None))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "paru", root / "opt", fake_asar)))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "run_cmd", return_value=(1, "", "SyntaxError: broken inspector")))
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(tp.AutofixHandoff) as ctx_h1:
                        tp._run_sync_locked(args)
            self.assertEqual(ctx_h1.exception.target_kind, "infra")
            self.assertEqual(ctx_h1.exception.failure_kind, "infra_asar_inspect_failure")
            self.assertTrue((state_rc1 / "autofix-request.json").is_file())

            # 3. verify_built_pkg_asar: rc in (124, 126, 127) raises retryable SyncError (NOT BuildVerifyFailureError)
            #    and leaves zero autofix-request.json even when exercised through _run_sync_locked!
            def _fake_tar(cmd, *, stdout=None, **kwargs):
                if stdout is not None:
                    stdout.write(b"extracted-asar-bytes")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            for rc, err_msg in (
                (124, "timed out after 120s: node inspect-asar-patches.mjs"),
                (126, "failed to execute node: [Errno 12] Cannot allocate memory"),
                (127, "command not found: node"),
            ):
                with (
                    mock.patch.object(tp.subprocess, "run", side_effect=_fake_tar),
                    mock.patch.object(tp, "run_cmd", return_value=(rc, "", err_msg)),
                ):
                    with self.assertRaises(tp.SyncError) as ctx_v:
                        tp.verify_built_pkg_asar(
                            fake_pkg,
                            "t3code-nightly-bin",
                            manifest,
                            [{"id": "p1"}],
                            expect_desktop_main=False,
                        )
                self.assertNotIsInstance(
                    ctx_v.exception,
                    tp.BuildVerifyFailureError,
                    f"verify_built_pkg_asar rc={rc} must NOT raise BuildVerifyFailureError",
                )
                self.assertNotEqual(ctx_v.exception.target_kind, "infra")
                self.assertIsNone(ctx_v.exception.failure_kind)
                self.assertIsNone(ctx_v.exception.script)
                self.assertIn(f"rc={rc}", str(ctx_v.exception))

            # Non-vacuous control at verify_built_pkg_asar: non-transient rc=1 DOES raise BuildVerifyFailureError(target_kind="infra")
            with (
                mock.patch.object(tp.subprocess, "run", side_effect=_fake_tar),
                mock.patch.object(tp, "run_cmd", return_value=(1, "", "TypeError: inspector crash")),
            ):
                with self.assertRaises(tp.BuildVerifyFailureError) as ctx_v1:
                    tp.verify_built_pkg_asar(
                        fake_pkg,
                        "t3code-nightly-bin",
                        manifest,
                        [{"id": "p1"}],
                        expect_desktop_main=False,
                    )
            self.assertEqual(ctx_v1.exception.target_kind, "infra")
            self.assertEqual(ctx_v1.exception.failure_kind, "infra_asar_inspect_failure")
            self.assertEqual(ctx_v1.exception.script, "inspect-asar-patches.mjs")

            # 4. End-to-end _run_sync_locked reaching verify_built_pkg_asar with transient rc=124/126/127 ->
            #    raises SyncError (NOT AutofixHandoff / BuildVerifyFailureError) with zero autofix-request.json!
            orig_run = tp.run_cmd
            orig_subproc = tp.subprocess.run
            for rc, err_msg in (
                (124, "timed out after 120s"),
                (126, "ENOMEM"),
                (127, "command not found: node"),
            ):
                wt_e2e = root / f"wt_v_{rc}"
                _git_init_commit(wt_e2e, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
                state_v = root / f"state_v_{rc}"
                state_v.mkdir()
                paru_dir = root / f"paru_{rc}"
                paru_dir.mkdir()
                (paru_dir / "t3code-nightly-bin-0.1.17-x86_64.AppImage").write_bytes(b"appimage")
                manifest_v = {**manifest, "worktree_dir": str(wt_e2e)}
                inspect_calls = 0

                def _e2e_run_cmd(cmd, _rc=rc, _err=err_msg, **kwargs):
                    nonlocal inspect_calls
                    if len(cmd) >= 2 and cmd[0] == "node" and str(cmd[1]).endswith("inspect-asar-patches.mjs"):
                        inspect_calls += 1
                        if inspect_calls == 1:
                            return 0, json.dumps({"commitHash": tag_sha[:12], "checks": {"p1": {"applied": False}}}), ""
                        return _rc, "", _err
                    return orig_run(cmd, **kwargs)

                def _e2e_subproc(cmd, *a, **kw):
                    if isinstance(cmd, list) and cmd[:3] == ["tar", "-xO", "--zstd"]:
                        return _fake_tar(cmd, **kw)
                    return orig_subproc(cmd, *a, **kw)

                with ExitStack() as es:
                    _patch_state_dir(es, state_v)
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_v / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest_v))
                    es.enter_context(mock.patch.object(tp, "wait_for_pacman_and_asar", return_value=None))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(paru_dir, root / "opt", fake_asar)))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.17"))
                    es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                    es.enter_context(mock.patch.object(tp, "has_desktop_patch_changes", return_value=False))
                    es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                    es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                    es.enter_context(mock.patch.object(tp, "run_cmd_tee", return_value=(0, "")))
                    es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=_e2e_run_cmd))
                    es.enter_context(mock.patch.object(tp.subprocess, "run", side_effect=_e2e_subproc))
                    with redirect_stdout(io.StringIO()):
                        with self.assertRaises(tp.SyncError) as ctx_e2e:
                            tp._run_sync_locked(args)
                self.assertEqual(inspect_calls, 2, "must reach verify_built_pkg_asar's inspect call")
                self.assertNotIsInstance(ctx_e2e.exception, tp.BuildVerifyFailureError)
                self.assertNotEqual(ctx_e2e.exception.target_kind, "infra")
                self.assertFalse(
                    (state_v / "autofix-request.json").exists(),
                    f"verify_built_pkg_asar transient rc={rc} via _run_sync_locked must NOT write autofix-request.json",
                )

    def test_interrupted_apply_refusal_zero_backups_and_staged_delete_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def _make_conflict_wt(path: Path, extra_files: dict[str, str]) -> None:
                files = {"c.txt": "base\n", **extra_files}
                _git_init_commit(path, files, "base")
                subprocess.run(["git", "-C", str(path), "checkout", "-q", "-b", "other"], check=True)
                _git_init_commit(path, {"c.txt": "other-side\n"}, "other")
                subprocess.run(["git", "-C", str(path), "checkout", "-q", "-"], check=True)
                _git_init_commit(path, {"c.txt": "main-side\n"}, "main")
                m = subprocess.run(["git", "-C", str(path), "merge", "other"], capture_output=True, text=True)
                self.assertNotEqual(m.returncode, 0)

            # 1. `git rm --cached` + gitignored + edited on disk -> status emits ONLY `D ` (no `??`),
            #    must be refused without reset and create 0 backup files across repeated retries.
            wt_del = root / "wt_del"
            _make_conflict_wt(wt_del, {"secret.local": "original-tracked\n"})
            subprocess.run(["git", "-C", str(wt_del), "rm", "-q", "--cached", "secret.local"], check=True)
            (wt_del / ".git/info/exclude").write_text("secret.local\n", encoding="utf-8")
            (wt_del / "secret.local").write_text("precious-edited-after-rm-cached\n", encoding="utf-8")
            (wt_del / "c.txt").write_text("manual-conflict-edit\n", encoding="utf-8")

            # Non-vacuous sanity check: git status emits `D  secret.local` and NO `?? secret.local`
            raw_st = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(wt_del),
                    "status",
                    "--porcelain",
                    "-z",
                    "--no-renames",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ]
            )
            self.assertIn(b"D  secret.local\x00", raw_st)
            self.assertNotIn(b"?? secret.local\x00", raw_st)

            state_del = root / "state_del"
            state_del.mkdir()
            flag_del = state_del / "applying.flag"
            flag_del.write_text("0.1.18\n", encoding="utf-8")

            for _ in range(2):
                with _isolated_state_dir(state_del), redirect_stdout(io.StringIO()):
                    with self.assertRaises(tp.SyncError) as ctx_del:
                        tp.autostash_worktree(wt_del)
                self.assertIn("secret.local", str(ctx_del.exception))
                self.assertEqual(
                    (wt_del / "secret.local").read_text(encoding="utf-8"),
                    "precious-edited-after-rm-cached\n",
                    "git reset --hard must NOT overwrite edited staged-delete file on disk",
                )
                self.assertEqual((wt_del / "c.txt").read_text(encoding="utf-8"), "manual-conflict-edit\n")
                self.assertTrue(flag_del.exists())
                self.assertIn("c.txt", subprocess.check_output(["git", "-C", str(wt_del), "ls-files", "-u"], text=True))
                self.assertEqual(
                    list(state_del.glob("aborted-conflict-*.diff")),
                    [],
                    "refused D-on-disk retry must create 0 backup files",
                )

            # 2. Broken symlink at a gitignored `D ` path -> detected via os.lstat (without following symlinks),
            #    refused without reset, 0 backup files!
            wt_lnk = root / "wt_lnk"
            _make_conflict_wt(wt_lnk, {"dangling.link": "orig\n"})
            subprocess.run(["git", "-C", str(wt_lnk), "rm", "-q", "--cached", "dangling.link"], check=True)
            (wt_lnk / ".git/info/exclude").write_text("dangling.link\n", encoding="utf-8")
            (wt_lnk / "dangling.link").unlink()
            os.symlink("/nonexistent/target/for/lstat/test", wt_lnk / "dangling.link")
            self.assertFalse((wt_lnk / "dangling.link").exists(), "sanity: Path.exists() is False for broken symlink")
            self.assertTrue((wt_lnk / "dangling.link").is_symlink())

            state_lnk = root / "state_lnk"
            state_lnk.mkdir()
            flag_lnk = state_lnk / "applying.flag"
            flag_lnk.write_text("0.1.18\n", encoding="utf-8")

            with _isolated_state_dir(state_lnk), redirect_stdout(io.StringIO()):
                with self.assertRaises(tp.SyncError) as ctx_lnk:
                    tp.autostash_worktree(wt_lnk)
            self.assertIn("dangling.link", str(ctx_lnk.exception))
            self.assertTrue((wt_lnk / "dangling.link").is_symlink())
            self.assertEqual(os.readlink(wt_lnk / "dangling.link"), "/nonexistent/target/for/lstat/test")
            self.assertTrue(flag_lnk.exists())
            self.assertEqual(list(state_lnk.glob("aborted-conflict-*.diff")), [])

            # 3. Control: normal `git rm` where path is genuinely absent from disk -> NOT refused;
            #    saves 1 backup diff and resets cleanly.
            wt_rm = root / "wt_rm"
            _make_conflict_wt(wt_rm, {"gone.txt": "to-be-removed\n"})
            subprocess.run(["git", "-C", str(wt_rm), "rm", "-q", "gone.txt"], check=True)
            self.assertFalse((wt_rm / "gone.txt").exists())

            state_rm = root / "state_rm"
            state_rm.mkdir()
            flag_rm = state_rm / "applying.flag"
            flag_rm.write_text("0.1.18\n", encoding="utf-8")

            with _isolated_state_dir(state_rm), redirect_stdout(io.StringIO()):
                res_rm = tp.autostash_worktree(wt_rm)
            self.assertIsNone(res_rm)
            self.assertFalse(flag_rm.exists())
            self.assertEqual((wt_rm / "gone.txt").read_text(encoding="utf-8"), "to-be-removed\n")
            self.assertEqual(len(list(state_rm.glob("aborted-conflict-*.diff"))), 1)

    def test_apply_dryrun_transient_rcs_and_ls_files_u_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base"
            _git_init_commit(base_repo, {"src/a.ts": "line1\nline2\nline3\n"}, "base")
            subprocess.run(["git", "-C", str(base_repo), "tag", "v0.1.17"], check=True)

            clean_patch = root / "clean.patch"
            clean_patch.write_text(
                "diff --git a/src/a.ts b/src/a.ts\n"
                "--- a/src/a.ts\n+++ a/src/a.ts\n"
                "@@ -1,3 +1,3 @@\n line1\n-line2\n+line2-patched\n line3\n",
                encoding="utf-8",
            )
            bad_patch = root / "bad.patch"
            bad_patch.write_text(
                "diff --git a/src/a.ts b/src/a.ts\n"
                "--- a/src/a.ts\n+++ a/src/a.ts\n"
                "@@ -1,3 +1,3 @@\n line1\n-NO-SUCH-LINE\n+line2-patched\n line3\n",
                encoding="utf-8",
            )
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(root / "wt"),
                "pkg_dir": str(root / "pkg"),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p-clean", "kind": "patch", "path": str(clean_patch), "enabled": True},
                    {"id": "p-bad", "kind": "patch", "path": str(bad_patch), "enabled": True},
                ],
            }
            orig_run = tp.run_cmd

            def _run_dryrun(pid: str, run_cmd_side_effect=None) -> tuple[int, str, str]:
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with ExitStack() as es:
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.17-1", "0.1.17", 1)))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value="deadbeef" * 5))
                    if run_cmd_side_effect is not None:
                        es.enter_context(mock.patch.object(tp, "run_cmd", side_effect=run_cmd_side_effect))
                    es.enter_context(redirect_stdout(out_buf))
                    es.enter_context(redirect_stderr(err_buf))
                    try:
                        rc_ret = tp.cmd_apply_dryrun(argparse.Namespace(id=pid))
                    except SystemExit as exc:
                        rc_ret = int(exc.code) if isinstance(exc.code, int) else 2
                return rc_ret, out_buf.getvalue(), err_buf.getvalue()

            # 1. Transient rc (124, 126, 127) on `git apply --check` -> exit 2 + transient error, NEVER false CONFLICT
            for rc_t in (124, 126, 127):
                def _fail_check(cmd, _rc=rc_t, **kwargs):
                    if "apply" in cmd and "--check" in cmd:
                        return _rc, "", f"simulated transient {_rc}"
                    return orig_run(cmd, **kwargs)

                ret, out, err = _run_dryrun("p-clean", _fail_check)
                self.assertEqual(ret, 2, f"apply --check rc={rc_t} must exit 2")
                self.assertNotIn("CONFLICT", out)
                self.assertNotIn("Clean", out)
                self.assertIn(f"rc={rc_t}", err)
                self.assertIn("transiently", err)

            # 2. Transient rc (124, 126, 127) on `git apply --3way` -> exit 2 + transient error, NEVER false CONFLICT
            for rc_t in (124, 126, 127):
                def _fail_3way(cmd, _rc=rc_t, **kwargs):
                    if "apply" in cmd and "--check" in cmd:
                        return 1, "", "error: patch does not apply"
                    if "apply" in cmd and "--3way" in cmd:
                        return _rc, "", f"simulated transient 3way {_rc}"
                    return orig_run(cmd, **kwargs)

                ret, out, err = _run_dryrun("p-clean", _fail_3way)
                self.assertEqual(ret, 2, f"apply --3way rc={rc_t} must exit 2")
                self.assertNotIn("CONFLICT", out)
                self.assertNotIn("Clean", out)
                self.assertIn(f"rc={rc_t}", err)
                self.assertIn("transiently", err)

            # 3. Non-zero `git ls-files -u` (124, 126, 127, 128) after `git apply --3way` returns 0 ->
            #    MUST fail closed (exit 2), NEVER falsely report Clean (3-way)!
            for rc_lu in (124, 126, 127, 128):
                def _fail_ls_u(cmd, _rc=rc_lu, **kwargs):
                    if "apply" in cmd and "--check" in cmd:
                        return 1, "", "error: patch does not apply"
                    if "apply" in cmd and "--3way" in cmd:
                        return 0, "", ""
                    if "ls-files" in cmd and "-u" in cmd:
                        return _rc, "", f"simulated ls-files -u error {_rc}"
                    return orig_run(cmd, **kwargs)

                ret, out, err = _run_dryrun("p-clean", _fail_ls_u)
                self.assertEqual(ret, 2, f"ls-files -u rc={rc_lu} must fail closed with exit 2")
                self.assertNotIn("Clean", out, f"ls-files -u rc={rc_lu} must NEVER report Clean (3-way)")
                self.assertNotIn("CONFLICT", out)
                self.assertIn("ls-files -u failed", err)
                self.assertIn(f"rc={rc_lu}", err)

            # 4. Non-vacuous controls: clean apply -> 0, genuine conflict -> 1 (CONFLICT)
            ret_ok, out_ok, err_ok = _run_dryrun("p-clean")
            self.assertEqual(ret_ok, 0, err_ok)
            self.assertIn("Clean:", out_ok)

            ret_bad, out_bad, _ = _run_dryrun("p-bad")
            self.assertEqual(ret_bad, 1)
            self.assertIn("CONFLICT", out_bad)


class TestHookBInfraPreflightAndCmdUpdateEffectiveKind(unittest.TestCase):
    @staticmethod
    def _clone_wt(base_repo: Path, wt: Path) -> None:
        subprocess.run(["git", "clone", "-q", str(base_repo), str(wt)], check=True)
        subprocess.run(["git", "-C", str(wt), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(wt), "config", "user.name", "Test"], check=True)

    def test_hook_b_broken_ineligible_infra_raises_sync_error_and_writes_last_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            self._clone_wt(base_repo, wt)

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            ebc = pkg_dir / "extract-build-config.mjs"
            ebc.write_text("export {};\n", encoding="utf-8")

            p_ok = root / "p-ok.patch"
            p_ok.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ a/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            state_dir.mkdir()
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p-ok",
                        "kind": "patch",
                        "path": str(p_ok),
                        "title": "ok",
                        "enabled": True,
                        "verify_needles": [],
                        "test_cmds": [{"cwd": "apps/server", "files": ["src/a.test.ts"]}],
                    }
                ],
            }
            hashes = ledger_lib.compute_infra_hashes(pkg_dir)
            secret_tok = "sk-1234567890abcdef1234567890abcdef"
            broken_infra = [
                tp._make_infra_target(
                    pkg_dir,
                    "extract-build-config.mjs",
                    "infra_build_script_failure",
                    error_tail=f"\x1b]52;c;cHduZWQ=\x07\x1b[31mbroken extractor key={secret_tok}\x1b[0m",
                    infra_hashes=hashes,
                )
            ]
            # Seed ledger with terminal `timeout` for infra:extract-build-config.mjs -> ineligible!
            cfg = ledger_lib.validate_autofix_config({})
            (state_dir / "autofix.json").write_text(json.dumps(cfg), encoding="utf-8")
            led = ledger_lib.AutofixLedger(state_dir / "autofix-ledger.json", cfg)
            led.record_outcome(
                tag_sha,
                "infra:extract-build-config.mjs",
                hashes["extract-build-config.mjs"],
                "timeout",
                target_kind="infra",
                summary="prior timeout",
            )

            tfe = tp.TestFailureError(
                "unit test failed in apps/server",
                cwd="apps/server",
                failing_files=["src/a.test.ts"],
                suspect_patch_ids=["p-ok"],
                file_to_patches={"apps/server/src/a.test.ts": ["p-ok"]},
                output_tail="vitest failed",
            )

            args_direct = argparse.Namespace(
                on_update=False, force=False, skip_tests=False, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", side_effect=tfe))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=broken_infra))

                with redirect_stdout(io.StringIO()), self.assertRaises(tp.SyncError) as ctx:
                    tp._run_sync_locked(args_direct)

            self.assertNotIsInstance(ctx.exception, tp.AutofixHandoff)
            self.assertEqual(ctx.exception.target_kind, "infra")
            self.assertEqual(ctx.exception.script, "extract-build-config.mjs")
            exc_msg = str(ctx.exception)
            self.assertNotIn(secret_tok, exc_msg, "SyncError must scrub secrets from error_tail")
            self.assertNotIn("\x1b", exc_msg, "SyncError must strip ANSI/OSC escapes")
            self.assertNotIn("\x07", exc_msg)
            self.assertNotIn("52;c;", exc_msg)
            self.assertIn("broken extractor", exc_msg)
            self.assertFalse(
                (state_dir / "autofix-request.json").exists(),
                "Hook B with ineligible broken infra must NOT emit autofix-request.json",
            )

            # Verify cmd_sync(--on-update) writes last-error.json (6h backoff), NEVER spawns autofix service,
            # and causes the subsequent --on-update tick to back off cleanly with exit 0!
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, stdout=subprocess.DEVNULL)
            args_on_upd = argparse.Namespace(
                on_update=True, force=False, skip_tests=False, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", side_effect=tfe))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=broken_infra))
                m_launch = es.enter_context(mock.patch.object(tp, "launch_autofix_service"))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx_exit:
                    tp.cmd_sync(args_on_upd, already_locked=True)

            self.assertEqual(ctx_exit.exception.code, 2)
            m_launch.assert_not_called()
            self.assertFalse((state_dir / "autofix-request.json").exists())
            le = json.loads((state_dir / "last-error.json").read_text(encoding="utf-8"))
            self.assertEqual(le["target_kind"], "infra")
            self.assertEqual(le["script"], "extract-build-config.mjs")
            self.assertNotIn(secret_tok, le["error"])
            self.assertNotIn("\x1b", le["error"])

            # Subsequent reconcile tick sees matching last-error.json -> 6h backoff, returns 0 cleanly without running tests or autofix!
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", side_effect=AssertionError("must back off cleanly")))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", side_effect=AssertionError("must back off cleanly")))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                backoff_out = io.StringIO()
                with redirect_stdout(backoff_out):
                    rc_backoff = tp._run_sync_locked(args_on_upd)
            self.assertEqual(rc_backoff, 0)
            self.assertIn("Backing off after recent failure", backoff_out.getvalue())

    def test_hook_b_broken_eligible_infra_emits_mixed_request_and_healthy_infra_stays_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            self._clone_wt(base_repo, wt)

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")

            p_ok = root / "p-ok.patch"
            p_ok.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ a/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            state_dir.mkdir()
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {
                        "id": "p-ok",
                        "kind": "patch",
                        "path": str(p_ok),
                        "title": "ok",
                        "enabled": True,
                        "verify_needles": [],
                        "test_cmds": [{"cwd": "apps/server", "files": ["src/a.test.ts"]}],
                    }
                ],
            }
            hashes = ledger_lib.compute_infra_hashes(pkg_dir)
            broken_infra = [
                tp._make_infra_target(
                    pkg_dir,
                    "extract-build-config.mjs",
                    "infra_build_script_failure",
                    error_tail="broken extractor",
                    infra_hashes=hashes,
                )
            ]
            tfe = tp.TestFailureError(
                "unit test failed in apps/server",
                cwd="apps/server",
                failing_files=["src/a.test.ts"],
                suspect_patch_ids=["p-ok"],
                file_to_patches={"apps/server/src/a.test.ts": ["p-ok"]},
                output_tail="vitest failed",
            )
            args = argparse.Namespace(
                on_update=False, force=False, skip_tests=False, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )

            # 1. Eligible broken infra + test failure -> mixed request (infra first, then patch)
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", side_effect=tfe))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=broken_infra))

                with redirect_stdout(io.StringIO()), self.assertRaises(tp.AutofixHandoff) as ctx_mix:
                    tp._run_sync_locked(args)

            handoff = ctx_mix.exception
            self.assertEqual(handoff.target_kind, "mixed")
            self.assertFalse(handoff.defer_half_patched_build)
            self.assertEqual(handoff.target_ids, ["infra:extract-build-config.mjs", "p-ok"])
            self.assertEqual(handoff.patch_ids, ["p-ok"])
            req = json.loads((state_dir / "autofix-request.json").read_text(encoding="utf-8"))
            self.assertEqual(req["target_kind"], "mixed")
            self.assertEqual([t["id"] for t in req["targets"]], ["infra:extract-build-config.mjs", "p-ok"])

            # 2. Control: healthy infra + test failure -> patch-only handoff
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, stdout=subprocess.DEVNULL)
            with ExitStack() as es:
                _patch_state_dir(es, state_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_patch_tests", side_effect=tfe))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))

                with redirect_stdout(io.StringIO()), self.assertRaises(tp.AutofixHandoff) as ctx_p:
                    tp._run_sync_locked(args)

            self.assertEqual(ctx_p.exception.target_kind, "patch")
            self.assertEqual(ctx_p.exception.target_ids, ["p-ok"])

    def test_cmd_update_uses_latest_report_target_kind_when_autofix_upgrades_patch_to_mixed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            req_file = root / "autofix-request.json"
            latest_file = root / "latest.json"
            req_file.write_text(
                json.dumps(
                    {
                        "request_id": "req-upgrade-1",
                        "target_kind": "patch",
                        "defer_half_patched_build": True,
                        "targets": [{"target_kind": "patch", "id": "p1", "rev": "r1"}],
                    }
                ),
                encoding="utf-8",
            )
            fake_lock = object()
            upd_args = argparse.Namespace(
                no_wait=False, no_harnesses=True, no_heal=False, force=False, skip_tests=False,
                backend=None, healer_chain=None, reviewer_chain=None,
            )

            def _run_update_case(af_rc: int, latest_payload: dict | None, *, symlink_target: Path | None = None) -> tuple[int, int, str]:
                if latest_file.exists() or latest_file.is_symlink():
                    latest_file.unlink()
                if symlink_target is not None:
                    latest_file.symlink_to(symlink_target)
                elif latest_payload is not None:
                    latest_file.write_text(json.dumps(latest_payload), encoding="utf-8")
                sync_calls = 0

                def _fake_sync(_s_args, already_locked=False):
                    nonlocal sync_calls
                    sync_calls += 1
                    return tp.EXIT_HEALING if sync_calls == 1 else 0

                err_buf = io.StringIO()
                with ExitStack() as es:
                    _patch_state_dir(
                        es,
                        root,
                        AUTOFIX_REQUEST_FILE=req_file,
                        AUTOFIX_REPORTS_DIR=root,
                        AUTOFIX_REPORT_LATEST=latest_file,
                    )
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value={"package_name": "t3code-nightly-bin", "patches": []}))
                    es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "acquire_run_lock", return_value=fake_lock))
                    es.enter_context(mock.patch.object(tp, "release_run_lock", return_value=None))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18-1", "0.1.18", 1)))
                    es.enter_context(
                        mock.patch.object(
                            tp.urllib.request,
                            "urlopen",
                            side_effect=lambda *a, **kw: io.BytesIO(json.dumps({"results": [{"Version": "0.1.18-1"}]}).encode("utf-8")),
                        )
                    )
                    es.enter_context(mock.patch.object(tp, "_check_update_already_synced", return_value=(False, [])))
                    es.enter_context(mock.patch.object(tp, "wait_for_autofix_lock_release", return_value=None))
                    es.enter_context(mock.patch.object(tp, "_acquire_run_lock_acyclic", return_value=(fake_lock, 0)))
                    es.enter_context(mock.patch.object(tp, "cmd_sync", side_effect=_fake_sync))
                    es.enter_context(mock.patch.object(tp, "_run_foreground_autofix", return_value=af_rc))
                    with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                        rc_ret = tp.cmd_update(upd_args)
                return rc_ret, sync_calls, err_buf.getvalue()

            # 1. Foreground autofix upgraded patch -> mixed and exited 1: MUST refuse Pass #2 even with defer_half_patched_build=True!
            rc1, calls1, err1 = _run_update_case(
                1,
                {
                    "request_id": "req-upgrade-1",
                    "target_kind": "mixed",
                    "overall_status": "failed",
                    "tamper_mutations": [],
                },
            )
            self.assertEqual(rc1, 1)
            self.assertEqual(calls1, 1, "upgraded mixed failure must block Pass #2")
            self.assertIn("mixed failure", err1)

            # 2. EXIT_LOCK_BUSY where active autofix upgraded to mixed and finished deferred_infra_blocked -> MUST refuse Pass #2!
            rc2, calls2, err2 = _run_update_case(
                tp.EXIT_LOCK_BUSY,
                {
                    "request_id": "req-upgrade-1",
                    "target_kind": "mixed",
                    "overall_status": "deferred_infra_blocked",
                    "tamper_mutations": [],
                },
            )
            self.assertEqual(rc2, 1)
            self.assertEqual(calls2, 1, "EXIT_LOCK_BUSY upgraded mixed failure must block Pass #2")
            self.assertIn("mixed failure", err2)

            # 3. Mismatched request_id in stale latest.json must NOT falsely block Pass #2 on patch-only defer_subset=True
            rc3, calls3, _err3 = _run_update_case(
                1,
                {
                    "request_id": "req-different-old",
                    "target_kind": "mixed",
                    "overall_status": "failed",
                    "tamper_mutations": [],
                },
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(calls3, 2, "stale latest.json from different request_id must fall back to req_kind=patch")

            # 4. Missing request_id in latest.json must NOT upgrade req_kind (strict non-empty equality!)
            rc4, calls4, _err4 = _run_update_case(
                1,
                {
                    "target_kind": "mixed",
                    "overall_status": "failed",
                    "tamper_mutations": [],
                },
            )
            self.assertEqual(rc4, 0)
            self.assertEqual(calls4, 2, "latest.json missing request_id must NOT upgrade req_kind")

            # 5. Symlinked latest.json must be refused via O_NOFOLLOW (neither reads tamper nor upgrades kind)
            outside = root / "outside-report.json"
            outside.write_text(
                json.dumps(
                    {
                        "request_id": "req-upgrade-1",
                        "target_kind": "mixed",
                        "overall_status": "failed",
                        "tamper_mutations": [],
                    }
                ),
                encoding="utf-8",
            )
            rc5, calls5, _err5 = _run_update_case(1, None, symlink_target=outside)
            self.assertEqual(rc5, 0)
            self.assertEqual(calls5, 2, "symlinked AUTOFIX_REPORT_LATEST must be ignored via O_NOFOLLOW")

    def test_setup_reconcile_and_pure_patch_backoff_prevents_30m_thrash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(base_repo, {"apps/server/src/a.ts": "export const a = 1;\n"}, "tag")
            wt = root / "wt"
            self._clone_wt(base_repo, wt)

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")

            p_ok = root / "p-ok.patch"
            p_ok.write_text(
                "diff --git a/apps/server/src/a.ts b/apps/server/src/a.ts\n"
                "--- a/apps/server/src/a.ts\n"
                "+++ a/apps/server/src/a.ts\n"
                "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            reports_dir = state_dir / "autofix-reports"
            reports_dir.mkdir(parents=True)
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p-ok", "kind": "patch", "path": str(p_ok), "title": "ok", "enabled": True, "verify_needles": [], "test_cmds": []}
                ],
            }
            cfg = ledger_lib.validate_autofix_config({})
            (state_dir / "autofix.json").write_text(json.dumps(cfg), encoding="utf-8")

            # 1. Pure-patch AutofixHandoff in cmd_sync writes last-error.json with target_kind="patch" & patch_ids=["p-ok"]
            req_path = state_dir / "autofix-request.json"
            req_path.write_text(
                json.dumps(
                    ledger_lib.build_autofix_request(
                        target_version="0.1.18-nightly.20261222.6600",
                        target_commit=tag_sha,
                        targets=[{"target_kind": "patch", "id": "p-ok", "rev": tp.sha256_file(p_ok), "failure_kind": "test_failure"}],
                    )
                ),
                encoding="utf-8",
            )
            handoff = tp.AutofixHandoff(
                target_version="0.1.18-nightly.20261222.6600",
                target_commit=tag_sha,
                patch_ids=["p-ok"],
                target_ids=["p-ok"],
                target_kind="patch",
                failure_kind="test_failure",
                request_path=req_path,
                defer_half_patched_build=False,
            )
            args_upd = argparse.Namespace(
                on_update=True, force=False, skip_tests=False, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json")
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "_run_sync_locked", side_effect=handoff))
                es.enter_context(mock.patch.object(tp, "launch_autofix_service", return_value=(True, "")))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_ho = tp.cmd_sync(args_upd, already_locked=True)
            self.assertEqual(rc_ho, tp.EXIT_HEALING)
            le = json.loads((state_dir / "last-error.json").read_text(encoding="utf-8"))
            self.assertEqual(le["target_kind"], "patch")
            self.assertEqual(le["patch_ids"], ["p-ok"])

            def _run_reconcile_tick(on_update: bool = True) -> tuple[int | str, str]:
                tick_args = argparse.Namespace(
                    on_update=on_update, force=False, skip_tests=True, no_notify=True,
                    auto_install=False, no_heal=False, wait=False,
                )
                buf = io.StringIO()
                with ExitStack() as es:
                    _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json")
                    es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                    es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                    es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                    es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                    es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                    es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-ok": {"applied": False}}}))
                    es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                    es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", side_effect=RuntimeError("BYPASSED_BACKOFF")))
                    es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                    with redirect_stdout(buf):
                        try:
                            rc_t = tp._run_sync_locked(tick_args)
                            return rc_t, buf.getvalue()
                        except RuntimeError as exc:
                            return str(exc), buf.getvalue()

            # 2. Setup failure (`infra_error` in latest.json) with p-ok STILL `unattempted` -> MUST back off (no 30m thrash!)
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "infra_error",
                        "target_commit": tag_sha,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            res_ie, out_ie = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_ie, 0, "infra_error setup failure must NOT thrash every 30m")
            self.assertIn("Backing off after recent failure", out_ie)

            # 3. 0-attempt terminated_sigterm (same boot) blocks; new boot with sigterm_shutdown unblocks; sigterm_unit_timeout stays blocked!
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "terminated_sigterm",
                        "termination_reason": "sigterm_shutdown",
                        "llm_patch_attempts": 0,
                        "boot_id": "boot-same",
                        "target_commit": tag_sha,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(tp, "_get_boot_id", return_value="boot-same"):
                res_st1, out_st1 = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_st1, 0, "0-attempt SIGTERM on same boot must back off")
            self.assertIn("Backing off after recent failure", out_st1)

            with mock.patch.object(tp, "_get_boot_id", return_value="boot-new"):
                res_st2, _ = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_st2, "BYPASSED_BACKOFF", "0-attempt sigterm_shutdown on NEW boot must allow reboot recovery")

            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "terminated_sigterm",
                        "termination_reason": "sigterm_unit_timeout",
                        "llm_patch_attempts": 0,
                        "boot_id": "boot-old",
                        "target_commit": tag_sha,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(tp, "_get_boot_id", return_value="boot-new"):
                res_st3, _ = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_st3, 0, "0-attempt sigterm_unit_timeout must stay blocked even across reboot")

            # 3b. 0-attempt interrupted & tamper_abort block; future-skewed timestamps (2099) fail closed in-window!
            for st_blk in ("interrupted", "tamper_abort"):
                (reports_dir / "latest.json").write_text(
                    json.dumps(
                        {
                            "overall_status": st_blk,
                            "llm_patch_attempts": 0,
                            "target_commit": tag_sha,
                            "finished_at": "2099-01-01T00:00:00+00:00",
                        }
                    ),
                    encoding="utf-8",
                )
                res_blk, _ = _run_reconcile_tick(on_update=True)
                self.assertEqual(res_blk, 0, f"0-attempt {st_blk} (incl. future skew) must back off fail-closed")

            # 3c. Future-skewed last-error.json `at` (year 2099) also fails closed in backoff window!
            le_fut = json.loads((state_dir / "last-error.json").read_text(encoding="utf-8"))
            le_fut["at"] = "2099-01-01T00:00:00+00:00"
            (state_dir / "last-error.json").write_text(json.dumps(le_fut), encoding="utf-8")
            (reports_dir / "latest.json").write_text(
                json.dumps({"overall_status": "infra_error", "target_commit": tag_sha, "finished_at": datetime.now(timezone.utc).isoformat()}),
                encoding="utf-8",
            )
            res_fut, _ = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_fut, 0, "future-skewed last-error.json timestamp must fail closed inside backoff window")
            le_fut["at"] = datetime.now(timezone.utc).isoformat()
            (state_dir / "last-error.json").write_text(json.dumps(le_fut), encoding="utf-8")

            # 4. Contrast: manual `t3-patches sync` (on_update=False) immediately bypasses backoff!
            res_man, _ = _run_reconcile_tick(on_update=False)
            self.assertEqual(res_man, "BYPASSED_BACKOFF")

            # 5. Contrast: eligible retryable status (`deferred_deadline` in latest.json + ledger) bypasses backoff cleanly!
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "deferred_deadline",
                        "target_commit": tag_sha,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            req_path.unlink(missing_ok=True)
            led = ledger_lib.AutofixLedger(state_dir / "autofix-ledger.json", cfg)
            led.record_outcome(tag_sha, "p-ok", tp.sha256_file(p_ok), "deferred_deadline", target_kind="patch")
            res_dl, _ = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_dl, "BYPASSED_BACKOFF", "eligible deferred_deadline patch must retry cleanly")

            # 6. Terminal failure (`failed`) in ledger -> backs off cleanly for 6h!
            led.record_outcome(tag_sha, "p-ok", tp.sha256_file(p_ok), "failed", target_kind="patch")
            res_f, out_f = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_f, 0, "terminal failed pure-patch must back off for 6h")
            self.assertIn("Backing off after recent failure", out_f)

            # 7. Editing p-ok.patch changes local_patch_hashes -> immediately expires backoff even with infra_error!
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "infra_error",
                        "target_commit": tag_sha,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            p_ok.write_text(p_ok.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            res_edit, _ = _run_reconcile_tick(on_update=True)
            self.assertEqual(res_edit, "BYPASSED_BACKOFF", "hash change must expire backoff immediately")

    def test_hook_a_failed_heal_pass2_and_reconcile_catchup_and_parent_symlink_and_split_secret(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_repo = root / "base-repo"
            tag_sha = _git_init_commit(
                base_repo,
                {"apps/server/src/clean.ts": "export const c = 1;\n", "apps/server/src/conf.ts": "export const x = 999;\n"},
                "tag",
            )
            wt = root / "wt"
            self._clone_wt(base_repo, wt)
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            (pkg_dir / "extract-build-config.mjs").write_text("export {};\n", encoding="utf-8")

            p_clean = root / "p-clean.patch"
            p_clean.write_text(
                "diff --git a/apps/server/src/clean.ts b/apps/server/src/clean.ts\n"
                "--- a/apps/server/src/clean.ts\n+++ a/apps/server/src/clean.ts\n"
                "@@ -1 +1 @@\n-export const c = 1;\n+export const c = 2;\n",
                encoding="utf-8",
            )
            p_conf = root / "p-conf.patch"
            p_conf.write_text(
                "diff --git a/apps/server/src/conf.ts b/apps/server/src/conf.ts\n"
                "--- a/apps/server/src/conf.ts\n+++ a/apps/server/src/conf.ts\n"
                "@@ -1 +1 @@\n-export const x = 1;\n+export const x = 2;\n",
                encoding="utf-8",
            )
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            state_dir = root / "state"
            reports_dir = state_dir / "autofix-reports"
            parked_dir = state_dir / "parked"
            reports_dir.mkdir(parents=True)
            parked_dir.mkdir(parents=True)
            cfg = ledger_lib.validate_autofix_config({})
            (state_dir / "autofix.json").write_text(json.dumps(cfg), encoding="utf-8")

            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [
                    {"id": "p-clean", "kind": "patch", "path": str(p_clean), "title": "clean", "enabled": True, "verify_needles": [], "test_cmds": []},
                    {"id": "p-conf", "kind": "patch", "path": str(p_conf), "title": "conf", "enabled": True, "verify_needles": [], "test_cmds": []},
                ],
            }

            # 1. Hook A (Pass #1) parks p-conf, defers half-patched build, cmd_sync writes last-error.json (source=autofix_handoff)
            args_p1 = argparse.Namespace(
                on_update=True, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-clean": {"applied": False}, "p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_p1 = tp.cmd_sync(args_p1, already_locked=True)
            self.assertEqual(rc_p1, tp.EXIT_HEALING)
            le_ha = json.loads((state_dir / "last-error.json").read_text(encoding="utf-8"))
            self.assertEqual(le_ha.get("source"), "autofix_handoff")
            self.assertTrue(le_ha.get("defer_half_patched_build"))

            # 2. Autofix FAILS on p-conf -> Pass #2 (--on-update --no-heal) MUST NOT back off; proceeds to build p-clean!
            led = ledger_lib.AutofixLedger(state_dir / "autofix-ledger.json", cfg)
            led.record_outcome(tag_sha, "p-conf", tp.sha256_file(p_conf), "failed", target_kind="patch")
            (reports_dir / "latest.json").write_text(
                json.dumps({"overall_status": "failed", "llm_patch_attempts": 1, "target_commit": tag_sha, "finished_at": datetime.now(timezone.utc).isoformat()}),
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, stdout=subprocess.DEVNULL)
            args_p2 = argparse.Namespace(
                on_update=True, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=True, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-clean": {"applied": False}, "p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", side_effect=RuntimeError("REACHED_BUILD_HEALTHY_SUBSET")))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "REACHED_BUILD_HEALTHY_SUBSET"):
                    tp._run_sync_locked(args_p2)

            # 3. Next 30m tick (on_update=True, no_heal=False) after normal failed heal ALSO builds healthy subset (no 6h starvation)!
            subprocess.run(["git", "-C", str(wt), "reset", "--hard", tag_sha], check=True, stdout=subprocess.DEVNULL)
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-clean": {"applied": False}, "p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", return_value="local/patched-0.1.18"))
                es.enter_context(mock.patch.object(tp, "ensure_server_deps", side_effect=RuntimeError("REACHED_BUILD_ON_30M_TICK")))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                es.enter_context(mock.patch.object(tp, "run_infra_preflight_checks", return_value=[]))
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "REACHED_BUILD_ON_30M_TICK"):
                    tp._run_sync_locked(args_p1)

            # 4. reconcile_catchup with parked p-conf (unattempted in ledger!) + recent infra_error -> MUST NOT emit autofix-request.json!
            (state_dir / "autofix-ledger.json").unlink(missing_ok=True)
            (state_dir / "autofix-ledger.json.bak").unlink(missing_ok=True)
            (state_dir / "autofix-request.json").unlink(missing_ok=True)
            (reports_dir / "latest.json").write_text(
                json.dumps({"overall_status": "infra_error", "target_commit": tag_sha, "finished_at": datetime.now(timezone.utc).isoformat()}),
                encoding="utf-8",
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-clean": {"applied": True}, "p-conf": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                rc_out = io.StringIO()
                with redirect_stdout(rc_out):
                    rc_rc = tp._run_sync_locked(args_p1)
            self.assertEqual(rc_rc, 0)
            self.assertFalse((state_dir / "autofix-request.json").exists(), "reconcile_catchup must respect setup_blocked and NOT thrash")
            self.assertTrue((state_dir / "last-error.json").is_file(), "reconcile_catchup must not unlink last-error.json while setup_blocked")
            self.assertIn("Skipping autofix reconcile_catchup", rc_out.getvalue())

            # 5. Strip-BEFORE-scrub (split SGR secret, unterminated OSC/DCS + newline, lone CR) + parent-dir symlink O_NOFOLLOW!
            split_secret = "\x1b[33msk-ant-api03-123456\x1b[0m7890abcdef1234567890abcdef"
            san_split = tp._sanitize_error_tail_line(split_secret)
            self.assertNotIn("123456", san_split)
            self.assertNotIn("7890abcdef", san_split)
            self.assertNotIn("\x1b", san_split)

            unterm = "\x1b]52;c;evil-osc\nkeep-after-osc\r\n\x1bP123-dcs\nkeep-after-dcs\rFAKE"
            stripped = ledger_lib.strip_terminal_controls(unterm)
            self.assertIn("keep-after-osc\n", stripped)
            self.assertIn("keep-after-dcs\nFAKE", stripped)
            self.assertNotIn("\r", stripped)
            self.assertNotIn("evil-osc", stripped)
            self.assertNotIn("123-dcs", stripped)

            # Parent-dir symlink refused by _read_json_dict_nofollow!
            real_dir = root / "real-state"
            real_dir.mkdir()
            (real_dir / "last-error.json").write_text(json.dumps({"error": "secret"}), encoding="utf-8")
            sym_dir = root / "sym-state"
            sym_dir.symlink_to(real_dir)
            self.assertEqual(tp._read_json_dict_nofollow(sym_dir / "last-error.json"), {})
            self.assertEqual(tp._read_json_dict_nofollow(real_dir / "last-error.json"), {"error": "secret"})

    def test_round3_final_polish_ecma48_request_sanitization_and_setup_blocks(self) -> None:
        from contextlib import ExitStack, redirect_stdout
        from datetime import datetime, timezone

        # 1. Lone CR -> LF preserves word boundary + full ECMA-48 ESC sequences + split secret + distinctive vs generic sk-
        cr_secret = "Fetching\rsk-ant-api03-SECRET12345678"
        self.assertEqual(ledger_lib.strip_terminal_controls(cr_secret), "Fetching\nsk-ant-api03-SECRET12345678")
        scrubbed_cr = ledger_lib.scrub_secret_patterns(cr_secret)
        self.assertEqual(scrubbed_cr, "Fetching\n[REDACTED]")

        # Distinctive prefixes without leading \b still redact when fused; generic sk- preserves leading \b (no false positives)
        self.assertEqual(ledger_lib.scrub_secret_patterns("Fetchingsk-ant-api03-SECRET12345678"), "Fetching[REDACTED]")
        self.assertEqual(ledger_lib.scrub_secret_patterns("fooAIzaSySECRET123456789012"), "foo[REDACTED]")
        self.assertEqual(ledger_lib.scrub_secret_patterns("disk-1234567890abcdef"), "disk-1234567890abcdef")

        # Full ECMA-48 sequences: tput sgr0 (\x1b(B\x1b[m), charset (\x1b%G, \x1b)0), DECSC/DECRC/DECKPAM/RIS (\x1b7\x1b8\x1b=\x1bc)
        ecma = "\x1b(B\x1b[mhello\x1b%G \x1b)0\x1b7\x1b8\x1b=\x1bcworld"
        self.assertEqual(ledger_lib.strip_terminal_controls(ecma), "hello world")

        # Split generic sk- secret across \x1b(B is reunited BEFORE pattern redaction!
        split_nf = "token=sk-abcde\x1b(Bfghijklm123456 end"
        scrubbed_nf = ledger_lib.scrub_secret_patterns(split_nf)
        self.assertEqual(scrubbed_nf, "token=[REDACTED] end")
        self.assertNotIn("abcde", scrubbed_nf)
        self.assertNotIn("fghijklm", scrubbed_nf)
        self.assertNotIn("\x1b", scrubbed_nf)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            reports_dir = state_dir / "autofix-reports"
            parked_dir = state_dir / "parked"
            pkg_dir = root / "pkg"
            base_repo = root / "base"
            wt = root / "wt"
            local_dir = root / "local"
            for d in (state_dir, reports_dir, parked_dir, pkg_dir, base_repo, wt, local_dir):
                d.mkdir(parents=True, exist_ok=True)
            for name in tp.INFRA_ALLOWLIST_FILES:
                (pkg_dir / name).write_text("// ok\n", encoding="utf-8")

            # 2. _make_infra_target & emit_autofix_request sanitize error_tail before writing autofix-request.json
            raw_tail = "\x1b]52;c;pwned\x07\x1b(Bboom Fetching\rsk-ant-api03-LEAKED99999999"
            it = tp._make_infra_target(
                pkg_dir,
                "inspect-asar-patches.mjs",
                "infra_asar_inspect_failure",
                error_tail=raw_tail,
                infra_hashes=tp.compute_infra_hashes(pkg_dir),
            )
            self.assertNotIn("\x1b", it["error_tail"])
            self.assertNotIn("LEAKED99999999", it["error_tail"])
            self.assertIn("[REDACTED]", it["error_tail"])

            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json")
                req_p = tp.emit_autofix_request(
                    target_version="0.1.18",
                    target_commit="a" * 40,
                    targets=[{"target_kind": "infra", "id": "infra:build-server.mjs", "rev": "r1", "error_tail": raw_tail}],
                    target_patches=[{"id": "p1", "patch_rev": "r2", "error_tail": "err sk-proj-\x1b(BLEAKED88888888"}],
                )
            req_data = json.loads(req_p.read_text(encoding="utf-8"))
            req_text = req_p.read_text(encoding="utf-8")
            self.assertNotIn("LEAKED99999999", req_text)
            self.assertNotIn("LEAKED88888888", req_text)
            self.assertNotIn("\\u001b", req_text)
            self.assertNotIn("\x1b", req_text)
            self.assertEqual(len(req_data["targets"]), 2)

            # 3. _is_autofix_setup_blocked: infra_error with llm_patch_attempts=1 is NOT blocked; 0 or missing IS blocked
            tag_sha = "b" * 40
            now_ts = datetime.now(timezone.utc).isoformat()
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json")
                (reports_dir / "latest.json").write_text(
                    json.dumps({"overall_status": "infra_error", "llm_patch_attempts": 1, "target_commit": tag_sha, "finished_at": now_ts}),
                    encoding="utf-8",
                )
                self.assertFalse(tp._is_autofix_setup_blocked(tag_sha), "mid-heal infra_error with >=1 attempts must NOT block healthy builds")
                (reports_dir / "latest.json").write_text(
                    json.dumps({"overall_status": "infra_error", "llm_patch_attempts": 0, "target_commit": tag_sha, "finished_at": now_ts}),
                    encoding="utf-8",
                )
                self.assertTrue(tp._is_autofix_setup_blocked(tag_sha), "0-attempt infra_error MUST block")
                (reports_dir / "latest.json").write_text(
                    json.dumps({"overall_status": "infra_error", "target_commit": tag_sha, "finished_at": now_ts}),
                    encoding="utf-8",
                )
                self.assertTrue(tp._is_autofix_setup_blocked(tag_sha), "infra_error with missing llm_patch_attempts MUST fail-closed block")

            # 4. ASAR-inspect failure under setup_blocked in --on-update mode backs off cleanly (no autofix-request.json, no handoff)
            (state_dir / "autofix-request.json").unlink(missing_ok=True)
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(base_repo),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [],
            }
            args_upd = argparse.Namespace(
                on_update=True, force=False, skip_tests=True, no_notify=True,
                auto_install=False, no_heal=False, wait=False,
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "cache", root / "opt", fake_asar)))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"error": "syntax error", "rc": 1, "transient": False}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                asar_out = io.StringIO()
                with redirect_stdout(asar_out):
                    rc_asar = tp._run_sync_locked(args_upd)
            self.assertEqual(rc_asar, 0)
            self.assertFalse((state_dir / "autofix-request.json").exists(), "setup_blocked ASAR-inspect must NOT emit autofix-request.json")
            self.assertIn("Skipping autofix ASAR-inspect handoff", asar_out.getvalue())

            # 5. Disabled autofix after Hook A handoff marker (source="autofix_handoff") MUST be exempt from 6h backoff!
            p_clean = local_dir / "p-clean.patch"
            p_clean.write_text("diff --git a/a b/a\n", encoding="utf-8")
            manifest_p = {
                **manifest,
                "patches": [{"id": "p-clean", "kind": "patch", "path": str(p_clean), "title": "clean", "enabled": True, "verify_needles": [], "test_cmds": []}],
            }
            cur_infra_h = tp.compute_infra_hashes(pkg_dir)
            (state_dir / "last-error.json").write_text(
                json.dumps(
                    {
                        "source": "autofix_handoff",
                        "defer_half_patched_build": True,
                        "base_pkg": "0.1.18_nightly.20261222.6600-1",
                        "enabled_ids": ["p-clean"],
                        "local_patch_hashes": {"p-clean": tp.sha256_file(p_clean)},
                        "override_hashes": {},
                        "infra_hashes": cur_infra_h,
                        "at": now_ts,
                        "target_kind": "patch",
                        "patch_ids": ["p-conf"],
                    }
                ),
                encoding="utf-8",
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "PACMAN_DB_LOCK", root / "pacman.lck"))
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest_p))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "opt", fake_asar, root / "bin")))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {"p-clean": {"applied": False}}}))
                es.enter_context(mock.patch.object(tp, "ensure_tag_fetched", return_value=tag_sha))
                es.enter_context(mock.patch.object(tp, "reset_worktree_to_tag", side_effect=RuntimeError("REACHED_BUILD_WITH_AUTOFIX_DISABLED")))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=False))
                with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "REACHED_BUILD_WITH_AUTOFIX_DISABLED"):
                    tp._run_sync_locked(args_upd)

            # 6. t3-patches cmd_status() recursively sanitizes poisoned latest.json & last-error.json in BOTH human & JSON output!
            (reports_dir / "latest.json").write_text(
                json.dumps(
                    {
                        "overall_status": "\x1b[31mPWN\x1b[0m\nFAKE_STATUS",
                        "target_kind": "patch\x1b]52;c;evil\x07",
                        "target_version": "0.1.18 sk-ant-a\x1b(Bpi03-STATUSLEAK123456",
                        "backend": "hermes\x1b(B",
                        "model": "deepseek\x1b[32m",
                        "finished_at": now_ts,
                    }
                ),
                encoding="utf-8",
            )
            (state_dir / "last-error.json").write_text(
                json.dumps(
                    {
                        "base_pkg": "0.1.18_nightly.20261222.6600-1",
                        "target_kind": "infra",
                        "script": "build-server.mjs\x1b[31m",
                        "at": now_ts,
                        "error": "boom \x1b]52;c;evil\x07\nFAKE_ERR sk-ant-a\x1b(Bpi03-ERRLEAK654321",
                    }
                ),
                encoding="utf-8",
            )
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18_nightly.20261222.6600-1", "0.1.18-nightly.20261222.6600", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "cache", root / "opt", fake_asar)))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": tag_sha[:12], "checks": {}}))
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                buf_st_human = io.StringIO()
                with redirect_stdout(buf_st_human):
                    rc_st_h = tp.cmd_status(argparse.Namespace(json=False, check_upstream=False))
                buf_st_json = io.StringIO()
                with redirect_stdout(buf_st_json):
                    rc_st_j = tp.cmd_status(argparse.Namespace(json=True, check_upstream=False))
            self.assertEqual(rc_st_h, 0)
            self.assertEqual(rc_st_j, 0)
            st_human = buf_st_human.getvalue()
            st_json_raw = buf_st_json.getvalue()
            for rendered in (st_human, st_json_raw):
                self.assertNotIn("\x1b", rendered)
                self.assertNotIn("\\u001b", rendered)
                self.assertNotIn("52;c;evil", rendered)
                self.assertNotIn("STATUSLEAK123456", rendered)
                self.assertNotIn("ERRLEAK654321", rendered)
                self.assertIn("[REDACTED]", rendered)
            self.assertIn("last run PWN FAKE_STATUS [patch] on 0.1.18 [REDACTED] via hermes/deepseek", st_human)
            self.assertIn("Last background infra: build-server.mjs error", st_human)
            self.assertIn("boom FAKE_ERR [REDACTED]", st_human)
            st_payload = json.loads(st_json_raw)
            self.assertEqual(st_payload["latest_autofix_report"]["overall_status"], "PWN\nFAKE_STATUS")
            self.assertEqual(st_payload["latest_autofix_report"]["target_version"], "0.1.18 [REDACTED]")
            self.assertEqual(st_payload["last_error"]["script"], "build-server.mjs")
            self.assertEqual(st_payload["last_error"]["error"], "boom \nFAKE_ERR [REDACTED]")

    def test_astra_r5_scrub_before_truncate_parked_status_and_parent_nofollow(self) -> None:
        from contextlib import ExitStack, redirect_stdout
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            reports_dir = state_dir / "autofix-reports"
            parked_dir = state_dir / "parked"
            pkg_dir = root / "pkg"
            wt = root / "wt"
            for d in (state_dir, reports_dir, parked_dir, pkg_dir, wt):
                d.mkdir(parents=True, exist_ok=True)
            for name in tp.INFRA_ALLOWLIST_FILES:
                (pkg_dir / name).write_text("// ok\n", encoding="utf-8")
            fake_asar = root / "app.asar"
            fake_asar.write_bytes(b"asar")

            # 1. Scrub BEFORE truncating error_tail: token straddling the -2500 boundary must NOT lose `sk-ant-` prefix!
            # Raw len = 34 + 2485 = 2519 (>2500), so truncating before scrubbing would drop `sk-ant-api03-BOUN` and leak `DARYSECRET999999`!
            boundary_err = "sk-ant-api03-BOUNDARYSECRET999999 " + ("x" * 2485)
            with mock.patch.object(tp, "run_cmd", return_value=(1, "", boundary_err)):
                fails = tp.run_infra_preflight_checks(pkg_dir, fake_asar, wt)
            self.assertEqual(len(fails), 1)
            self.assertNotIn("DARYSECRET999999", fails[0]["error_tail"])
            self.assertIn("[REDACTED]", fails[0]["error_tail"])

            # 2. park_patch sanitizes err_text BEFORE persisting parked metadata; cmd_status sanitizes poisoned parked files!
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, PARKED_DIR=parked_dir)
                tp.park_patch(
                    {"id": "p-park", "title": "park test"},
                    "diff --git a/a b/a\n",
                    "0.1.18",
                    "a" * 40,
                    "error: patch failed: src/a.ts\n\x1b]52;c;evil\x07tok=sk-ant-a\x1b(Bpi03-PARKWRITE123456\n",
                )
            raw_pk_txt = (parked_dir / "p-park.json").read_text(encoding="utf-8")
            self.assertNotIn("PARKWRITE123456", raw_pk_txt)
            self.assertNotIn("\x1b", raw_pk_txt)
            self.assertNotIn("\\u001b", raw_pk_txt)
            self.assertIn("[REDACTED]", raw_pk_txt)

            # Poison an existing parked metadata JSON on disk (simulating pre-existing/untrusted file) and inspect cmd_status
            pk_obj = json.loads(raw_pk_txt)
            pk_obj["target_version"] = "0.1.18\x1b[31mPWN\x1b[0m\nFAKEVER"
            pk_obj["conflicts"] = ["src/a.ts\x1b]52;c;evil\x07 sk-ant-a\x1b(Bpi03-PARKSTAT999999"]
            pk_obj["error_tail"] = ["line \x1b(Bsk-ant-api03-PARKTAIL888888"]
            (parked_dir / "p-park.json").write_text(json.dumps(pk_obj), encoding="utf-8")
            manifest = {
                "repo": "example/t3",
                "base_repo_dir": str(root),
                "worktree_dir": str(wt),
                "pkg_dir": str(pkg_dir),
                "package_name": "t3code-nightly-bin",
                "patches": [],
            }
            with ExitStack() as es:
                _patch_state_dir(es, state_dir, AUTOFIX_REPORTS_DIR=reports_dir, AUTOFIX_REPORT_LATEST=reports_dir / "latest.json", PARKED_DIR=parked_dir)
                es.enter_context(mock.patch.object(tp, "AUTOFIX_CONFIG_PATH", state_dir / "autofix.json"))
                es.enter_context(mock.patch.object(tp, "load_manifest", return_value=manifest))
                es.enter_context(mock.patch.object(tp, "get_installed_pkg", return_value=("0.1.18-1", "0.1.18", 1)))
                es.enter_context(mock.patch.object(tp, "pkg_paths", return_value=(root / "cache", root / "opt", fake_asar)))
                es.enter_context(mock.patch.object(tp, "inspect_installed_asar", return_value={"commitHash": "a" * 12, "checks": {}}))
                es.enter_context(mock.patch.object(tp, "read_active_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "read_active_autofix_lock", return_value=None))
                es.enter_context(mock.patch.object(tp, "autofix_enabled", return_value=True))
                buf_h = io.StringIO()
                with redirect_stdout(buf_h):
                    self.assertEqual(tp.cmd_status(argparse.Namespace(json=False, check_upstream=False)), 0)
                buf_j = io.StringIO()
                with redirect_stdout(buf_j):
                    self.assertEqual(tp.cmd_status(argparse.Namespace(json=True, check_upstream=False)), 0)
            for out_s in (buf_h.getvalue(), buf_j.getvalue()):
                self.assertNotIn("\x1b", out_s)
                self.assertNotIn("\\u001b", out_s)
                self.assertNotIn("52;c;evil", out_s)
                self.assertNotIn("PARKSTAT999999", out_s)
                self.assertNotIn("PARKTAIL888888", out_s)
                self.assertIn("[REDACTED]", out_s)
            self.assertIn("0.1.18PWN FAKEVER", buf_h.getvalue())

            # 3. Symlinked parent directory on parked-file reader MUST be refused (parent+leaf O_NOFOLLOW)
            sym_parked = root / "sym-parked"
            sym_parked.symlink_to(parked_dir)
            with mock.patch.object(tp, "PARKED_DIR", sym_parked):
                self.assertIsNone(tp.read_valid_parked_meta("p-park"))
                self.assertEqual(tp.list_valid_parked_entries(), [])
            self.assertIsNone(tp._read_regular_file_nofollow(sym_parked / "p-park.json"))
            with mock.patch.object(tp, "PARKED_DIR", parked_dir):
                self.assertIsNotNone(tp.read_valid_parked_meta("p-park"))
                self.assertEqual(len(tp.list_valid_parked_entries()), 1)

            # 4. ASAR inspector diagnostics scrub BEFORE [:200] truncation (both rc!=0 error & invalid JSON preview)
            asar_manifest = {"package_name": "t3code-nightly-bin", "pkg_dir": str(pkg_dir)}
            # Raw len = 186 + 34 = 220 (>200), so truncating before scrubbing would chop inside the token & leave raw prefix/ESC!
            err_200 = ("a" * 185) + " sk-ant-a\x1b(Bpi03-ASAR200LEAK999999"
            with mock.patch.object(tp, "run_cmd", return_value=(1, "", err_200)):
                res_asar_err = tp.inspect_installed_asar(asar_manifest, asar_path=fake_asar)
            self.assertNotIn("ASAR200LEAK", res_asar_err["error"])
            self.assertNotIn("sk-ant-", res_asar_err["error"])
            self.assertNotIn("\x1b", res_asar_err["error"])
            self.assertIn("[REDACTED]", res_asar_err["error"])

            out_bad_json = ("b" * 185) + " sk-ant-a\x1b(Bpi03-JSON200LEAK888888"
            with mock.patch.object(tp, "run_cmd", return_value=(0, out_bad_json, "")):
                with self.assertRaises(tp.SyncError) as cm_json:
                    tp.inspect_installed_asar(asar_manifest, asar_path=fake_asar)
            json_err_msg = str(cm_json.exception)
            self.assertNotIn("JSON200LEAK", json_err_msg)
            self.assertNotIn("sk-ant-", json_err_msg)
            self.assertNotIn("\x1b", json_err_msg)
            self.assertNotIn("\\x1b", json_err_msg)
            self.assertIn("[REDACTED]", json_err_msg)

            # 5. print_parked_banner() and cmd_parked() sanitize poisoned parked metadata
            banner_buf = io.StringIO()
            with redirect_stdout(banner_buf):
                tp.print_parked_banner(
                    [
                        {
                            "id": "p-park\x1b[31m",
                            "target_version": "0.1.18\x1b]52;c;evil\x07\nFAKEVER",
                            "pr_head_oid": "abcdef1234\x1b(B999",
                            "conflicts": ["src/a.ts sk-ant-a\x1b(Bpi03-BANNERLEAK123456"],
                        }
                    ],
                    context="sync",
                )
            banner_txt = banner_buf.getvalue()
            self.assertNotIn("\x1b", banner_txt)
            self.assertNotIn("52;c;evil", banner_txt)
            self.assertNotIn("BANNERLEAK123456", banner_txt)
            self.assertIn("[REDACTED]", banner_txt)
            self.assertIn("* p-park @ abcdef1234 (vs 0.1.18 FAKEVER): src/a.ts [REDACTED]", banner_txt)

            parked_cmd_buf = io.StringIO()
            with mock.patch.object(tp, "PARKED_DIR", parked_dir), redirect_stdout(parked_cmd_buf):
                rc_pk = tp.cmd_parked(argparse.Namespace())
            self.assertEqual(rc_pk, 0)
            pk_cmd_txt = parked_cmd_buf.getvalue()
            self.assertNotIn("\x1b", pk_cmd_txt)
            self.assertNotIn("52;c;evil", pk_cmd_txt)
            self.assertNotIn("PARKSTAT999999", pk_cmd_txt)
            self.assertIn("[REDACTED]", pk_cmd_txt)
            self.assertIn("0.1.18PWN FAKEVER", pk_cmd_txt)


if __name__ == "__main__":
    unittest.main()
